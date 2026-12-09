import pytest
from datetime import datetime
from contextlib import contextmanager
from app.models.domain import (
    Commit,
    DiscoveredRepo,
    RedmineProject,
    RedmineFeature,
)
from app.services.classifier import FeatureClassifierService
from app.services.reporting import ReportingService
from app.services.sync import SyncService
from app.services.todo_planner import TodoPlannerService, split_hours, merge_related_todos
from app.mappings.resolver import MappingResolver
from app.database.repository import DatabaseRepository
from app.ai.provider import AIProvider


class MockAIProvider(AIProvider):
    def __init__(self, response_text: str):
        self.response_text = response_text
        self.prompt_received = ""

    def classify(self, prompt: str) -> str:
        self.prompt_received = prompt
        return self.response_text


def test_mapping_resolver(tmp_path):
    """Verifies that the YAML mapping resolver parses structures correctly."""
    yaml_content = """
repositories:
  org/repo-a: Project A
  org/repo-b:
    redmine_project: Project B
    provider: gitlab
"""
    mapping_file = tmp_path / "mappings.yaml"
    mapping_file.write_text(yaml_content)

    resolver = MappingResolver(str(mapping_file))
    assert resolver.resolve_project("org/repo-a") == "Project A"
    assert resolver.resolve_project("org/repo-b") == "Project B"
    assert resolver.resolve_project("org/unknown") is None
    assert resolver.resolve_provider("org/repo-b") == "gitlab"


def test_mapping_resolver_fuzzy_match(tmp_path):
    """Fuzzy-matches repo short names to Redmine project names."""
    mapping_file = tmp_path / "mappings.yaml"
    mapping_file.write_text("repositories: {}")

    resolver = MappingResolver(str(mapping_file), match_threshold=70)
    projects = [
        RedmineProject(id=1, name="Mixa Shop", identifier="mixa", description=""),
        RedmineProject(id=2, name="Digiflux AssetTrack", identifier="asset", description=""),
    ]
    assert resolver.resolve_project(
        "digiflux-devs/mixa-shop",
        redmine_projects=projects,
        repo_short_name="mixa-shop",
    ) == "Mixa Shop"
    assert resolver.resolve_project(
        "digiflux-devs/Digiflux-AssetTrack-BE",
        redmine_projects=projects,
        repo_short_name="Digiflux-AssetTrack-BE",
    ) == "Digiflux AssetTrack"


def test_split_hours_sums_to_goal():
    assert sum(split_hours(8, 3)) == 8
    assert sum(split_hours(8, 6)) == 8
    assert len(split_hours(8, 6)) == 6
    assert all(h > 0 for h in split_hours(8, 3))


def test_weighted_hours_favor_large_features():
    """Big feat gets more hours than a tiny quick fix; total still 8h."""
    from app.models.domain import ClassifiedCommit
    from app.services.todo_planner import score_commit, allocate_hours_by_weights

    small = Commit(
        hash="s1",
        message="fix: typo in label",
        author="u",
        repository="org/repo",
        committed_date=datetime(2026, 7, 16, 10, 0, 0),
        changed_files=["a.tsx"],
        additions=2,
        deletions=1,
    )
    big = Commit(
        hash="b1",
        message="feat: implement event visibility management",
        author="u",
        repository="org/repo",
        committed_date=datetime(2026, 7, 16, 12, 0, 0),
        changed_files=[f"f{i}.tsx" for i in range(12)],
        additions=280,
        deletions=40,
    )
    medium = Commit(
        hash="m1",
        message="feat: enhance venue map preview",
        author="u",
        repository="org/repo",
        committed_date=datetime(2026, 7, 16, 14, 0, 0),
        changed_files=["map.tsx", "preview.tsx", "types.ts"],
        additions=90,
        deletions=20,
    )

    assert score_commit(big) > score_commit(medium) > score_commit(small)

    hours = allocate_hours_by_weights(8.0, [score_commit(small), score_commit(big), score_commit(medium)])
    assert round(sum(hours), 2) == 8.0
    assert hours[1] > hours[0]  # big > small
    assert hours[1] >= hours[2]  # big >= medium
    assert hours[0] <= 1.5  # quick fix stays modest


