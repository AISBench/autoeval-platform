"""合并用户权限与上游资产、报告迁移分支。"""

revision = "0063_merge_permission_heads"
down_revision = ("0056_user_permissions", "0062_merge_asset_report_heads")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass