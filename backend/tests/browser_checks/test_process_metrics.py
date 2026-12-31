"""Verify the two entry points with an actual process projection and mock transport."""

import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from autoeval.reporting.process_metrics import project


@pytest.mark.parametrize("theme", ["紫色", "金黄色"])
def test_process_drilldown(browser_page, theme):
    page, url, artifacts = browser_page
    sample = {
        "case_id": "one",
        "attempt": 2,
        "status": "success",
        "input_tokens": 100,
        "output_tokens": 80,
        "process": {
            "estimated_fields": ["content", "other"],
            "content_tokens": 28,
            "reasoning_tokens": 50,
            "reasoning_is_thinking": True,
            "other_tokens": 2,
            "judging_seconds": 0.00001,
            "generations": [{"id": 0, "finish_reason": "length"}],
            "generations_complete": True,
        },
    }
    policy = {"n": 2, "selector_version": "native-v1"}
    projection = project(
        {
            "dataset": "GPQA",
            "samples": [{"sample_id": "one"}],
            "compilation": {"config": {"params": {"best_of_n": policy}}},
        },
        {"accuracy": 100, "scored_cases": 1},
        {
            "cases": [sample],
            "best_of_n": {
                **policy,
                "samples": {
                    "one": {"selected": "b", "candidates": {"a": False, "b": True}},
                },
            },
        },
        [{**sample, "attempt": 1}],
    )
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf-8")
        + "const metrics = "
        + json.dumps(projection)
        + ";"
        + """
        metrics.process_metrics.metrics.case_timeout_rate = {
          value:null,unit:"%",missing_reason:"not_collected",observed:0,expected:1
        };
        const report = window.chartReport;
        report.gate_status = "PENDING";
        report.validity = "partial";
        report.versions = [{id:report.id,version:2},{id:"prior",version:1}];
        report.summary={...report.summary,expected_samples:1,successful_samples:1,executed_attempts:1,accuracy:100};
        report.dataset_results = [{dataset_key:"GPQA", evidence_status:"verified",
          validity:"complete", baseline_comparison:report.baseline_comparison,
          summary:report.summary,process_metrics:metrics.process_metrics}];
        const original = window.fetch;
        window.fetch = async url => {
          const path=String(url);
          const respond=data=>new Response(JSON.stringify({data,total:0,next_offset:null}));
          if(path.endsWith("/reports/prior")) {
            const old = JSON.parse(JSON.stringify(report));
            old.id="prior";
            old.dataset_results[0].process_metrics.cumulative = metrics.process_metrics.selected;
            return respond(old);
          }
          if(path.includes("/case-executions?")) window.evidenceQuery=path;
          if(path.includes("process-metrics/cases")) {
            window.caseUrl=path;
            const row=metrics.process_cases[0];
            return respond({total:1,items:[{...row,score:0,usage:row.cumulative,value:path.includes("dimension=input") ? 200 : 360}]});
          }
          if(path.includes("evaluation-tasks/fixture-run")) return respond({
            id:report.run_id, state:"completed", run_mode:"exploration",report,
            snapshot:{parameters:{},sample_count:1},cleanup:{state:"cleaned",attempt_count:0},
            datasets:[{id:"1",dataset:"GPQA",state:"succeeded",selected_cases:1}]
          });
          if(path.includes("/runs/") || path.endsWith("evaluation-tasks")) return respond([]);
          return original(url);
        };
        """
    )
    page.goto(url + "/#run/fixture-run")
    package = Path(__file__).resolve().parents[3] / "frontend/package.json"
    version = json.loads(package.read_text(encoding="utf8"))["version"]
    expect(page.get_by_text(f"v{version}", exact=True)).to_be_visible()
    page.get_by_role("button", name="外观设置", exact=True).click()
    page.get_by_role("dialog", name="外观设置").get_by_role("button", name=theme).click()
    page.keyboard.press("Escape")
    overview = page.get_by_role("region", name="指标概览")
    total = overview.locator(".process-stat").filter(has_text="每例平均总 Token").locator("strong")
    expect(total).to_have_text("180")
    expect(overview).to_contain_text("未采集")
    expect(overview).not_to_contain_text("证据不可用")
    expect(overview).to_contain_text("缺少超时判定依据")
    overview.get_by_label("Token 范围").select_option("cumulative")
    expect(total).to_have_text("360")
    overview.get_by_label("报告版本").select_option("prior")
    expect(total).to_have_text("180")
    overview.get_by_label("报告版本").select_option("chart-fixture")
    expect(total).to_have_text("360")
    overview.get_by_role("button", name="查看输出分布").click()
    page.wait_for_function("window.caseUrl?.includes('dimension=output')")
    expect(page.get_by_role("button", name="输出", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(page.get_by_label("Token 范围")).to_have_value("cumulative")
    expect(page.get_by_text("门禁待定 · 必测项判分证据不足")).to_be_visible()
    page.locator(".precision-header").screenshot(path=artifacts / f"gate-{theme}.png")
    page.locator(".process-block").filter(
        has=page.get_by_role("heading", name="指标概览")
    ).first.screenshot(path=artifacts / f"reason-{theme}.png")
    bar = page.locator(".process-bins button").first
    page.get_by_role("button", name="查看已评分样本").click()
    page.wait_for_function("window.caseUrl?.includes('outcome=scored')")
    expect(page.get_by_label("样本结果")).to_have_value("scored")
    bar.focus()
    bar.press("Enter")
    page.wait_for_function("window.caseUrl?.includes('lower=0')")
    expect(page.locator(".process-table")).to_contain_text("one")
    chart = page.get_by_role("region", name="每例 Token 构成")
    expect(chart).to_contain_text("360 Token")
    expect(chart).to_contain_text("正文（估算）")
    expect(chart.locator("[data-kind=think]")).to_contain_text("100")
    assert chart.bounding_box()["x"] > bar.bounding_box()["x"]
    row = page.locator(".process-table tbody tr").first
    expect(row.locator("td").nth(2)).to_have_text("0")
    trigger = row.get_by_role("button", name="查看详情")
    trigger.click()
    drawer = page.get_by_role("dialog", name="样本详情")
    expect(drawer).to_be_visible()
    expect(drawer).to_contain_text("尝试 2")
    expect(drawer).to_contain_text("输出分项 · 思考 50 · 正文 28（估算）")
    for text in ["选中 ID b", "判分耗时 10 μs", "生成 1 次 · 截断 1 次", "（估算）"]:
        expect(drawer).to_contain_text(text)
    drawer.get_by_text("查看此样本的历次执行证据").click()
    page.wait_for_function("window.evidenceQuery?.includes('sample_id=one')")
    drawer.get_by_text("关闭执行证据").click()
    page.keyboard.press("Escape")
    expect(drawer).not_to_be_visible()
    expect(trigger).to_be_focused()
    trigger.click()
    drawer.get_by_text("返回样本列表").click()
    expect(drawer).not_to_be_visible()
    expect(bar).to_have_attribute("aria-pressed", "true")
    page.get_by_label("每页样本数").select_option("5")
    page.wait_for_function(
        "window.caseUrl?.includes('limit=5') && window.caseUrl.includes('lower=0')"
    )
    expect(page.get_by_label("每页样本数")).to_have_value("5")
    page.get_by_role("button", name="输入", exact=True).click()
    page.wait_for_function(
        "window.caseUrl?.includes('dimension=input') && !window.caseUrl.includes('lower=')"
    )
    page.get_by_role("button", name="查看样本明细 →").click()
    expect(page.locator(".case-history")).to_be_visible()
    expect(page.get_by_label("样本结果")).to_have_value("scored")
    expect(page.get_by_label("每页样本数")).to_have_value("5")
    expect(page.get_by_label("Token 范围")).to_have_value("cumulative")
    page.get_by_role("button", name="返回过程指标").click()
    expect(page.get_by_role("button", name="输入", exact=True)).to_have_attribute("aria-pressed", "true")


def test_agent_usage_card_layout(browser_page):
    page, url, _ = browser_page
    sample = {
        "case_id": "long-token-count",
        "attempt": 1,
        "status": "success",
        "input_tokens": 11756361,
        "output_tokens": 120112,
        "score": 1,
        "process": {
            "iterations_complete": True,
            "iterations": [
                {
                    "id": i,
                    "input_tokens": 1587 if i == 0 else 129173 + int(i <= 31),
                    "output_tokens": 1305 + int(i < 52),
                    "reasoning_tokens": 1306 if i == 1 else 1038 + int(i < 67),
                    "finish_reason": "length" if i < 2 else "tool_calls",
                    "split_reason": "redacted" if i == 0 else "missing_channel",
                }
                for i in range(92)
            ],
        },
    }
    projection = project(
        {"dataset": "DeepSWE", "samples": [{"sample_id": sample["case_id"]}]},
        {"accuracy": 100, "scored_cases": 1},
        {"cases": [sample], "subcommand": "harbor_agent"},
    )
    metrics = projection["process_metrics"]["selected"]["metrics"]
    metrics["mean_content_tokens_per_iteration"]["missing_reason"] = "missing_split"
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf8")
        + "const metrics = "
        + json.dumps(projection)
        + ";"
        + """
        const report = window.chartReport;
        report.summary={...report.summary,expected_samples:1,executed_attempts:1,successful_samples:1,accuracy:100};
        report.dataset_results = [{dataset_key:"DeepSWE", evidence_status:"verified",
          validity:"complete", baseline_comparison:report.baseline_comparison,
          summary:report.summary,process_metrics:metrics.process_metrics}];
        const original = window.fetch;
        window.fetch = async url => String(url).includes("process-metrics/cases")
          ? new Response(JSON.stringify({data:{total:1,items:[{...metrics.process_cases[0],
              usage:metrics.process_cases[0].selected}]}})) : original(url);
        """
    )
    page.goto(url + "/#report/chart-fixture?process=DeepSWE")
    expect(page.locator(".process-usage-heading")).to_contain_text("Token")
    cards = page.locator(".process-usage-heading + .process-cards")
    expect(cards.locator("strong")).to_have_count(8)
    expect(cards).to_contain_text("11,756,361")
    expect(cards).to_contain_text("缺少原生正文计数")
    expect(cards).to_contain_text("覆盖 92/92")
    expect(cards).not_to_contain_text("Token")
    for width, rows in [(1920, 1), (1440, 2), (390, 4)]:
        page.set_viewport_size({"width": width, "height": 1000})
        bounds = cards.evaluate("""group => [...group.children].map(card => {
          const value = card.querySelector('strong');
          const range = document.createRange();
          range.selectNodeContents(value);
          return [card.offsetTop, value.offsetTop, card.querySelector('small').offsetTop,
              range.getClientRects().length, value.scrollWidth <= value.clientWidth];
        })""")
        assert len({y for y, *_ in bounds}) == rows
        assert len({tuple(row[:3]) for row in bounds}) == rows
        assert all(row[3:] == [1, True] for row in bounds)

    page.set_viewport_size({"width": 1440, "height": 1000})
    page.locator(".process-table").get_by_role("button", name="查看详情").click()
    dialog = page.get_by_role("dialog", name="样本详情")
    expect(dialog).to_contain_text("拆分覆盖 0/92 轮")
    select = dialog.get_by_label("筛选轮次")
    select.select_option("truncated")
    expect(dialog.locator("tbody tr")).to_have_count(2)
    expect(dialog).to_contain_text("脱敏影响分词")
    expect(dialog).to_contain_text("截断时输出全为推理，分项未核验")
    assert dialog.locator(".process-round-scroll").evaluate("el => el.scrollWidth <= el.clientWidth")
    select.select_option("split")
    expect(dialog.locator("tbody tr")).to_have_count(92)


@pytest.mark.parametrize("command", ["pier_agent", "harbor_agent", "llm_accuracy"])
def test_verified_subtotals_never_enter_distributions(browser_page, command):
    page, url, _ = browser_page
    agent = command != "llm_accuracy"
    trial = {
        "case_id": "example",
        "status": "success",
        "attempt": 2,
        "input_tokens": 100,
        "output_tokens": 20,
        "process": {"reasoning_tokens": 12},
    }
    if agent:
        trial["process"].update(
            iterations_complete=True,
            iterations=[
                {
                    "id": 1,
                    "input_tokens": 30,
                    "output_tokens": 10,
                    "reasoning_tokens": 4,
                    "think_verified": 4,
                    "content_tokens": 0,
                    "content_source": "estimated",
                    "other_estimated": 6,
                },
                {
                    "id": 2,
                    "input_tokens": 70,
                    "output_tokens": 10,
                    "reasoning_tokens": 8,
                    "split_reason": "redacted",
                },
            ],
        )
        previous = {**trial, "attempt": 1}
        if command == "pier_agent":
            previous["process"] = {}
    else:
        previous = {
            **trial,
            "attempt": 1,
            "process": {"think_tokens": 8, "content_tokens": 0, "other_tokens": 12},
        }
    projection = project(
        {"dataset": "TestDataset", "samples": [{"sample_id": "example"}]},
        {"accuracy": 100, "scored_cases": 1},
        {"cases": [trial], "subcommand": command},
        [previous],
    )
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf8")
        + "const metrics = "
        + json.dumps(projection)
        + ";"
        + """
        const report = window.chartReport;
        report.dataset_results=[{dataset_key:"TestDataset", validity:"complete",
          evidence_status:"verified",baseline_comparison:report.baseline_comparison,
          summary:{...report.summary,expected_samples:1},
          process_metrics:metrics.process_metrics}];
        const original=window.fetch;
        window.fetch=async url=>{
          if(!String(url).includes("process-metrics/cases"))return original(url);
          const scope=new URL(url,location.href).searchParams.get("scope");
          const row=metrics.process_cases[0];
          return new Response(JSON.stringify({data:{total:1,items:[{...row,usage:row[scope]}]}}));
        };
        """
    )
    page.goto(url + "/#report/chart-fixture?process=TestDataset")
    table = page.locator(".process-table")
    chart = page.get_by_role("region", name="每例 Token 构成")
    if agent:
        expect(table.locator(".verified-subtotal")).to_have_text(["4*", "0*", "6*"])
        expect(table.locator(".verified-subtotal").first).to_have_attribute(
            "title", re.compile("脱敏影响分词")
        )
        cards = page.locator(".process-usage-heading + .process-cards")
        expect(cards).to_contain_text("每轮正文（原生）")
        native = cards.locator(".process-stat").filter(has_text="每轮正文（原生）")
        expect(native).to_contain_text("脱敏影响分词")
        expect(cards).to_contain_text("每轮正文（估算）")
        expect(table).to_contain_text("1/2 轮 · 50%")
        expect(table).to_contain_text("脱敏影响分词 1 轮")
        expect(chart.locator(".verified-subtotal")).to_have_text(["4*", "0*", "6*"])
    else:
        expect(table).to_contain_text("缺少完整分项证据")
        expect(table.locator(".verified-subtotal")).to_have_count(0)
    page.get_by_label("Token 范围").select_option("cumulative")
    expected = ["4*", "0*", "6*"] if command == "pier_agent" else ["8*", "0*", "12*"]
    expect(table.locator(".verified-subtotal")).to_have_text(expected)
    expect(chart.locator(".verified-subtotal")).to_have_text(expected)
    if command == "pier_agent":
        expect(table).to_contain_text("另有 1 次尝试缺少轮次记录")
        expect(table).not_to_contain_text("50%")
    else:
        expect(table).to_contain_text("2/4 轮" if agent else "1/2 次尝试")
    expect(page.locator(".process-bins")).to_contain_text("1")
    for name in ("思考", "正文", "其他"):
        expect(page.get_by_role("button", name=name, exact=True)).to_have_count(0)
    table.get_by_role("button", name="查看详情").click()
    dialog = page.get_by_role("dialog", name="样本详情")
    expect(dialog.locator(".verified-subtotal")).to_have_text(expected)
    expect(dialog).to_contain_text("部分用量不计入逐例分布")
    page.keyboard.press("Escape")
    expect(table).to_contain_text(expected[0])


