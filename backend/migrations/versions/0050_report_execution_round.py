"""Separate append-only report versions from actual execution rounds."""

import sqlalchemy as sa
from alembic import op

revision = "0050_report_execution_round"
down_revision = "0049_host_output_path"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "evaluation_report",
        sa.Column("execution_round", sa.Integer(), nullable=False, server_default="1"),
    )
    op.execute("UPDATE evaluation_report SET execution_round = version")


def downgrade():
    # A native-summary revision can have a newer version for the same execution round.
    # Dropping the distinction would make its historical round association ambiguous.
    diverged = op.get_bind().scalar(
        sa.text("SELECT 1 FROM evaluation_report WHERE version <> execution_round LIMIT 1")
    )
    if diverged is not None:
        raise RuntimeError("Cannot restore round-numbered versions after report revisions")
    op.drop_column("evaluation_report", "execution_round")
