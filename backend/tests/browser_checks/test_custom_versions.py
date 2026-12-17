"""Exercise version selection, mixed one-click configuration, and service changes."""

from urllib.parse import urlparse

import pytest
from playwright.sync_api import expect


def test_custom_version_survives_standard_batch_and_service_switch(browser_page):
    page, url, _ = browser_page
    configured = []
    resolved = []
    submitted = []
    name = "五题验证"

    def api(route):
        path = urlparse(route.request.url).path.split("/v1")[-1]
        data = []
        if path == "/auth/me":
            data = {
                "id": "fixture",
                "login": "fixture",
                "role": "regular",
                "display_name": "Fixture",
                "provider": "local",
            }
        elif path == "/system/capabilities":
            data = {"workspace_mode": "single", "foundation": True}
        elif path == "/target-bindings":
            data = [
                {
                    "id": service,
                    "service_name": service,
                    "remote_model": "m",
                    "model_key": "m",
                    "model_id": "m" if service != "Other" else "other",
                    "base_url": "https://fixture.invalid",
                }
                for service in ["A", "B", "Other"]
            ]
        elif path == "/ssh-resources":
            data = [{"id": "node", "binding_key": "fixture", "host": "fixture.invalid", "port": 22}]
        elif path == "/planning/active-probe":
            data = None
        elif path == "/test-configs" and "model_asset_id" in route.request.url:
            data = [
                {
                    "id": "v1",
                    "display_name": name,
                    "version_label": "第一版",
                    "model_asset_id": "m",
                    "items": {"GPQA": {}},
                }
            ]
        elif path == "/planning/options":
            data = {
                "compilations": [
                    {
                        "id": "standard", "display_name": "标准配置",
                        "dataset": "MMMU-Pro",
                        "target_id": "A",
                        "config": {"subcommand": "llm_accuracy", "params": {}},
                        "sha256": "a" * 64,
                        "input_ready": True,
                    }
                ],
                "manifests": [
                    {"id": "full", "dataset": "MMMU-Pro", "scope": "full", "sample_count": 10}
                ],
                "curves": [],
            }
        elif path == "/planning/resolve-custom-config":
            body = route.request.post_data_json
            resolved.append(body)
            blocked = body["target_id"] == "B"
            data = [
                {
                    "version_id": "v1",
                    "dataset": "GPQA",
                    "display_name": name,
                    "scope": "lite",
                    "compilation_id": None if blocked else "custom",
                    "manifest_id": "five",
                    "manifest_name": "固定五题",
                    "sample_count": 5,
                    "parameters": {
                        "output": 2048,
                        "concurrency": 2,
                        "temperature": 0.5,
                        "top_p": 0.9,
                    },
                    "blocking_reasons": ["无适用执行资源"] if blocked else [],
                }
            ]
        elif path == "/planning/batch-configure":
            configured.append(route.request.post_data_json)
            data = [
                {"dataset": "MMMU-Pro", "compilation_id": "standard", "display_name": "标准配置"}
            ]
        elif path == "/planning/resources/preflight" or path.startswith("/planning/preflights/"):
            data = {
                "id": "check",
                "state": "completed",
                "result": {
                    "execution_ready": True,
                    "dataset_checks": [
                        {"task_id": d.replace("-", "_"), "dataset": d, "blocking_reasons": []}
                        for d in ["GPQA", "MMMU-Pro"]
                    ],
                },
            }
        elif path == "/evaluation-tasks" and route.request.method == "POST":
            submitted.append(route.request.post_data_json)
            data = {"run_id": "fixture-run", "state": "accepted"}
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", api)
    page.goto(url + "/#console")

    def service(name):
        page.get_by_label("规划模型服务", exact=True).click()
        page.get_by_text(name, exact=True).last.click()

    service("A")
    page.get_by_role("button", name="载入自定义版本").click()
    page.get_by_label("配置版本", exact=True).select_option("v1")
    page.get_by_role("button", name="载入版本", exact=True).click()
    expect(page.get_by_text("Lite · 固定五题 · 5 个样本")).to_be_visible()
    page.get_by_label("GPQA 测评次数").fill("3")
    page.get_by_label("启用 MMMU-Pro", exact=True).check()
    page.get_by_role("button", name="重新生成全部").click()
    expect(page.get_by_text("已配置 2 / 2")).to_be_visible()
    assert configured[-1]["datasets"] == ["MMMU-Pro"]
    summary = page.get_by_role("complementary", name="任务摘要")
    custom = summary.locator("section").filter(
        has=page.get_by_role("heading", name=name, exact=True)
    )
    standard = summary.locator("section").filter(
        has=page.get_by_role("heading", name="标准配置", exact=True)
    )
    expect(custom.get_by_role("listitem")).to_contain_text("GPQA")
    expect(custom).to_contain_text("版本 第一版")
    expect(custom).to_contain_text("Lite · 5 个样本")
    expect(standard.get_by_role("listitem")).to_contain_text("MMMU-Pro")
    expect(standard).to_contain_text("全量 · 10 个样本")
    expect(summary).to_contain_text("2 个数据集 · 4 个作业 · 25 个样本")
    service("B")
    expect(page.get_by_text("无适用执行资源")).to_be_visible()
    expect(summary.get_by_text("模型服务", exact=True).locator("..")).to_contain_text(
        "B"
    )
    expect(custom).to_contain_text("执行配置待补全")
    assert resolved[-1]["target_id"] == "B" and resolved[-1]["config_version_id"] == "v1"
    expect(page.get_by_role("button", name="提交测评", exact=True)).to_be_disabled()
    service("A")
    expect(page.get_by_text("Lite · 固定五题 · 5 个样本")).to_be_visible()
    page.get_by_role("button", name="环境检查", exact=True).click()
    submit = page.get_by_role("button", name="提交测评", exact=True)
    expect(submit).to_be_enabled()
    with page.expect_request(
        lambda request: request.url.endswith("/evaluation-tasks") and request.method == "POST"
    ):
        submit.click()
    page.wait_for_url("**/#run/fixture-run")
    assert submitted[-1]["tasks"][0]["repeat_count"] == 3
    assert [
        (r["dataset"], r["compilation_id"], r["manifest_id"]) for r in submitted[-1]["tasks"]
    ] == [("GPQA", "custom", "five"), ("MMMU-Pro", "standard", "full")]


