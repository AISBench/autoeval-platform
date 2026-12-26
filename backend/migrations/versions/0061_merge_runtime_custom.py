"""汇合 Runtime 部署和自定义配置版本的迁移历史。"""

revision = "0061_merge_runtime_custom"
down_revision = ("0060_merge_runtime_dataset_heads", "0057_merge_repeats_custom")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
