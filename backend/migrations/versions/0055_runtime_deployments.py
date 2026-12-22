"""Runtime image and dataset asset deployment inventory."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0055_runtime_deployments"
down_revision = "0054_execution_outcome"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "runtime_inventory",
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
        sa.Column("runtime_version", sa.String(64), nullable=False),
        sa.Column("os", sa.String(16), server_default="linux", nullable=False),
        sa.Column("arch", sa.String(16), nullable=False),
        sa.Column("image_id", sa.String(256), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), server_default="installed", nullable=False),
        sa.Column("is_default", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("installed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("ssh_resource_id", "manifest_sha256"),
        sa.CheckConstraint("state IN ('installed','failed','pending')", name="ck_runtime_state"),
        sa.CheckConstraint("arch IN ('x86_64','aarch64')", name="ck_runtime_arch"),
    )
    op.create_index(
        "ix_runtime_inventory_scope",
        "runtime_inventory",
        ["ssh_resource_id", "tool", "scenario"],
    )

    op.create_table(
        "asset_inventory",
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
        sa.Column("dataset_key", sa.String(128), nullable=False),
        sa.Column("dataset_version", sa.String(64), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("node_path", sa.String(512)),
        sa.Column("state", sa.String(16), server_default="ready", nullable=False),
        sa.Column("is_default", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("prepared_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint(
            "ssh_resource_id", "tool", "scenario", "dataset_key", "dataset_version"
        ),
        sa.CheckConstraint("state IN ('ready','failed','preparing')", name="ck_asset_state"),
    )

    op.create_table(
        "runtime_deployment",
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
        sa.Column("runtime_version", sa.String(64), nullable=False),
        sa.Column("arch", sa.String(16), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("download_mode", sa.String(16), server_default="direct", nullable=False),
        sa.Column("proxy_ref", sa.String(128)),
        sa.Column("status", sa.String(16), server_default="queued", nullable=False),
        sa.Column("created_by", sa.String(256), server_default="local-operator", nullable=False),
        sa.CheckConstraint(
            "status IN ('queued','running','succeeded','partial','failed')",
            name="ck_deployment_status",
        ),
        sa.CheckConstraint(
            "download_mode IN ('direct','proxy','relay')", name="ck_deployment_mode"
        ),
    )
    op.create_index(
        "ix_deployment_scope", "runtime_deployment", ["ssh_resource_id", "created_at"]
    )

    op.create_table(
        "deployment_component",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "deployment_id",
            pg.UUID(),
            sa.ForeignKey("runtime_deployment.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("component_kind", sa.String(16), nullable=False),
        sa.Column("component_key", sa.String(128), nullable=False),
        sa.Column("dataset_version", sa.String(64)),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("force", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("state", sa.String(24), server_default="queued", nullable=False),
        sa.Column("stage", sa.String(24), server_default="queued", nullable=False),
        sa.Column("attempt_id", sa.String(32), nullable=False),
        sa.Column("transferred_bytes", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_message", sa.Text()),
        sa.UniqueConstraint(
            "deployment_id",
            "component_kind",
            "component_key",
            "dataset_version",
            name="uq_deployment_component",
        ),
        sa.CheckConstraint("component_kind IN ('runtime','dataset')", name="ck_component_kind"),
        sa.CheckConstraint(
            "state IN ('queued','checking','downloading','transferring','installing',"
            "'verifying','skipped','succeeded','failed','needs_reconcile')",
            name="ck_component_state",
        ),
    )

    op.create_table(
        "deployment_log",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "deployment_id",
            pg.UUID(),
            sa.ForeignKey("runtime_deployment.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("component_key", sa.String(128), nullable=False),
        sa.Column("attempt_id", sa.String(32), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("complete", sa.Boolean(), server_default="false", nullable=False),
        sa.UniqueConstraint("deployment_id", "component_key", "attempt_id", "seq"),
    )


def downgrade():
    op.drop_table("deployment_log")
    op.drop_table("deployment_component")
    op.drop_index("ix_deployment_scope", table_name="runtime_deployment")
    op.drop_table("runtime_deployment")
    op.drop_table("asset_inventory")
    op.drop_index("ix_runtime_inventory_scope", table_name="runtime_inventory")
    op.drop_table("runtime_inventory")
