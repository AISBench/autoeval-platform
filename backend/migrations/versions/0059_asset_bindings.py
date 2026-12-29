"""Remember dataset asset binding paths on the node inventory."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0059_asset_bindings"
down_revision = "0058_dataset_bindings"
branch_labels = None
depends_on = None


def upgrade():
    # 上次成功准备使用的逻辑绑定 → 节点路径，部署页据此回填
    op.add_column("asset_inventory", sa.Column("bindings", pg.JSONB()))


def downgrade():
    op.drop_column("asset_inventory", "bindings")