def test_todo_planner_pads_below_min():
    """1 commit → 3 to-dos totaling 8h."""
    from app.models.domain import ClassifiedCommit

    commit = Commit(
        hash="abc123",
        message="Fix login",
        author="u",
        repository="org/repo",
        committed_date=datetime(2026, 7, 10, 12, 0, 0),
        changed_files=["login.ts"],
        additions=15,
        deletions=3,
    )
    classified = [
        ClassifiedCommit(
            commit=commit,
            project_name="Proj",
            project_id=1,
            feature_name="Payment",
            parent_issue_id=10,
        )
    ]
    planner = TodoPlannerService(daily_hour_goal=8.0, min_todos=3)
    todos = planner.plan(classified, "2026-07-10")
    assert len(todos) == 3
    assert round(sum(t.hours for t in todos), 2) == 8.0
    assert sum(1 for t in todos if t.is_synthetic) == 2
    # Main commit should get the largest share
    assert todos[0].hours >= todos[1].hours
    assert todos[0].hours >= todos[2].hours


def test_todo_planner_one_per_commit_when_many():
    """6 commits → 6 to-dos totaling 8h with unequal effort weights."""
    from app.models.domain import ClassifiedCommit

    classified = []
    for i in range(6):
        classified.append(
            ClassifiedCommit(
                commit=Commit(
                    hash=f"hash{i}",
                    message=f"feat: work item {i}" if i < 2 else f"fix: quick tweak {i}",
                    author="u",
                    repository="org/repo",
                    committed_date=datetime(2026, 7, 10, 12, 0, 0),
                    changed_files=[f"f{j}.ts" for j in range(1 + i * 2)],
                    additions=10 + i * 40,
                    deletions=2 + i,
                ),
                project_name="Proj",
                project_id=1,
                feature_name="Payment",
                parent_issue_id=10,
            )
        )
    planner = TodoPlannerService(daily_hour_goal=8.0, min_todos=3)
    todos = planner.plan(classified, "2026-07-10")
    assert len(todos) == 6
    assert round(sum(t.hours for t in todos), 2) == 8.0
    assert all(not t.is_synthetic for t in todos)
    # Not all equal anymore
    assert len(set(t.hours for t in todos)) > 1


def test_todo_planner_merges_down_to_max_todos():
    """16 commits under one feature, max_todos=5 → 5 merged to-dos, hours preserved."""
    from app.models.domain import ClassifiedCommit

    classified = []
    for i in range(16):
        classified.append(
            ClassifiedCommit(
                commit=Commit(
                    hash=f"hash{i}",
                    message=f"feat: work item {i}",
                    author="u",
                    repository="org/repo",
                    committed_date=datetime(2026, 8, 7, 12, 0, 0),
                    changed_files=[f"f{i}.ts"],
                    additions=10 + i,
                    deletions=2,
                ),
                project_name="Ezytix Tech",
                project_id=1,
                feature_name="Landing Page Development",
                parent_issue_id=99,
            )
        )
    planner = TodoPlannerService(daily_hour_goal=8.5, min_todos=3, max_todos=5)
    todos = planner.plan(classified, "2026-08-07")

    assert len(todos) == 5
    assert round(sum(t.hours for t in todos), 2) == 8.5
    assert all(t.parent_issue_id == 99 for t in todos)
    assert all(t.feature_name == "Landing Page Development" for t in todos)
    # Every original commit must still be represented in the merged plan
    assert sum(len(t.commits) for t in todos) == 16


def test_todo_planner_max_todos_never_merges_across_features():
    """Distinct features are never combined, even if that exceeds max_todos."""
    from app.models.domain import ClassifiedCommit

    classified = [
        ClassifiedCommit(
            commit=Commit(
                hash=f"h{i}",
                message=f"feat: item {i}",
                author="u",
                repository="org/repo",
                committed_date=datetime(2026, 8, 7, 12, 0, 0),
                changed_files=["f.ts"],
                additions=20,
                deletions=1,
            ),
            project_name="Ezytix Tech",
            project_id=1,
            feature_name=f"Feature {i}",
            parent_issue_id=100 + i,
        )
        for i in range(4)
    ]
    planner = TodoPlannerService(daily_hour_goal=8.0, min_todos=1, max_todos=2)
    todos = planner.plan(classified, "2026-08-07")

    # Cannot go below one to-do per distinct feature parent
    assert len(todos) == 4
    assert {t.feature_name for t in todos} == {f"Feature {i}" for i in range(4)}