@pytest.mark.parametrize("theme", ["紫色", "金黄色"])
def test_unbound_history_remains_accessible_after_a_bound_successor(browser_page, theme):
    saved = []
    page, url, _ = browser_page
    config = {
        "config_key": "custom-history", "display_name": "存量配置", "kind": "custom",
        "latest_version": 2,
        "items": {"GPQA": {"scope": "Lite", "output": 256, "concurrency": 2}},
    }

    def api(route):
        path = urlparse(route.request.url).path.split("/v1")[-1]
        data = []
        if path == "/auth/me":
            data = {"id": "test", "login": "test", "display_name": "Test", "role": "regular", "provider": "local"}
        elif path == "/system/capabilities":
            data = {"workspace_mode": "single", "foundation": True}
        elif path == "/target-bindings":
            data = [{"id": "a", "service_name": "服务 A", "model_key": "m", "model_id": "m", "remote_model": "m",
                     "base_url": "https://fixture.invalid"}]
        elif path == "/ssh-resources":
            data = [{"id": "node", "binding_key": "fixture", "host": "fixture.invalid", "port": 22}]
        elif path == "/models":
            data = [{"id": "m", "model_id": "model", "name": "测试模型"}]
        elif path == "/test-configs/standard-options":
            data = [{"id": "std", "source_model": "m", "benchmark": "GPQA_Diamond", "revision": "a" * 40}]
        elif path == "/profiles":
            data = [{"id": "rule", "profile_key": "test", "version": "1", "dataset_name": "GPQA",
                     "lite_manifest_id": "lite"}]
        elif path == "/dataset-manifests":
            data = [{"id": "lite", "manifest_key": "test", "sample_count": 5, "scope": "Lite",
                     "dataset_version_id": "fixture"}]
        elif path == "/test-configs" and route.request.method == "POST":
            saved.append(route.request.post_data_json)
            data = {"id": "bound", "version": 3, "created_by_name": "Test"}
        elif path == "/test-configs":
            data = [{**config, "id": "new", "version_label": "新版", "model_asset_id": "m"}]
            if "model_asset_id" not in route.request.url:
                data.append({**config, "id": "old", "version_label": "旧版", "model_asset_id": None})
        elif path == "/planning/options":
            data = {"compilations": [], "manifests": [], "curves": []}
        elif path == "/planning/active-probe":
            data = None
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", api)
    page.goto(url + "/#console")
    page.get_by_role("button", name="外观设置", exact=True).click()
    page.get_by_role("dialog", name="外观设置").get_by_role("button", name=theme).press("Enter")
    page.keyboard.press("Escape")
    page.get_by_label("规划模型服务", exact=True).click()
    page.get_by_text("服务 A", exact=True).last.click()
    page.get_by_role("button", name="载入自定义版本").click()
    page.get_by_role("link", name="查看并补全未绑定模型的历史版本").click()
    expect(page.get_by_label("仅看未绑定模型的历史版本")).to_be_checked()
    expect(page.get_by_label("存量配置版本")).to_have_value("旧版")
    expect(page.get_by_role("button", name="发起测评")).to_be_disabled()
    page.get_by_role("button", name="补全执行绑定").click()
    expect(page.get_by_label("配置所属模型", exact=True)).to_have_value("")
    expect(page.get_by_text("当前版本：旧版")).to_be_visible()
    page.get_by_label("配置所属模型", exact=True).select_option("m")
    page.get_by_label("GPQA 标准输入", exact=True).select_option("std")
    page.get_by_label("GPQA 执行规则与样本清单", exact=True).select_option("rule")
    page.get_by_placeholder("例如：多模态验证-第三版").fill("已补全")
    page.get_by_role("button", name="保存配置", exact=True).click()
    expect(page.get_by_label("存量配置版本")).to_have_value("已补全")
    expect(page.get_by_label("存量配置版本").locator("option")).to_have_count(3)
    assert saved[0]["expected_version"] == 2
    assert saved[0]["items"] == config["items"]
    assert saved[0]["standard_inputs"] == {"GPQA": "std"}
    assert saved[0]["profile_bindings"] == {"GPQA": "rule"}
