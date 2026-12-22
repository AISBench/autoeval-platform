"""Deployment receipts and reconciliation support."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0057_deployment_receipts"
down_revision = "0056_host_assets"
branch_labels = None
depends_on = None


def upgrade():
    # 安装回执：镜像身份、对象摘要、落盘路径等可对账字段
    op.add_column("deployment_component", sa.Column("receipt", pg.JSONB()))


def downgrade():
    op.drop_column("deployment_component", "receipt")