def test_todo_planner_below_max_todos_is_unchanged():
    """max_todos above the natural count should not trigger any merging."""
    from app.models.domain import WorkTodo

    real_todos = [
        WorkTodo(
            subject=f"s{i}",
            description="",
            hours=1.0,
            project_id=1,
            project_name="P",
            feature_name="F",
            parent_issue_id=1,
            commits=[],
            is_synthetic=False,
        )
        for i in range(3)
    ]
    assert merge_related_todos(real_todos, 10) is real_todos
    assert merge_related_todos(real_todos, None) is real_todos


def test_settings_rejects_max_todos_below_min_todos():
    from app.config.settings import Settings
    import pytest as _pytest

    with _pytest.raises(Exception):
        Settings(
            REDMINE_URL="https://redmine.mock.com",
            REDMINE_API_KEY="rm_mock_key",
            MIN_TODOS=5,
            MAX_TODOS=2,
        )


def test_related_feature_match_from_commit_paths(mock_redmine_features):
    """Commit paths/messages should map to a related parent even without an exact AI label."""
    from app.services.feature_match import best_feature_for_commits, resolve_related_feature

    commit = Commit(
        hash="abc",
        message="feat(orders): add expired status handling",
        author="u",
        repository="r",
        committed_date=datetime.now(),
        changed_files=["src/pages/orders/OrderList.tsx", "src/api/orders.ts"],
    )
    # Add an Orders-like feature for relatedness
    features = list(mock_redmine_features) + [
        RedmineFeature(
            id=2004,
            subject="Orders Management",
            description="Order list, status, payments",
            project_id=101,
        )
    ]
    hit = best_feature_for_commits([commit], features)
    assert hit is not None
    assert "order" in hit[0].subject.lower()

    resolved = resolve_related_feature(
        predicted_name="General Development",
        commits=[commit],
        features=features,
        default_feature="General Development",
        confidence=40,
        confidence_threshold=80,
    )
    assert resolved == "Orders Management"


def test_resolve_related_feature_ignores_fallback_label_exact_match():
    """
    Regression test: when the AI gives up on a low-confidence commit and returns
    the configured default/fallback feature label verbatim, and that label
    happens to already exist as a real Redmine feature (e.g. a catch-all like
    'Search & Discovery Module'), it must NOT short-circuit onto that feature
    just because the name matches itself exactly. Content relatedness should
    still be checked first — otherwise every low-confidence commit collapses
    onto whichever feature the fallback label names, regardless of its content.
    """
    from app.services.feature_match import resolve_related_feature

    catch_all = RedmineFeature(
        id=1, subject="Search & Discovery Module", description="", project_id=101
    )
    payments = RedmineFeature(
        id=2, subject="Payment", description="Billing, invoices, payment gateway", project_id=101
    )
    features = [catch_all, payments]

    commit = Commit(
        hash="pay1",
        message="fix: correct invoice tax calculation in payment gateway",
        author="u",
        repository="r",
        committed_date=datetime.now(),
        changed_files=["src/payment/invoice.py", "src/payment/gateway.py"],
    )

    resolved = resolve_related_feature(
        predicted_name="Search & Discovery Module",  # AI gave up and echoed the fallback label
        commits=[commit],
        features=features,
        default_feature="Search & Discovery Module",
        confidence=10,  # low confidence — AI wasn't sure
        confidence_threshold=80,
    )
    assert resolved == "Payment"


def test_resolve_feature_parent_does_not_force_unrelated_match():
    """
    Regression test for the sync-side half of the same bug: when neither a name
    match nor a genuinely related content match exists, planning must leave the
    parent unresolved (None) rather than force-attaching to whatever existing
    Feature scores highest by accident. A missing parent is expected to be
    handled later by the normal create/confirm flow, never silently guessed.
    """
    from app.services.sync import SyncService

    unrelated_features = [
        RedmineFeature(id=1, subject="Search & Discovery Module", description="", project_id=101),
    ]
    commit = Commit(
        hash="zzz",
        message="chore: bump lockfile",
        author="u",
        repository="r",
        committed_date=datetime.now(),
        changed_files=["package-lock.json"],
    )

    class _Settings:
        default_feature = "General Development"

    # Lightweight instance stub since _resolve_feature_parent only touches
    # `self.settings.default_feature`.
    stub = object.__new__(SyncService)
    stub.settings = _Settings()
    parent, name = stub._resolve_feature_parent(unrelated_features, "General Development", commits=[commit])
    assert parent is None
    assert name == "General Development"


