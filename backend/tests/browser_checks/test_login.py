"""登录入口、主题与 OAuth 配置读取失败的浏览器回归。"""

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize(
    ("width", "color", "ink"), [(1440, "#5138ff", "white"), (320, "#ffd700", "black")]
)
def test_login_methods_and_provider_retry(browser_page, width, color, ink):
    page, origin, _ = browser_page
    page.set_viewport_size({"width": width, "height": 800})
    page.add_init_script(
        f"""localStorage.setItem('autoeval.appearance.v1', JSON.stringify({{color: '{color}'}}));"""
    )
    page.route(
        "**/auth/me",
        lambda route: route.fulfill(status=401, json={"error": {"code": "NOT_AUTHENTICATED"}}),
    )
    page.route("**/auth/providers", lambda route: route.fulfill(status=503, json={}))
    page.goto(origin + "/#login")
    username = page.get_by_label("用户名", exact=True)
    password = page.get_by_label("密码", exact=True)
    submit = page.get_by_role("button", name="登录", exact=True)
    username.fill("member")
    username.press("Tab")
    expect(password).to_be_focused()
    page.get_by_role("button", name="显示密码").click()
    expect(password).to_have_attribute("type", "text")
    page.get_by_role("button", name="隐藏密码").click()
    expect(submit).to_be_enabled()
    page.route(
        "**/auth/providers",
        lambda route: route.fulfill(
            json={
                "data": [
                    {"provider": "github", "display_name": "GitHub"},
                    {"provider": "gitcode", "display_name": "GitCode"},
                ]
            }
        ),
    )
    page.get_by_role("button", name="重试").click()
    for key, label in [("github", "GitHub"), ("gitcode", "GitCode")]:
        expect(page.get_by_role("link", name=f"使用 {label} 登录")).to_have_attribute(
            "href", f"/api/autoeval/v1/auth/login/{key}"
        )
    expect(username).to_have_value("member")
    expect(submit).to_have_css("color", "rgb(255, 255, 255)" if ink == "white" else "rgb(0, 0, 0)")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
