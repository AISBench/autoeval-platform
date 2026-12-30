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
        elif path == "/test-configs":
            data = [
                {
                    "id": "v1",
                    "version": 1,
                    "config_key": "gpqa",
                    "kind": "custom",
                    "standard_inputs": {"GPQA": "input"},
                    "profile_bindings": {"GPQA": "rule"},
                    "manifests": {"GPQA": {"name": "固定五题", "sample_count": 5, "scope": "lite"}},
                    "display_name": name,
                    "version_label": "第一版",
                    "model_asset_id": "m",
                    "items": {
                        "GPQA": {"output": 2048, "concurrency": 2, "temperature": 0.5, "top_p": 0.9}
                    },
                }
            ]
            data.insert(
                0,
                {
                    **data[0],
                    "id": "v2",
                    "version": 2,
                    "version_label": "第二版",
                    "items": {
                        "GPQA": {
                            "output": 4096,
                            "concurrency": 5,
                            "temperature": 0.6,
                            "top_p": 0.95,
                        }
                    },
                },
            )
        elif path == "/planning/options":
            data = {
                "compilations": [
                    {
                        "id": "standard",
                        "display_name": "标准配置",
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
    page.get_by_role("button", name="选择配置", exact=True).click()
    drawer = page.get_by_role("dialog", name="选择配置")
    drawer.get_by_role("tab", name="执行快照").click()
    expect(drawer.get_by_text("标准配置", exact=True)).to_be_visible()
    drawer.get_by_role("tab", name="自定义配置").click()
    drawer.get_by_role("radio", name=name).check()
    expect(drawer).to_contain_text("4096 tokens")
    drawer.get_by_label(name + "版本").select_option("v1")
    expect(drawer).to_contain_text("2048 tokens")
    expect(drawer).to_contain_text("5 个样本")
    drawer.get_by_role("searchbox").fill("第一版")
    expect(drawer.get_by_label(name + "版本")).to_have_value("v1")
    edit = drawer.get_by_role("link", name="编辑配置")
    expect(edit).to_have_attribute("href", "#config/edit/v1")
    edit.press("Enter")
    editor = page.get_by_role("dialog", name="配置编辑")
    expect(editor).to_contain_text("当前版本：第一版")
    expect(editor.locator(".config-save-fields select")).to_have_value("gpqa")
    output = editor.locator(".adapter-fields label").filter(has_text="输出长度上限").locator("input")
    expect(output).to_have_value("2048")
    output.fill("1234")
    editor.get_by_role("button", name="取消", exact=True).click()
    expect(drawer.get_by_role("searchbox")).to_have_value("第一版")
    expect(drawer).to_contain_text("2048 tokens")
    assert not resolved and not submitted
    drawer.get_by_role("searchbox").fill("")
    page.screenshot(path=browser_page[2] / "custom-picker.png")
    drawer.get_by_role("button", name="载入所选配置").click()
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
    page.get_by_role("button", name="选择配置", exact=True).click()
    edit.click()
    expect(editor).to_contain_text("当前版本：第二版")
    page.go_back()
    expect(drawer).to_contain_text("4096 tokens")
    drawer.get_by_role("button", name="取消", exact=True).click()
    expect(page.get_by_label("GPQA 测评次数")).to_have_value("3")
    expect(custom).to_contain_text("版本 第一版")
    expect(standard).to_contain_text("全量 · 10 个样本")
    service("B")
    expect(page.get_by_text("无适用执行资源")).to_be_visible()
    expect(summary.get_by_text("模型服务", exact=True).locator("..")).to_contain_text("B")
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
        "config_key": "custom-history",
        "display_name": "存量配置",
        "kind": "custom",
        "latest_version": 2,
        "items": {"GPQA": {"scope": "Lite", "output": 256, "concurrency": 2}},
    }

    def api(route):
        path = urlparse(route.request.url).path.split("/v1")[-1]
        data = []
        if path == "/auth/me":
            data = {
                "id": "test",
                "login": "test",
                "display_name": "Test",
                "role": "regular",
                "provider": "local",
            }
        elif path == "/system/capabilities":
            data = {"workspace_mode": "single", "foundation": True}
        elif path == "/target-bindings":
            data = [
                {
                    "id": "a",
                    "service_name": "服务 A",
                    "model_key": "m",
                    "model_id": "m",
                    "remote_model": "m",
                    "base_url": "https://fixture.invalid",
                }
            ]
        elif path == "/ssh-resources":
            data = [{"id": "node", "binding_key": "fixture", "host": "fixture.invalid", "port": 22}]
        elif path == "/models":
            data = [{"id": "m", "model_id": "model", "name": "测试模型"}]
        elif path == "/test-configs/standard-options":
            data = [
                {
                    "id": "std",
                    "source_model": "m",
                    "benchmark": "GPQA_Diamond",
                    "revision": "a" * 40,
                }
            ]
        elif path == "/profiles":
            data = [
                {
                    "id": "rule",
                    "profile_key": "test",
                    "version": "1",
                    "dataset_name": "GPQA",
                    "lite_manifest_id": "lite",
                }
            ]
        elif path == "/dataset-manifests":
            data = [
                {
                    "id": "lite",
                    "manifest_key": "test",
                    "sample_count": 5,
                    "scope": "Lite",
                    "dataset_version_id": "fixture",
                }
            ]
        elif path == "/test-configs" and route.request.method == "POST":
            saved.append(route.request.post_data_json)
            data = {"id": "bound", "version": 3, "created_by_name": "Test"}
        elif path == "/test-configs":
            data = [{**config, "id": "new", "version_label": "新版", "model_asset_id": "m"}]
            if "model_asset_id" not in route.request.url:
                data.append(
                    {**config, "id": "old", "version_label": "旧版", "model_asset_id": None}
                )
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
    page.get_by_role("button", name="选择配置", exact=True).click()
    expect(page.get_by_role("radio", name="存量配置")).to_be_disabled()
    page.get_by_role("link", name="编辑配置", exact=True).click()
    editor = page.get_by_role("dialog", name="配置编辑")
    expect(editor).to_contain_text("当前版本：新版")
    editor.get_by_role("button", name="关闭", exact=True).click()
    expect(page.get_by_role("button", name="载入所选配置")).to_be_disabled()
    page.get_by_role("link", name="查看并补全历史配置").click()
    expect(page.get_by_label("仅看未绑定模型的历史版本")).to_be_checked()
    expect(page.get_by_label("存量配置版本")).to_have_value("旧版")
    expect(page.get_by_role("button", name="发起测评")).to_have_count(0)
    page.get_by_role("button", name="补全配置").click()
    expect(page.get_by_label("配置所属模型", exact=True)).to_have_value("")
    expect(page.get_by_text("当前版本：旧版")).to_be_visible()
    page.get_by_label("配置所属模型", exact=True).select_option("m")
    page.get_by_label("GPQA 标准输入", exact=True).select_option("std")
    page.get_by_label("GPQA 执行规则与样本清单", exact=True).select_option("rule")
    version = page.get_by_placeholder("留空自动使用 v3")
    version.fill("旧版")
    page.get_by_role("button", name="保存配置", exact=True).click()
    expect(page.get_by_text("该版本名称已存在，请换一个名称或留空自动命名")).to_be_visible()
    assert not saved
    version.fill("已补全" if theme == "紫色" else "   ")
    page.get_by_role("button", name="保存配置", exact=True).click()
    expected = "已补全" if theme == "紫色" else "v3"
    expect(page.get_by_label("存量配置版本")).to_have_value(expected)
    assert saved[0]["version_label"] == expected
    expect(page.get_by_label("存量配置版本").locator("option")).to_have_count(3)
    assert saved[0]["expected_version"] == 2
    assert saved[0]["items"] == config["items"]
    assert saved[0]["standard_inputs"] == {"GPQA": "std"}
    assert saved[0]["profile_bindings"] == {"GPQA": "rule"}

    page.goto(url + "/#config/edit/missing")
    expect(page.get_by_text("找不到指定的自定义配置版本，请重新选择。")).to_be_visible()
    expect(page.get_by_role("dialog", name="配置编辑")).to_have_count(0)
    page.goto(url + "/#config/edit/new")
    expect(page.get_by_role("dialog", name="配置编辑")).to_contain_text("当前版本：新版")


@pytest.mark.parametrize("theme", ["紫色", "金黄色"])
@pytest.mark.parametrize("pier", [False, True], ids=["harbor", "pier"])
def test_deepswe_version_with_local_api(browser_page, core_postgres_url, monkeypatch, theme, pier):
    """Real in-process configuration API and disposable PostgreSQL. No executor."""
    import json
    from functools import partial
    from pathlib import Path
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from autoeval.entrypoints.api import create_app
    from autoeval.infrastructure.config import Settings

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from test_custom_config_versions import seed

    page, url, artifacts = browser_page
    page.set_default_timeout(5000)
    app = create_app(
        Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    )
    previews = []
    saved = []
    resolved = []
    node = uuid4()
    create_first = pier and theme == "金黄色"
    service_ready = not create_first
    if pier:
        monkeypatch.setattr(
            "autoeval.resources.runtime_selection.preflight_selection", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            "autoeval.planning.standard_selection.registered_resources",
            AsyncMock(return_value={node}),
        )
        monkeypatch.setattr(
            "autoeval.resources.deployment_templates.deployment_environment",
            AsyncMock(return_value={str(node): {"mounts": ["/data/pier/tasks"]}}),
        )
        monkeypatch.setattr(
            "autoeval.planning.planning_transport.select_execution_template",
            lambda settings, candidates, supported, task: (
                str(node),
                {"image_id": "pier-fixture", "readonly_mounts": ["/data/pier/tasks"]},
            ),
        )
    with TestClient(app) as client:
        model, source, targets, rules = client.portal.call(
            partial(
                seed, app.state.sessions, dataset="DeepSWE", built_in=True, pier=pier, scoped=pier
            )
        )

        def api(route):
            nonlocal service_ready
            if client.portal is None:
                route.abort()
                return
            request = route.request
            parsed = urlparse(request.url)
            path = parsed.path.split("/v1")[-1]
            if path in {
                "/planning/resources/preview",
                "/test-configs",
                "/test-configs/standard-options",
                "/profiles",
                "/dataset-manifests",
                "/planning/resolve-custom-config",
            }:
                response = client.request(
                    request.method,
                    parsed.path + "?" + parsed.query,
                    content=request.post_data,
                    headers={"Content-Type": "application/json"},
                )
                if request.method == "POST":
                    if path == "/test-configs":
                        saved.append(response)
                    elif path == "/planning/resources/preview":
                        previews.append(response)
                    elif path == "/planning/resolve-custom-config":
                        resolved.append(response)
                route.fulfill(status=response.status_code, json=response.json())
                return
            data = []
            if path == "/auth/me":
                data = {
                    "id": "test",
                    "login": "test",
                    "display_name": "Test",
                    "role": "regular",
                    "provider": "local",
                }
            elif path == "/system/capabilities":
                data = {"workspace_mode": "single", "foundation": True}
            elif path == "/ssh-resources" and pier:
                data = [
                    {
                        "id": str(node),
                        "binding_key": "测试节点",
                        "host": "fixture.invalid",
                        "port": 22,
                        "shared_image": True,
                    }
                ]
            elif path == "/models":
                data = [{"id": model, "name": "测试模型", "model_id": "deepseek-flash"}]
            elif path == f"/models/{model}/versions":
                data = [{"id": "version", "version": "v1"}]
            elif path == "/target-bindings" and request.method == "POST":
                assert request.post_data_json["model_version_id"] == "version"
                service_ready = True
                data = {"id": targets[0]}
            elif path == "/target-bindings" and service_ready:
                data = [
                    {
                        "id": targets[0],
                        "service_name": "测试服务",
                        "model_id": model,
                        "model_key": "deepseek-flash",
                        "remote_model": "deepseek-flash",
                        "base_url": "https://fixture.invalid",
                    }
                ]
            elif path == "/planning/options":
                data = {"compilations": [], "manifests": [], "curves": []}
            elif path == "/planning/active-probe":
                data = None
            route.fulfill(json={"data": data, "next_offset": None})

        page.route("**/api/autoeval/v1/**", api)
        page.goto(url + "/#config/legacy")
        page.get_by_role("button", name="外观设置", exact=True).click()
        page.get_by_role("dialog", name="外观设置").get_by_role("button", name=theme).press("Enter")
        page.keyboard.press("Escape")
        version = json.loads((Path(__file__).parents[3] / "frontend/package.json").read_text())[
            "version"
        ]
        expect(page.get_by_text("v" + version, exact=True)).to_be_visible()
        page.get_by_role("button", name="新建配置").click()
        page.get_by_label("选择 GPQA", exact=True).click()
        page.get_by_role("button", name="添加数据集").click()
        page.get_by_label("选择 DeepSWE", exact=True).check()
        page.get_by_role("button", name="确认添加").click()
        page.get_by_role("button", name="DeepSWE", exact=True).click()
        page.get_by_label("配置所属模型", exact=True).select_option(model)
        page.get_by_label("DeepSWE 标准输入", exact=True).select_option(source)
        page.get_by_label("DeepSWE 执行规则与样本清单", exact=True).select_option(rules[0][0])
        panel = page.locator(".custom-parameter-panel")
        temperature = (
            panel.locator(".adapter-fields label").filter(has_text="temperature").locator("input")
        )
        name = ("Pier 回归 " if pier else "DeepSWE 回归 ") + theme + "-" + node.hex[:6]
        page.get_by_placeholder("例如：多模态验证-第三版").fill(name)
        save = page.get_by_role("button", name="保存配置", exact=True)
        if pier:
            expect(temperature).to_have_count(0)
            expect(panel).to_contain_text("Pier 使用标准输入")
            panel.locator(".adapter-fields label").filter(has_text="concurrency").locator(
                "input"
            ).fill("3")
            panel.screenshot(path=artifacts / f"pier-config-{theme}.png")
        else:
            expect(temperature).to_have_value("1")
            expect(
                panel.locator(".adapter-fields label").filter(has_text="top_p").locator("input")
            ).to_have_value("1")
            temperature.fill("0.6")
            with page.expect_response("**/test-configs"):
                save.click()
            assert saved[-1].status_code == 422 and "model_kwargs.temperature" in saved[-1].text
            expect(
                page.get_by_role("alert").filter(has_text="model_kwargs.temperature")
            ).to_be_in_viewport()
            page.screenshot(path=artifacts / f"conflict-{theme}.png")
            panel.get_by_role("button", name="应用固定参数").click()
            expect(temperature).to_have_value("1")
            panel.screenshot(path=artifacts / f"defaults-{theme}.png")
        with page.expect_response("**/test-configs"):
            save.click()
        assert saved[-1].status_code == 201, saved[-1].text
        page.get_by_placeholder("搜索配置名称或来源").fill(name)
        row = page.get_by_role("row").filter(has_text=name)
        count = saved[-1].json()["data"]["manifests"]["DeepSWE"]["sample_count"]
        expect(row).to_contain_text(f"{count} 个样本")
        if create_first:
            row.get_by_role("button", name="发起测评").click()
            expect(page.get_by_text("此配置所属模型暂无可用服务", exact=False)).to_be_visible()
            page.screenshot(path=artifacts / "no-service.png")
            page.get_by_label("规划模型服务", exact=True).click()
            page.get_by_role("button", name="新增模型服务", exact=True).click()
            drawer = page.get_by_role("dialog", name="新增模型服务")
            drawer.locator("summary").nth(0).click()
            drawer.get_by_label("服务绑定模型", exact=True).select_option(model)
            drawer.locator("summary").nth(1).click()
            drawer.get_by_label("服务绑定模型版本", exact=True).select_option("version")
            drawer.get_by_label("本地服务 Base URL").fill("https://fixture.invalid/v1")
            drawer.get_by_label("部署的模型名").fill("deepseek-flash")
            drawer.get_by_role("button", name="保存服务绑定").click()
            expect(drawer.get_by_text("服务绑定已保存，尚未检测。")).to_be_visible()
            drawer.screenshot(path=artifacts / "new-service.png")
            with page.expect_response("**/planning/resolve-custom-config"):
                drawer.get_by_role("button", name="使用此服务").click()
        else:
            with page.expect_response("**/planning/resolve-custom-config"):
                row.get_by_role("button", name="发起测评").click()
        assert resolved[-1].status_code == 200, resolved[-1].text
        result = resolved[-1].json()["data"][0]
        assert result["compilation_id"] and not result["blocking_reasons"]
        assert result["version_id"] == saved[-1].json()["data"]["id"]
        expect(page.get_by_text("全量 · full · 7 个样本")).to_be_visible()
        if pier:
            expect(page.get_by_text("Pier · 使用标准输入的模型设置")).to_be_visible()
            expect(page.get_by_text("/data/pier/tasks", exact=False).first).to_be_visible(
                timeout=15000
            )
            assert previews[-1].json()["data"][0]["execution_mode"] == result["subcommand"]
            expect(page.get_by_text("DeepSWE 3", exact=True)).to_be_visible()
            print(
                "Pier preview",
                theme,
                result["version_id"],
                resolved[-1].json()["data"][0]["compilation_id"],
            )
            page.screenshot(path=artifacts / f"pier-console-{theme}.png")
        else:
            page.screenshot(path=artifacts / f"console-{theme}.png", full_page=True)


def test_selected_datasets_share_model_and_keep_compatible_rules(browser_page, core_postgres_url):
    from uuid import UUID

    from fastapi.testclient import TestClient
    from test_custom_config_versions import seed, seed_dataset

    from autoeval.catalog.models import Asset
    from autoeval.entrypoints.api import create_app
    from autoeval.infrastructure.config import Settings

    page, url, artifacts = browser_page
    app = create_app(Settings(environment="test", auth_mode="local", database_url=core_postgres_url))

    async def seed_pair():
        sessions = app.state.sessions
        model, gpqa, _, gpqa_rules = await seed(sessions)
        async with sessions.begin() as db:
            name = (await db.get(Asset, UUID(model))).name
            alias = Asset(kind="model", asset_key=f"provider/{name}", name=name)
            db.add(alias)
            await db.flush()
            alias_id = str(alias.id)
        deep, deep_rules = await seed_dataset(
            sessions, name, "DeepSWE", None, None, built_in=True, parent_model=model
        )
        return model, alias_id, gpqa, gpqa_rules[0][0], deep, deep_rules[0][0]

    with TestClient(app) as client:
        model, alias, gpqa, gpqa_rule, deep, deep_rule = client.portal.call(seed_pair)
        saved = []

        def api(route):
            request = route.request
            parsed = urlparse(request.url)
            path = parsed.path.split("/v1")[-1]
            if path == "/models":
                data = [
                    {"id": model, "name": "测试模型", "model_id": "flash"},
                    {"id": alias, "name": "测试模型", "model_id": "provider/flash"},
                ]
            elif path in {
                "/auth/me",
                "/system/capabilities",
                "/test-configs",
                "/test-configs/standard-options",
                "/profiles",
                "/dataset-manifests",
            }:
                response = client.request(
                    request.method,
                    parsed.path + "?" + parsed.query,
                    content=request.post_data,
                    headers={"Content-Type": "application/json"},
                )
                if request.method == "POST":
                    saved.append(request.post_data_json)
                route.fulfill(status=response.status_code, json=response.json())
                return
            else:
                data = []
            route.fulfill(json={"data": data, "next_offset": None})

        page.route("**/api/autoeval/v1/**", api)
        page.goto(url + "/#config/legacy")
        page.get_by_role("button", name="新建配置").click()
        editor = page.get_by_role("dialog", name="配置编辑")
        shared = editor.get_by_label("配置所属模型", exact=True)
        expect(shared).to_have_count(1)
        expect(editor.locator(".workflow-grid").get_by_label("配置所属模型")).to_have_count(0)
        shared.select_option(model)
        editor.locator(".adapter-fields select").select_option(label="Lite")
        editor.get_by_label("GPQA 标准输入").select_option(gpqa)
        editor.get_by_label("GPQA 执行规则与样本清单").select_option(gpqa_rule)
        editor.get_by_role("button", name="添加数据集").click()
        page.get_by_label("选择 DeepSWE", exact=True).check()
        page.get_by_role("button", name="确认添加").click()
        expect(editor).to_contain_text("所选 2 个数据集共用此模型")
        editor.get_by_role("button", name="补全 DeepSWE").click()
        expect(shared).to_have_value(model)
        editor.get_by_label("DeepSWE 标准输入").select_option(deep)
        rule = editor.get_by_label("DeepSWE 执行规则与样本清单")
        rule.select_option(deep_rule)
        editor.get_by_placeholder("例如：多模态验证-第三版").fill("共享模型")
        save = editor.get_by_role("button", name="保存配置", exact=True)

        # The second asset accepts both inputs but cannot use the first asset's private rule.
        shared.select_option(alias)
        expect(editor.get_by_label("DeepSWE 标准输入")).to_have_value(deep)
        expect(rule).to_have_value("")
        editor.get_by_role("button", name="GPQA", exact=True).click()
        expect(editor.get_by_label("GPQA 执行规则与样本清单")).to_have_value(gpqa_rule)
        save.click()
        expect(editor.get_by_role("alert")).to_have_text("DeepSWE 需选择执行规则与样本清单")
        expect(rule).to_be_visible()
        assert not saved
        editor.screenshot(path=artifacts / "missing-rule.png")

        shared.select_option(model)
        expect(rule).to_have_value(deep_rule)
        expect(editor.locator(".config-missing-bindings")).to_have_count(0)
        editor.screenshot(path=artifacts / "shared-model.png")
        with page.expect_response("**/test-configs") as created:
            save.click()
        assert created.value.status == 201, created.value.text()
        assert saved[0]["model_asset_id"] == model
        assert saved[0]["standard_inputs"] == {"GPQA": gpqa, "DeepSWE": deep}
        assert saved[0]["profile_bindings"] == {"GPQA": gpqa_rule, "DeepSWE": deep_rule}
        manifests = created.value.json()["data"]["manifests"]
        assert manifests["GPQA"]["sample_count"] == 5
        assert manifests["DeepSWE"]["sample_count"] == 7


def test_new_drawer_service_keeps_unbound_launch_for_same_model(browser_page):
    page, url, _ = browser_page
    page.add_init_script("""history.replaceState({customConfigLaunch: {
        versionId:'v1',name:'首个服务验证',scopes:{GPQA:'lite'},versionLabel:'第一版',modelId:'model',datasets:['GPQA']
    }},'')""")
    available = []
    resolutions = []

    def api(route):
        path = urlparse(route.request.url).path.split("/v1")[-1]
        data = []
        if path == "/auth/me":
            data = {
                "id": "fixture",
                "login": "fixture",
                "display_name": "Test",
                "role": "regular",
                "provider": "local",
            }
        elif path == "/system/capabilities":
            data = {"workspace_mode": "single", "foundation": True}
        elif path == "/target-bindings":
            data = available
        elif path == "/planning/options":
            data = {"compilations": [], "manifests": [], "curves": []}
        elif path == "/planning/active-probe":
            data = None
        elif path == "/planning/resolve-custom-config":
            resolutions.append(route.request.post_data_json)
            data = [
                {
                    "dataset": "GPQA",
                    "version_id": "v1",
                    "scope": "lite",
                    "sample_count": 5,
                    "manifest_name": "首个服务",
                    "manifest_id": "five",
                    "compilation_id": "custom",
                    "parameters": {"output": 2048, "concurrency": 2},
                    "blocking_reasons": [],
                }
            ]
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", api)
    page.goto(url + "/#console")
    page.get_by_label("规划模型服务", exact=True).click()
    expect(page.get_by_text("暂无匹配选项", exact=True)).to_be_visible()
    available.append(
        {
            "id": "new",
            "model_id": "model",
            "remote_model": "model",
            "service_name": "new",
            "model_key": "model",
            "base_url": "https://fixture.invalid",
        }
    )
    page.get_by_role("button", name="新增模型服务", exact=True).click()
    page.get_by_role("button", name="使用此服务", exact=True).click()
    expect(page.get_by_text("Lite · 首个服务 · 5 个样本")).to_be_visible()
    assert resolutions[-1]["config_version_id"] == "v1"
    assert resolutions[-1]["target_id"] == "new"


@pytest.mark.parametrize("theme", ["紫色", "金黄色"])
def test_gpqa_picker_with_bound_versions(browser_page, core_postgres_url, theme):
    """Use the version and compilation APIs on isolated PostgreSQL, without an executor."""
    from fastapi.testclient import TestClient
    from test_custom_config_versions import PARAMS, seed

    from autoeval.entrypoints.api import create_app
    from autoeval.infrastructure.config import Settings

    page, url, artifacts = browser_page
    prefix = "/api/autoeval/v1"
    name = "GPQA Lite 5样本 · 2048输出"
    app = create_app(
        Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    )
    with TestClient(app) as client:
        model, source, targets, rules = client.portal.call(seed, app.state.sessions)

        def create(label, key, title, previous, rule, output):
            result = client.post(
                prefix + "/test-configs",
                json={
                    "config_key": f"{key}-{model}",
                    "display_name": title,
                    "version_label": label,
                    "expected_version": previous,
                    "model_asset_id": model,
                    "items": {
                        "GPQA": {
                            **PARAMS,
                            "output": output,
                            "temperature": 0.6,
                            "top_p": 0.95,
                            "concurrency": 5,
                        }
                    },
                    "standard_inputs": {"GPQA": source},
                    "profile_bindings": {"GPQA": rule},
                },
            )
            assert result.status_code == 201, result.text
            return result.json()["data"]["id"]

        original = create("v2", "regression", "GPQA 回归测评", 0, rules[1][0], 1024)
        create("v1", "small", "GPQA Lite 5样本真实测评", 0, rules[0][0], 4096)
        create("v1", "light", name, 0, rules[1][0], 512)
        chosen = create("v2", "light", name, 1, rules[0][0], 2048)
        resolved = []

        def respond(route):
            request = route.request
            parsed = urlparse(request.url)
            path = parsed.path.removeprefix(prefix)
            if path in {"/test-configs", "/planning/resolve-custom-config"}:
                response = client.request(
                    request.method,
                    parsed.path
                    + "?"
                    + parsed.query
                    + (
                        f"&model_asset_id={model}"
                        if request.method == "GET" and path == "/test-configs" and "model_asset_id" not in parsed.query
                        else ""
                    ),
                    content=request.post_data,
                    headers={"Content-Type": "application/json"},
                )
                assert response.status_code in (200, 201), response.text
                if path == "/planning/resolve-custom-config":
                    resolved.append(response.json()["data"][0])
                route.fulfill(status=response.status_code, json=response.json())
                return
            data = {
                "/models": [{"id": model, "name": "DeepSeek Flash", "model_id": "deepseek-flash"}],
                "/test-configs/standard-options": [{
                    "id": source, "source_model": "deepseek-flash",
                    "benchmark": "GPQA_Diamond", "revision": "a" * 40,
                }],
                "/profiles": [{
                    "id": rules[0][0], "profile_key": "gpqa", "version": "v1",
                    "dataset_name": "GPQA", "lite_manifest_id": rules[0][1],
                }],
                "/dataset-manifests": [{
                    "id": rules[0][1], "manifest_key": "lite-5", "sample_count": 5,
                    "scope": "lite", "dataset_version_id": "fixture",
                }],
                "/auth/me": {
                    "id": "test",
                    "login": "test",
                    "display_name": "测试用户",
                    "role": "regular",
                    "provider": "local",
                },
                "/system/capabilities": {"workspace_mode": "single", "foundation": True},
                "/target-bindings": [
                    {
                        "id": targets[0],
                        "model_id": model,
                        "model_key": "deepseek-flash",
                        "service_name": "deepseek-flash",
                        "remote_model": "deepseek-flash",
                        "base_url": "https://fixture.invalid",
                    }
                ],
                "/planning/options": {"compilations": [], "manifests": [], "curves": []},
                "/planning/active-probe": None,
            }.get(path, [])
            route.fulfill(json={"data": data, "next_offset": None})

        page.route("**/api/autoeval/v1/**", respond)
        page.goto(url + "/#config/legacy")
        page.get_by_role("button", name="外观设置", exact=True).click()
        page.get_by_role("dialog", name="外观设置").get_by_role("button", name=theme).press("Enter")
        page.keyboard.press("Escape")
        page.get_by_label("仅看未绑定模型的历史版本").uncheck()
        row = page.get_by_role("row").filter(has_text=name)
        expect(row).to_contain_text("可载入")
        expect(row.get_by_role("combobox")).to_have_value("v2")
        page.screenshot(path=artifacts / f"gpqa-catalog-{theme}.png")
        row.get_by_role("button", name="发起测评").click()
        expect(page.get_by_text("Lite · lite-5 · 5 个样本")).to_be_visible()
        assert resolved[-1]["version_id"] == chosen
        assert resolved[-1]["parameters"]["output"] == 2048
        opener = page.get_by_role("button", name="选择配置", exact=True)
        opener.click()
        drawer = page.get_by_role("dialog", name="选择配置")
        radio = drawer.get_by_role("radio", name=name)
        radio.check()
        expect(drawer.get_by_role("button", name="确认替换并载入")).to_be_enabled()
        drawer.get_by_label(name + "版本").select_option(label="v1")
        expect(drawer).to_contain_text("512 tokens")
        drawer.get_by_role("button", name="取消").click()
        expect(page.get_by_text("Lite · lite-5 · 5 个样本")).to_be_visible()
        page.get_by_role("button", name="切换到标准配置").click()
        expect(page.get_by_label("GPQA 执行配置", exact=True)).to_be_visible()
        page.get_by_label("启用 GPQA", exact=True).uncheck()
        opener.click()
        radio.hover()
        radio.press("Space")
        expect(drawer).to_contain_text("2048 tokens")
        expect(drawer.get_by_role("button", name="载入所选配置")).to_be_enabled()
        page.mouse.move(100, 100)
        page.screenshot(path=artifacts / f"gpqa-picker-{theme}.png")
        drawer.get_by_role("button", name="载入所选配置").click()
        expect(page.get_by_text("Lite · lite-5 · 5 个样本")).to_be_visible()
        assert resolved[-1]["version_id"] == chosen
        page.screenshot(path=artifacts / f"gpqa-console-{theme}.png")
        expect(page.get_by_role("button", name="提交测评", exact=True)).to_be_disabled()
        opener.click()
        radio.check()
        drawer.get_by_label(name + "版本").select_option(label="v1")
        drawer.get_by_role("button", name="确认替换并载入").click()
        expect(page.get_by_text("Lite · lite-2 · 2 个样本")).to_be_visible()
        assert resolved[-1]["parameters"]["output"] == 512

        # Save this version into a different configuration. Its first label already uses v2.
        page.goto(url + "/#config/legacy")
        page.get_by_label("仅看未绑定模型的历史版本").uncheck()
        row.get_by_role("button", name="维护配置").click()
        panel = page.locator(".config-save-panel")
        selector = panel.get_by_role("combobox")
        submit = panel.get_by_role("button", name="保存配置", exact=True)
        selector.select_option(label="新建配置")
        expect(submit).to_be_disabled()
        selector.select_option(f"regression-{model}")
        expect(panel.get_by_placeholder("留空自动使用 v3")).to_be_empty()
        expect(submit).to_be_enabled()
        panel.screenshot(path=artifacts / f"save-existing-{theme}.png")
        with page.expect_response("**/test-configs") as saved:
            submit.click()
        assert saved.value.status == 201
        target = page.get_by_role("row").filter(has_text="GPQA 回归测评")
        expect(target.get_by_role("combobox")).to_have_value("v3")
        versions = client.get(
            prefix + "/test-configs", params={"config_key": f"regression-{model}"}
        ).json()["data"]
        added, previous = versions
        assert added["display_name"] == previous["display_name"] == "GPQA 回归测评"
        assert added["version"] == 2 and added["version_label"] == "v3"
        assert added["items"]["GPQA"]["output"] == 2048
        assert added["manifests"]["GPQA"]["sample_count"] == 5
        assert previous["id"] == original and previous["version_label"] == "v2"
        assert previous["items"]["GPQA"]["output"] == 1024
        assert previous["manifests"]["GPQA"]["sample_count"] == 2
        expect(row.get_by_role("combobox")).to_have_value("v2")

        # Saving a new version must not replace the pinned console input.
        row.get_by_role("button", name="发起测评").click()
        expect(page.get_by_text("Lite · lite-5 · 5 个样本")).to_be_visible()
        page.get_by_label("GPQA 测评次数").fill("3")
        opener.click()
        drawer.get_by_role("searchbox").fill("v2")
        card = drawer.locator(".custom-choice").filter(has_text=name)
        edit = card.get_by_role("link", name="编辑配置")
        expect(edit).to_have_attribute("href", f"#config/edit/{chosen}")
        edit.hover()
        edit.press("Enter")
        editor = page.get_by_role("dialog", name="配置编辑")
        expect(editor).to_contain_text("当前版本：v2")
        expect(editor.get_by_label("GPQA 执行规则与样本清单")).to_have_value(rules[0][0])
        output = editor.locator(".adapter-fields label").filter(has_text="输出长度上限")
        expect(output.locator("input")).to_have_value("2048")
        output.locator("input").fill("8192")
        editor.screenshot(path=artifacts / f"edit-version-{theme}.png")
        with page.expect_response("**/test-configs") as saved:
            submit.click()
        saved_id = saved.value.json()["data"]["id"]
        expect(drawer.get_by_role("searchbox")).to_have_value("")
        expect(drawer.get_by_label(name + "版本")).to_have_value(saved_id)
        expect(radio).to_be_checked()
        expect(card).to_contain_text("8192 tokens")
        drawer.screenshot(path=artifacts / f"saved-version-{theme}.png")
        expect(card).to_contain_text("5 个样本")
        assert resolved[-1]["version_id"] == chosen
        drawer.get_by_role("button", name="确认替换并载入").click()
        expect(page.get_by_label("GPQA 测评次数")).to_have_value("3")
        expect(page.get_by_text("Lite · lite-5 · 5 个样本")).to_be_visible()
        assert resolved[-1]["version_id"] == saved_id
        assert resolved[-1]["parameters"]["output"] == 8192