def test_feature_classifier_resolution(mock_redmine_features):
    """Checks that predicted features are resolved using fuzzy matching and threshold safeguards."""
    response_json = """{
        "selected_features": [
            {
                "feature_name": "Paymnts Integration",
                "confidence": 95,
                "commits": ["hash1"],
                "reason": "payment file modified"
            },
            {
                "feature_name": "UI Design",
                "confidence": 50,
                "commits": ["hash2"],
                "reason": "low confidence change"
            }
        ]
    }"""

    mock_provider = MockAIProvider(response_json)
    classifier = FeatureClassifierService(
        ai_provider=mock_provider,
        confidence_threshold=80,
        default_feature="General Development",
    )

    commits = [
        Commit(hash="hash1", message="a", author="u", repository="r", committed_date=datetime.now(), changed_files=[]),
        Commit(hash="hash2", message="b", author="u", repository="r", committed_date=datetime.now(), changed_files=[]),
    ]

    result = classifier.classify_commits(
        repository="r",
        project_name="p",
        commits=commits,
        features=mock_redmine_features,
        feedback_logs=[],
    )

    assert len(result.selected_features) == 2
    assert result.selected_features[0].feature_name == "Payment"
    assert result.selected_features[0].confidence == 95
    # Low confidence but exact/near feature name still maps to the real parent
    assert result.selected_features[1].feature_name == "UI Design"


def test_reporting_service(mock_commits):
    """Verifies that the markdown and HTML reports compile developer details without errors."""
    commits_by_feature = {
        "Payment": [mock_commits[0]],
        "UI Design": [mock_commits[1]],
    }

    md_report = ReportingService.generate_markdown(commits_by_feature, "2026-07-06")
    assert "# Daily Development Update - 2026-07-06" in md_report
    assert "Feature: Payment" in md_report
    assert "Fixed invoice calculation issue" in md_report

    html_report = ReportingService.generate_html(commits_by_feature, "2026-07-06")
    assert "Daily Work Summary - 2026-07-06" in html_report
    assert "dashboard layout" in html_report

    csv_report = ReportingService.generate_csv(commits_by_feature, "2026-07-06")
    assert "Date,Feature,Repository" in csv_report


