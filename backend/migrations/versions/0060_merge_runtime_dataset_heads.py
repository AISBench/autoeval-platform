"""合并数据集重复项与 Runtime 部署迁移分支。"""

revision = "0060_merge_runtime_dataset_heads"
down_revision = ("0055_dataset_repeats", "0059_asset_bindings")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
