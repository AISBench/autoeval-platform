"""Join the deployed model-service branch without rebuilding version identities."""

revision = "0061_merge_site_targets"
down_revision = ("0060_merge_runtime_dataset_heads", "0055_target_versions")
branch_labels = depends_on = None


def upgrade():
    pass


def downgrade():
    pass
