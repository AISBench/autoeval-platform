# AutoEval 1.0.3 本地界面导览

前端版本 **1.0.3**，取图使用源码提交 `83bd47ab9eb6f37eb99e7d0a0e526bb90194f5bc` 的前端和本次交付的浏览器夹具。以下画面均由本地 Vite 与 Chrome 实际渲染，页面中的服务、任务、分数和费用提示使用模拟接口数据。真实测评结果请查[历史验收记录](../README.md#历史验收记录)。

## 从配置登记到提交

首页的最近任务与报告指向示例模型 `AutoEval-Demo`。精度示例使用 GPQA 的 4 个 Lite 样本，清单 ID 为 `gpqa-lite`。

![1.0.3 首页与当前工作空间的示例记录](screenshots/home.png)

在测评配置或数据工作台打开标准仓输入，检查导入预览中的模型、数据集、提交及参数差异，再确认登记。在控制台的「管理模型服务」中选择模型、版本和服务来源，填写推理端点与部署的模型名，保存后可直接用于测评。

![GPQA 标准配置的导入预览和参数差异](screenshots/config.png)

![为 AutoEval-Demo 登记本地模型服务](screenshots/model-service.png)

精度页选择执行配置、样本清单和候选 SSH 节点。资源检查通过后提交。示例验证了检查受阻时无法提交，以及取消选择数据集后原检查失效。

![GPQA Lite 配置、预检和精度提交入口](screenshots/accuracy.png)

性能测评单独提交。图中为 AgentX 的 smoke 配置，两档会话并发分别为 1 和 4，每档 60 秒。回归也覆盖普通推理的输入长度、输出上限、并发和请求数。

![AgentX 的负载设置与环境预检结果](screenshots/performance.png)

## 从任务查看结果与证据

示例任务 ID 为 `task`。完成页面可查看 GPQA 的样本记录并打开报告。重试图演示同一任务被取消时的页面状态，在确认弹窗中核对数据集和样本 `GPQA · q2`。

![完成状态的任务、样本记录和报告入口](screenshots/task.png)

![取消状态下重试 GPQA 样本 q2 的确认弹窗](screenshots/retry.png)

报告 `report-demo` 展示 4 个样本的示例准确率 75%，其中 q2 判分为 0，另三个样本各得 1 分。示例基线为 50%。执行成功数和判分准确率分别展示。在「数据集结果 → 查看详情 → 报告证据」点击读取，可核对该报告的样本与清单标识。

![GPQA 的示例准确率与可比基线](screenshots/report.png)

![读取 report-demo 的模拟证据](screenshots/evidence.png)

## 评审与发布

在数据工作台的「报告评审入榜」提名报告，核对候选成绩、填写依据并批准。模拟接口返回符合提名条件的报告状态，让读者可以操作完整评审流程。进入榜单后可通过「来源报告」返回同一个 `report-demo`。

![待评审的 GPQA 成绩与评审依据](screenshots/review.png)

![发布后的示例成绩和来源报告入口](screenshots/leaderboard.png)

## 复现截图

使用本次交付的测试文件。在仓库根目录打开 PowerShell，运行 `cd frontend`、`npm ci`、`npm run dev`。在第二个终端从仓库根运行以下命令。浏览器默认视口为 1440 × 1000，较长页面保存整页图。

```powershell
cd backend
uv sync --locked --python 3.12
uv run playwright install chromium
$env:AE_BROWSER_TEST = '1'
$env:AE_BROWSER_URL = 'http://127.0.0.1:5173'
uv run pytest -q -rs tests/browser_checks
```

也可用 `AE_CHROME_PATH` 指向已安装的 Chrome。保持额外的真实 API 与诊断提交开关关闭即可复现模拟演示。输出位于仓库的 `.screenshots/browser-checks/` 或 `AE_BROWSER_ARTIFACT_DIR`。本页选用其中 11 张具名截图；重新交付前核对首页版本、可见文字和报告回链，再复制到本页的 `screenshots/`。[浏览器测试说明](../../backend/tests/browser_checks/README.md)

## 验收记录

2026-12-09 在本地 Windows 环境验收（Asia/Shanghai）。模拟前端使用回环端口 5193，真实只读前端使用 5194 并代理本轮独立 API；复现时可使用上文的默认端口。精简前从干净的源提交收集 **969 项**，含顶层 133 个测试模块和浏览器目录 20 个模块。精简后收集 **121 项**，顶层 18 个模块、浏览器目录 8 个模块。下表列出各次运行。离线运行与固定产物抽查通过的用例也在 PostgreSQL 回归中运行。

| 检查 | 实际结果 | 前置条件与证据范围 |
| --- | --- | --- |
| 后端依赖、Ruff 和迁移 | 通过 | Python 3.12，锁定依赖，独立 PostgreSQL 16.6，Alembic 升级至 head |
| 默认离线 pytest | **85 通过，36 跳过，0 失败** | 未启用数据库、浏览器和跨服务专项；需要数据库的恢复用例按前置条件跳过 |
| 与 PR 同配置的 pytest | **97 通过，24 跳过，0 失败** | 仅启用 `AE_CORE_POSTGRES_TEST=1`。17 个浏览器用例和 7 个额外基础设施用例由各自开关控制 |
| 固定产物解析抽查 | **5 通过** | 上游 GPQA / DeepSWE 样例、合法零分与缺失诊断、AISBench 性能原生输出与 smoke 缺测 |
| 前端边界和构建 | 通过 | `npm ci`、`npm run check:boundaries`、`npm run build`；Vite 提示一个产物超过 500 kB |
| 模拟浏览器 | **15 通过，2 跳过，0 失败** | 本地 Vite 与 Chrome。真实只读页面另行运行；固定产物诊断提交需要受保护配置 |
| 归档与重试协议 | **4 通过** | 独立 PostgreSQL 与 Moto 的 S3 协议端点。核对归档原文、重复写入、单 Case 实际派发和两个中断状态下的证据恢复 |
| 真实本地 API 只读浏览器 | **1 通过** | 独立 FastAPI 与 Vite，读取临时 PostgreSQL 内已有的固定产物报告，完成任务、报告和数据集详情导航 |
| 真实模型测评 | 本次未运行 | GPQA、AutomationBench 与性能 smoke 的历史真机证据见[交付索引](../README.md) |

各模块按主要业务目标归入一行，跨流程用例只计一次。精度行包含固定产物与原生数据流水线，报告行包含实际本地 API 的只读导航。[用例与运行条件](../../backend/tests/README.md)

| 核心流程 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| 配置与模型服务登记 | 25 | 0 | 0 |
| 精度提交、预检与任务流水线 | 27 | 0 | 4 |
| 普通推理与 AgentX 性能测评 | 13 | 0 | 0 |
| 取消恢复、续跑与单 Case 重试 | 21 | 0 | 0 |
| 报告、证据与榜单 | 31 | 0 | 0 |

按 pytest 用例标识合并以上运行，**117 项通过，4 项因前置条件跳过，最终失败 0 项**。剩余 4 项分别为：

- `test_evaluation_pipeline_live.py` 的 1 项需要导入的原生 GPQA 数据及运行中的 Temporal 工作流服务。
- `test_fixture_pipeline.py` 的 2 项分别需要受保护的固定产物提交配置，以及已经归档、可回读的源产物。
- `browser_checks/test_fixture_pipeline_live.py` 的 1 项需要同一诊断配置、执行 Worker 与显式诊断提交开关。

### 已删除文档

下表文件均位于原 `docs/` 目录。

| 已删除文件 | 当前入口 |
| --- | --- |
| `readme-history-2026-11-17.md`、`backend-readme-history-2026-11-17.md` | [根 README](../../README.md) · [后端说明](../../backend/README.md) |
| `platform-only-upgrade-1a32797.md`、`platform-only-upgrade-4ddc14d.md` | [平台升级手册](../../docs/operations/platform-update.md) |
| `intranet-deployment-preflight-2026-11-13.md`、`intranet-deployment-progress-2026-11-13.md` | [同次内网部署的最终验收](../../docs/operations/records/intranet-deployment-validation-2026-11-13.md) |
| `unified-integration-readiness.md` | [统一输出接入](../../docs/integrations/unified-output-integration.md) |

仓库文档的本地链接、标题锚点和交付图片已核对。归档模卡的阅读版可打开配图、许可证和补充说明。复核历史成绩时，按证据索引里的文件名与 SHA-256 读取采集原文。[模卡与证据索引](../../docs/official-data/2026-11-11/latest-models/README.md)
