"""合并单任务多次执行迁移与平台部署迁移。"""

revision = "0060_merge_dataset_repeats"
down_revision = ("0055_dataset_repeats", "0059_asset_bindings")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
