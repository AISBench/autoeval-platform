"""Host asset inventory and locked object targets for deployment components."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0056_host_assets"
down_revision = "0055_runtime_deployments"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "host_asset_inventory",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "ssh_resource_id",
            pg.UUID(),
            sa.ForeignKey("ssh_resource_binding.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("scenario", sa.String(64), nullable=False),
        sa.Column("asset_key", sa.String(128), nullable=False),
        sa.Column("asset_version", sa.String(64), nullable=False),
        sa.Column("object_name", sa.String(128), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("node_path", sa.String(512), nullable=False),
        sa.Column("state", sa.String(16), server_default="installed", nullable=False),
        sa.Column("installed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint(
            "ssh_resource_id", "tool", "scenario", "asset_key", "asset_version"
        ),
        sa.CheckConstraint(
            "state IN ('installed','failed','pending')", name="ck_host_asset_state"
        ),
    )
    op.create_index(
        "ix_host_asset_inventory_scope",
        "host_asset_inventory",
        ["ssh_resource_id", "tool", "scenario"],
    )

    # 组件入队时锁定发布对象键与落盘目录，重试沿用同一目标
    op.add_column("deployment_component", sa.Column("object_name", sa.String(128)))
    op.add_column("deployment_component", sa.Column("target_dir", sa.String(512)))
    op.drop_constraint("ck_component_kind", "deployment_component", type_="check")
    op.create_check_constraint(
        "ck_component_kind",
        "deployment_component",
        "component_kind IN ('runtime','dataset','host_asset')",
    )


def downgrade():
    op.drop_constraint("ck_component_kind", "deployment_component", type_="check")
    op.create_check_constraint(
        "ck_component_kind",
        "deployment_component",
        "component_kind IN ('runtime','dataset')",
    )
    op.drop_column("deployment_component", "target_dir")
    op.drop_column("deployment_component", "object_name")
    op.drop_index("ix_host_asset_inventory_scope", table_name="host_asset_inventory")
    op.drop_table("host_asset_inventory")
