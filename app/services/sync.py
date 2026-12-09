import re
from datetime import datetime, time as datetime_time
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo
from loguru import logger
from app.config.settings import Settings
from app.models.domain import (
    Commit,
    DiscoveredRepo,
    ClassifiedCommit,
    RedmineFeature,
    SyncResult,
    WorkTodo,
)
from app.github.client import GitHubClient
from app.gitlab.client import GitLabClient
from app.redmine.client import RedmineClient
from app.mappings.resolver import MappingResolver
from app.database.repository import DatabaseRepository
from app.database.connection import db_session
from app.services.classifier import FeatureClassifierService
from app.services.reporting import ReportingService
from app.services.todo_planner import TodoPlannerService
from app.services.feature_match import (
    best_feature_for_commits,
    match_feature_by_name,
)


class MissingParentError(Exception):
    """Raised when to-dos would be written without a matched parent feature and user has not confirmed."""

    def __init__(self, todos: List[WorkTodo]):
        self.todos = list(todos)
        features = sorted({(t.feature_name or "").strip() or "(unnamed)" for t in self.todos})
        super().__init__(
            f"{len(self.todos)} to-do(s) have no matched parent feature in Redmine "
            f"({', '.join(features)}). Confirm to proceed."
        )

    def as_detail(self) -> dict:
        return {
            "code": "missing_parent",
            "message": str(self),
            "count": len(self.todos),
            "feature_names": sorted(
                {(t.feature_name or "").strip() or "(unnamed)" for t in self.todos}
            ),
            "subjects": [t.subject for t in self.todos[:8]],
        }


class ParentRejectedError(Exception):
    """The parent shown in the plan cannot be used. Never substitute a different one."""


def _relabel_description(description: str, feature_name: str) -> str:
    """Keep the generated 'Feature:' header line in step with the actual parent."""
    return re.sub(
        r"(?m)^(Repository: .*\n)Feature: .*$",
        lambda m: f"{m.group(1)}Feature: {feature_name}",
        description or "",
    )


def _match_feature(features: List[RedmineFeature], name: str) -> Optional[RedmineFeature]:
    """Exact case-insensitive match, then fuzzy related name match."""
    target = (name or "").strip().lower()
    if not target:
        return None
    for feature in features:
        if feature.subject.strip().lower() == target:
            return feature
    hit = match_feature_by_name(name, features)
    return hit[0] if hit else None


