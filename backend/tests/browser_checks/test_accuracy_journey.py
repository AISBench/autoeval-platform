"""本地拦截 API，验证精度提交、证据读取与评审操作，并采集导览图片。"""

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from autoeval.evaluation.evaluation_tasks import SubmitTask


@pytest.mark.smoke("browser")
def test_accuracy_to_review(browser_page):
    page, url, artifacts = browser_page
    model = "AutoEval-Demo"
    manifest = "11111111-1111-1111-1111-111111111111"
    summary = {
        "expected_samples": 4,
        "executed_attempts": 4,
        "successful_samples": 4,
        "failed_samples": 0,
        "missing_samples": 0,
        "accuracy": 75,
        "subset_scope": "lite",
        "dataset_samples": 198,
        "metric_scope": "selected_manifest",
        "scoring_status": "succeeded",
    }
    baseline = {
        "status": "matched",
        "baseline_key": "GPQA · 示例基线",
        "baseline_version": "v1",
        "baseline_value": 50,
        "baseline_unit": "percent",
        "baseline_direction": "higher",
        "measured_value": 75,
        "difference": 25,
    }
    report = {
        "id": "report-demo",
        "run_id": "task",
        "remote_model": model,
        "task_type": "accuracy",
        "dataset_key": "GPQA",
        "created_at": "2026-12-09T02:00:00Z",
        "validity": "complete",
        "dataset_concurrency": 1,
        "baseline_comparison": baseline,
        "snapshot_sha256": "b" * 64,
        "evidence_status": "verified",
        "summary": summary,
        "sha256": "a" * 64,
        "execution_origin": "real",
        "run_mode": "exploration",
        "analysis_status": "not_enabled",
        "dataset_results": [
            {
                "dataset_key": "GPQA",
                "summary": summary,
                "validity": "complete",
                "evidence_status": "verified",
                "baseline_comparison": baseline,
            }
        ],
        "nomination_conditions": {"manifest_id": manifest, "tool_revision": "demo-v1"},
    }
    task = {
        "id": "task",
        "remote_model": model,
        "datasets": ["GPQA"],
        "state": "completed",
        "created_at": report["created_at"],
    }
    target = {
        "id": "22222222-2222-2222-2222-222222222222",
        "remote_model": model,
        "service_name": model,
        "service_kind": "local",
        "base_url": "https://model.example.invalid/v1",
    }
    node = {
        "id": "33333333-3333-3333-3333-333333333333",
        "binding_key": "演示执行节点",
        "host": "runner.example.invalid",
        "port": 22,
        "username": "demo",
    }
    config = {
        "id": "44444444-4444-4444-4444-444444444444",
        "display_name": "GPQA · 示例配置",
        "target_id": target["id"],
        "dataset": "GPQA",
        "sha256": "b" * 64,
        "input_ready": True,
        "config": {"subcommand": "llm_accuracy", "params": {}},
        "runtime_config": {"manifest_ids": [manifest], "resource_ids": [node["id"]]},
    }
    entries = []
    submitted = []
    ready = False
    reads = {
        "/auth/me": {
            "id": "user",
            "provider": "local",
            "login": "demo",
            "display_name": "演示用户",
            "role": "superadmin",
        },
        "/system/capabilities": {"evaluation_enabled": True, "data_workbench_enabled": True},
        "/evaluation-tasks": [task],
        "/evaluation-tasks/task": {
            **task,
            "snapshot": {
                "remote_model": model,
                "sample_count": 4,
                "resource_kind": "customer_ssh",
                "parameters": {},
                "dataset_concurrency": 1,
            },
            "datasets": [
                {
                    "id": "g",
                    "dataset": "GPQA",
                    "state": "succeeded",
                    "selected_cases": 4,
                    "observed_cases": 4,
                    "expected_cases": 4,
                }
            ],
            "report": report,
            "cleanup": {"state": "cleaned"},
        },
        "/target-bindings": [target],
        "/ssh-resources": [node],
        "/planning/options": {
            "compilations": [config],
            "curves": [],
            "manifests": [{"id": manifest, "scope": "lite", "dataset": "GPQA", "sample_count": 4}],
        },
        "/planning/active-probe": None,
        "/runs/task/case-executions": [
            {
                "id": f"case-{i}",
                "sample_id": f"q{i}",
                "dataset_key": "GPQA",
                "attempt_no": 1,
                "state": "succeeded",
                "tool_metadata": {
                    "score": 0 if i == 2 else 1,
                    "status": "success",
                    "duration_sec": 3,
                    "diagnostics": [],
                },
                "evidence_available": True,
                "evidence_sha256": "a" * 64,
                "created_at": task["created_at"],
                "finished_at": report["created_at"],
            }
            for i in range(1, 5)
        ],
        "/reports": [report],
        "/reports/report-demo": report,
        "/reports/report-demo/evidence": {
            "manifest_id": manifest,
            "sample_id": "q2",
            "summary": summary,
            "source": "本地模拟数据",
        },
        "/data-workbench/entries": entries,
    }

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix("/api/autoeval/v1")
        if path == "/data-workbench/published":
            data = [
                {
                    "comparison": {
                        "dataset": "GPQA",
                        "metric": "accuracy",
                        "unit": "%",
                        "direction": "higher_is_better",
                        "scope": "lite",
                        "source_name": "AutoEval",
                    },
                    "entries": [row for row in entries if row["state"] == "approved"],
                }
            ]
        elif request.method == "GET":
            data = reads.get(path, [])
        elif path == "/planning/resources/preview":
            data = []
        elif path == "/planning/batch-configure":
            # Automatic configuration resolves the standard on the backend.
            data = [
                {
                    "dataset": "GPQA",
                    "compilation_id": config["id"],
                    "display_name": config["display_name"],
                    "input_id": "standard-input",
                    "manifest_ids": [manifest],
                    "blocking_reasons": [],
                }
            ]
        elif path == "/planning/resources/preflight":
            data = {
                "id": "check",
                "state": "completed",
                "result": {
                    "execution_ready": ready,
                    "blocking_reasons": [] if ready else ["resource_not_ready"],
                },
            }
        elif path == "/planning/probes":
            route.fulfill(status=503, json={"detail": "探测执行器未启用"})
            return
        elif path == "/evaluation-tasks":
            assert request.headers.get("idempotency-key")
            submitted.append(request.post_data_json)
            data = {"run_id": task["id"]}
        elif path == "/data-workbench/entries":
            entries.append(
                {"id": "entry", "state": "draft", "revision": 1, "entry": request.post_data_json}
            )
            data = entries[0]
        elif path == "/data-workbench/entries/entry/review":
            assert request.post_data_json == {
                "action": "approve",
                "expected_revision": 1,
                "reason": "已核对示例报告及清单",
            }
            entries[0].update(state="approved", revision=2)
            data = entries[0]
        else:
            raise AssertionError(f"Unexpected write: {request.method} {path}")
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", respond)
    page.goto(url + "/#home")
    package = Path(__file__).resolve().parents[3] / "frontend" / "package.json"
    version = json.loads(package.read_text(encoding="utf-8"))["version"]
    expect(page.get_by_text(f"v{version}", exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="最近任务")).to_contain_text(model)
    expect(page.get_by_role("region", name="最近测评报告")).to_contain_text(model)
    page.screenshot(path=artifacts / "home.png", full_page=True)
    page.get_by_role("button", name="发起精度测评").click()
    page.get_by_label("规划模型服务", exact=True).click()
    page.get_by_text(model, exact=True).click()
    page.get_by_label("启用 GPQA", exact=True).check()
    page.get_by_label("GPQA 样本范围", exact=True).select_option(manifest)
    submit = page.get_by_role("button", name="提交测评", exact=True)
    expect(submit).to_be_disabled()
    page.get_by_role("button", name="环境检查", exact=True).click()
    retry = page.get_by_role("button", name="重新检查", exact=True)
    expect(retry).to_be_enabled()
    expect(submit).to_be_disabled()
    ready = True
    retry.click()
    expect(submit).to_be_enabled()
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=artifacts / "accuracy.png", full_page=True)
    page.get_by_label("启用 GPQA", exact=True).uncheck()
    expect(submit).to_be_disabled()
    page.get_by_label("启用 GPQA", exact=True).check()
    page.get_by_label("GPQA 样本范围", exact=True).select_option(manifest)
    page.get_by_role("button", name="环境检查", exact=True).click()
    submit.click()
    expect(page).to_have_url(url + "/#run/task")
    assert len(submitted) == 1
    task_input = SubmitTask.model_validate(submitted[0])
    assert str(task_input.target_id) == target["id"]
    assert str(task_input.resource_id) == node["id"]
    (selected,) = submitted[0]["tasks"]
    assert (selected["dataset"], selected["compilation_id"], selected["manifest_id"]) == (
        "GPQA",
        config["id"],
        manifest,
    )

    task_report = page.get_by_role("link", name="查看报告", exact=True)
    expect(task_report).to_be_visible()
    expect(page.get_by_test_id("case-attempts")).to_contain_text("q2")
    page.screenshot(path=artifacts / "task.png", full_page=True)
    task_report.click()
    dataset_tab = page.get_by_role("tab", name="数据集结果")
    expect(dataset_tab).to_be_visible()
    page.screenshot(path=artifacts / "report.png")
    dataset_tab.click()
    page.get_by_role("button", name="查看详情").click()
    page.get_by_role("button", name="报告证据", exact=True).click()
    page.get_by_role("button", name="读取并校验报告证据").click()
    expect(page.get_by_test_id("real-report-evidence")).to_contain_text(manifest)
    page.screenshot(path=artifacts / "evidence.png")
    page.goto(url + "/#data-workbench")
    page.get_by_role("button", name="报告评审入榜").click()
    page.get_by_role("button", name="提名评审").click()
    expect(page.get_by_role("row").filter(has_text=model)).to_contain_text("待评审")
    assert entries[0]["entry"]["report_id"] == report["id"]
    assert entries[0]["entry"]["value"] == 75
    page.get_by_label("评审 / 修改原因").fill("已核对示例报告及清单")
    page.screenshot(path=artifacts / "review.png")
    page.get_by_role("button", name="批准入榜").click()
    expect(page.get_by_role("row").filter(has_text=model)).to_contain_text("已入榜")
    page.get_by_role("link", name="测评榜单").click()
    board = page.get_by_test_id("published-leaderboard")
    row = board.get_by_role("row").filter(has_text=model)
    expect(row).to_contain_text("75")
    expect(row.get_by_role("link", name="来源报告")).to_have_attribute(
        "href", "#report/report-demo"
    )
    page.screenshot(path=artifacts / "leaderboard.png")
