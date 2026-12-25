"""按子任务记录历史审核状态。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0061_report_subtask_reviews"
down_revision = "0060_merge_runtime_dataset_heads"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "evaluation_report",
        sa.Column(
            "subtask_reviews",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade():
    op.drop_column("evaluation_report", "subtask_reviews")
