"""Local PostgreSQL and task API with fixed trial files and in-memory monitor storage."""

import json
from datetime import UTC, datetime
from urllib.parse import urlparse
from uuid import uuid4

from fastapi.testclient import TestClient
from playwright.sync_api import expect

from autoeval.catalog.standard_compilation import digest
from autoeval.entrypoints.api import create_app
from autoeval.evaluation import task_monitor
from autoeval.evaluation.models import DatasetExecution
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.planning.planning_observations import harbor_dispatch_contract, publish
from autoeval.reporting import case_metrics
from autoeval.reporting.models import CaseExecutionRecord
from autoeval_runtime.answer_quality import live_trials
from autoeval_runtime.trial_replies import record_completion


async def seed_trial(app, root):
    run_id, child_id = uuid4(), uuid4()
    task = {
        "task_id": "deepswe",
        "dataset": "DeepSWE",
        "samples": [{"tool_case_id": name, "sample_id": "sample-" + name} for name in ("a", "b")],
        "subset_scope": "lite",
        "compilation": {
            "custom_version": {"name": "Agent 回归", "version_label": "v1", "id": "v1"},
            "config": {
                "subcommand": "harbor_agent",
                "params": {"llm_kwargs": {"max_tokens": 2048}},
            },
        },
    }
    body = {"inputs": {"tasks": [task]}, "service_name": "测试服务"}
    sessions = app.state.sessions
    async with sessions.begin() as db:
        db.add(
            EvaluationRun(
                id=run_id,
                trigger_scope="local-operator:orchestration",
                idempotency_key=str(run_id),
                request_hash=digest(body),
                state="running",
                run_mode="exploration",
                created_by="fixture",
            )
        )
        await db.flush()
        child = DatasetExecution(
            id=child_id, run_id=run_id, task_id="deepswe", state="running", payload=task
        )
        db.add_all(
            [
                child,
                RunSnapshot(
                    run_id=run_id,
                    canonical_body=body,
                    schema_version="planned-run.v1",
                    sha256=digest(body),
                ),
                task_monitor.MonitorBinding(
                    run_id=run_id,
                    attempt=1,
                    identity={
                        "task_name": str(child_id),
                        "child_id": str(child_id),
                        "dataset": "DeepSWE",
                    },
                ),
            ]
        )
    journal = root / "sample-dispatch"
    agent = root / "trial/agent"
    agent.mkdir(parents=True)
    journal.mkdir()
    (journal / "marker").write_text(json.dumps({"trial_name": "trial", "tool_case_id": "a"}))
    (agent / "trajectory.json").write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "source": "agent",
                        "response_id": "first",
                        "output_tokens": 8,
                        "message": "A",
                        "finish_reason": "stop",
                    },
                    {"source": "agent", "response_id": "second", "output_tokens": 0, "message": ""},
                ]
            }
        )
    )
    record_completion(
        journal,
        "trial",
        "second",
        {
            "id": "second",
            "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 0},
        },
        datetime.now(UTC),
    )
    observations = live_trials(root, journal, harbor_dispatch_contract(task))
    progress = {
        "job_id": str(child_id),
        "answer_observations": observations,
        "source": "harbor_result_files",
        "finished_case_ids": ["datacurve/a"],
        "finish_count": 1,
        "total_count": 2,
        "observed_at": datetime.now(UTC).isoformat(),
    }
    projected = await publish(sessions, app.state.settings, run_id, child, progress)
    async with sessions.begin() as db:
        stored = await db.get(DatasetExecution, child_id)
        stored.summary = {
            "progress": {
                **projected,
                "cases": [{"sample_id": "sample-a", "state": "succeeded"}],
            }
        }
    return run_id, observations[0]["replies"]


