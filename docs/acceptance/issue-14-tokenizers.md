# Issue 14 · 模型分词器管理复验

在[自动采集复验](issue-14-automation-live.md)使用的隔离 PostgreSQL 和持久化 S3 测试桶中读取已有 AutomationBench 真实产物。另建四份模拟任务和报告，保留来源记录。未配置进程分词器及历史回填索引，未调用模型、派发 SSH 作业或替换适配器镜像。

## 操作与核验

1. 通过模型登记接口建立 Flash 1017 测试身份。按[管理说明](../catalog/tokenizers.md)在 Chrome 上传 6,367,257 字节的真实分词器，绑定到模型版本 1017。使用平台提交时的绑定解析函数生成第一份快照，归档原始统一输出和作业文件。此时统一输出的输入和输出为缺失。
2. 给同一 JSON 末尾追加一个换行作为第二版，验证不同文件摘要的隔离。两个版本的词表相同，未验证不同词表的模型兼容性。在页面切换绑定后生成第二份快照，再发布两份报告。发布时由 Worker 的报告代码校验 S3 对象、脱敏事件、rollout 和轨迹。每份报告重复发布得到同一摘要，完整性核验为 `verified`。
3. 对照报告 API、过程明细归档和两个主题下的页面。两份报告各自保留版本、修订号和完整 SHA-256。正文和其他标为估算，推理按原生值计入思考，仅计一次。下表是**同一份** 21 轮真实产物的两次回放。

| 任务冻结版本 | 修订 | SHA-256 | 原生输入 | 原生输出 | 原生推理 | 正文估算 | 其他估算 | 总量 |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| flash-1017 | 1 | `c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b` | 1,010,504 | 32,475 | 25,267 | 486 | 6,722 | 1,042,979 |
| flash-1017-r2 | 2 | `4871b548b422633cdf6975bdca2cf156a1b0de6596432c6e3b54fe1309d9f4df` | 1,010,504 | 32,475 | 25,267 | 486 | 6,722 | 1,042,979 |

4. 回放另一个 16 轮样本，统一输出已有第一版估算，新任务绑定第二版且缺少复算所需事件。结果保留 837,963 输入、25,108 输出、18,257 原生推理和 863,071 总量。正文和其他估算缺失。回放失败样本时用量仍为空。两份均为 `insufficient_evidence`。

## 自动化验证

| 范围 | 结果 |
| --- | --- |
| 后端静态检查和默认测试 | `uv run --frozen ruff check .` 通过，`uv run --frozen pytest -q` 411 通过、57 跳过 |
| 临时数据库 | 新建 PostgreSQL 库，Alembic 升至 head 后启用 `AE_CORE_POSTGRES_TEST=1`，425 通过、43 跳过。包含模型版本绑定竞争、跨模型拒绝、重复提交和切换版本后的新任务。提交测试模拟资源预检、输入解析和 S3 写入 |
| 分词器与事件专项 | 67 通过，涵盖非法文件、超限、摘要损坏、无全局回退、跨版本重试和原生计数保留 |
| 前端 | 1.3.0 通过 `npm run check:boundaries` 和 `npm run build`，Vite 保留大包提示 |
| 浏览器 | Chrome 模拟接口上传、绑定与解绑 1 项通过。真实只读接口校验 1 项通过，包含四份新报告和一份旧报告的本版及累计分布，打开四份新报告的来源提示和样本详情。另在隔离环境实测上传及切换，默认紫色与金黄色均核对 |

在 `backend/` 下可用以下命令复跑专项。浏览器用例按[前置条件](../../backend/tests/browser_checks/README.md)设置本地前端、Chrome、`AE_BROWSER_TEST=1`、`AE_BROWSER_LIVE_TEST=1` 和 `AE_PROCESS_REPORT_IDS`（逗号分隔的本地报告 UUID）。默认跳过的外部服务、真实执行和其他浏览器专项未计入通过数。真实产物验收调用归档与发布函数，任务提交接口由独立的临时数据库测试覆盖。

```powershell
uv run --frozen pytest -q tests/reporting/test_tokenizer_assets.py tests/reporting/test_automation_backfill.py tests/configuration/test_targets.py
uv run --frozen pytest -q tests/browser_checks/test_tokenizer_catalog.py tests/browser_checks/test_archived_process.py
```
