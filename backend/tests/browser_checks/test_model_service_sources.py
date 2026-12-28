from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

USER = {"login": "fixture", "display_name": "演示用户", "role": "admin", "provider": "local"}


@pytest.mark.parametrize("kind", ["local", "official"])
def test_configure_service_by_source(browser_page, kind):
    page, url, artifacts = browser_page
    services = []
    writes = []
    labels = {"local": "本地模型服务", "official": "官方 API"}

    def mock(route):
        path = urlsplit(route.request.url).path.split("/api/autoeval/v1")[-1]
        data = []
        if route.request.method == "POST":
            writes.append(path)
            if path == "/credentials":
                data = {"credential_ref": "fixture-ref"}
            elif path == "/target-bindings":
                body = route.request.post_data_json
                assert body["service_kind"] == kind
                assert body["model_version_id"] == "version"
                assert body["remote_model"] == "AutoEval-Demo"
                services.append({**body, "id": "binding", "service_name": "AutoEval-Demo"})
                data = {"id": "binding"}
        elif path == "/target-bindings":
            data = services
        elif path == "/auth/me":
            data = USER
        elif path == "/models":
            data = [{"id": "model", "model_id": "AutoEval-Demo", "name": "Example"}]
        elif path == "/models/model/versions":
            data = [{"id": "version", "version": "v1"}]
        elif path == "/planning/options":
            data = {"compilations": [], "manifests": [], "curves": []}
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#console/performance")
    page.get_by_role("button", name="管理模型服务").click()
    page.get_by_role("button", name="新增服务").click()
    drawer = page.get_by_role("dialog", name="新增服务")
    local = drawer.get_by_role("button", name=labels["local"], exact=False)
    official = drawer.get_by_role("button", name=labels["official"], exact=False)
    if kind == "official":
        official.click()
    expect(local).to_have_attribute("aria-pressed", "true" if kind == "local" else "false")
    drawer.locator("summary").nth(0).click()
    drawer.get_by_label("服务绑定模型", exact=True).select_option("model")
    drawer.locator("summary").nth(1).click()
    drawer.get_by_label("服务绑定模型版本", exact=True).select_option("version")
    drawer.get_by_label("本地服务 Base URL" if kind == "local" else "厂商 API Base URL").fill(
        "https://model.example.invalid/v1"
    )
    drawer.get_by_label("部署的模型名" if kind == "local" else "厂商模型 ID").fill("AutoEval-Demo")
    if kind == "official":
        expect(drawer.get_by_role("button", name="保存服务绑定")).to_be_disabled()
        drawer.get_by_label("厂商 API Key").fill("fixture")
    if kind == "local":
        page.screenshot(path=artifacts / "model-service.png")
    drawer.get_by_role("button", name="保存服务绑定").click()
    expect(drawer.get_by_text("服务绑定已保存，尚未检测。")).to_be_visible()
    drawer.get_by_role("button", name="关闭新增服务").click()
    manager = page.get_by_role("dialog", name="管理模型服务")
    manager.get_by_label("服务来源").select_option(kind)
    expect(manager.get_by_role("cell", name=labels[kind])).to_be_visible()
    assert writes == (
        ["/target-bindings"] if kind == "local" else ["/credentials", "/target-bindings"]
    )
    manager.get_by_role("button", name="编辑服务").click()
    edit = page.get_by_role("dialog", name="编辑服务")
    expect(edit.get_by_text("新任务需重新编译执行配置",exact=False)).to_be_visible()
    expect(edit.locator("code")).to_have_text("binding")
    edit.screenshot(path=artifacts / f"edit-{kind}.png")
    edit.get_by_role("button", name="关闭编辑服务").click()
    manager.get_by_role("button", name="用于测评", exact=True).click()
    expect(page.get_by_label("模型服务", exact=True)).to_have_value("binding")
