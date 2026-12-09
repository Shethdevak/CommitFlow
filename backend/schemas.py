from typing import Optional
import re
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

PASSWORD_RULE = (
    "Password must be at least 8 characters and include 1 uppercase letter, "
    "1 number, and 1 special character"
)


def validate_strong_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError(PASSWORD_RULE)
    if not re.search(r"[A-Z]", password):
        raise ValueError(PASSWORD_RULE)
    if not re.search(r"[0-9]", password):
        raise ValueError(PASSWORD_RULE)
    if not re.search(r"[^A-Za-z0-9]", password):
        raise ValueError(PASSWORD_RULE)
    return password


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8)
    display_name: Optional[str] = None
    remember_me: bool = False

    @field_validator("password")
    @classmethod
    def password_must_be_strong(cls, value: str) -> str:
        return validate_strong_password(value)

class LoginRequest(BaseModel):
    email: EmailStr
    password: str
    remember_me: bool = False


class AuthResponse(BaseModel):
    """Login/register response — JWT is set as an HttpOnly cookie, not returned in JSON."""

    user: "UserOut"


class RegisterPendingResponse(BaseModel):
    """Account created; email verification required before login."""

    requires_verification: bool = True
    email: EmailStr
    expires_in_seconds: int
    resend_after_seconds: int


class OtpSendRequest(BaseModel):
    email: EmailStr
    purpose: str = Field(..., pattern="^(signup|reset)$")


class OtpVerifyRequest(BaseModel):
    email: EmailStr
    code: str = Field(min_length=4, max_length=8)
    purpose: str = Field(..., pattern="^(signup|reset)$")
    remember_me: bool = False


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class VerifyResetCodeRequest(BaseModel):
    email: EmailStr
    code: str = Field(min_length=4, max_length=8)


class VerifyResetCodeResponse(BaseModel):
    email: EmailStr
    reset_token: str


class ResetPasswordRequest(BaseModel):
    reset_token: str
    password: str = Field(min_length=8)

    @field_validator("password")
    @classmethod
    def password_must_be_strong(cls, value: str) -> str:
        return validate_strong_password(value)


class OtpMetaResponse(BaseModel):
    email: EmailStr
    purpose: str
    expires_in_seconds: int
    resend_after_seconds: int


class TokenResponse(BaseModel):
    """Deprecated shape kept for compatibility with older clients."""

    access_token: str
    token_type: str = "bearer"
    user: "UserOut"


class UserOut(BaseModel):
    id: int
    email: Optional[str] = None
    display_name: Optional[str] = None
    github_login: Optional[str] = None
    email_verified: bool = False
    has_password: bool = False

    class Config:
        from_attributes = True


def user_to_out(user) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        github_login=user.github_login,
        email_verified=bool(user.email_verified),
        has_password=bool(user.password_hash),
    )


class UpdateDisplayNameRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=255)

    @field_validator("display_name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("Display name cannot be empty")
        return name


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)

    @field_validator("new_password")
    @classmethod
    def password_must_be_strong(cls, value: str) -> str:
        return validate_strong_password(value)


class ChangeEmailRequest(BaseModel):
    new_email: EmailStr
    current_password: str


class VerifyChangeEmailRequest(BaseModel):
    new_email: EmailStr
    code: str = Field(min_length=4, max_length=8)


