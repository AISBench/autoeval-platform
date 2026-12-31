"""Exercise the model manager with browser-local API replies only."""

from playwright.sync_api import expect


def test_upload_bind_and_unbind(browser_page):
    page, url, _ = browser_page
    page.add_init_script("""(() => {
      const binding={model_version_id:"m-v",model_version:"1017",revision:0,tokenizer_id:null};
      const versions=[];
      window.fetch=async (input, init={})=>{
        const p=String(input);
        let data=[];
        if(p.includes("/auth/me")) data={id:"u",login:"admin",display_name:"Admin",role:"admin",provider:"local"};
        else if(p.includes("/system/capabilities")) data={data_workbench_enabled:true};
        else if(p.includes("/models/m/")) {
          if(init.method==="POST") {
            if(!p.endsWith("?version=r1") || !(init.body instanceof File)) throw Error("bad file");
            versions.push({id:"t",version:"r1",sha256:"a".repeat(64),size:init.body.size,created_at:"2026-01-01"});
          } else if(init.method==="PUT") {
            const body=JSON.parse(init.body);
            if(!p.endsWith("/versions/m-v/tokenizer") || body.expected_revision!==binding.revision)
              throw Error("bad binding");
            binding.tokenizer_id=body.tokenizer_id;
            binding.revision++;
          }
          data={versions,bindings:[binding]};
        } else if(p.includes("/models?")) data=[{id:"m",model_id:"deepseek-ai/DeepSeek-V4",name:"DeepSeek"}];
        return new Response(JSON.stringify({data,next_offset:null}),{headers:{"Content-Type":"application/json"}});
      };
    })()""")
    page.goto(url + "/#data-workbench")
    page.get_by_text("模型列表", exact=True).first.click()
    page.get_by_role("button", name="管理分词器").click()
    dialog = page.get_by_role("dialog", name="管理分词器")
    dialog.get_by_label("分词器版本号").fill("r1")
    dialog.get_by_label("分词器文件").set_input_files(
        {"name": "tokenizer.json", "mimeType": "application/json", "buffer": b"{}"}
    )
    dialog.get_by_role("button", name="上传版本").click()
    expect(dialog.get_by_text("未绑定", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="绑定 r1").click()
    expect(dialog.get_by_text("已绑定", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="解除绑定").click()
    expect(dialog.get_by_text("未绑定", exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name="绑定 r1")).to_be_visible()
