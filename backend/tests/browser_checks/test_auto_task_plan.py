"""Mocked browser checks for environment-check auto Task Plan behavior."""

from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from playwright.sync_api import expect


def _setup(
    page,
    *,
    with_curve=True,
    offline_beam=False,
    beam_blocked=False,
    probe_mode="success",
    plan_gate=None,
    probe_gate=None,
    plan_fail_first=False,
    meta=None,
):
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
        "config": {"subcommand": "llm_accuracy", "params": {"batch_size": 2}},
        "runtime_config": {"manifest_ids": ["gpqa-lite"], "resource_ids": ["node"]},
        "adaptor_revision": "955089ab32ef696c231d628f5ad0d9da28f430c4",
    }
    if offline_beam:
        config["config"]["params"] = {"model_type": "transformers_beam_cpu"}
    curves = (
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
    )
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
        "curves": curves,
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
    probe_id = "probe-1"
    plan_id = "plan-1"
    writes = []
    plan_jobs = {}
    plan_keys = []
    if meta is not None:
        meta["plan_keys"] = plan_keys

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
            elif path == "/planning/active-probe":
                data = None
            elif path == f"/planning/probes/{preflight_id}":
                data = {
                    "id": preflight_id,
                    "kind": "preflight",
                    "state": "completed",
                    "result": {
                        "execution_ready": not beam_blocked,
                        "preflight_valid_until": (
                            datetime.now(UTC) + timedelta(minutes=5)
                        ).isoformat(),
                        "blocking_reasons": ["offline_beam_capacity"] if beam_blocked else [],
                        "dataset_checks": [],
                    },
                    "created_at": "2026-12-20T00:00:00Z",
                    "updated_at": "2026-12-20T00:00:00Z",
                    "cancel_requested": False,
                }
            elif path == f"/planning/probes/{probe_id}":
                if probe_gate is not None and not probe_gate["ready"]:
                    data = {
                        "id": probe_id,
                        "kind": "probe",
                        "state": "pending",
                        "result": (
                            {"progress": probe_gate["progress"]}
                            if "progress" in probe_gate
                            else None
                        ),
                        "created_at": "2026-12-20T00:00:00Z",
                        "updated_at": "2026-12-20T00:00:00Z",
                        "cancel_requested": False,
                    }
                elif probe_mode == "failed":
                    data = {
                        "id": probe_id,
                        "kind": "probe",
                        "state": "failed",
                        "result": {"reason": "remote_probe_failed"},
                        "created_at": "2026-12-20T00:00:00Z",
                        "updated_at": "2026-12-20T00:00:00Z",
                        "cancel_requested": False,
                    }
                else:
                    if not any(curve["id"] == "curve-auto" for curve in curves):
                        curves.append(
                            {
                                "id": "curve-auto",
                                "target_id": "target",
                                "resource_id": "node",
                                "resource_kind": "customer_ssh",
                                "measured_at": "2026-12-20T00:00:00Z",
                            }
                        )
                    data = {
                        "id": probe_id,
                        "kind": "probe",
                        "state": "completed",
                        "result": {"throughput_profile_id": "curve-auto"},
                        "created_at": "2026-12-20T00:00:00Z",
                        "updated_at": "2026-12-20T00:00:00Z",
                        "cancel_requested": False,
                    }
            elif path.startswith("/planning/probes/plan-"):
                job_id = path.rsplit("/", 1)[-1]
                job = next((item for item in plan_jobs.values() if item["id"] == job_id), None)
                if job is not None and job["failed"]:
                    data = {
                        "id": job_id,
                        "kind": "plan",
                        "state": "failed",
                        "result": {"reason": "fixture_failed"},
                        "created_at": "2026-12-20T00:00:00Z",
                        "updated_at": "2026-12-20T00:00:00Z",
                        "cancel_requested": False,
                    }
                elif plan_gate is not None and not plan_gate["ready"]:
                    data = {
                        "id": job_id,
                        "kind": "plan",
                        "state": "pending",
                        "result": None,
                        "created_at": "2026-12-20T00:00:00Z",
                        "updated_at": "2026-12-20T00:00:00Z",
                        "cancel_requested": False,
                    }
                else:
                    data = {
                        "id": job_id,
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
            elif path == "/planning/probes":
                if probe_mode == "start_error":
                    route.fulfill(status=503, json={"detail": "探测执行器未启用"})
                    return
                data = {"id": probe_id, "state": "pending", "result": None}
            elif path == "/planning/plans":
                key = request.headers.get("idempotency-key") or f"missing-{len(plan_keys)}"
                plan_keys.append(key)
                job = plan_jobs.get(key)
                if job is None:
                    index = len(plan_jobs)
                    job = {
                        "id": plan_id if index == 0 else f"plan-{index + 1}",
                        "failed": bool(plan_fail_first and index == 0),
                    }
                    plan_jobs[key] = job
                data = {"id": job["id"], "state": "pending", "result": None}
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
    expect(page.get_by_text("最优 task plan 已自动应用", exact=False)).to_be_visible(timeout=15000)
    plans = [body for path, body in writes if path == "/planning/plans"]
    assert len(plans) == 1
    assert plans[0]["recommend"] is True
    assert plans[0]["total_concurrency"] == 8
    assert plans[0]["tasks"][0]["repeat_count"] == 3
    assert not [path for path, _ in writes if path == "/planning/probes"]
    assert not [path for path, _ in writes if path == "/evaluation-tasks"]
    assert page.get_by_label("GPQA 测评次数", exact=True).input_value() == "3"
    assert page.get_by_label("GPQA case 并发", exact=True).input_value() == "2"
    assert page.get_by_label("数据集同时运行数", exact=True).input_value() == "3"
    expect(page.get_by_text("GPQA · 第 1 次", exact=False)).to_be_visible()
    page.screenshot(path=artifacts / "auto-task-plan-repeat.png", full_page=True)


def test_environment_check_without_curve_auto_probes_and_applies_plan(browser_page):
    page, url, artifacts = browser_page
    writes = _setup(page, with_curve=False)
    _prepare_console(page, url, with_curve=False)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("最优 task plan 已自动应用", exact=False)).to_be_visible(timeout=15000)
    probes = [body for path, body in writes if path == "/planning/probes"]
    plans = [body for path, body in writes if path == "/planning/plans"]
    assert len(probes) == 1
    assert probes[0]["target_id"] == "target"
    assert probes[0]["resource_id"] == "node"
    assert probes[0]["concurrency"] == [8]
    assert probes[0]["adaptive"] is False
    assert probes[0]["prompt_tokens"] == 512
    assert probes[0]["max_tokens"] == 512
    assert len(plans) == 1
    assert plans[0]["recommend"] is True
    assert plans[0]["total_concurrency"] == 8
    assert plans[0]["throughput_profile_id"] == "curve-auto"
    assert not [path for path, _ in writes if path == "/evaluation-tasks"]
    expect(page.get_by_text("自动吞吐探测完成", exact=False)).to_be_visible()
    page.screenshot(path=artifacts / "auto-probe-success.png", full_page=True)


def test_offline_beam_skips_online_probe(browser_page):
    page, url, _ = browser_page
    writes = _setup(page, with_curve=False, offline_beam=True)
    _prepare_console(page, url, with_curve=False)
    page.get_by_label("GPQA 测评次数", exact=True).fill("1")
    expect(page.get_by_text("Best-of-N · 离线束搜索")).to_be_visible()
    expect(page.get_by_text("启动探测", exact=True)).to_have_count(0)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_role("button", name="提交测评")).to_be_enabled(timeout=15000)
    page.wait_for_timeout(750)
    assert not [p for p, _ in writes if p in ("/planning/probes", "/evaluation-tasks")]


def test_offline_beam_insufficient_capacity(browser_page):
    page, url, _ = browser_page
    writes = _setup(page, with_curve=False, offline_beam=True, beam_blocked=True)
    _prepare_console(page, url, with_curve=False)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("离线 Beam 可用容量不足", exact=False).first).to_be_visible()
    expect(page.get_by_role("button", name="提交测评")).to_be_disabled()
    assert not [p for p, _ in writes if p in ("/planning/probes", "/evaluation-tasks")]


def test_auto_probe_failure_alerts_user_and_skips_plan(browser_page):
    page, url, artifacts = browser_page
    writes = _setup(page, with_curve=False, probe_mode="failed")
    _prepare_console(page, url, with_curve=False)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("自动吞吐探测失败", exact=False)).to_be_visible(timeout=15000)
    expect(page.get_by_text("远端探测执行失败", exact=False)).to_be_visible()
    assert not [path for path, _ in writes if path == "/planning/plans"]
    expect(page.get_by_role("button", name="提交测评", exact=True)).to_be_enabled()
    page.screenshot(path=artifacts / "auto-probe-failed.png", full_page=True)


