"""Store dataset asset scope and container binding targets on node inventory."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0061_asset_scope_targets"
down_revision = "0060_merge_runtime_dataset_heads"
branch_labels = None
depends_on = None


def upgrade():
    # 发布条目声明的 full/smoke 层级与附加绑定容器挂载点，新资产无需再改平台代码表
    op.add_column("asset_inventory", sa.Column("asset_scope", sa.String(length=16)))
    op.add_column(
        "asset_inventory", sa.Column("container_targets", pg.JSONB())
    )


def downgrade():
    op.drop_column("asset_inventory", "container_targets")
    op.drop_column("asset_inventory", "asset_scope")