def test_verified_subtotals_are_independent_of_pagination(browser_page):
    page, url, _ = browser_page
    cases = []
    for i in range(6):
        cases.append(
            {
                "case_id": str(i),
                "attempt": 1,
                "status": "success",
                "input_tokens": 40,
                "output_tokens": 10,
                "process": {
                    "iterations_complete": True,
                    "iterations": [
                        {
                            "id": 1,
                            "output_tokens": 6,
                            "think_verified": 2,
                            "content_tokens": 3,
                            "content_source": "estimated",
                            "other_estimated": 1,
                        },
                        {"id": 2, "output_tokens": 4, "split_reason": "token_mismatch"},
                    ],
                },
            }
        )
    projection = project(
        {"dataset": "TestDataset", "samples": [{"sample_id": t["case_id"]} for t in cases]},
        {"accuracy": 100, "scored_cases": 6},
        {"cases": cases, "subcommand": "harbor_agent"},
    )
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf8")
        + "const metrics = "
        + json.dumps(projection)
        + ";"
        + """
        const report = window.chartReport;
        report.dataset_results=[{dataset_key:"TestDataset", validity:"complete",
          evidence_status:"verified",baseline_comparison:report.baseline_comparison,
          summary:{...report.summary,expected_samples:6},
          process_metrics:metrics.process_metrics}];
        const original=window.fetch;
        window.fetch=async url=>{
          if(!String(url).includes("process-metrics/cases"))return original(url);
          const params=new URL(url,location.href).searchParams;
          const start=Number(params.get('offset'));
          const items=metrics.process_cases.slice(start,start+Number(params.get('limit')))
             .map(row=>({...row,usage:row.selected}));
          return new Response(JSON.stringify({data:{total:6,items}}));
        };
        """
    )
    page.goto(url + "/#report/chart-fixture?process=TestDataset")
    table = page.locator(".process-table")
    chart = page.get_by_role("region", name="每例 Token 构成")
    expect(table).to_contain_text("分词结果与原生计数不一致")
    page.get_by_label("每页样本数").select_option("5")
    expect(table.locator("tbody tr")).to_have_count(5)
    expect(chart).to_contain_text("思考 12 · 正文 18 · 其他 6")
    page.locator(".process-pages").get_by_role("button", name="下一页").click()
    expect(table.locator("tbody tr")).to_have_count(1)
    expect(table.locator(".verified-subtotal")).to_have_text(["2*", "3*", "1*"])
    expect(chart).to_contain_text("6/12 轮 · 50%")
    expect(chart).to_contain_text("思考 12 · 正文 18 · 其他 6")
    expect(page.locator(".process-bins")).to_contain_text("6")


