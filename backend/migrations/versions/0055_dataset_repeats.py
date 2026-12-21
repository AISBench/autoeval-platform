"""Isolate case attempts and recovered results by planned measurement."""

import sqlalchemy as sa
from alembic import op

revision = "0055_dataset_repeats"
down_revision = "0054_execution_outcome"
branch_labels = depends_on = None

CASE = "case_execution_record"
REVISION = "result_archive_revision"


def _identity(table, adding):
    bind = op.get_bind()
    tail = ["sample_id", "attempt_no"] if table == CASE else ["sha256"]
    fields = ["run_id", "dataset_key"]
    prefix = "case" if table == CASE else "revision"
    check = f"ck_{prefix}_repeat_index"
    # 0036 creates the revision table from the ORM on fresh installations.
    has_index = "repeat_index" in {c["name"] for c in sa.inspect(bind).get_columns(table)}
    if adding == has_index:
        return
    before = fields + ([] if adding else ["repeat_index"]) + tail
    after = fields + (["repeat_index"] if adding else []) + tail
    old = next(
        c for c in sa.inspect(bind).get_unique_constraints(table) if c["column_names"] == before
    )
    if adding:
        op.add_column(
            table, sa.Column("repeat_index", sa.Integer(), nullable=False, server_default="1")
        )
        op.create_check_constraint(check, table, "repeat_index BETWEEN 1 AND 10")
    elif bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE repeat_index <> 1)")):
        raise RuntimeError("Cannot discard existing repeat identities")
    op.drop_constraint(old["name"], table, type_="unique")
    op.create_unique_constraint(f"uq_{prefix}_measurement", table, after)
    if table == CASE:
        op.drop_index("ix_case_history_run_sample", table_name=table)
        op.create_index("ix_case_history_run_sample", table, after)
    if not adding:
        op.drop_constraint(check, table, type_="check")
        op.drop_column(table, "repeat_index")


def _protect(adding):
    fields = [
        "id",
        "created_at",
        "run_id",
        "dataset_key",
        "sample_id",
        "attempt_no",
        "operation_key",
    ]
    if adding:
        fields.append("repeat_index")
    old = ", ".join("OLD." + name for name in fields)
    new = ", ".join("NEW." + name for name in fields)
    op.execute(f"""
    CREATE OR REPLACE FUNCTION protect_case_execution_history() RETURNS trigger AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Case execution history cannot be deleted';
      END IF;
      IF OLD.state <> 'started' THEN
        RAISE EXCEPTION 'Finalized case execution history is immutable';
      END IF;
      IF ({new}) IS DISTINCT FROM ({old}) THEN
        RAISE EXCEPTION 'Case execution identity is immutable';
      END IF;
      RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;
    """)


def upgrade():
    _identity(CASE, True)
    _identity(REVISION, True)
    _protect(True)


def downgrade():
    _protect(False)
    _identity(REVISION, False)
    _identity(CASE, False)
