"""报告历史审核交互回归：单子任务状态同步与多子任务归档不可读时撤销入口。"""

from urllib.parse import urlsplit

from playwright.sync_api import expect


def base_report(**overrides):
    value = {
        "id": "chart-fixture",
        "run_id": "fixture-run",
        "remote_model": "测试模型",
        "created_at": "2026-11-11T00:00:00Z",
        "updated_at": "2026-11-11T00:00:00Z",
        "created_by": "fixture-user",
        "created_by_name": "演示用户",
        "validity": "complete",
        "evidence_status": "verified",
        "task_type": "accuracy",
        "dataset_key": "GPQA-Diamond",
        "execution_kind": "planned",
        "dataset_concurrency": 1,
        "summary": {
            "expected_samples": 4,
            "executed_attempts": 4,
            "successful_samples": 4,
            "failed_samples": 0,
            "missing_samples": 0,
            "accuracy": 75,
            "subset_scope": "lite",
            "dataset_samples": 4,
            "metric_scope": "selected_manifest",
            "scoring_status": "succeeded",
        },
        "dataset_results": [
            {
                "dataset_key": "GPQA-Diamond",
                "validity": "complete",
                "evidence_status": "verified",
                "summary": {
                    "expected_samples": 4,
                    "executed_attempts": 4,
                    "successful_samples": 4,
                    "failed_samples": 0,
                    "missing_samples": 0,
                    "accuracy": 75,
                    "subset_scope": "lite",
                    "dataset_samples": 4,
                    "metric_scope": "selected_manifest",
                },
                "baseline_comparison": {"status": "missing"},
            }
        ],
        "baseline_comparison": {"status": "missing"},
        "analysis_status": "not_enabled",
        "sha256": "fixture",
        "snapshot_sha256": "fixture",
        "run_mode": "exploration",
        "execution_origin": "real",
        "gate_status": "not_applicable",
        "review_status": "pending",
        "reviewed_by": None,
        "reviewed_at": None,
        "review_note": None,
        "subtask_reviews": [],
        "subtask_review_targets": [
            {
                "dataset_key": "GPQA-Diamond",
                "repeat_index": 1,
                "repeat_count": 1,
                "review_status": "pending",
                "reviewed_by": None,
                "reviewed_at": None,
                "review_note": None,
                "source": "report",
            }
        ],
    }
    value.update(overrides)
    return value


