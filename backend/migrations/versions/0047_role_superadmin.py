"""Superadmin role: widen the role constraint and bootstrap the deployment owner.

按部署显式指定的稳定账号标识（AE_SUPERADMIN_ACCOUNTS，逗号分隔的
``provider:provider_uid`` 条目）把已存在的管理员一次性提升为超管；
未配置时不提升任何账号。不再按 provider 批量提升，避免多管理员部署中
每个 GitCode 管理员都被授予角色调整与停用其他管理员的权限。
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "0047_role_superadmin"
down_revision = "0046_platform_config"
branch_labels = depends_on = None

ROLE_CHECK = "ck_platform_user_role"


def _bootstrap_entries() -> list[tuple[str, str]]:
    """解析 AE_SUPERADMIN_ACCOUNTS：provider:provider_uid 稳定标识列表。"""
    entries: list[tuple[str, str]] = []
    for item in os.environ.get("AE_SUPERADMIN_ACCOUNTS", "").split(","):
        provider, _, uid = item.strip().partition(":")
        provider, uid = provider.strip(), uid.strip()
        if provider and uid:
            entries.append((provider, uid))
    return entries


def _set_role(bind, provider: str, uid: str, role: str, previous: str) -> None:
    bind.execute(
        sa.text(
            "UPDATE platform_user SET role = :role "
            "WHERE provider = :provider AND provider_uid = :uid AND role = :previous"
        ),
        {"role": role, "provider": provider, "uid": uid, "previous": previous},
    )


def upgrade():
    op.execute(f"ALTER TABLE platform_user DROP CONSTRAINT {ROLE_CHECK}")
    op.execute(
        f"ALTER TABLE platform_user ADD CONSTRAINT {ROLE_CHECK} "
        "CHECK (role IN ('superadmin','admin','regular'))"
    )
    # 仅提升部署显式指定的账号；未配置时保持无超管，由后续白名单首次登录引导
    bind = op.get_bind()
    for provider, uid in _bootstrap_entries():
        _set_role(bind, provider, uid, "superadmin", "admin")


def downgrade():
    bind = op.get_bind()
    # 先转换所有提供方的超管再重建旧约束：应用支持创建 GitHub 超管，
    # 仅恢复白名单条目会残留其他提供方的超管行，导致旧约束重建失败
    bind.execute(sa.text("UPDATE platform_user SET role = 'admin' WHERE role = 'superadmin'"))
    op.execute(f"ALTER TABLE platform_user DROP CONSTRAINT {ROLE_CHECK}")
    op.execute(
        f"ALTER TABLE platform_user ADD CONSTRAINT {ROLE_CHECK} CHECK (role IN ('admin','regular'))"
    )
