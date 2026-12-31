"""Join process metrics and planner migration histories without new DDL."""

revision = "0065_merge_metrics_planner"
down_revision = ("0062_merge_asset_report_heads", "0064_merge_asset_scope")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
