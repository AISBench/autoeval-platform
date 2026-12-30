# 浏览器核心回归

从仓库根目录在第一个 PowerShell 启动 Vite。

```powershell
cd frontend
npm ci
npm run dev
```

在第二个 PowerShell 从仓库根目录进入 `backend/`。浏览器使用 Playwright Chromium，也可将 `AE_CHROME_PATH` 指向本机 Chrome 可执行文件。

```powershell
cd backend
uv sync --locked --python 3.12
uv run playwright install chromium
$env:AE_BROWSER_TEST = '1'
$env:AE_BROWSER_URL = 'http://127.0.0.1:5173'
uv run pytest -q -rs tests/browser_checks
```

默认浏览器环境仅允许回环前端。模拟用例拦截 API，操作覆盖标准输入预览与登记、模型服务登记、两类测评提交、样本重试、报告证据和评审。截图默认写到仓库根目录的 `.screenshots/browser-checks/`；可用 `AE_BROWSER_ARTIFACT_DIR` 指定独立输出目录。[交付导览取图步骤](../../../deliverables/v1.0.3/README.md)

| 可选检查 | 额外前置条件 |
| --- | --- |
| `test_custom_versions.py` 的 `test_deepswe_version_with_local_api`、`test_gpqa_picker_with_bound_versions` 和 `test_harbor_quality.py` | 另设 `AE_CORE_POSTGRES_TEST=1`，将 `AE_DATABASE_URL` 指向已迁移的临时 PostgreSQL。浏览器请求转给进程内 FastAPI，会向该库写入固定样本和测试报告。GPQA 用例验证版本选择、确认替换及留空版本名保存至已有配置，并回读原版本及新增版本。Pier 用例通过原编译专用的执行规则验证自定义版本保存、派生编译和资源预览。模型列表、节点、挂载、执行模板、外围页面或对象存储使用夹具，无需启动 Worker。 |
| `test_live_views.py` | `AE_BROWSER_LIVE_TEST=1`、本地真实 API、已迁移 PostgreSQL、可访问的对象存储和已有报告。无报告时跳过。 |
| `test_archived_process.py` | 同上，另设 `AE_PROCESS_REPORT_IDS` 为用英文逗号分隔的已有报告 UUID。逐页只读核对两种范围的样本集合、各维度分布、正式准确率和逐例质量指标。指定的每个版本都需要可读取的过程指标。对已绑定分词器且两阶段均成功的验收任务，可设 `AE_PROCESS_CHECK_STAGES=1`，核对监控接口、运行概览中的推理与判分计数及归档标记。 |
| `test_fixture_pipeline_live.py` | `AE_FIXTURE_PIPELINE_TEST=1`、已配置的固定产物、开发 API 和后台执行角色。该专项显式提交无模型诊断作业并等待报告。[固定产物验收步骤](../../../.skills/deploy-autoeval/references/acceptance-recovery.md) |

[核心测试与数据库专项](../README.md)
