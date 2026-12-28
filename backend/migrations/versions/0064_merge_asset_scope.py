"""Join the dataset asset scope and custom review histories without new DDL."""

revision = "0064_merge_asset_scope"
down_revision = ("0063_merge_custom_reviews", "0061_asset_scope_targets")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
