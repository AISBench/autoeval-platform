"""合并用户权限与 Runtime 部署迁移分支。"""

revision = "0061_merge_permission_deployment_heads"
down_revision = ("0056_user_permissions", "0060_merge_runtime_dataset_heads")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass