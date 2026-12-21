"""Mocked browser checks for environment-check auto Task Plan behavior."""

from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from playwright.sync_api import expect


def _setup(page, *, with_curve=True):
    target = {
        "id": "target",
        "remote_model": "demo-model",
        "service_name": "demo-model",
        "service_kind": "official",
        "base_url": "https://model.example.invalid/v1",
    }
    node = {
        "id": "node",
        "binding_key": "demo-node",
        "host": "runner.example.invalid",
        "port": 22,
        "username": "demo",
    }
    config = {
        "id": "gpqa-config",
        "display_name": "GPQA 示例配置",
        "target_id": "target",
        "dataset": "GPQA",
        "sha256": "b" * 64,
        "input_ready": True,
        "config": {"subcommand": "llm_accuracy", "params": {}},
        "runtime_config": {"manifest_ids": ["gpqa-lite"], "resource_ids": ["node"]},
        "adaptor_revision": "955089ab32ef696c231d628f5ad0d9da28f430c4",
    }
    options = {
        "compilations": [config],
        "manifests": [
            {
                "id": "gpqa-lite",
                "dataset": "GPQA",
                "scope": "lite",
                "sample_count": 1,
                "sha256": "c" * 64,
            }
        ],
        "curves": (
            [
                {
                    "id": "curve",
                    "target_id": "target",
                    "resource_id": "node",
                    "resource_kind": "customer_ssh",
                    "measured_at": "2026-12-20T00:00:00Z",
                }
            ]
            if with_curve
            else []
        ),
    }
    report = {
        "input_sha256": "d" * 64,
        "conditional": False,
        "confidence": "high",
        "warnings": [],
        "representative_duration_sec": 12,
        "estimate": {"total_duration_sec": 12, "range": {"p10_sec": 11, "p90_sec": 14}},
        "plan": {
            "dataset_order": ["GPQA"],
            "dataset_concurrency": 3,
            "case_concurrency": {"GPQA": 2, "repeat_1_1": 2, "repeat_1_2": 2, "repeat_1_3": 2},
        },
        "planner_revision": "bundled-0.1.0",
        "throughput_source": {"type": "probe", "measured_at": "2026-12-20T00:00:00Z"},
        "tasks": [
            {
                "task_id": f"repeat_1_{index}",
                "source_task_id": "GPQA",
                "repeat_index": index,
                "repeat_count": 3,
                "standalone_duration_sec": 4,
                "scheduled_duration_sec": 12,
                "scheduled_start_sec": 0,
                "scheduled_end_sec": 12,
            }
            for index in (1, 2, 3)
        ],
    }
    preflight_id = "preflight-1"
    plan_id = "plan-1"
    writes = []

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path.rsplit("/api/autoeval/v1", 1)[-1]
        method = request.method
        data = None
        if method == "GET":
            if path == "/auth/me":
                data = {
                    "id": "user",
                    "provider": "local",
                    "login": "demo",
                    "display_name": "演示用户",
                    "role": "superadmin",
                }
            elif path == "/system/capabilities":
                data = {"evaluation_enabled": True, "data_workbench_enabled": True}
            elif path == "/target-bindings":
                data = [target]
            elif path == "/ssh-resources":
                data = [node]
            elif path == "/planning/options":
                data = options
            elif path == "/planning/standard-configs":
                data = []
            elif path == f"/planning/probes/{preflight_id}":
                data = {
                    "id": preflight_id,
                    "kind": "preflight",
                    "state": "completed",
                    "result": {
                        "execution_ready": True,
                        "preflight_valid_until": (
                            datetime.now(UTC) + timedelta(minutes=5)
                        ).isoformat(),
                        "blocking_reasons": [],
                        "dataset_checks": [],
                    },
                    "created_at": "2026-12-20T00:00:00Z",
                    "updated_at": "2026-12-20T00:00:00Z",
                    "cancel_requested": False,
                }
            elif path == f"/planning/probes/{plan_id}":
                data = {
                    "id": plan_id,
                    "kind": "plan",
                    "state": "completed",
                    "result": {"report": report},
                    "created_at": "2026-12-20T00:00:00Z",
                    "updated_at": "2026-12-20T00:00:00Z",
                    "cancel_requested": False,
                }
            else:
                data = []
        else:
            writes.append((path, request.post_data_json))
            if path == "/planning/batch-configure":
                data = [
                    {
                        "dataset": "GPQA",
                        "compilation_id": config["id"],
                        "display_name": config["display_name"],
                        "input_id": "standard-input",
                        "manifest_ids": ["gpqa-lite"],
                        "blocking_reasons": [],
                    }
                ]
            elif path == "/planning/resources/preview":
                data = []
            elif path == "/planning/resources/preflight":
                data = {"id": preflight_id, "state": "pending", "result": None}
            elif path == "/planning/plans":
                data = {"id": plan_id, "state": "pending", "result": None}
            elif path == "/evaluation-tasks":
                data = {"run_id": "run-1"}
            else:
                data = None
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", respond)
    return writes


def _prepare_console(page, url, *, with_curve):
    page.goto(url + "/#console")
    expect(page.get_by_label("规划模型服务", exact=True)).to_be_visible()
    page.get_by_label("规划模型服务", exact=True).click()
    page.get_by_text("demo-model", exact=True).click()
    page.get_by_label("启用 GPQA", exact=True).check()
    expect(page.get_by_label("GPQA 样本范围", exact=True)).to_be_enabled()
    page.get_by_label("GPQA 样本范围", exact=True).select_option("gpqa-lite")
    page.get_by_label("GPQA 测评次数", exact=True).fill("3")
    if with_curve:
        page.get_by_label("吞吐来源", exact=True).select_option("curve")


def test_environment_check_starts_and_applies_optimal_repeat_plan(browser_page):
    page, url, artifacts = browser_page
    writes = _setup(page, with_curve=True)
    _prepare_console(page, url, with_curve=True)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("最优 task plan 已自动应用", exact=False)).to_be_visible(
        timeout=15000
    )
    plans = [body for path, body in writes if path == "/planning/plans"]
    assert len(plans) == 1
    assert plans[0]["recommend"] is True
    assert plans[0]["tasks"][0]["repeat_count"] == 3
    assert not [path for path, _ in writes if path == "/evaluation-tasks"]
    assert page.get_by_label("GPQA 测评次数", exact=True).input_value() == "3"
    assert page.get_by_label("GPQA case 并发", exact=True).input_value() == "2"
    assert page.get_by_label("数据集同时运行数", exact=True).input_value() == "3"
    expect(page.get_by_text("GPQA · 第 1 次", exact=False)).to_be_visible()
    page.screenshot(path=artifacts / "auto-task-plan-repeat.png", full_page=True)


def test_environment_check_without_curve_skips_auto_plan(browser_page):
    page, url, artifacts = browser_page
    writes = _setup(page, with_curve=False)
    _prepare_console(page, url, with_curve=False)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("未选择吞吐曲线", exact=False)).to_be_visible(timeout=15000)
    assert not [path for path, _ in writes if path == "/planning/plans"]
    page.screenshot(path=artifacts / "auto-task-plan-no-curve.png", full_page=True)
