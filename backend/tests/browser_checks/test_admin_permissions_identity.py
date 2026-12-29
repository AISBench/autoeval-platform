"""同名同来源用户靠来源与用户 ID 区分，权限保存落在选中的账号上。"""

from urllib.parse import urlsplit

from playwright.sync_api import expect

FIRST_ID = "11111111-aaaa-4bbb-8ccc-000000000001"
SECOND_ID = "22222222-bbbb-4ccc-8ddd-000000000002"
TOGGLE_LABEL = "控制台"


def same_name_user(user_id: str) -> dict:
    return {
        "id": user_id,
        "provider": "aiclusterhub",
        "login": "张三",
        "display_name": "张三",
        "email": None,
        "avatar_url": None,
        "role": "regular",
        "suspended_at": None,
        "created_at": "2026-01-01T00:00:00Z",
    }


def permission_items() -> list[dict]:
    return [
        {
            "key": "page.console",
            "label": TOGGLE_LABEL,
            "group": "页面",
            "api_label": "POST /evaluation-tasks",
            "default_granted": True,
            "description": "控制台页面",
            "granted": False,
        }
    ]


def test_same_name_users_show_identity_and_save_selected_account(browser_page):
    page, url, _ = browser_page
    patches = []

    def permissions_for(user_id: str) -> dict:
        return {
            "user_id": user_id,
            "login": "张三",
            "display_name": "张三",
            "role": "regular",
            "editable": True,
            "items": permission_items(),
        }

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix("/api/autoeval/v1")
        if path == "/auth/me":
            data = {"login": "root", "display_name": "管理员", "role": "superadmin", "permissions": []}
        elif path == "/admin/users":
            data = [same_name_user(FIRST_ID), same_name_user(SECOND_ID)]
        elif path == f"/admin/users/{FIRST_ID}/permissions":
            data = permissions_for(FIRST_ID)
        elif path == f"/admin/users/{SECOND_ID}/permissions":
            if request.method == "PATCH":
                patches.append((SECOND_ID, request.post_data_json["grants"]))
            data = permissions_for(SECOND_ID)
        elif request.method == "GET":
            data = []
        else:
            raise AssertionError(f"Unexpected write: {request.method} {path}")
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", respond)
    page.goto(url + "/#admin/permissions")

    picker = page.get_by_label("选择要配置权限的普通用户")
    expect(picker.locator("option")).to_have_count(2)
    options = picker.locator("option").all_inner_texts()
    assert len(options) == 2, options
    assert "AiClusterHub" in options[0] and "ID 11111111" in options[0], options[0]
    assert "AiClusterHub" in options[1] and "ID 22222222" in options[1], options[1]
    identity = page.locator(".permission-user-identity")
    expect(identity).to_contain_text("AiClusterHub")
    expect(identity).to_contain_text("11111111")

    picker.select_option(SECOND_ID)
    expect(identity).to_contain_text("22222222")
    expect(identity).to_contain_text("@张三")
    page.get_by_label(f"{TOGGLE_LABEL}权限").check()
    expect(page.get_by_text(f"已开通「{TOGGLE_LABEL}」")).to_be_visible()
    assert patches == [(SECOND_ID, {"page.console": True})]