"""Badcase 多子任务可视化对比的浏览器回归。"""

import json
from pathlib import Path

from playwright.sync_api import expect


def test_badcase_multi_subtask_visual_comparison(browser_page):
    page, url, artifacts = browser_page
    comparison = {
        "run_id": "fixture-run",
        "report_id": "chart-fixture",
        "generated_at": "2026-12-25T00:00:00Z",
        "report": {
            "validity": "complete",
            "evidence_status": "verified",
            "review_status": "pending",
            "remote_model": "测试模型",
            "created_at": "2026-12-25T00:00:00Z",
        },
        "algorithm": {
            "name": "beta-binomial-t1",
            "alpha": 1,
            "beta": 1,
            "min_history": 3,
            "p_threshold": 0.5,
        },
        "history_policy": {
            "review_statuses": ["approved", "pending"],
            "excluded_review_statuses": ["revoked"],
        },
        "datasets": [
            {
                "dataset_key": "GPQA-Diamond",
                "config": {
                    "manifest_sha256": "a" * 64,
                    "tool_revision": "tool",
                    "output": 2048,
                    "concurrency": 1,
                    "scope": "lite",
                },
                "report_summary": {
                    "accuracy": 50,
                    "validity": "complete",
                    "expected_samples": 2,
                    "successful_samples": 1,
                    "failed_samples": 1,
                    "missing_samples": 0,
                },
                "history_coverage": 0.5,
                "history": {
                    "approved_reports": 0,
                    "pending_reports": 1,
                    "total_reports": 1,
                    "report_ids": ["old-gpqa"],
                },
                "summary": {"total": 2, "high": 1, "low": 0, "non_badcase": 1, "missing": 0},
                "cases": [
                    {
                        "sample_id": "gpqa-1",
                        "current": {
                            "score": 0,
                            "state": "failed",
                            "attempt_no": 1,
                            "error_code": "ERR",
                            "has_evidence": True,
                            "evidence_status": "available",
                            "score_status": "scored",
                            "trace_status": "unsupported",
                        },
                        "history": {
                            "n": 1,
                            "k": 1,
                            "mean": 1,
                            "scores": [
                                {
                                    "report_id": "old-gpqa",
                                    "run_id": "run-old-gpqa",
                                    "review_status": "pending",
                                    "created_at": "2026-12-24T00:00:00Z",
                                    "score": 1,
                                }
                            ],
                        },
                        "delta": -1,
                        "verdict": {
                            "is_badcase": True,
                            "band": "high",
                            "suspicion": 1,
                            "method": "hard",
                            "confidence": "hard",
                            "p_hat": 0,
                            "hard_signals": ["execution-failed"],
                            "soft_signals": [],
                            "multiplier": 1,
                            "why_not_badcase": None,
                            "reasons": ["执行异常"],
                        },
                    },
                    {
                        "sample_id": "gpqa-2",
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
                    },
                ],
            },
            {
                "dataset_key": "MMMU-Pro",
                "repeat_index": 2,
                "repeat_count": 2,
                "config": {
                    "manifest_sha256": "b" * 64,
                    "tool_revision": "tool",
                    "output": 2048,
                    "concurrency": 1,
                    "scope": "lite",
                },
                "report_summary": {
                    "accuracy": 0,
                    "validity": "partial",
                    "expected_samples": 1,
                    "successful_samples": 0,
                    "failed_samples": 1,
                    "missing_samples": 0,
                },
                "history_coverage": 1,
                "history": {
                    "approved_reports": 1,
                    "pending_reports": 0,
                    "total_reports": 1,
                    "report_ids": ["old-mmmu"],
                },
                "summary": {"total": 1, "high": 0, "low": 1, "non_badcase": 0, "missing": 0},
                "cases": [
                    {
                        "sample_id": "mmmu-1",
                        "current": {
                            "score": 0,
                            "state": "succeeded",
                            "attempt_no": 1,
                            "error_code": None,
                            "has_evidence": True,
                            "evidence_status": "available",
                            "score_status": "scored",
                            "trace_status": "unsupported",
                        },
                        "history": {
                            "n": 1,
                            "k": 1,
                            "mean": 1,
                            "scores": [
                                {
                                    "report_id": "old-mmmu",
                                    "run_id": "run-old-mmmu",
                                    "review_status": "approved",
                                    "created_at": "2026-12-24T00:00:00Z",
                                    "score": 1,
                                }
                            ],
                        },
                        "delta": -1,
                        "verdict": {
                            "is_badcase": True,
                            "band": "low",
                            "suspicion": 0.5,
                            "method": "T1",
                            "confidence": "T1/low-n",
                            "p_hat": 0.6667,
                            "hard_signals": [],
                            "soft_signals": [],
                            "multiplier": 1,
                            "why_not_badcase": None,
                            "reasons": ["同配置历史通过率 66.7%，本次未通过"],
                        },
                    }
                ],
            },
        ],
    }
    detail = {
        "sample_id": "gpqa-1",
        "dataset_key": "GPQA-Diamond",
        "repeat_index": 1,
        "current": {
            "score": 0,
            "state": "failed",
            "missing": False,
            "evidence_status": "available",
            "available": True,
            "prompt": "question",
            "response": "bad answer",
        },
        "history": [
            {
                "report_id": "old-gpqa",
                "run_id": "run-old-gpqa",
                "review_status": "pending",
                "created_at": "2026-12-24T00:00:00Z",
                "score": 1,
                "available": True,
                "prompt": "question",
                "response": "correct answer",
            }
        ],
    }
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf-8")
        + f"""
        (() => {{
          const comparison = {json.dumps(comparison)};
          const detail = {json.dumps(detail)};
          const original = window.fetch;
          window.comparisonUrl = "";
          window.reviewPayload = null;
          window.fetch = async (input, init) => {{
            const target = String(input);
            if (target.includes("/review") && init && init.method === "POST") {{
              window.reviewPayload = JSON.parse(init.body);
              const payload = window.reviewPayload;
              return new Response(JSON.stringify({{data: {{
                review_status: "pending",
                subtask: {{
                  dataset_key: payload.dataset_key,
                  repeat_index: payload.repeat_index,
                  review_status: payload.decision === "approve" ? "approved" : "revoked",
                  reviewed_by: "local:operator",
                  reviewed_at: "2026-12-25T00:00:00Z",
                  review_note: null,
                }},
              }}}}), {{
                headers: {{"Content-Type": "application/json"}},
              }});
            }}
            if (target.includes("/badcase-comparison")) {{
              window.comparisonUrl = target;
              return new Response(JSON.stringify({{data: comparison}}), {{
                headers: {{"Content-Type": "application/json"}},
              }});
            }}
            if (target.includes("/badcase-case")) {{
              return new Response(JSON.stringify({{data: detail}}), {{
                headers: {{"Content-Type": "application/json"}},
              }});
            }}
            return original(input, init);
          }};
        }})();
        """
    )
    page.goto(url + "/#report/chart-fixture")
    page.get_by_role("tab", name="Badcase 分析").click()
    page.wait_for_function("window.comparisonUrl.length > 0")
    overview = page.get_by_test_id("badcase-subtasks")
    expect(overview).to_be_visible()
    expect(overview).to_contain_text("GPQA-Diamond")
    expect(overview).to_contain_text("MMMU-Pro · 第 2 次")
    expect(page.get_by_test_id("badcase-subtask-GPQA-Diamond")).to_contain_text("50.00%")
    expect(page.get_by_test_id("badcase-subtask-MMMU-Pro · 第 2 次")).to_contain_text("0.00%")
    expect(overview).to_contain_text("待审核 1")
    page.screenshot(path=artifacts / "badcase-multi-subtask.png", full_page=True)

    page.get_by_test_id("badcase-subtask-MMMU-Pro · 第 2 次").click()
    expect(page.locator(".badcase-toolbar select").first).to_have_value(
        "MMMU-Pro · 第 2 次"
    )
    expect(page.locator(".badcase-table tbody tr")).to_have_count(1)
    expect(page.locator(".badcase-table tbody")).to_contain_text("mmmu-1")

    page.get_by_test_id("badcase-subtask-GPQA-Diamond").click()
    page.locator(".badcase-table tbody").get_by_text("gpqa-1", exact=True).click()
    expect(page.locator(".badcase-answer-diff")).to_contain_text("correct answer")
    expect(page.locator(".badcase-row-detail")).to_contain_text("待审核历史")

    gpqa_card = page.get_by_test_id("badcase-subtask-GPQA-Diamond").locator("..")
    gpqa_card.get_by_role("button", name="确认有效历史").click()
    page.wait_for_function("window.reviewPayload !== null")
    payload = page.evaluate("window.reviewPayload")
    assert payload == {
        "decision": "approve",
        "dataset_key": "GPQA-Diamond",
        "repeat_index": 1,
    }
    expect(gpqa_card).to_contain_text("已审核有效历史")
