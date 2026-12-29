"""运行中逐样本占位记录（无证据）的单元测试。"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from autoeval.reporting.case_history import live_cases


def running_child(dataset="GPQA", cases=None, observed="2026-12-16T00:50:59+00:00"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        state="running",
        started_at=None,
        payload={"dataset": dataset},
        summary={"progress": {"observed_at": observed, "cases": cases or []}},
    )


def session_with(rows):
    session = MagicMock()
    session.scalars = AsyncMock(return_value=MagicMock(all=lambda: rows))
    return session


@pytest.mark.asyncio
async def test_live_cases_exposes_running_samples_without_evidence():
    row = running_child(
        cases=[
            {
                "sample_id": "b",
                "state": "succeeded",
                "input_tokens": 10,
                "output_tokens": 5,
            },
            {"sample_id": "a", "state": "failed", "input_tokens": None, "output_tokens": None},
        ]
    )
    settings = SimpleNamespace(langfuse_browser_url=None)
    items = await live_cases(
        session_with([row]), settings, uuid.uuid4(), None, None, None
    )
    assert [item["sample_id"] for item in items] == ["a", "b"]
    assert items[0]["state"] == "failed"
    assert items[0]["evidence_available"] is False
    assert items[0]["evidence_sha256"] is None
    assert items[0]["id"].startswith("live:")
    assert items[0]["tool_metadata"]["live"] is True
    assert items[0]["observed_only"] and items[0]["round_no"] == 1
    row.payload.update(repeat_index=2, attempts=2)
    assert not await live_cases(session_with([row]), settings, uuid.uuid4(), None, None, None, 1)
    repeated = await live_cases(session_with([row]), settings, uuid.uuid4(), None, None, None, 2)
    assert repeated[0]["repeat_index"] == 2 and repeated[0]["round_no"] is None
    assert items[0]["trace_status"] == "unsupported"


@pytest.mark.asyncio
async def test_live_cases_respects_dataset_and_sample_filters():
    row = running_child(
        cases=[{"sample_id": "b", "state": "succeeded"}],
    )
    settings = SimpleNamespace(langfuse_browser_url=None)
    session = session_with([row])
    matched = await live_cases(session, settings, uuid.uuid4(), "GPQA", "b", "succeeded")
    assert [item["sample_id"] for item in matched] == ["b"]
    assert await live_cases(session, settings, uuid.uuid4(), "DeepSWE", None, None) == []
    assert await live_cases(session, settings, uuid.uuid4(), "GPQA", None, "failed") == []


@pytest.mark.asyncio
async def test_live_cases_ignores_children_without_live_progress():
    row = running_child(cases=[])
    settings = SimpleNamespace(langfuse_browser_url=None)
    assert await live_cases(session_with([row]), settings, uuid.uuid4(), None, None, None) == []
