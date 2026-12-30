"""汇合过程指标和自定义配置两条已发布的迁移路径。"""

revision = "0066_merge_metrics_custom"
down_revision = ("0065_merge_metrics_planner", "0063_merge_custom_asset")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