class UserSettingsUpdate(BaseModel):
    # Prefer sending full values; secrets left blank/null keep existing stored value
    author_name: Optional[str] = None
    timezone: Optional[str] = None
    github_token: Optional[str] = None
    gitlab_token: Optional[str] = None
    gitlab_api_url: Optional[str] = None
    redmine_url: Optional[str] = None
    redmine_api_key: Optional[str] = None
    ai_provider: Optional[str] = None
    daily_hour_goal: Optional[float] = None
    min_todos: Optional[int] = None
    # None/omitted = no cap. Sent explicitly (incl. null) so it can be cleared.
    max_todos: Optional[int] = None
    project_match_threshold: Optional[int] = None
    groq_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    openrouter_api_key: Optional[str] = None
    openai_model: Optional[str] = None
    gemini_model: Optional[str] = None
    anthropic_model: Optional[str] = None
    openrouter_model: Optional[str] = None
    ollama_api_url: Optional[str] = None
    ollama_model: Optional[str] = None
    groq_model: Optional[str] = None
    mappings_yaml: Optional[str] = None

    @model_validator(mode="after")
    def check_todo_bounds(self) -> "UserSettingsUpdate":
        # Best-effort: only catches the conflict when both are edited together
        # in the same request. The authoritative check runs in app.config.settings
        # (Settings) against the full stored row whenever a sync actually runs.
        if (
            self.max_todos is not None
            and self.min_todos is not None
            and self.max_todos < self.min_todos
        ):
            raise ValueError("Max to-dos must be greater than or equal to Min to-dos")
        return self


class UserSettingsOut(BaseModel):
    author_name: Optional[str] = None
    timezone: Optional[str] = None
    gitlab_api_url: Optional[str] = None
    redmine_url: Optional[str] = None
    ai_provider: Optional[str] = None
    daily_hour_goal: Optional[float] = None
    min_todos: Optional[int] = None
    max_todos: Optional[int] = None
    project_match_threshold: Optional[int] = None
    openai_model: Optional[str] = None
    gemini_model: Optional[str] = None
    anthropic_model: Optional[str] = None
    openrouter_model: Optional[str] = None
    ollama_api_url: Optional[str] = None
    ollama_model: Optional[str] = None
    groq_model: Optional[str] = None
    mappings_yaml: Optional[str] = None
    # Masked secrets
    github_token: Optional[str] = None
    gitlab_token: Optional[str] = None
    redmine_api_key: Optional[str] = None
    groq_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    openrouter_api_key: Optional[str] = None
    has_github_token: bool = False
    has_gitlab_token: bool = False
    has_redmine_api_key: bool = False
    has_groq_api_key: bool = False
    has_openai_api_key: bool = False


class SyncRequest(BaseModel):
    date: Optional[str] = None  # YYYY-MM-DD; default today in user timezone
    dry_run: bool = True
    today: bool = True
    allow_missing_parent: bool = False
    # Temporary day goal for this preview/sync only — does not update Integrations.
    daily_hour_goal: Optional[float] = Field(default=None, ge=0.25, le=24)


class PlannedTodoOut(BaseModel):
    subject: str
    hours: float
    project_name: str
    feature_name: str
    is_synthetic: bool
    project_id: int = 0
    parent_issue_id: Optional[int] = None
    description: str = ""
    planning_id: Optional[int] = None
    planning_name: Optional[str] = None


class CommitPlannedRequest(BaseModel):
    """Write a prior dry-run plan to Redmine without re-fetching commits."""
    date: str
    planned_todos: list[PlannedTodoOut]
    # Required when any planned to-do lacks parent_issue_id (safety gate).
    allow_missing_parent: bool = False


class SyncResultOut(BaseModel):
    date: str
    dry_run: bool
    processed_commits_count: int
    cached_commits_count: int
    todos_planned: int
    hours_logged: float
    created_issues: list[int]
    updated_issues: list[int]
    time_entries_created: int
    errors: list[str]
    unmapped_repos: list[str]
    planned_todos: list[PlannedTodoOut]


class RedmineFeatureOut(BaseModel):
    id: int
    subject: str


class RedmineDayEntryOut(BaseModel):
    id: Optional[int] = None
    hours: float
    spent_on: str
    comments: str = ""
    issue_id: Optional[int] = None
    issue_subject: str = ""
    project_name: str = ""
    issue_url: Optional[str] = None


class RedmineDayOut(BaseModel):
    date: str
    total_hours: float
    entry_count: int
    redmine_url: str
    entries: list[RedmineDayEntryOut]


TokenResponse.model_rebuild()
AuthResponse.model_rebuild()