def test_editing_total_after_auto_probe_failure_does_not_restart_probe(browser_page):
    page, url, artifacts = browser_page
    writes = _setup(page, with_curve=False, probe_mode="failed")
    _prepare_console(page, url, with_curve=False)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("自动吞吐探测失败", exact=False)).to_be_visible(timeout=15000)
    probes = [body for path, body in writes if path == "/planning/probes"]
    assert len(probes) == 1
    assert probes[0]["concurrency"] == [8]
    page.get_by_label("总并发数", exact=True).fill("16")
    page.wait_for_timeout(1200)
    probes_after = [body for path, body in writes if path == "/planning/probes"]
    assert len(probes_after) == 1
    assert not [path for path, _ in writes if path == "/planning/plans"]
    page.screenshot(path=artifacts / "auto-probe-total-edit-no-restart.png", full_page=True)


def test_auto_probe_start_error_alerts_user(browser_page):
    page, url, artifacts = browser_page
    writes = _setup(page, with_curve=False, probe_mode="start_error")
    _prepare_console(page, url, with_curve=False)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("自动吞吐探测失败", exact=False)).to_be_visible(timeout=15000)
    expect(page.get_by_text("探测执行器未启用或暂不可用", exact=False)).to_be_visible()
    assert not [path for path, _ in writes if path == "/planning/plans"]
    page.screenshot(path=artifacts / "auto-probe-start-error.png", full_page=True)


def test_manual_edit_during_auto_plan_wait_is_preserved(browser_page):
    page, url, artifacts = browser_page
    gate = {"ready": False}
    writes = _setup(page, with_curve=True, plan_gate=gate)
    _prepare_console(page, url, with_curve=True)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("正在自动计算最优 task plan", exact=False)).to_be_visible(timeout=15000)
    assert len([body for path, body in writes if path == "/planning/plans"]) == 1
    # 等待方案返回期间用户手动修改样本并发，方案返回后不得覆盖并应标注已手动调整。
    page.get_by_label("GPQA case 并发", exact=True).fill("7")
    gate["ready"] = True
    expect(page.get_by_text("已保留当前设置", exact=False)).to_be_visible(timeout=15000)
    expect(page.get_by_text("最优 task plan 已自动应用（已手动调整）", exact=False)).to_be_visible()
    assert page.get_by_label("GPQA case 并发", exact=True).input_value() == "7"
    assert page.get_by_label("数据集同时运行数", exact=True).input_value() == "2"
    page.screenshot(path=artifacts / "auto-task-plan-manual-edit.png", full_page=True)


def test_clearing_curve_after_check_does_not_start_probe(browser_page):
    page, url, artifacts = browser_page
    writes = _setup(page, with_curve=True)
    _prepare_console(page, url, with_curve=True)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("最优 task plan 已自动应用", exact=False)).to_be_visible(timeout=15000)
    page.get_by_label("吞吐来源", exact=True).select_option("")
    page.wait_for_timeout(1200)
    assert not [path for path, _ in writes if path == "/planning/probes"]
    page.screenshot(path=artifacts / "clear-curve-no-probe.png", full_page=True)


