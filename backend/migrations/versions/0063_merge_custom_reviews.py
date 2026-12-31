"""Reconcile deployed custom-config and report-review histories without new DDL."""

revision = "0063_merge_custom_reviews"
down_revision = ("0061_merge_runtime_custom", "0062_merge_reviews_targets")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
