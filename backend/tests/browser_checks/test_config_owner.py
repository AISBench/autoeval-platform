from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect


def test_mine_reads_past_fifty_pages_and_saves_against_latest(browser_page):
    page, url, _ = browser_page
    writes = []

    def mock(route):
        request = route.request
        parsed = urlsplit(request.url)
        query = parse_qs(parsed.query)
        data = []
        next_offset = None
        if parsed.path.endswith("/auth/me"):
            data = {
                "login": "alice",
                "display_name": "Alice",
                "role": "regular",
                "provider": "local",
            }
        elif parsed.path.endswith("/standard-inputs/filters"):
            data = {"latest_revision": None, "revisions": [], "models": [], "datasets": []}
        elif parsed.path.endswith("/standard-inputs/tags"):
            data = {"status": "available", "tags": []}
        elif parsed.path.endswith("/test-configs") and request.method == "POST":
            writes.append(request.post_data_json)
            data = {"version": 3, "created_by_name": "alice"}
        elif parsed.path.endswith("/test-configs") and query.get("mine") == ["true"]:
            offset = int(query["offset"][0])
            limit = int(query["limit"][0])
            # 最后一页的共享配置只有自己的 v1 可见，其他作者已发布 v2。
            total = 10001
            end = min(offset + limit, total)
            next_offset = end if end < total else None
            data = [
                {
                    "config_key": f"config-{i}",
                    "display_name": f"配置-{i}",
                    "version": 1,
                    "version_label": "v1",
                    "latest_version": 2,
                    "kind": "custom",
                    "model_asset_id": "model-1",
                    "model_key": "Model-A",
                    "standard_inputs": {"GPQA": "standard-1"},
                    "profile_bindings": {"GPQA": "profile-1"},
                    "items": {
                        "GPQA": {
                            "output": 100,
                            "concurrency": 1,
                            "temperature": 0.5,
                            "top_p": 1,
                            "scope": "全量",
                        }
                    },
                }
                for i in range(offset, end)
            ]
        route.fulfill(json={"data": data, "next_offset": next_offset})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#config")
    page.get_by_role("tab", name="自定义配置").click()
    page.get_by_label("配置创建人筛选").select_option("mine")
    page.get_by_label("搜索配置").fill("配置-10000")
    expect(page.get_by_label("配置-10000版本")).to_have_value("v1")
    page.get_by_role("button", name="维护配置").click()
    page.get_by_label("保存方式").select_option("config-10000")
    page.get_by_placeholder("例如：多模态验证-第三版").fill("v3")
    page.get_by_role("button", name="保存配置", exact=True).click()
    expect(page.get_by_label("配置-10000版本")).to_have_value("v3")
    assert len(writes) == 1
    assert writes[0]["expected_version"] == 2
    assert writes[0]["standard_inputs"] == {"GPQA": "standard-1"}
    assert writes[0]["profile_bindings"] == {"GPQA": "profile-1"}