def test_auto_plan_recheck_after_failure_uses_new_idempotency_key(browser_page):
    page, url, artifacts = browser_page
    meta = {}
    _setup(page, with_curve=True, plan_fail_first=True, meta=meta)
    _prepare_console(page, url, with_curve=True)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("自动寻优失败", exact=False)).to_be_visible(timeout=15000)
    page.get_by_role("button", name="重新检查", exact=True).click()
    expect(page.get_by_text("最优 task plan 已自动应用", exact=False)).to_be_visible(timeout=15000)
    assert len(meta["plan_keys"]) == 2
    assert meta["plan_keys"][0] != meta["plan_keys"][1]
    page.screenshot(path=artifacts / "auto-plan-recheck-new-key.png", full_page=True)


def test_late_auto_probe_result_preserves_user_curve_and_plan(browser_page):
    page, url, artifacts = browser_page
    probe_gate = {"ready": False}
    writes = _setup(page, with_curve=True, probe_gate=probe_gate)
    _prepare_console(page, url, with_curve=True)
    page.get_by_label("吞吐来源", exact=True).select_option("")
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("正在自动探测吞吐曲线", exact=False)).to_be_visible(timeout=15000)
    page.get_by_label("吞吐来源", exact=True).select_option("curve")
    expect(page.get_by_text("最优 task plan 已自动应用", exact=False)).to_be_visible(timeout=15000)
    probe_gate["ready"] = True
    expect(page.get_by_text("未自动选用新曲线", exact=False)).to_be_visible(timeout=15000)
    assert page.get_by_label("吞吐来源", exact=True).input_value() == "curve"
    plans = [body for path, body in writes if path == "/planning/plans"]
    assert plans and plans[-1]["throughput_profile_id"] == "curve"
    page.screenshot(path=artifacts / "late-probe-preserves-curve.png", full_page=True)


def test_total_concurrency_validation_probe_progress_and_auto_plan_payload(browser_page):
    page, url, artifacts = browser_page
    probe_gate = {
        "ready": False,
        "progress": {
            "stage": "probing",
            "current_concurrency": 64,
            "completed_levels": 0,
            "total_levels": 1,
        },
    }
    writes = _setup(page, with_curve=False, probe_gate=probe_gate)
    _prepare_console(page, url, with_curve=False)

    total = page.get_by_label("总并发数", exact=True)
    assert total.input_value() == "8"
    total.fill("0")
    expect(page.get_by_text("总并发数须为 1 至 1024 的整数。", exact=False).first).to_be_visible()
    expect(page.get_by_role("button", name="环境检查", exact=True)).to_be_disabled()
    total.fill("64")

    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("正在自动探测吞吐曲线… 当前并发 64", exact=False).first).to_be_visible(
        timeout=15000
    )
    expect(page.get_by_text("当前并发 64", exact=False).first).to_be_visible(timeout=15000)
    summary = page.get_by_label("任务摘要", exact=True)
    card = summary.get_by_label("吞吐探测进度", exact=True)
    expect(card).to_be_visible()
    expect(card).to_contain_text("当前并发档位：64")
    expect(card).to_contain_text("已完成 0/1 档")
    page.screenshot(path=artifacts / "auto-probe-progress-total-concurrency.png", full_page=True)

    probe_gate["ready"] = True
    expect(page.get_by_text("最优 task plan 已自动应用", exact=False)).to_be_visible(timeout=15000)
    probes = [body for path, body in writes if path == "/planning/probes"]
    plans = [body for path, body in writes if path == "/planning/plans"]
    assert probes[0]["concurrency"] == [64]
    assert probes[0]["adaptive"] is False
    assert plans[0]["total_concurrency"] == 64
    page.screenshot(path=artifacts / "auto-plan-total-concurrency-64.png", full_page=True)