def test_harbor_task_and_partial_callback(browser_page, core_postgres_url, monkeypatch, tmp_path):
    page, url, artifacts = browser_page
    objects = {}
    monkeypatch.setattr(
        task_monitor, "write_manifest", lambda _, key, raw: objects.update({key: raw})
    )
    monkeypatch.setattr(
        task_monitor, "read_manifest", lambda _, ref: json.loads(objects[ref.object_key])
    )
    app = create_app(
        Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    )
    with TestClient(app) as client:
        run, replies = client.portal.call(seed_trial, app, tmp_path)
        print("Harbor fixed trial", run)

        def api(route):
            if client.portal is None:
                route.abort()
                return
            parsed = urlparse(route.request.url)
            path = parsed.path.split("/v1")[-1]
            if path.startswith(f"/evaluation-tasks/{run}") or path in (
                f"/runs/{run}/monitor", f"/runs/{run}/case-executions"
            ):
                response = client.get(parsed.path + "?" + parsed.query)
                route.fulfill(status=response.status_code, json=response.json())
            else:
                data = (
                    {"id": "test", "login": "test", "role": "regular", "display_name": "Test"}
                    if path == "/auth/me"
                    else []
                )
                route.fulfill(json={"data": data, "next_offset": None, "total": 0})

        page.route("**/api/autoeval/v1/**", api)
        page.goto(url + "/#run/" + str(run))
        summary = page.locator(".frozen-review")
        expect(summary.get_by_role("button", name="4 / 8", exact=True)).to_be_visible()
        expect(summary.get_by_role("button", name="50%（1/2）", exact=True)).to_have_count(2)
        summary.screenshot(path=artifacts / "quality.png")
        section = page.get_by_test_id("case-detail")
        expect(section).to_contain_text("DeepSWE 已结束的样本（1）")
        expect(section.get_by_role("listitem").filter(has_text="sample-a")).to_be_visible()
        section.screenshot(path=artifacts / "progress.png")
        with page.expect_response(lambda r: "/answer-quality/replies?" in r.url) as detail:
            page.get_by_role("button", name="查看回复", exact=True).first.click()
        assert detail.value.status == 200
        assert "case_execution_id=" not in detail.value.url
        assert all(
            k in detail.value.url
            for k in ("repeat_index=1", "round_no=1", "attempt_no=1", "sample_id=sample-a")
        )
        live = page.get_by_role("region", name="回答明细")
        expect(live).to_contain_text("回复 2 · 0 Token")
        live.screenshot(path=artifacts / "live-replies.png")
        page.keyboard.press("Escape")
        summary.get_by_role("button", name="4 / 8", exact=True).click()
        drawer = page.get_by_role("region", name="回答明细")
        for index, tokens in [(1, 8), (2, 0)]:
            drawer.get_by_text(f"第 1 轮 · 回复 {index} · {tokens} Token").click()
        expect(drawer.locator("details").first).to_contain_text("结束原因 stop")
        expect(drawer.locator("details").last).to_contain_text("结束原因 length")
        drawer.screenshot(path=artifacts / "replies.png")
        page.keyboard.press("Escape")

        async def archive():
            async with app.state.sessions.begin() as db:
                db.add(
                    CaseExecutionRecord(
                        run_id=run,
                        dataset_key="DeepSWE",
                        sample_id="sample-a",
                        attempt_no=1,
                        operation_key="unified:fixture",
                        state="succeeded",
                        finished_at=datetime.now(UTC),
                        object_key="sample",
                        sha256=digest(replies),
                        tool_metadata={"quality_trial": "trial", "quality_replies": replies},
                    )
                )

        client.portal.call(archive)

        async def unavailable(*args):
            raise ValueError("Manifest integrity mismatch")

        monkeypatch.setattr(case_metrics, "current_metrics", unavailable)
        with page.expect_response(
            lambda r: "/answer-quality/attempts?" in r.url and r.status == 503
        ):
            summary.get_by_role("button", name="50%（1/2）", exact=True).first.click()
        expect(section).to_contain_text("当前报告证据不可用")
        section.screenshot(path=artifacts / "unavailable.png")