def test_sync_service_execution(mocker, mock_settings, mock_commits, mock_redmine_project, mock_redmine_features, db_session):
    """Full workflow: discover → classify → plan to-dos → create issues + time entries."""

    mock_gh = mocker.Mock()
    mock_gh.list_repos.return_value = [
        DiscoveredRepo(full_name="digiflux-ezytix/be-api", name="be-api", provider="github")
    ]
    mock_gh.fetch_commits.return_value = [mock_commits[0]]

    mock_gl = mocker.Mock()
    mock_gl.list_repos.return_value = []
    mock_gl.fetch_commits.return_value = []

    mock_rm = mocker.Mock()
    mock_rm.get_projects.return_value = [mock_redmine_project]
    mock_rm.get_project.return_value = mock_redmine_project
    mock_rm.get_features.return_value = mock_redmine_features
    mock_rm.get_plannings.return_value = []  # project has no Planning tracker
    mock_rm.find_feature_by_subject.side_effect = lambda project_id, subject: next(
        (f for f in mock_redmine_features if f.subject.lower() == subject.lower()),
        None,
    )
    mock_rm.ensure_feature.side_effect = lambda project_id, subject: next(
        f for f in mock_redmine_features if f.subject.lower() == subject.lower()
    )
    mock_rm.find_issue_by_subject.return_value = None
    mock_rm.create_issue.return_value = {"id": 12345}
    mock_rm.get_time_entries_for_issue_on_date.return_value = []
    mock_rm.create_time_entry.return_value = {"id": 1}
    # Direct attribute assignment (not .side_effect on the auto-attr) — unittest.mock
    # blocks auto-creating any attribute named like an assertion (assert_*) via
    # plain attribute access, which would otherwise raise on this real client method.
    mock_rm.assert_feature_parent = mocker.Mock(
        side_effect=lambda issue_id: next(
            (f for f in mock_redmine_features if f.id == issue_id), None
        )
    )
    mock_rm.ensure_todo_under_feature = mocker.Mock(return_value=None)
    mock_rm.ensure_todo_assignment = mocker.Mock(return_value=None)

    mock_resolver = mocker.Mock()
    mock_resolver.mappings = {"digiflux-ezytix/be-api": "Ezytix Tech"}
    mock_resolver.providers = {"digiflux-ezytix/be-api": "github"}
    mock_resolver.resolve_project.return_value = "Ezytix Tech"
    mock_resolver.resolve_provider.return_value = "github"

    ai_response = """{
        "selected_features": [
            {
                "feature_name": "Payment",
                "confidence": 98,
                "commits": ["c1b2a3d4e5f6g7h8"],
                "reason": "Tax calculations updated"
            }
        ]
    }"""
    mock_provider = MockAIProvider(ai_response)
    classifier = FeatureClassifierService(
        ai_provider=mock_provider,
        confidence_threshold=80,
        default_feature="General Development",
    )

    @contextmanager
    def mock_db_session():
        yield db_session

    mocker.patch("app.services.sync.db_session", mock_db_session)
    mocker.patch("app.services.reporting.ReportingService.export_reports")

    sync_service = SyncService(
        settings=mock_settings,
        github_client=mock_gh,
        gitlab_client=mock_gl,
        redmine_client=mock_rm,
        mapping_resolver=mock_resolver,
        classifier_service=classifier,
    )

    result = sync_service.sync_date("2026-07-06", allow_missing_parent=True)

    assert result.processed_commits_count == 1
    # 1 commit → min 3 to-dos
    assert result.todos_planned == 3
    assert len(result.created_issues) == 3
    assert result.time_entries_created == 3
    assert round(result.hours_logged, 2) == 8.0

    assert mock_rm.create_issue.call_count == 3
    assert mock_rm.create_time_entry.call_count == 3
    for call in mock_rm.create_issue.call_args_list:
        kwargs = call.kwargs
        parent_id = kwargs.get("parent_issue_id")
        if parent_id is None and len(call.args) >= 2:
            parent_id = call.args[1]
        assert parent_id, "to-dos must be created under a parent feature"

    db_repo = DatabaseRepository(db_session)
    cached = db_repo.get_cached_prediction(mock_commits[0].hash, mock_commits[0].repository)
    assert cached is not None
    assert cached.predicted_feature == "Payment"
    assert cached.confidence == 98


