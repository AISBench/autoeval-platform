"""Dataset asset bindings locked at deployment time."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0058_dataset_bindings"
down_revision = "0057_deployment_receipts"
branch_labels = None
depends_on = None


def upgrade():
    # 入队时锁定的逻辑绑定 → 节点路径；重试沿用同一目标
    op.add_column("deployment_component", sa.Column("bindings", pg.JSONB()))


def downgrade():
    op.drop_column("deployment_component", "bindings")
