"""汇合过程指标和作业路由事件，保留两条迁移路径。"""

revision = "0067_merge_metrics_routes"
down_revision = ("0066_merge_metrics_custom", "0064_job_route_events")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