def test_sync_service_scopes_feature_match_to_matched_planning(mocker, mock_settings, db_session):
    """
    Regression test for a Planning -> Feature -> To-Do hierarchy: a commit
    must be matched to the Feature under its OWN related Planning, never to a
    similarly-scored Feature that happens to live under a different Planning
    (this is the real-world "every to-do gets stuck under one catch-all
    Planning/Feature" bug — scoping the Feature search to the matched Planning
    is what prevents it).
    """
    from app.services.sync import SyncService

    planning_search = RedmineFeature(
        id=500, subject="Search & Discovery Module", description="", project_id=101
    )
    planning_payment = RedmineFeature(
        id=501,
        subject="Payment Initiatives",
        description="Billing, invoices, payment gateway work",
        project_id=101,
    )
    feature_search_ui = RedmineFeature(
        id=600, subject="Global Search UI", description="", project_id=101
    )
    feature_payment_gateway = RedmineFeature(
        id=601,
        subject="Payment Gateway Integration",
        description="Stripe/PayPal gateway retries and webhooks",
        project_id=101,
    )
    all_features = [feature_search_ui, feature_payment_gateway]

    project = RedmineProject(id=101, name="Ezytix Tech", identifier="ezytix-tech", description="")

    commit = Commit(
        hash="pay123",
        message="fix: correct payment gateway retry logic on webhook failure",
        author="Test Author",
        repository="digiflux-ezytix/be-api",
        committed_date=datetime(2026, 7, 6, 12, 0, 0),
        changed_files=["src/payment/gateway.py", "src/payment/webhooks.py"],
        additions=20,
        deletions=4,
    )

    mock_gh = mocker.Mock()
    mock_gh.list_repos.return_value = [
        DiscoveredRepo(full_name="digiflux-ezytix/be-api", name="be-api", provider="github")
    ]
    mock_gh.fetch_commits.return_value = [commit]

    mock_gl = mocker.Mock()
    mock_gl.list_repos.return_value = []
    mock_gl.fetch_commits.return_value = []

    mock_rm = mocker.Mock()
    mock_rm.get_projects.return_value = [project]
    mock_rm.get_project.return_value = project
    mock_rm.get_plannings.return_value = [planning_search, planning_payment]

    def _features_side_effect(project_id, planning_id=None):
        if planning_id == planning_payment.id:
            return [feature_payment_gateway]
        if planning_id == planning_search.id:
            return [feature_search_ui]
        return all_features

    mock_rm.get_features.side_effect = _features_side_effect
    mock_rm.assert_feature_parent = mocker.Mock(
        side_effect=lambda issue_id: next((f for f in all_features if f.id == issue_id), None)
    )
    mock_rm.ensure_todo_under_feature = mocker.Mock(return_value=None)
    mock_rm.ensure_todo_assignment = mocker.Mock(return_value=None)
    mock_rm.find_feature_by_subject.side_effect = lambda project_id, subject: next(
        (f for f in all_features if f.subject.lower() == subject.lower()), None
    )
    mock_rm.ensure_feature.side_effect = lambda project_id, subject, planning_id=None: next(
        f for f in all_features if f.subject.lower() == subject.lower()
    )
    mock_rm.find_issue_by_subject.return_value = None
    mock_rm.create_issue.return_value = {"id": 99999}
    mock_rm.get_time_entries_for_issue_on_date.return_value = []
    mock_rm.create_time_entry.return_value = {"id": 1}

    mock_resolver = mocker.Mock()
    mock_resolver.mappings = {"digiflux-ezytix/be-api": "Ezytix Tech"}
    mock_resolver.providers = {"digiflux-ezytix/be-api": "github"}
    mock_resolver.resolve_project.return_value = "Ezytix Tech"
    mock_resolver.resolve_provider.return_value = "github"

    ai_response = """{
        "selected_features": [
            {
                "feature_name": "Payment Gateway Integration",
                "confidence": 90,
                "commits": ["pay123"],
                "reason": "payment gateway retry logic"
            }
        ]
    }"""
    classifier = FeatureClassifierService(
        ai_provider=MockAIProvider(ai_response),
        confidence_threshold=80,
        default_feature="General Development",
    )

    @contextmanager
    def mock_db_session():
        yield db_session

    mocker.patch("app.services.sync.db_session", mock_db_session)
    mocker.patch("app.services.reporting.ReportingService.export_reports")

    sync_service = SyncService(
        settings=mock_settings,
        github_client=mock_gh,
        gitlab_client=mock_gl,
        redmine_client=mock_rm,
        mapping_resolver=mock_resolver,
        classifier_service=classifier,
    )

    result = sync_service.sync_date("2026-07-06", allow_missing_parent=True)

    assert result.errors == []
    assert mock_rm.create_issue.call_count == 3  # 1 commit padded to min_todos=3
    for call in mock_rm.create_issue.call_args_list:
        kwargs = call.kwargs
        parent_id = kwargs.get("parent_issue_id")
        if parent_id is None and len(call.args) >= 2:
            parent_id = call.args[1]
        assert parent_id == feature_payment_gateway.id, (
            "to-do was scoped to the wrong Planning's Feature — "
            f"expected {feature_payment_gateway.id}, got {parent_id}"
        )


def test_sync_service_dry_run_resolves_unmatched_todo_to_default_feature(
    mocker, mock_settings, db_session
):
    """
    When neither the AI's predicted feature nor commit-content matching finds
    any related existing Feature, planning must still resolve a real parent —
    idempotently finding/creating the default ("General Development") catch-all
    Feature — instead of leaving the to-do unmatched. This must happen during
    planning itself (even in a dry run), not only once the user clicks "Write
    to Redmine", and only one ensure_feature call should be made per project
    no matter how many commits fall back to it.
    """
    feature_unrelated = RedmineFeature(
        id=700,
        subject="Warehouse Barcode Scanning",
        description="Inventory pallet tracking hardware integration",
        project_id=101,
    )
    project = RedmineProject(id=101, name="Ezytix Tech", identifier="ezytix-tech", description="")

    commit_a = Commit(
        hash="otp111",
        message="feat(user): add email change via OTP verification",
        author="Test Author",
        repository="digiflux-ezytix/be-api",
        committed_date=datetime(2026, 7, 6, 12, 0, 0),
        changed_files=["src/user/otp.py"],
        additions=30,
        deletions=1,
    )
    commit_b = Commit(
        hash="otp222",
        message="feat(user): add phone number change via WhatsApp OTP verification",
        author="Test Author",
        repository="digiflux-ezytix/be-api",
        committed_date=datetime(2026, 7, 6, 13, 0, 0),
        changed_files=["src/user/otp_phone.py"],
        additions=25,
        deletions=1,
    )

    mock_gh = mocker.Mock()
    mock_gh.list_repos.return_value = [
        DiscoveredRepo(full_name="digiflux-ezytix/be-api", name="be-api", provider="github")
    ]
    mock_gh.fetch_commits.return_value = [commit_a, commit_b]

    mock_gl = mocker.Mock()
    mock_gl.list_repos.return_value = []
    mock_gl.fetch_commits.return_value = []

    default_feature_created = RedmineFeature(
        id=9999,
        subject="General Development",
        description="Generic catch-all",
        project_id=101,
    )

    mock_rm = mocker.Mock()
    mock_rm.get_projects.return_value = [project]
    mock_rm.get_project.return_value = project
    mock_rm.get_plannings.return_value = []
    mock_rm.get_features.return_value = [feature_unrelated]
    mock_rm.find_feature_by_subject.return_value = None
    mock_rm.ensure_feature.side_effect = (
        lambda project_id, subject, planning_id=None: default_feature_created
    )
    mock_rm.assert_feature_parent = mocker.Mock(
        side_effect=lambda issue_id: (
            default_feature_created if issue_id == default_feature_created.id else None
        )
    )
    mock_rm.ensure_todo_under_feature = mocker.Mock(return_value=None)
    mock_rm.ensure_todo_assignment = mocker.Mock(return_value=None)

    mock_resolver = mocker.Mock()
    mock_resolver.mappings = {"digiflux-ezytix/be-api": "Ezytix Tech"}
    mock_resolver.providers = {"digiflux-ezytix/be-api": "github"}
    mock_resolver.resolve_project.return_value = "Ezytix Tech"
    mock_resolver.resolve_provider.return_value = "github"

    ai_response = """{
        "selected_features": [
            {
                "feature_name": "General Development",
                "confidence": 20,
                "commits": ["otp111", "otp222"],
                "reason": "No specific feature looked related"
            }
        ]
    }"""
    classifier = FeatureClassifierService(
        ai_provider=MockAIProvider(ai_response),
        confidence_threshold=80,
        default_feature="General Development",
    )

    @contextmanager
    def mock_db_session():
        yield db_session

    mocker.patch("app.services.sync.db_session", mock_db_session)
    mocker.patch("app.services.reporting.ReportingService.export_reports")

    sync_service = SyncService(
        settings=mock_settings,
        github_client=mock_gh,
        gitlab_client=mock_gl,
        redmine_client=mock_rm,
        mapping_resolver=mock_resolver,
        classifier_service=classifier,
    )

    result = sync_service.sync_date("2026-07-06", dry_run=True)

    assert result.planned_todos, "expected planned to-dos in the preview"
    assert all(t.parent_issue_id == default_feature_created.id for t in result.planned_todos), (
        "every to-do must resolve to a real parent feature during planning, even in dry-run"
    )
    mock_rm.ensure_feature.assert_called_once()


