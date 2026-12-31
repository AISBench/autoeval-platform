import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from autoeval.catalog.datasets import canonical_manifest, write_manifest
from autoeval.catalog.standard_inputs import digest
from autoeval.evaluation.inputs import selection_identity

PREFLIGHT_TTL = timedelta(minutes=5)


def preflight_matches(payload, inputs):
    """Environment selection identity shared by cached snapshots and in-flight jobs."""
    return (
        all(payload.get(k) == inputs.get(k) for k in ("resource_id", "resource_kind"))
        and payload.get("resource_ids", []) == inputs.get("resource_ids", [])
        and payload.get("target_id") == inputs.get("target_id")
        and payload.get("target_version_id") == inputs.get("target_version_id")
        and selection_identity(payload) == selection_identity(inputs)
    )


async def artifact(session, settings, kind, payload):
    from autoeval.planning.models import PlanningArtifact

    raw = canonical_manifest(payload)
    sha = digest(payload)
    key = f"planning/{kind}/{sha}.json"
    await asyncio.to_thread(write_manifest, settings, key, raw)
    row = PlanningArtifact(kind=kind, sha256=sha, object_key=key, payload=payload)
    session.add(row)
    await session.flush()
    return row


async def current_preflight(session, inputs, *, probe_container=None):
    from autoeval.planning.models import PlanningArtifact

    rows = (
        await session.scalars(
            select(PlanningArtifact)
            .where(PlanningArtifact.kind == "resource")
            .order_by(PlanningArtifact.created_at.desc())
            .limit(100)
        )
    ).all()
    row = next(
        (
            r
            for r in rows
            if (
                preflight_matches(r.payload, inputs)
                if probe_container is None
                else (
                    all(r.payload.get(k) == inputs[k] for k in ("resource_id", "resource_kind"))
                    and all(probe_container)
                    and r.payload.get("planning_container") == probe_container
                    and r.payload.get("planner_ready") is True
                    and not r.payload.get("execution_templates")
                    and r.payload.get("resource_ids", []) in ([], [inputs["resource_id"]])
                )
            )
            and r.created_at > datetime.now(UTC) - PREFLIGHT_TTL
        ),
        None,
    )
    if (
        row
        and (expires := row.payload.get("preflight_valid_until"))
        and datetime.fromisoformat(expires) <= datetime.now(UTC)
    ):
        return None
    return row


async def matching_preflight_jobs(session, inputs, states=None, *, since=None):
    """Recent preflight jobs for the same environment selection, newest first."""
    from autoeval.planning.models import PlanningJob

    query = (
        select(PlanningJob)
        .where(PlanningJob.kind == "preflight")
        .order_by(PlanningJob.created_at.desc())
    )
    # 先把可下推的环境身份条件下推到 SQL，再在 Python 中做完整 selection_identity 比较；
    # 不再先截断最近 20 条，避免其它节点/选择的历史预检挤掉正在等待的匹配预检。
    for field in ("resource_id", "resource_kind", "target_id"):
        expected = inputs.get(field)
        column = PlanningJob.payload[field].astext
        query = query.where(column.is_(None) if expected is None else column == str(expected))
    if states:
        query = query.where(PlanningJob.state.in_(list(states)))
    if since is not None:
        query = query.where(PlanningJob.created_at > since)
    rows = (await session.scalars(query)).all()
    return [row for row in rows if preflight_matches(row.payload or {}, inputs)]
