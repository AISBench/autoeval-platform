"""管理员创建的用户名账号及密码凭据。"""

import sqlalchemy as sa
from alembic import op

revision = "0048_username_login"
down_revision = "0047_role_superadmin"
branch_labels = depends_on = None


def upgrade():
    op.drop_constraint("ck_platform_user_provider", "platform_user", type_="check")
    op.create_check_constraint(
        "ck_platform_user_provider", "platform_user", "provider IN ('github','gitcode','password')"
    )
    op.create_table(
        "password_credential",
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("platform_user.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("password_hash", sa.String(200), nullable=False),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM platform_user WHERE provider = 'password')")
    ):
        raise RuntimeError("已有用户名账号，回退前请先迁移这些账号。")
    op.drop_table("password_credential")
    op.drop_constraint("ck_platform_user_provider", "platform_user", type_="check")
    op.create_check_constraint(
        "ck_platform_user_provider", "platform_user", "provider IN ('github','gitcode')"
    )