class SyncService:
    """Orchestrates Git discovery, AI classification, to-do creation, and time logging."""

    def __init__(
        self,
        settings: Settings,
        github_client: GitHubClient,
        gitlab_client: GitLabClient,
        redmine_client: RedmineClient,
        mapping_resolver: MappingResolver,
        classifier_service: FeatureClassifierService,
    ):
        self.settings = settings
        self.github_client = github_client
        self.gitlab_client = gitlab_client
        self.redmine_client = redmine_client
        self.mapping_resolver = mapping_resolver
        self.classifier_service = classifier_service
        self.reporting_service = ReportingService()
        self.todo_planner = TodoPlannerService(
            daily_hour_goal=settings.daily_hour_goal,
            min_todos=settings.min_todos,
            max_todos=settings.max_todos,
        )
        self._author_name = self._resolve_author_name()

    def _resolve_author_name(self) -> str:
        """Returns AUTHOR_NAME from settings, or auto-detects it from the Git provider API."""
        if self.settings.author_name:
            logger.info(f"Using configured author name: '{self.settings.author_name}'")
            return self.settings.author_name

        logger.info("AUTHOR_NAME not set — auto-detecting from Git provider token...")

        if self.settings.github_token:
            name = self.github_client.get_authenticated_user()
            if name:
                logger.info(f"Auto-detected author name from GitHub: '{name}'")
                return name

        if self.settings.gitlab_token:
            name = self.gitlab_client.get_authenticated_user()
            if name:
                logger.info(f"Auto-detected author name from GitLab: '{name}'")
                return name

        raise ValueError(
            "Could not determine author name. "
            "Either set AUTHOR_NAME in .env or ensure GITHUB_TOKEN / GITLAB_TOKEN is valid."
        )

    def _get_date_range(self, date_str: str) -> tuple[datetime, datetime]:
        """Calculates timezone-aware start and end datetimes in UTC for the query."""
        try:
            tz = ZoneInfo(self.settings.timezone)
        except Exception as e:
            logger.warning(f"Invalid timezone '{self.settings.timezone}' ({e}). Falling back to UTC.")
            tz = ZoneInfo("UTC")

        parsed_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        local_start = datetime.combine(parsed_date, datetime_time.min, tzinfo=tz)
        local_end = datetime.combine(parsed_date, datetime_time.max, tzinfo=tz)
        return local_start.astimezone(ZoneInfo("UTC")), local_end.astimezone(ZoneInfo("UTC"))

    def _discover_repos(self) -> List[DiscoveredRepo]:
        """Fetches repositories from GitHub and/or GitLab."""
        discovered: List[DiscoveredRepo] = []
        seen: set[str] = set()

        if self.settings.github_token:
            try:
                for repo in self.github_client.list_repos():
                    key = f"github:{repo.full_name.lower()}"
                    if key not in seen:
                        seen.add(key)
                        discovered.append(repo)
            except Exception as e:
                logger.error(f"GitHub repo discovery failed: {e}")

        if self.settings.gitlab_token:
            try:
                for repo in self.gitlab_client.list_repos():
                    key = f"gitlab:{repo.full_name.lower()}"
                    if key not in seen:
                        seen.add(key)
                        discovered.append(repo)
            except Exception as e:
                logger.error(f"GitLab repo discovery failed: {e}")

        # Also include YAML-only overrides that may not appear in discovery
        for repo_key in self.mapping_resolver.mappings.keys():
            provider = self.mapping_resolver.providers.get(repo_key)
            # Prefer gitlab if configured (common for Digiflux), else github
            if not provider:
                if self.settings.gitlab_token and not any(
                    r.full_name.lower() == repo_key for r in discovered
                ):
                    provider = "gitlab" if self.settings.gitlab_token else "github"
                elif self.settings.github_token:
                    provider = "github"
                else:
                    continue
            if not any(r.full_name.lower() == repo_key and r.provider == provider for r in discovered):
                # Avoid duplicate same full_name+provider
                if not any(r.full_name.lower() == repo_key for r in discovered):
                    discovered.append(
                        DiscoveredRepo(
                            full_name=repo_key,
                            name=repo_key.split("/")[-1],
                            provider=provider if provider in ("github", "gitlab") else "gitlab",
                        )
                    )

        logger.info(f"Total discovered repositories: {len(discovered)}")
        return discovered

    def _fetch_commits_for_repo(
        self,
        repository: str,
        provider: str,
        since: datetime,
        until: datetime,
    ) -> List[Commit]:
        """Fetches commits from the specified provider only."""
        if provider == "github":
            if not self.settings.github_token:
                logger.warning(f"No GitHub token; skipping '{repository}'.")
                return []
            return self.github_client.fetch_commits(
                repository=repository,
                author_name=self._author_name,
                since=since,
                until=until,
            )

        if provider == "gitlab":
            if not self.settings.gitlab_token:
                logger.warning(f"No GitLab token; skipping '{repository}'.")
                return []
            return self.gitlab_client.fetch_commits(
                repository=repository,
                author_name=self._author_name,
                since=since,
                until=until,
            )

        logger.error(f"Unknown provider '{provider}' for repository '{repository}'.")
        return []

    def sync_date(
        self,
        date_str: str,
        dry_run: bool = False,
        *,
        allow_missing_parent: bool = False,
    ) -> SyncResult:
        """Runs the sync workflow for a specific date.

        When dry_run=True, fetches/classifies/plans but does not write to Redmine.
        """
        utc_since, utc_until = self._get_date_range(date_str)
        logger.info(
            f"Starting synchronization for {date_str} "
            f"(UTC Range: {utc_since.isoformat()} to {utc_until.isoformat()})"
            + (" [DRY RUN]" if dry_run else "")
        )

        sync_result = SyncResult(date=date_str, processed_commits_count=0, dry_run=dry_run)

        # 1. Discover repos from both providers
        discovered = self._discover_repos()
        if not discovered:
            logger.warning("No repositories discovered. Sync complete with 0 operations.")
            return sync_result

        # 2. Load Redmine projects for fuzzy matching
        try:
            redmine_projects = self.redmine_client.get_projects()
        except Exception as e:
            error_msg = f"Failed to load Redmine projects: {e}"
            logger.error(error_msg)
            sync_result.errors.append(error_msg)
            return sync_result

        project_by_name = {p.name: p for p in redmine_projects}

        # 3. Resolve each repo → Redmine project, fetch commits from the correct provider
        all_commits: List[Commit] = []
        repo_project_map: Dict[str, str] = {}  # repo full_name -> project name

        for repo in discovered:
            project_name = self.mapping_resolver.resolve_project(
                repository=repo.full_name,
                redmine_projects=redmine_projects,
                repo_short_name=repo.name,
            )
            if not project_name:
                sync_result.unmapped_repos.append(f"{repo.provider}:{repo.full_name}")
                continue

            if project_name not in project_by_name:
                # Override may use a name that still needs lookup
                matched = self.redmine_client.get_project(project_name)
                if matched:
                    project_by_name[matched.name] = matched
                    project_name = matched.name
                else:
                    sync_result.errors.append(
                        f"Redmine project '{project_name}' not found for repo '{repo.full_name}'."
                    )
                    continue

            provider = self.mapping_resolver.resolve_provider(repo.full_name, repo) or repo.provider
            repo_project_map[repo.full_name] = project_name

            try:
                commits = self._fetch_commits_for_repo(
                    repository=repo.full_name,
                    provider=provider,
                    since=utc_since,
                    until=utc_until,
                )
                all_commits.extend(commits)
            except Exception as e:
                error_msg = f"Failed fetching commits for '{repo.full_name}' ({provider}): {e}"
                logger.error(error_msg)
                sync_result.errors.append(error_msg)

        if not all_commits:
            logger.info(f"No commits found for author '{self._author_name}' on {date_str}.")
            if sync_result.unmapped_repos:
                logger.warning(f"Unmapped repos: {sync_result.unmapped_repos}")
            return sync_result

        sync_result.processed_commits_count = len(all_commits)

        # 4. Classify commits → features (with cache)
        classified: List[ClassifiedCommit] = []

        with db_session() as session:
            db_repo = DatabaseRepository(session)

            uncached_by_repo: Dict[str, List[Commit]] = {}
            cached_feature_by_hash: Dict[Tuple[str, str], str] = {}

            for commit in all_commits:
                cached = db_repo.get_cached_prediction(commit.hash, commit.repository)
                if cached:
                    logger.info(
                        f"Cache hit: Commit {commit.hash[:8]} → '{cached.predicted_feature}'"
                    )
                    cached_feature_by_hash[(commit.hash, commit.repository)] = cached.predicted_feature
                    sync_result.cached_commits_count += 1
                else:
                    uncached_by_repo.setdefault(commit.repository, []).append(commit)

            # Resolve features for cached commits
            features_cache: Dict[int, list] = {}
            plannings_cache: Dict[int, list] = {}

            def _features_for_project(project_id: int):
                if project_id not in features_cache:
                    features_cache[project_id] = self.redmine_client.get_features(project_id)
                return features_cache[project_id]

            def _plannings_for_project(project_id: int):
                if project_id not in plannings_cache:
                    plannings_cache[project_id] = self.redmine_client.get_plannings(project_id)
                return plannings_cache[project_id]

            default_feature_cache: Dict[int, Optional[RedmineFeature]] = {}

            def _ensure_default_feature(project_id: int) -> Optional[RedmineFeature]:
                """
                Idempotently find-or-create the shared default ("General
                Development") catch-all Feature for a project, so a to-do with
                no genuinely related Feature still gets a real parent during
                planning instead of showing unresolved. Cached per project for
                the rest of this sync run — at most one lookup/creation call
                per project, reused for every other unmatched to-do.
                """
                if project_id in default_feature_cache:
                    return default_feature_cache[project_id]
                try:
                    feature = self.redmine_client.ensure_feature(
                        project_id, self.settings.default_feature
                    )
                except Exception as e:
                    logger.error(
                        f"Could not ensure default Feature for project {project_id}: {e}"
                    )
                    feature = None
                default_feature_cache[project_id] = feature
                if feature and project_id in features_cache:
                    existing_ids = {f.id for f in features_cache[project_id]}
                    if feature.id not in existing_ids:
                        features_cache[project_id] = features_cache[project_id] + [feature]
                return feature

            def _scoped_features(project_id: int, commits_for_scope: List[Commit]):
                """
                Some Redmine setups group Features under a broader Planning
                issue (Planning -> Feature -> To-Do). Matching a commit against
                every Feature in the whole project makes a broad/generic-sounding
                Feature look related to almost anything; narrowing the search to
                the Planning's own children first fixes that. Falls back to the
                full project Feature list whenever there's no Planning tracker,
                no confident Planning match, or the matched Planning has no
                Feature children yet — Planning-awareness only narrows the
                search, it never blocks a match the flat lookup would've found.
                """
                all_features = _features_for_project(project_id)
                plannings = _plannings_for_project(project_id)
                if not plannings:
                    return None, all_features

                planning_hit = best_feature_for_commits(commits_for_scope, plannings)
                if not planning_hit:
                    return None, all_features

                planning, score = planning_hit
                scoped = self.redmine_client.get_features(project_id, planning_id=planning.id)
                if not scoped:
                    logger.info(
                        f"Planning '{planning.subject}' #{planning.id} matched "
                        f"(score {score:.1f}) but has no Feature children yet; "
                        "searching the whole project instead."
                    )
                    return planning, all_features

                logger.info(
                    f"Scoped Feature search to Planning '{planning.subject}' "
                    f"#{planning.id} (score {score:.1f}) — {len(scoped)} Feature(s) under it."
                )
                return planning, scoped

            for commit in all_commits:
                project_name = repo_project_map.get(commit.repository)
                if not project_name:
                    continue
                project = project_by_name.get(project_name)
                if not project:
                    continue

                feature_name = cached_feature_by_hash.get((commit.hash, commit.repository))
                if feature_name:
                    planning, features = _scoped_features(project.id, [commit])
                    parent, feature_name = self._resolve_feature_parent(
                        features,
                        feature_name,
                        commits=[commit],
                        fallback_features=_features_for_project(project.id),
                    )
                    if not parent:
                        parent = _ensure_default_feature(project.id)
                        if parent:
                            feature_name = parent.subject
                    classified.append(
                        ClassifiedCommit(
                            commit=commit,
                            project_name=project.name,
                            project_id=project.id,
                            feature_name=feature_name,
                            parent_issue_id=parent.id if parent else None,
                            planning_id=planning.id if planning else None,
                            planning_name=planning.subject if planning else None,
                        )
                    )

            # AI-classify uncached commits per repository
            feedback_logs = db_repo.get_feedback_logs()
            for repo, commits in uncached_by_repo.items():
                project_name = repo_project_map.get(repo)
                if not project_name:
                    continue
                project = project_by_name.get(project_name)
                if not project:
                    continue

                planning, features = _scoped_features(project.id, commits)
                all_project_features = _features_for_project(project.id)
                classification_result = self.classifier_service.classify_commits(
                    repository=repo,
                    project_name=project.name,
                    commits=commits,
                    features=features,
                    feedback_logs=feedback_logs,
                    fallback_features=all_project_features,
                )

                hash_to_feature: Dict[str, str] = {}
                for selection in classification_result.selected_features:
                    for h in selection.commits:
                        hash_to_feature[h] = selection.feature_name
                        matched = [c for c in commits if c.hash == h]
                        for commit in matched:
                            db_repo.save_cache_entry(
                                commit_hash=commit.hash,
                                repository=commit.repository,
                                predicted_feature=selection.feature_name,
                                confidence=selection.confidence,
                                reason=selection.reason,
                                provider=self.settings.ai_provider,
                            )

                for commit in commits:
                    feature_name = hash_to_feature.get(commit.hash, self.settings.default_feature)
                    parent, feature_name = self._resolve_feature_parent(
                        features,
                        feature_name,
                        commits=[commit],
                        fallback_features=all_project_features,
                    )
                    if not parent:
                        parent = _ensure_default_feature(project.id)
                        if parent:
                            feature_name = parent.subject
                    classified.append(
                        ClassifiedCommit(
                            commit=commit,
                            project_name=project.name,
                            project_id=project.id,
                            planning_id=planning.id if planning else None,
                            planning_name=planning.subject if planning else None,
                            feature_name=feature_name,
                            parent_issue_id=parent.id if parent else None,
                        )
                    )

        if not classified:
            logger.info("No commits could be classified into Redmine projects/features.")
            return sync_result

        # 5. Plan to-dos + distribute 8h across the day
        todos = self.todo_planner.plan(classified, date_str)
        sync_result.todos_planned = len(todos)
        sync_result.planned_todos = todos

        # 6. Create/update Redmine issues and log time entries (skipped in dry-run)
        if dry_run:
            sync_result.hours_logged = round(sum(t.hours for t in todos), 2)
            missing_parents = [t for t in todos if not t.parent_issue_id]
            if missing_parents:
                logger.warning(
                    f"DRY RUN: {len(missing_parents)} to-do(s) have no matched parent feature."
                )
            logger.info(
                f"DRY RUN: skipping Redmine writes. Would create/update "
                f"{len(todos)} to-do(s) totaling {sync_result.hours_logged}h."
            )
        else:
            self._assert_parents_or_confirm(todos, allow_missing_parent=allow_missing_parent)
            failed: List[WorkTodo] = []
            for todo in todos:
                ok = self._upsert_todo_and_time(
                    todo,
                    date_str,
                    sync_result,
                    allow_missing_parent=allow_missing_parent,
                )
                if not ok:
                    failed.append(todo)
            if failed:
                sync_result.planned_todos = failed
                sync_result.todos_planned = len(failed)
                sync_result.dry_run = True
                sync_result.errors.append(
                    f"Wrote {len(todos) - len(failed)} of {len(todos)} to-do(s). "
                    f"{len(failed)} failed and remain for retry "
                    f"(already-written subjects will be reused, not duplicated)."
                )

        # 7. Export reports (group by feature for compatibility)
        commits_by_feature: Dict[str, List[Commit]] = {}
        for item in classified:
            commits_by_feature.setdefault(item.feature_name, []).append(item.commit)

        if not dry_run:
            try:
                self.reporting_service.export_reports(commits_by_feature, date_str)
                logger.info("Daily summaries successfully exported (Markdown, HTML, CSV).")
            except Exception as e:
                logger.error(f"Error exporting reports: {e}")
                sync_result.errors.append(f"Failed exporting reports: {e}")
        else:
            logger.info("DRY RUN: skipping report export.")

        logger.info(
            f"Synchronization complete. Commits={sync_result.processed_commits_count}, "
            f"todos={sync_result.todos_planned}, created={len(sync_result.created_issues)}, "
            f"updated={len(sync_result.updated_issues)}, "
            f"hours={sync_result.hours_logged}, time_entries={sync_result.time_entries_created}."
        )
        return sync_result

    def _resolve_feature_parent(
        self,
        features: List[RedmineFeature],
        feature_name: str,
        commits: Optional[List[Commit]] = None,
        fallback_features: Optional[List[RedmineFeature]] = None,
    ) -> Tuple[Optional[RedmineFeature], str]:
        """
        Bind a feature label to a real Redmine parent — but only when we're actually
        confident about it (exact/fuzzy name match, or a commit-content match that
        clears CONTENT_MATCH_MIN). Forcing a low-confidence guess onto *any* existing
        Feature is worse than leaving it unresolved: it silently misattributes real
        work to the wrong parent. When nothing matches in `features` (typically
        Planning-scoped), retry against `fallback_features` (typically the whole
        project) before giving up — a wrong/weak Planning match shouldn't hide a
        genuinely related Feature that lives elsewhere. When nothing matches even
        then, return None instead — at write time `ensure_feature()` will
        create/find the Feature by its actual (AI-resolved) name, and a missing
        parent surfaces via the normal missing-parent confirmation flow rather than
        a wrong-but-valid one.
        """
        candidate_lists = [features]
        if fallback_features and fallback_features is not features:
            candidate_lists.append(fallback_features)

        for candidates in candidate_lists:
            parent = _match_feature(candidates, feature_name)
            if parent:
                return parent, parent.subject

            # Cached/AI label may be default or stale — try relatedness from commit content
            if commits:
                related = best_feature_for_commits(commits, candidates)
                if related:
                    feature, score = related
                    logger.info(
                        f"Remapped '{feature_name}' → related feature '{feature.subject}' "
                        f"(#{feature.id}, score {score:.1f})"
                    )
                    return feature, feature.subject

            default_name = self.settings.default_feature
            if (feature_name or "").strip().lower() != (default_name or "").strip().lower():
                parent = _match_feature(candidates, default_name)
                if parent:
                    logger.info(
                        f"Feature '{feature_name}' not found; using default '{parent.subject}' "
                        f"(#{parent.id})."
                    )
                    return parent, parent.subject

        logger.info(
            f"No confident Feature match for '{feature_name}' during planning; "
            "leaving parent unresolved so it can be created/matched by name at write time."
        )
        default_name = self.settings.default_feature
        return None, (feature_name or default_name).strip() or default_name

    def _assert_parents_or_confirm(
        self, todos: List[WorkTodo], *, allow_missing_parent: bool
    ) -> None:
        missing = [t for t in todos if not t.parent_issue_id]
        if missing and not allow_missing_parent:
            raise MissingParentError(missing)

    def _pick_existing_feature_parent(
        self,
        project_id: int,
        feature_name: str,
        todo: Optional[WorkTodo] = None,
    ) -> Optional[RedmineFeature]:
        """
        Pick an existing Feature tracker issue to parent a To-Do.
        Used ONLY when creating a new Feature failed (e.g. no rights) — never
        Support/Meeting. Tries a real match first (name, then commit content, both
        at their normal confidence thresholds — never an unconditional min_score=0
        "whatever scores highest" pick, which would attach unrelated work to
        whichever Feature happens to have the most generic name). Falls back to
        the first existing Feature only as a genuine last resort, so a To-Do is
        never left without any parent when Feature creation isn't possible.
        """
        planning_id = todo.planning_id if todo else None
        features = (
            self.redmine_client.get_features(project_id, planning_id=planning_id)
            if planning_id
            else []
        )
        if not features:
            # No Planning scope, or the scoped search came up empty — search the
            # whole project rather than dead-ending.
            features = self.redmine_client.get_features(project_id)
        if not features:
            return None

        hit = match_feature_by_name(feature_name, features, min_score=45)
        if hit:
            return hit[0]

        commits = list(todo.commits) if todo and todo.commits else []
        if commits:
            related = best_feature_for_commits(commits, features)
            if related:
                return related[0]

        if todo and (todo.subject or todo.description):
            from datetime import timezone

            probe = Commit(
                hash="fallback-probe",
                message=todo.subject or "",
                description=todo.description or "",
                author="",
                repository="",
                committed_date=datetime.now(timezone.utc),
            )
            related = best_feature_for_commits([probe], features)
            if related:
                return related[0]

        default_hit = match_feature_by_name(
            self.settings.default_feature, features, min_score=80
        )
        if default_hit:
            return default_hit[0]

        logger.warning(
            f"No related or default Feature match for '{feature_name}'; attaching to "
            f"first existing Feature '{features[0].subject}' #{features[0].id} as a "
            "last resort (Feature creation was unavailable)."
        )
        return features[0]

    def _ensure_todo_parent(
        self, todo: WorkTodo, *, allow_missing_parent: bool = False
    ) -> Optional[int]:
        """
        Resolve a Feature parent for a To-Do.
        Prefer create when missing; if create fails (e.g. no rights), attach under
        any related existing Feature — never Support/Meeting, never orphan when a Feature exists.
        """
        feature_name = (todo.feature_name or self.settings.default_feature).strip()

        # A parent shown in the plan is the user's choice: verify it, never swap it.
        if todo.parent_issue_id:
            verified = self.redmine_client.assert_feature_parent(int(todo.parent_issue_id))
            if not verified:
                raise ParentRejectedError(
                    f"parent #{todo.parent_issue_id} could not be verified as a Feature"
                )
            if verified.project_id != todo.project_id:
                raise ParentRejectedError(
                    f"parent #{verified.id} belongs to a different Redmine project"
                )
            todo.feature_name = verified.subject or todo.feature_name
            todo.description = _relabel_description(todo.description, todo.feature_name)
            return int(verified.id)

        try:
            feature = self.redmine_client.ensure_feature(
                todo.project_id, feature_name, planning_id=todo.planning_id
            )
            # Double-check created/found issue is Feature
            verified = self.redmine_client.assert_feature_parent(int(feature.id))
            if verified:
                logger.info(
                    f"Resolved parent feature '{verified.subject}' #{verified.id} "
                    f"for to-do '{todo.subject[:60]}'"
                )
                todo.feature_name = verified.subject
                return int(verified.id)
            raise RuntimeError(
                f"ensure_feature returned non-Feature #{feature.id} "
                f"'{feature.subject}'"
            )
        except Exception as e:
            fallback = self._pick_existing_feature_parent(
                todo.project_id, feature_name, todo
            )
            if fallback:
                verified = self.redmine_client.assert_feature_parent(int(fallback.id))
                if verified:
                    logger.warning(
                        f"Cannot create Feature '{feature_name}' ({e}). "
                        f"Placing To-Do under existing Feature "
                        f"'{verified.subject}' #{verified.id} "
                        "(not Support/Meeting)."
                    )
                    todo.feature_name = verified.subject
                    return int(verified.id)

            if allow_missing_parent:
                logger.error(
                    f"No Feature exists and cannot create '{feature_name}' for "
                    f"'{todo.subject[:60]}': {e}. Refusing orphan To-Do "
                    "(would risk wrong tracker)."
                )
                return None
            raise MissingParentError([todo]) from e

    def _upsert_todo_and_time(
        self,
        todo: WorkTodo,
        date_str: str,
        sync_result: SyncResult,
        *,
        allow_missing_parent: bool = False,
    ) -> bool:
        """Creates or reuses a to-do issue and logs hours. Returns True on success."""
        from app.redmine.client import RedmineAPIError

        subject = todo.subject[:255]
        try:
            parent_issue_id = self._ensure_todo_parent(
                todo, allow_missing_parent=allow_missing_parent
            )
        except ParentRejectedError as e:
            error_msg = f"Skipped To-Do '{subject}': {e}. Nothing was written for it."
            logger.error(error_msg)
            sync_result.errors.append(error_msg)
            return False
        todo.parent_issue_id = parent_issue_id

        if not parent_issue_id:
            error_msg = (
                f"Skipped To-Do '{subject}': no Feature parent available and "
                "Feature create is not allowed. Will not create Support/Meeting or orphan issues."
            )
            logger.error(error_msg)
            sync_result.errors.append(error_msg)
            return False

        try:
            existing = self.redmine_client.find_issue_by_subject(
                project_id=todo.project_id,
                subject=subject,
                parent_issue_id=parent_issue_id,
            )

            if existing:
                if not self.redmine_client.is_todo_issue(existing):
                    error_msg = (
                        f"Skipped '{subject}': existing issue #{existing.get('id')} is "
                        f"{((existing.get('tracker') or {}).get('name'))!r}, not To-Do. "
                        "Will not log time on Support/Meeting."
                    )
                    logger.error(error_msg)
                    sync_result.errors.append(error_msg)
                    return False
                issue_id = int(existing["id"])
                logger.info(f"Reusing existing to-do #{issue_id}: {subject}")
                try:
                    # Critical: old runs parented To-Dos under Support/Meeting (#36408).
                    self.redmine_client.ensure_todo_under_feature(
                        issue_id, parent_issue_id
                    )
                    self.redmine_client.ensure_todo_assignment(issue_id)
                except Exception as reparent_err:
                    logger.warning(
                        f"Could not reparent/fix To-Do #{issue_id} "
                        f"(likely under Support/Meeting): {reparent_err}. "
                        "Creating a new To-Do under the Feature instead."
                    )
                    existing = None

            if existing:
                issue_id = int(existing["id"])
                if issue_id not in sync_result.updated_issues:
                    sync_result.updated_issues.append(issue_id)
            else:
                new_issue = self.redmine_client.create_issue(
                    project_id=todo.project_id,
                    parent_issue_id=parent_issue_id,
                    subject=subject,
                    description=todo.description,
                    for_parent=False,
                )
                issue_id = int(new_issue["id"])
                sync_result.created_issues.append(issue_id)
                self.redmine_client.ensure_todo_assignment(issue_id)
                self.redmine_client.ensure_todo_under_feature(issue_id, parent_issue_id)

            # Avoid duplicate time entries on re-sync
            existing_entries = self.redmine_client.get_time_entries_for_issue_on_date(
                issue_id, date_str
            )
            already = sum(float(e.get("hours", 0)) for e in existing_entries)
            if already >= todo.hours:
                logger.info(
                    f"Issue #{issue_id} already has {already}h on {date_str}; skipping time log."
                )
                sync_result.hours_logged += already
                return True

            hours_to_log = round(todo.hours - already, 2)
            if hours_to_log > 0:
                self.redmine_client.create_time_entry(
                    issue_id=issue_id,
                    hours=hours_to_log,
                    spent_on=date_str,
                    comments=todo.subject[:200],
                )
                sync_result.time_entries_created += 1
                sync_result.hours_logged += hours_to_log + already
            else:
                sync_result.hours_logged += already
            return True

        except RedmineAPIError as e:
            error_msg = f"Failed to upsert to-do '{subject}': {e}"
            logger.error(error_msg)
            sync_result.errors.append(error_msg)
            return False
        except Exception as e:
            error_msg = f"Failed to upsert to-do '{subject}': {e}"
            logger.error(error_msg)
            sync_result.errors.append(error_msg)
            return False

    def apply_planned_todos(
        self,
        date_str: str,
        todos: List[WorkTodo],
        *,
        allow_missing_parent: bool = False,
    ) -> SyncResult:
        """Write an already-planned to-do list to Redmine (no fetch / AI re-run).

        Idempotent: existing subjects are reused (no duplicate issues).
        Partial failure: failed to-dos stay in planned_todos with dry_run=True for retry.
        """
        self._assert_parents_or_confirm(todos, allow_missing_parent=allow_missing_parent)
        sync_result = SyncResult(
            date=date_str,
            processed_commits_count=0,
            todos_planned=len(todos),
            planned_todos=[],
            dry_run=False,
        )
        failed: List[WorkTodo] = []
        for todo in todos:
            ok = self._upsert_todo_and_time(
                todo,
                date_str,
                sync_result,
                allow_missing_parent=allow_missing_parent,
            )
            if not ok:
                failed.append(todo)

        written = len(todos) - len(failed)
        if failed:
            sync_result.planned_todos = failed
            sync_result.todos_planned = len(failed)
            sync_result.dry_run = True
            sync_result.errors.append(
                f"Wrote {written} of {len(todos)} to-do(s). "
                f"{len(failed)} failed and remain in your plan — fix/retry Write all "
                f"(already-written subjects will be reused, not duplicated)."
            )
        else:
            sync_result.planned_todos = []
            sync_result.todos_planned = 0

        logger.info(
            f"Applied planned to-dos for {date_str}: "
            f"ok={written}, failed={len(failed)}, "
            f"created={len(sync_result.created_issues)}, "
            f"updated={len(sync_result.updated_issues)}, "
            f"hours={sync_result.hours_logged}."
        )
        return sync_result