def test_harbor_history_in_report(browser_page, core_postgres_url, monkeypatch):
    """Use the local comparison API with fixed report bodies and a simulated report shell."""
    from pathlib import Path

    from autoeval.catalog.standard_inputs import STANDARD_REPO, StandardInputVersion
    from autoeval.evaluation.models import EvaluationReport
    from autoeval.reporting import badcases
    from autoeval.reporting.task_reports import dataset_context

    page, url, artifacts = browser_page
    app = create_app(
        Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    )
    target = str(uuid4())
    ids = [(uuid4(), uuid4()) for _ in range(3)]
    run, report = ids[0]

    async def seed_reports():
        async with app.state.sessions.begin() as db:
            standards = []
            for temperature in (0, 0.6):
                files = {"standard_config.json": {"sha256": digest([target, temperature])}}
                standard = StandardInputVersion(
                    id=uuid4(),
                    repository=STANDARD_REPO,
                    revision=uuid4().hex + "a" * 8,
                    source_model="fixture",
                    benchmark="AutomationBench",
                    content_sha256=digest(files),
                    payload={"files": files},
                )
                db.add(standard)
                standards.append(str(standard.id))
            for (rid, report_id), temperature, score in zip(
                ids, [0, 0, 0.6], [0, 0, 1], strict=True
            ):
                task = {
                    "dataset": "AutomationBench",
                    "samples": [{"sample_id": "A"}],
                    "compilation_id": "c",
                    "manifest_id": "m",
                    "manifest_sha256": digest(["A"]),
                    "tool": {"revision": "fixture-v1"},
                    "concurrency": 1,
                    "subset_scope": "lite",
                    "compilation": {
                        "input_id": standards[0 if temperature == 0 else 1],
                        "custom_version": {"id": "v1"},
                        "config": {
                            "subcommand": "harbor_agent",
                            "params": {
                                "llm_kwargs": {
                                    "temperature": temperature,
                                    "max_tokens": 2048,
                                    "top_p": 0.95,
                                }
                            },
                        },
                    },
                }
                body = dataset_context(
                    {"inputs": {}, "remote_model": "fixture", "target_id": target}, task
                )
                db.add(
                    EvaluationRun(
                        id=rid,
                        trigger_scope="local-operator:orchestration",
                        idempotency_key=str(rid),
                        request_hash=digest(body),
                        state="completed",
                        run_mode="exploration",
                        created_by="fixture",
                    )
                )
                await db.flush()
                db.add_all(
                    [
                        RunSnapshot(
                            run_id=rid,
                            canonical_body=body,
                            schema_version="planned-run.v1",
                            sha256=digest(body),
                        ),
                        EvaluationReport(
                            id=report_id,
                            run_id=rid,
                            validity="complete",
                            snapshot_sha256=digest(body),
                            summary={},
                            object_key=str(report_id),
                            sha256=digest(body),
                            execution_origin="real",
                            review_status="approved",
                        ),
                        CaseExecutionRecord(
                            run_id=rid,
                            dataset_key="AutomationBench",
                            sample_id="A",
                            attempt_no=1,
                            operation_key="unified:" + str(rid),
                            state="succeeded",
                            finished_at=datetime.now(UTC),
                            object_key="sample",
                            sha256=digest(score),
                            tool_metadata={"score": score},
                        ),
                    ]
                )

    async def verified(settings, report, run, snapshot, **kwargs):
        return "verified", {
            "schema_version": "task-report.v2",
            "datasets": [{"context": snapshot.canonical_body}],
        }

    monkeypatch.setattr(badcases, "verified_report_body", verified)
    with TestClient(app) as client:
        client.portal.call(seed_reports)
        print("Badcase current, matching, excluded", ids)

        def api(route):
            parsed = urlparse(route.request.url)
            result = client.get(parsed.path + "?" + parsed.query)
            route.fulfill(status=result.status_code, json=result.json())

        page.route("**/badcase-comparison?*", api)
        page.add_init_script(
            "const apiFetch = window.fetch.bind(window);\n"
            + Path(__file__).with_name("charts.js").read_text(encoding="utf-8")
            + f"\nwindow.chartReport.id='{report}'; window.chartReport.run_id='{run}';"
            + """
            const shell = window.fetch;
            window.fetch = (url, opts) => String(url).includes('badcase-comparison')
              ? apiFetch(url, opts) : shell(url);
            """
        )
        page.goto(url + "/#report/" + str(report))
        with page.expect_response(
            f"**/runs/{run}/badcase-comparison?report_id={report}"
        ) as response:
            page.get_by_role("tab", name="Badcase 分析").click()
        assert response.value.status == 200, response.value.text()
        section = response.value.json()["data"]["datasets"][0]
        assert section["config"]["temperature"] == 0
        assert section["history"]["report_ids"] == [str(ids[1][1])]
        stats = section["cases"][0]["history"]
        assert stats["n"] == 1 and stats["mean"] == 0
        view = page.get_by_test_id("badcase-comparison")
        view.get_by_text("比较配置").click()
        expect(view.get_by_text("历史报告 1 份")).to_be_visible()
        view.screenshot(path=artifacts / "badcase.png")
