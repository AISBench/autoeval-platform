"""Record verified SSH output mounts independently of container lifetime."""

import sqlalchemy as sa
from alembic import op

revision = "0049_host_output_path"
down_revision = "0048_username_login"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("dataset_execution_environment", "execution_shard_environment"):
        # Migration 0040 builds the shard table from current ORM metadata on a fresh install.
        if "host_output_path" not in {
            c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)
        }:
            op.add_column(table, sa.Column("host_output_path", sa.String(256), nullable=True))


def downgrade():
    for table in ("dataset_execution_environment", "execution_shard_environment"):
        op.drop_column(table, "host_output_path")
