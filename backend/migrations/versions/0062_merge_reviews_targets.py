"""Join subtask reviews and model version compatibility without changing report data."""

revision = "0062_merge_reviews_targets"
down_revision = ("0061_report_subtask_reviews", "0061_merge_site_targets")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