def test_sync_service_default_feature_failure_leaves_parent_unresolved(
    mocker, mock_settings, db_session
):
    """
    If ensure_feature can't create/find the default catch-all (e.g. the
    Redmine API key lacks create rights), planning must degrade to the old
    'no parent' state rather than raising — the write-time missing-parent
    confirmation flow is still the safety net for this genuine failure case.
    """
    feature_unrelated = RedmineFeature(
        id=700,
        subject="Warehouse Barcode Scanning",
        description="Inventory pallet tracking hardware integration",
        project_id=101,
    )
    project = RedmineProject(id=101, name="Ezytix Tech", identifier="ezytix-tech", description="")

    commit_a = Commit(
        hash="otp111",
        message="feat(user): add email change via OTP verification",
        author="Test Author",
        repository="digiflux-ezytix/be-api",
        committed_date=datetime(2026, 7, 6, 12, 0, 0),
        changed_files=["src/user/otp.py"],
        additions=30,
        deletions=1,
    )

    mock_gh = mocker.Mock()
    mock_gh.list_repos.return_value = [
        DiscoveredRepo(full_name="digiflux-ezytix/be-api", name="be-api", provider="github")
    ]
    mock_gh.fetch_commits.return_value = [commit_a]

    mock_gl = mocker.Mock()
    mock_gl.list_repos.return_value = []
    mock_gl.fetch_commits.return_value = []

    mock_rm = mocker.Mock()
    mock_rm.get_projects.return_value = [project]
    mock_rm.get_project.return_value = project
    mock_rm.get_plannings.return_value = []
    mock_rm.get_features.return_value = [feature_unrelated]
    mock_rm.find_feature_by_subject.return_value = None
    mock_rm.ensure_feature.side_effect = RuntimeError("403 Forbidden: no create rights")

    mock_resolver = mocker.Mock()
    mock_resolver.mappings = {"digiflux-ezytix/be-api": "Ezytix Tech"}
    mock_resolver.providers = {"digiflux-ezytix/be-api": "github"}
    mock_resolver.resolve_project.return_value = "Ezytix Tech"
    mock_resolver.resolve_provider.return_value = "github"

    ai_response = """{
        "selected_features": [
            {
                "feature_name": "General Development",
                "confidence": 20,
                "commits": ["otp111"],
                "reason": "No specific feature looked related"
            }
        ]
    }"""
    classifier = FeatureClassifierService(
        ai_provider=MockAIProvider(ai_response),
        confidence_threshold=80,
        default_feature="General Development",
    )

    @contextmanager
    def mock_db_session():
        yield db_session

    mocker.patch("app.services.sync.db_session", mock_db_session)
    mocker.patch("app.services.reporting.ReportingService.export_reports")

    sync_service = SyncService(
        settings=mock_settings,
        github_client=mock_gh,
        gitlab_client=mock_gl,
        redmine_client=mock_rm,
        mapping_resolver=mock_resolver,
        classifier_service=classifier,
    )

    result = sync_service.sync_date("2026-07-06", dry_run=True)

    assert result.planned_todos, "expected planned to-dos in the preview"
    assert all(t.parent_issue_id is None for t in result.planned_todos), (
        "a genuine ensure_feature failure must surface as an unresolved parent, not a crash"
    )


def _parent_service(verified):
    from unittest.mock import MagicMock
    from app.services.sync import SyncService

    service = SyncService.__new__(SyncService)
    service.settings = MagicMock(default_feature="General Development")
    service.redmine_client = MagicMock(unsafe=True)
    service.redmine_client.assert_feature_parent.return_value = verified
    return service


def _parented_todo():
    from app.models.domain import WorkTodo

    return WorkTodo(
        subject="fix: x",
        description="Date: d\nRepository: a/b\nFeature: Old name\nCommit: abc\n",
        hours=1,
        project_id=7,
        project_name="P",
        feature_name="Old name",
        parent_issue_id=46294,
    )


@pytest.mark.parametrize("project_id", [None, 99])
def test_unusable_chosen_parent_is_never_substituted(project_id):
    from app.models.domain import RedmineFeature, SyncResult

    verified = (
        RedmineFeature(id=46294, subject="Other", project_id=project_id) if project_id else None
    )
    service = _parent_service(verified)
    result = SyncResult(date="2026-12-08", processed_commits_count=0)

    assert service._upsert_todo_and_time(_parented_todo(), "2026-12-08", result) is False
    assert "46294" in result.errors[0]
    service.redmine_client.ensure_feature.assert_not_called()
    service.redmine_client.create_issue.assert_not_called()


def test_chosen_parent_renames_feature_in_description():
    from app.models.domain import RedmineFeature

    service = _parent_service(RedmineFeature(id=46294, subject="New name", project_id=7))
    todo = _parented_todo()

    assert service._ensure_todo_parent(todo) == 46294
    assert todo.feature_name == "New name"
    assert "Feature: New name\nCommit: abc" in todo.description
