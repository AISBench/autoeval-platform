"""独立记录作业路由事件，不参与测评状态流转。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0064_job_route_events"
down_revision = "0063_merge_custom_asset"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "job_route_event",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "run_id",
            sa.UUID(),
            sa.ForeignKey("evaluation_run.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("job_id", sa.UUID(), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(), unique=True, nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("details", JSONB(), nullable=False),
        sa.UniqueConstraint("run_id", "job_id", "kind", name="uq_route_event_identity"),
    )
    op.create_index("ix_route_run_seq", "job_route_event", ["run_id", "seq"])


def downgrade():
    op.drop_table("job_route_event")
