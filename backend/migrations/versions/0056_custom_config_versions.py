"""Pin model and standard inputs on executable custom versions."""

import sqlalchemy as sa
from alembic import op

revision = "0056_custom_config_versions"
down_revision = "0055_target_versions"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "test_config_version",
        sa.Column("model_asset_id", sa.Uuid(), sa.ForeignKey("asset.id", ondelete="RESTRICT")),
    )
    op.create_index(
        "ix_test_config_version_model_asset_id", "test_config_version", ["model_asset_id"]
    )
    op.add_column(
        "test_config_item",
        sa.Column(
            "standard_input_id",
            sa.Uuid(),
            sa.ForeignKey("standard_input_version.id", ondelete="RESTRICT"),
        ),
    )


def downgrade():
    op.drop_column("test_config_item", "standard_input_id")
    op.drop_index("ix_test_config_version_model_asset_id", table_name="test_config_version")
    op.drop_column("test_config_version", "model_asset_id")