def test_single_subtask_review_updates_header_and_badcase_config(browser_page):
    page, url, _ = browser_page
    report = base_report()
    writes = []
    comparison = {
        "run_id": "fixture-run",
        "report_id": "chart-fixture",
        "generated_at": "2026-12-25T00:00:00Z",
        "report": {
            "validity": "complete",
            "evidence_status": "verified",
            "review_status": "pending",
            "subtask_reviews": [],
            "remote_model": "测试模型",
            "created_at": "2026-12-25T00:00:00Z",
        },
        "algorithm": {"name": "beta-binomial-t1"},
        "history_policy": {"review_statuses": ["approved", "pending"]},
        "datasets": [
            {
                "dataset_key": "GPQA-Diamond",
                "config": {"manifest_sha256": "a" * 64, "tool_revision": "tool"},
                "review": {"review_status": "pending", "source": "report"},
                "report_summary": {"accuracy": 75, "validity": "complete"},
                "history_coverage": 0,
                "history": {
                    "approved_reports": 0,
                    "pending_reports": 0,
                    "total_reports": 0,
                    "report_ids": [],
                },
                "summary": {"total": 1, "high": 0, "low": 0, "non_badcase": 1, "missing": 0},
                "cases": [
                    {
                        "sample_id": "s1",
                        "current": {
                            "score": 1,
                            "state": "succeeded",
                            "attempt_no": 1,
                            "error_code": None,
                            "has_evidence": True,
                            "evidence_status": "available",
                            "score_status": "scored",
                            "trace_status": "unsupported",
                        },
                        "history": {"n": 0, "k": 0, "mean": None, "scores": []},
                        "delta": None,
                        "verdict": {
                            "is_badcase": False,
                            "band": "non_badcase",
                            "suspicion": 0,
                            "method": "pass",
                            "confidence": "pass",
                            "p_hat": None,
                            "hard_signals": [],
                            "soft_signals": [],
                            "multiplier": 1,
                            "why_not_badcase": None,
                            "reasons": ["本次通过"],
                        },
                    }
                ],
            }
        ],
    }

    def mock(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(
                json={
                    "data": {
                        "id": "fixture-user",
                        "provider": "local",
                        "login": "fixture",
                        "display_name": "演示用户",
                        "role": "superadmin",
                    }
                }
            )
            return
        if path.endswith("/capabilities"):
            route.fulfill(json={"data": {"evaluation_enabled": True}})
            return
        if request.method == "POST" and path.endswith("/reports/chart-fixture/review"):
            writes.append(request.post_data_json)
            route.fulfill(
                json={
                    "data": {
                        **report,
                        "review_status": "approved",
                        "reviewed_by": "local:fixture",
                        "subtask_reviews": [
                            {
                                "dataset_key": "GPQA-Diamond",
                                "repeat_index": 1,
                                "review_status": "approved",
                                "reviewed_by": "local:fixture",
                                "reviewed_at": "2026-12-25T00:00:00Z",
                                "review_note": None,
                            }
                        ],
                        "subtask": {
                            "dataset_key": "GPQA-Diamond",
                            "repeat_index": 1,
                            "review_status": "approved",
                            "reviewed_by": "local:fixture",
                            "reviewed_at": "2026-12-25T00:00:00Z",
                            "review_note": None,
                        },
                    }
                }
            )
            return
        if path.endswith("/runs/fixture-run/badcase-comparison"):
            route.fulfill(json={"data": comparison})
            return
        if path.endswith("/reports/chart-fixture"):
            route.fulfill(json={"data": report})
            return
        route.fulfill(json={"data": None})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#report/chart-fixture")
    expect(page.get_by_test_id("real-report-detail")).to_be_visible()
    page.get_by_role("tab", name="Badcase 分析").click()
    expect(page.get_by_test_id("badcase-comparison")).to_be_visible()
    page.locator(".badcase-embedded-head summary").click()
    meta = page.locator(".badcase-meta")
    config = page.locator(".badcase-config")
    expect(meta).to_contain_text("待审核（完整报告参与历史对比）")
    expect(config).to_contain_text("待审核（完整报告参与历史对比）")
    page.get_by_role("button", name="确认有效历史", exact=True).click()
    page.wait_for_function("() => true")
    expect(meta).to_contain_text("已审核有效历史")
    expect(config).to_contain_text("已审核有效历史")
    assert writes == [{"decision": "approve"}]


def test_multi_subtask_report_offers_revoke_without_readable_archive(browser_page):
    page, url, _ = browser_page
    targets = [
        {
            "dataset_key": "GPQA-Diamond",
            "repeat_index": 1,
            "repeat_count": 1,
            "review_status": "approved",
            "reviewed_by": "local:operator",
            "reviewed_at": "2026-12-24T00:00:00Z",
            "review_note": None,
            "source": "report",
        },
        {
            "dataset_key": "DeepSWE",
            "repeat_index": 1,
            "repeat_count": 1,
            "review_status": "approved",
            "reviewed_by": "local:operator",
            "reviewed_at": "2026-12-24T00:00:00Z",
            "review_note": None,
            "source": "report",
        },
    ]
    report = base_report(
        evidence_status="unavailable",
        dataset_key="多个数据集",
        review_status="approved",
        dataset_results=None,
        summary={
            "expected_samples": 2,
            "executed_attempts": 2,
            "successful_samples": 2,
            "failed_samples": 0,
            "missing_samples": 0,
            "accuracy": None,
            "subset_scope": "lite",
            "dataset_samples": 2,
            "metric_scope": "selected_manifest",
            "dataset_results": [
                {"dataset_key": "GPQA-Diamond", "summary": {"validity": "complete"}},
                {"dataset_key": "DeepSWE", "summary": {"validity": "complete"}},
            ],
        },
        subtask_review_targets=targets,
    )
    writes = []

    def mock(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(
                json={
                    "data": {
                        "id": "fixture-user",
                        "provider": "local",
                        "login": "fixture",
                        "display_name": "演示用户",
                        "role": "superadmin",
                    }
                }
            )
            return
        if request.method == "POST" and path.endswith("/reports/chart-fixture/review"):
            payload = request.post_data_json
            writes.append(payload)
            subtask = {
                "dataset_key": payload["dataset_key"],
                "repeat_index": payload["repeat_index"],
                "review_status": "revoked",
                "reviewed_by": "local:fixture",
                "reviewed_at": "2026-12-25T00:00:00Z",
                "review_note": None,
            }
            updated_targets = [
                {**item, **subtask}
                if item["dataset_key"] == payload["dataset_key"]
                else item
                for item in targets
            ]
            route.fulfill(
                json={
                    "data": {
                        **report,
                        "review_status": "pending",
                        "subtask_review_targets": updated_targets,
                        "subtask_reviews": [subtask],
                        "subtask": subtask,
                    }
                }
            )
            return
        if path.endswith("/reports/chart-fixture"):
            route.fulfill(json={"data": report})
            return
        route.fulfill(json={"data": None})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#report/chart-fixture")
    expect(page.get_by_test_id("real-report-detail")).to_be_visible()
    page.locator(".subtask-review-menu summary").click()
    panel = page.locator(".subtask-review-panel")
    expect(panel).to_contain_text("GPQA-Diamond")
    expect(panel).to_contain_text("DeepSWE")
    rows = panel.locator(".subtask-review-row")
    rows.nth(0).get_by_role("button", name="撤销有效历史").click()
    page.wait_for_function("() => true")
    assert writes[0] == {
        "decision": "revoke",
        "dataset_key": "GPQA-Diamond",
        "repeat_index": 1,
    }
    expect(rows.nth(0)).to_contain_text("已排除历史")
    expect(rows.nth(0).get_by_role("button", name="恢复参与历史")).to_be_disabled()
    expect(rows.nth(1)).to_contain_text("已审核有效历史")


def test_embedded_subtask_card_review_syncs_report_header(browser_page):
    page, url, _ = browser_page
    targets = [
        {
            "dataset_key": "GPQA-Diamond",
            "repeat_index": 1,
            "repeat_count": 1,
            "review_status": "pending",
            "reviewed_by": None,
            "reviewed_at": None,
            "review_note": None,
            "source": "report",
        },
        {
            "dataset_key": "DeepSWE",
            "repeat_index": 1,
            "repeat_count": 1,
            "review_status": "pending",
            "reviewed_by": None,
            "reviewed_at": None,
            "review_note": None,
            "source": "report",
        },
    ]
    report = base_report(
        dataset_key="多个数据集",
        dataset_results=None,
        summary={
            "expected_samples": 2,
            "executed_attempts": 2,
            "successful_samples": 2,
            "failed_samples": 0,
            "missing_samples": 0,
            "accuracy": None,
            "subset_scope": "lite",
            "dataset_samples": 2,
            "metric_scope": "selected_manifest",
            "scoring_status": "succeeded",
            "dataset_results": [
                {"dataset_key": "GPQA-Diamond", "summary": {"validity": "complete"}},
                {"dataset_key": "DeepSWE", "summary": {"validity": "complete"}},
            ],
        },
        subtask_review_targets=targets,
    )

    def dataset(dataset_key: str):
        return {
            "dataset_key": dataset_key,
            "config": {"manifest_sha256": "a" * 64, "tool_revision": "tool"},
            "review": {"review_status": "pending", "source": "report"},
            "report_summary": {"accuracy": 100, "validity": "complete"},
            "history_coverage": 0,
            "history": {
                "approved_reports": 0,
                "pending_reports": 0,
                "total_reports": 0,
                "report_ids": [],
            },
            "summary": {"total": 1, "high": 0, "low": 0, "non_badcase": 1, "missing": 0},
            "cases": [
                {
                    "sample_id": f"{dataset_key}-1",
                    "current": {
                        "score": 1,
                        "state": "succeeded",
                        "attempt_no": 1,
                        "error_code": None,
                        "has_evidence": True,
                        "evidence_status": "available",
                        "score_status": "scored",
                        "trace_status": "unsupported",
                    },
                    "history": {"n": 0, "k": 0, "mean": None, "scores": []},
                    "delta": None,
                    "verdict": {
                        "is_badcase": False,
                        "band": "non_badcase",
                        "suspicion": 0,
                        "method": "pass",
                        "confidence": "pass",
                        "p_hat": None,
                        "hard_signals": [],
                        "soft_signals": [],
                        "multiplier": 1,
                        "why_not_badcase": None,
                        "reasons": ["本次通过"],
                    },
                }
            ],
        }

    comparison = {
        "run_id": "fixture-run",
        "report_id": "chart-fixture",
        "generated_at": "2026-12-25T00:00:00Z",
        "report": {
            "validity": "complete",
            "evidence_status": "verified",
            "review_status": "pending",
            "subtask_reviews": [],
            "remote_model": "测试模型",
            "created_at": "2026-12-25T00:00:00Z",
        },
        "algorithm": {"name": "beta-binomial-t1"},
        "history_policy": {"review_statuses": ["approved", "pending"]},
        "datasets": [dataset("GPQA-Diamond"), dataset("DeepSWE")],
    }
    writes = []

    def mock(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(
                json={
                    "data": {
                        "id": "fixture-user",
                        "provider": "local",
                        "login": "fixture",
                        "display_name": "演示用户",
                        "role": "superadmin",
                    }
                }
            )
            return
        if path.endswith("/capabilities"):
            route.fulfill(json={"data": {"evaluation_enabled": True}})
            return
        if request.method == "POST" and path.endswith("/reports/chart-fixture/review"):
            payload = request.post_data_json
            writes.append(payload)
            subtask = {
                "dataset_key": payload["dataset_key"],
                "repeat_index": payload["repeat_index"],
                "review_status": "approved",
                "reviewed_by": "local:fixture",
                "reviewed_at": "2026-12-25T00:00:00Z",
                "review_note": None,
            }
            route.fulfill(
                json={
                    "data": {
                        **report,
                        "review_status": "pending",
                        "subtask_reviews": [
                            subtask,
                            {
                                "dataset_key": "DeepSWE",
                                "repeat_index": 1,
                                "review_status": "pending",
                                "reviewed_by": None,
                                "reviewed_at": None,
                                "review_note": None,
                            },
                        ],
                        "subtask": subtask,
                    }
                }
            )
            return
        if path.endswith("/runs/fixture-run/badcase-comparison"):
            route.fulfill(json={"data": comparison})
            return
        if path.endswith("/reports/chart-fixture"):
            route.fulfill(json={"data": report})
            return
        route.fulfill(json={"data": None})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#report/chart-fixture")
    expect(page.get_by_test_id("real-report-detail")).to_be_visible()
    page.locator(".subtask-review-menu summary").click()
    rows = page.locator(".subtask-review-row")
    expect(rows.nth(0)).to_contain_text("GPQA-Diamond")
    expect(rows.nth(0)).to_contain_text("待审核")
    page.get_by_role("tab", name="Badcase 分析").click()
    expect(page.get_by_test_id("badcase-comparison")).to_be_visible()
    card = page.locator(".badcase-subtask-card").filter(has_text="GPQA-Diamond")
    card.get_by_role("button", name="确认有效历史").click()
    page.wait_for_function("() => true")
    assert writes == [
        {"decision": "approve", "dataset_key": "GPQA-Diamond", "repeat_index": 1}
    ]
    expect(rows.nth(0)).to_contain_text("已审核有效历史")
    expect(rows.nth(0)).not_to_contain_text("待审核")
    expect(rows.nth(0).get_by_role("button", name="撤销有效历史")).to_be_visible()
    expect(rows.nth(0).get_by_role("button", name="排除历史对比")).to_have_count(0)
    expect(rows.nth(1)).to_contain_text("待审核")