def test_selected_version_shows_its_model_and_dataset_names(browser_page):
    page, url, _ = browser_page
    common = {
        "config_key": "shared",
        "display_name": "版本对照",
        "kind": "custom",
        "latest_version": 2,
    }
    versions = [
        {
            **common,
            "version_label": "第二版",
            "model_asset_id": "b",
            "model_key": "Model-B",
            "items": {"GPQA": {"scope": "Lite"}, "DeepSWE": {"scope": "全量"}},
            "profile_bindings": {"GPQA": "g", "DeepSWE": "d"},
        },
        {
            **common,
            "id": "saved-first",
            "standard_inputs": {"MMMU-Pro": "input-m", "GPQA": "input-g"},
            "version_label": "第一版",
            "model_asset_id": "a",
            "model_key": "Model-A",
            "items": {"MMMU-Pro": {"scope": "全量"}, "GPQA": {"scope": "Lite"}},
            "profile_bindings": {"MMMU-Pro": "m", "GPQA": "g"},
        },
    ]

    resolutions = []
    submissions = []

    def respond(route):
        path = urlsplit(route.request.url).path
        data = []
        if path.endswith("/auth/me"):
            data = {
                "login": "alice",
                "display_name": "Alice",
                "role": "regular",
                "provider": "local",
            }
        elif path.endswith("/test-configs"):
            data = versions
        elif path.endswith("/target-bindings"):
            data = [
                {"id": key, "model_id": model, "service_name": key, "remote_model": model}
                for key, model in [("Service-A1", "a"), ("Service-A2", "a"), ("Service-B", "b")]
            ]
        elif path.endswith("/planning/options"):
            data = {"compilations": [], "manifests": [], "curves": []}
        elif path.endswith("/planning/resolve-custom-config"):
            resolutions.append(route.request.post_data_json)
            data = [
                {
                    "dataset": name,
                    "scope": "lite",
                    "sample_count": 5,
                    "manifest_name": "五题",
                    "parameters": {"output": 2048},
                    "blocking_reasons": [],
                }
                for name in ["MMMU-Pro", "GPQA"]
            ]
        elif path.endswith("/evaluation-tasks") and route.request.method == "POST":
            submissions.append(route.request.post_data_json)
        elif path.endswith("/standard-inputs/filters"):
            data = {"latest_revision": None, "revisions": [], "models": [], "datasets": []}
        elif path.endswith("/standard-inputs/tags"):
            data = {"status": "available", "tags": []}
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", respond)
    page.goto(url + "/#config")
    page.get_by_role("tab", name="自定义配置").click()
    row = page.get_by_role("table", name="自定义配置").locator("tbody tr")
    selector = row.get_by_role("combobox", name="版本对照版本")
    expect(selector).to_have_value("第二版")
    expect(row.get_by_text("Model-B", exact=True)).to_be_visible()
    expect(row.locator("li strong")).to_have_text(["GPQA", "DeepSWE"])
    launch = row.get_by_role("button", name="发起测评")
    expect(launch).to_be_disabled()
    selector.select_option("第一版")
    expect(row.get_by_text("Model-A", exact=True)).to_be_visible()
    expect(row.locator("li strong")).to_have_text(["MMMU-Pro", "GPQA"])
    expect(row.get_by_text("Model-B", exact=True)).to_have_count(0)
    launch.click()
    expect(page).to_have_url(url + "/#console")
    for dataset in ["MMMU-Pro", "GPQA"]:
        expect(page.get_by_label("启用 " + dataset, exact=True)).to_be_checked()
    expect(page.get_by_label("启用 DeepSWE", exact=True)).not_to_be_checked()
    expect(page.get_by_text("自定义 · 版本对照 · 第一版", exact=True)).to_have_count(2)
    expect(page.get_by_text("请选择此配置所属模型的服务。")).to_be_visible()
    summary = page.get_by_role("complementary", name="任务摘要")
    expect(summary.get_by_role("heading", name="版本对照")).to_be_visible()
    expect(summary.get_by_text("版本 第一版", exact=True)).to_be_visible()
    expect(summary.get_by_text("2 个数据集 · 样本数待确认", exact=True)).to_be_visible()
    expect(summary.get_by_role("listitem").filter(has_text="MMMU-Pro")).to_contain_text("全量")
    expect(summary.get_by_role("listitem").filter(has_text="GPQA")).to_contain_text("Lite")
    assert not resolutions
    page.get_by_label("规划模型服务", exact=True).click()
    options = page.locator(".planning-select-options")
    expect(options.get_by_text("Service-B", exact=True)).to_have_count(0)
    options.get_by_text("Service-A2", exact=True).click()
    expect(page.get_by_text("Lite · 五题 · 5 个样本")).to_have_count(2)
    assert resolutions[-1]["config_version_id"] == "saved-first"
    assert resolutions[-1]["target_id"] == "Service-A2"
    expect(summary.get_by_text("2 个数据集 · 10 个样本", exact=True)).to_be_visible()
    expect(summary).to_contain_text("Service-A2")
    page.get_by_label("启用 GPQA", exact=True).uncheck()
    expect(summary.get_by_role("listitem")).to_have_count(1)
    expect(summary.get_by_role("listitem")).to_contain_text("MMMU-Pro")
    expect(summary.get_by_text("1 个数据集 · 5 个样本", exact=True)).to_be_visible()
    assert not submissions
