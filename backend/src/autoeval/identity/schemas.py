"""OAuth 会话与管理接口的公开响应。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class AuthResponse[T](BaseModel):
    data: T


class ProviderOption(BaseModel):
    provider: str
    display_name: str


class PasswordLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    password: SecretStr = Field(min_length=1, max_length=128)


class CreatePasswordUser(PasswordLogin):
    password: SecretStr = Field(min_length=12, max_length=128)


class CurrentUserView(BaseModel):
    id: str
    provider: str
    login: str
    display_name: str
    email: str | None
    avatar_url: str | None
    role: Literal["superadmin", "admin", "regular"]


class AdminUserView(CurrentUserView):
    suspended_at: str | None
    created_at: str | None


class AdminConfigView(BaseModel):
    enforce_task_budget: bool
    evaluation_follow_up_enabled: bool
    langfuse_browser_url: str | None
    langfuse_host: str | None
    langfuse_project_id: str | None
    billing_execution_config: str | None


class LogoutResult(BaseModel):
    ok: bool
