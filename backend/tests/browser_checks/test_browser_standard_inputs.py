"""Simulated input management only: all API writes intercepted before networking."""

import json
from pathlib import Path

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize("unified", [False, True], ids=["legacy", "unified"])
def test_standard_preview_import_mapping_and_compilation_drawers(browser_page, unified):
    page, url, artifacts = browser_page
    source = json.loads(
        (Path(__file__).parents[1] / "fixtures/standard_inputs/upstream.json").read_text(
            encoding="utf-8"
        )
    )
    page.add_init_script("window.unified=" + json.dumps(unified))
    page.add_init_script("window.standardBundle=" + json.dumps(source))
    page.add_init_script("""(() => {
      window.inputImported = false; window.compiledInput = null; window.snapshots = []; window.forbiddenCalls = [];
      const row = {id:'input-fixture',source_model:'AutoEval-Demo',benchmark:'GPQA_Diamond',
        revision:window.standardBundle.revision,sha256:'a'.repeat(64),startup_missing:false,
        mapping:{dataset:'GPQA',variant:'diamond'},locked_fields:{'params.max_out_len':262144},
        files:{'standard_config.json':{path:'fixture/GPQA_Diamond/standard_config.json',raw:'{}',sha256:'b'.repeat(64)}},
        changed_files:['standard_config.json'],field_changes:[{field:'params.max_out_len',before:64,after:262144,change:'modified'}]};
      window.fetch=async (input, init={})=>{
        const p=String(input); let data=[];
        if(p.includes('/runs') && init.method==='POST') {window.forbiddenCalls.push(p); throw Error('forbidden');}
        if(p.includes('/standard-inputs/sync-preview') || p.includes('/standard-inputs/preview'))
          data={bundle:window.standardBundle,sha256:'c'.repeat(64),entries:[row]};
        else if(p.includes('/standard-inputs/import')) {window.inputImported=true;data=[row];}
        else if(p.includes('/standard-inputs/input-fixture/autocomplete')) {
          data={candidate:{model_id:'model-1',target_id:'target-1',template_version:'auto.v1.fixture',template:{tool:'ais_bench',subcommand:'llm_accuracy',params:{max_out_len:262144}}},preview:{input_ready:false,blocking_reasons:['tool_root_missing'],field_sources:{'params.max_out_len':'standard-lock'},overrides:[]},template_source:'platform-standard-template.v1:fixture',notes:['预览不保存、不批准、不执行']};
        } else if(p.includes('/standard-inputs/input-fixture/compile')) {
          window.compiledInput=JSON.parse(init.body);
          const ready=!!window.compiledInput.target_id;
          data={id:ready?'ready':'incomplete',dataset:'GPQA',target_id:window.compiledInput.target_id,
            model_id:window.compiledInput.model_id,template_version:"auto.v1.fixture",
            input_ready:ready,blocking_reasons:ready?[]:['target_missing'],sha256:(ready?'d':'e').repeat(64),config:{tool:'ais_bench',subcommand:'llm_accuracy',params:{max_out_len:262144,execution:'docker'}},locked_fields:row.locked_fields,field_sources:{},overrides:[]};
          window.snapshots.unshift(data);
        } else if(p.includes('/standard-inputs/input-fixture')) data={...row,compilations:window.snapshots};
        else if(p.includes('/standard-inputs/filters')) data={revisions:[],models:[],datasets:[]};
        else if(p.includes('/planning/options')) data={compilations:window.snapshots,manifests:[],curves:[]};
        else if(p.includes('/ssh-resources')) data=window.unified ? [{id:'node', binding_key:'fixture', shared_image:{version:'v1',tool_root:'/opt/aisbench'}, datasets:{GPQA:{mounts:[{source:'/host/gpqa',target:'/data'}]}}}] : ['fixture-a','fixture-a-old','fixture-b'].map(id=>({id,binding_key:id,host:(id==='fixture-a-old'?'fixture-a':id)+'.test',username:'runner',port:22}));
        else if(p.includes('/standard-inputs')) data=window.inputImported?[{...row,latest_compilation:window.snapshots[0]}]:[];
        else if(p.includes('/auth/me')) data={id:'user-1',login:'fixture',display_name:'Fixture admin',role:'admin',provider:'local'};
        else if(p.includes('/system/capabilities')) data={evaluation_enabled:false,data_workbench_enabled:true};
        else if(p.includes('/models')) data=[{id:'model-1',model_id:'test/model',name:'Fixture'}];
        else if(p.includes('/target-bindings')) data=[{id:'target-1',model_id:'model-1',remote_model:'AutoEval-Demo',base_url:'https://example.com/v1'}];
        return new Response(JSON.stringify({data,next_offset:null}),{status:200,headers:{'Content-Type':'application/json'}});
      };
    })()""")
    from_console = not unified
    page.goto(url + ("/#console" if from_console else "/#data-workbench"))
    if from_console:
        page.get_by_label("规划模型服务", exact=True).click()
        page.get_by_text("AutoEval-Demo", exact=True).click()
        page.get_by_text("管理配置与清单 · 缺少配置时在此维护").click()
        page.get_by_role("button", name="配置标准", exact=True).click()
    else:
        page.get_by_role("button", name="标准仓输入", exact=True).click()
    expect(page.get_by_text("暂无标准仓输入版本", exact=True)).to_be_visible()
    page.get_by_role("button", name="同步预览", exact=True).click()
    expect(page.get_by_role("heading", name="导入预览")).to_be_visible()
    page.get_by_text("查看标准参数差异与原文", exact=True).click()
    expect(page.locator("pre.snapshot")).to_contain_text('"before": 64')
    if unified:
        page.get_by_role("heading", name="导入预览").scroll_into_view_if_needed()
        page.screenshot(path=artifacts / "config.png")
    page.get_by_role("button", name="确认登记输入版本").click()
    expect(page.get_by_text("标准输入已登记。", exact=True)).to_be_visible()
    page.get_by_role("button", name="查看输入详情", exact=True).click()
    expect(page.get_by_role("dialog", name="查看输入详情", exact=True)).to_contain_text(
        "标准参数 · 只读"
    )
    page.get_by_role("button", name="补全启动参数与模型映射").click()
    dialog = page.get_by_role("dialog", name="补全启动参数与模型映射", exact=True)
    dialog.get_by_role("button", name="从标准仓读取配置", exact=True).click()
    expect(dialog.get_by_role("region", name="自动补全预览")).to_contain_text("AISBench 源码目录")
    dialog.get_by_text("高级参数调整", exact=True).click()
    assert page.evaluate("window.compiledInput === null")
    dialog.get_by_label("平台模型", exact=True).select_option("model-1")
    dialog.get_by_label("模型服务", exact=True).select_option("target-1")
    dialog.get_by_label("允许调整的参数 JSON", exact=True).fill('{"params":{"max_num_workers":1}}')
    save = dialog.get_by_role("button", name="校验并保存输入快照")
    if unified:
        expect(dialog.get_by_role("button", name="规划执行资源")).to_have_count(0)
        expect(dialog.get_by_label("AISBench 源码目录")).to_have_value("/opt/aisbench")
        expect(dialog.get_by_label("数据集目录", exact=True)).to_have_value("/data")
        assert not dialog.get_by_label("AISBench 源码目录").is_editable()
    else:
        dialog.get_by_role("button", name="规划执行资源").click()
        first_host = "runner@fixture-a.test:22"
        for resource in [first_host, "fixture-b"]:
            dialog.get_by_role("checkbox", name=resource).check()
        dialog.get_by_role("button", name="完成选择").click()
        expect(dialog.get_by_label("fixture-b", exact=True)).to_have_value("/benchmark")
        expect(dialog.locator(".ssh-directory-row")).to_have_count(2)
        dialog.get_by_label(first_host, exact=True).fill("/other")
        expect(save).to_be_disabled()
        dialog.get_by_label(first_host, exact=True).fill("/benchmark")
        expect(save).to_be_enabled()
    body = dialog.locator(".input-editor-body")
    body.evaluate("el => el.scrollTop = el.scrollHeight")
    expect(save).to_be_in_viewport()
    expect(dialog.get_by_role("heading", name="补全启动参数与模型映射")).to_be_in_viewport()
    assert body.evaluate("el => el.scrollWidth <= el.clientWidth")
    dialog.get_by_label("数据集目录", exact=True).fill("/data")
    dialog.get_by_label("模型服务", exact=True).select_option("")
    save.click()
    expect(dialog.locator("footer")).to_contain_text("输入快照已保存。请补全")
    expect(dialog.get_by_role("listitem")).to_have_text("模型服务绑定")
    dialog.get_by_label("模型服务", exact=True).select_option("target-1")
    save.click()
    expect(dialog.locator("footer")).to_contain_text("输入快照已保存。请在控制台")
    expect(dialog.get_by_role("heading", name="输入字段校验通过")).to_be_visible()
    expect(dialog.get_by_role("heading", name="输入字段校验通过")).to_be_in_viewport()
    dialog.get_by_label("允许调整的参数 JSON", exact=True).fill('{"params":{}}')
    expect(dialog.get_by_role("heading", name="输入字段校验通过")).to_have_count(0)
    assert page.evaluate("window.compiledInput.model_id") == "model-1"
    if not unified:
        assert page.evaluate("window.compiledInput.resource_ids") == [
            "fixture-a",
            "fixture-a-old",
            "fixture-b",
        ]
    assert page.evaluate("window.compiledInput.adjustments.params.max_num_workers") == 1
    assert page.evaluate("window.forbiddenCalls.length") == 0
    assert "api_key" not in page.evaluate("JSON.stringify(window.compiledInput)")
    dialog.get_by_role("button", name="关闭补全启动参数与模型映射").click()
    page.get_by_text("历史编译快照（最近 20 条）", exact=True).click()
    expect(page.get_by_text("auto.v1.fixture · 待补全 · model-1", exact=True)).to_be_visible()
    expect(page.get_by_text("auto.v1.fixture · 输入齐备 · model-1", exact=True)).to_be_visible()
    page.get_by_role("button", name="关闭查看输入详情").click()
    expect(page.get_by_text("最近快照：输入齐备", exact=True)).to_be_visible()
    if from_console:
        page.get_by_role("button", name="关闭配置标准").click()
        page.get_by_label("启用 GPQA").check()
        expect(page.get_by_label("GPQA 执行配置")).to_have_value("ready")