@pytest.mark.parametrize("partial", [False, True])
def test_native_selection_drilldown(browser_page, partial):
    """Use the two real CPU beam-search records, with browser transport mocked."""
    from autoeval.reporting.reports import case_page
    from autoeval.reporting.unified_outputs import parse_output

    page, url, artifacts = browser_page
    fixture = Path(__file__).parents[1] / "fixtures/process_metrics/qwen_cpu.json"
    run = json.loads(fixture.read_bytes())
    body = run["llm"]["output"]
    ids = run["plan"]["arithmetic"]
    if partial:
        del body["best_of_n"]["samples"][ids[0]]
    _, summary = parse_output(json.dumps(body).encode(), {"arithmetic": ids}, "arithmetic")
    task = {
        "dataset": "arithmetic",
        "samples": [{"sample_id": key} for key in ids],
        "compilation": {"config": {"params": {"best_of_n": run["policy"]}}},
    }
    result = project(task, summary, body)
    pages = {
        key: case_page(result["process_cases"], "selected", "total", "desc", None, None, outcome=key)
        for key in ("all", "selection_verified", "selection_correct", "selection_wrong")
    }
    page.add_init_script(
        Path(__file__).with_name("charts.js").read_text(encoding="utf8")
        + "const native = "
        + json.dumps({"pages": pages, "metrics": result["process_metrics"], "summary": summary})
        + """
        ;const report = window.chartReport;
        report.dataset_results = [{dataset_key:"arithmetic", evidence_status:"verified",
          validity:"complete", baseline_comparison:report.baseline_comparison,
          summary:native.summary, process_metrics:native.metrics}];
        const original=window.fetch;
        window.fetch=async url=>{
          if(!String(url).includes("process-metrics/cases"))return original(url);
          const params = new URL(url,location.href).searchParams;
          const items = native.pages[params.get("outcome") || "all"];
          return new Response(JSON.stringify({data:{items,total:items.length}}));
        };
        """
    )
    page.goto(url + "/#report/chart-fixture?process=arithmetic")
    card = page.locator(".process-stat").filter(has_text="选优准确率")
    expect(card.locator("strong")).to_have_text("选优证据不全" if partial else "50%")
    if partial:
        expect(card).to_contain_text("覆盖 1/2")
        expect(card).not_to_contain_text("0/1")
        card.screenshot(path=artifacts / "partial-selection.png")
    card.get_by_role("button").click()
    result_filter = page.get_by_label("样本结果")
    expect(result_filter).to_have_value("selection_verified")
    rows = page.locator(".process-table tbody tr")
    expect(rows).to_have_count(1 if partial else 2)
    result_filter.select_option("selection_wrong")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("错误")
    rows.get_by_role("button", name="查看详情").click()
    dialog = page.get_by_role("dialog", name="样本详情")
    expect(dialog).to_contain_text("选中 ID 0 · 错误")
    expect(dialog).to_contain_text(run["policy"]["selector_version"])
    expect(dialog).to_contain_text("排名分")
    if not partial:
        dialog.screenshot(path=artifacts / "native-selection.png")
