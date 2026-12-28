# 历史精度报告的过程指标回填

补充索引限本地开发和测试验收。`AE_ENVIRONMENT` 为 `development` 或 `test` 时，API 才按 `AE_PROCESS_BACKFILL_SHA256` 读取独立索引。预发和生产即使设置了摘要也不会读取该索引，报告内嵌的指标仍可用。AutomationBench 的 Harbor 和 Pier 归档均按试次、事件文件和摘要核对，证据不足或计数冲突时保留原有观测。

新提交的 AutomationBench 任务见[自动采集配置](../integrations/unified-output-integration.md#automationbench-新任务自动采集)。本命令仅用于历史报告。

适用于本地开发和测试环境。命令读取既有 PostgreSQL 记录和持久化 S3 归档，生成独立的过程指标索引。无需启动执行 Worker、连接推理服务、重跑样本或重新判分。原报告的 ID、版本、摘要、有效性、审核状态和基线逻辑保持不变。

## 准备

在 `backend/` 目录运行。复用本地 API 的 `AE_DATABASE_URL`、`AE_S3_ENDPOINT`、`AE_S3_BUCKET` 和对象存储凭据。先核对数据库与证据桶属于同一环境，保留已有 `.env`。仅支持 `AE_ENVIRONMENT=development` 或 `test`。生产环境拒绝生成并忽略读取开关。

- 数据库只需查询权限。命令使用 PostgreSQL 可重复读、只读事务。没有数据库迁移。
- 预览需要读取原归档。写入还需要在同一桶的 `process-backfill/v2/` 下读写对象，S3 服务须支持 `If-None-Match: *` 条件写入。
- 若已有 `AE_PROCESS_BACKFILL_SHA256`，先记录原值以便回退。生成命令不会自动改动 API 配置。

## 全版本扫描与增量核验

从 `backend/` 执行以下 PowerShell 命令。先在仓库外准备 JSON 映射。键为已核验的历史服务模型名，值含本机分词器文件和原始字节的 SHA-256。若无法核验历史映射，省略 `--tokenizer-map` 及其值。冻结快照优先，包括明确未绑定或对象不可读的情况。同名服务曾更换模型且无法区分时，不要建立别名映射。

```json
{"deepseek-flash":{"file":"D:/verified/1017.json","sha256":"c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b"}}
```

```powershell
$dir = 'D:/verified'
$old = $env:AE_PROCESS_BACKFILL_SHA256
$scan = @('--scan-all', '--enrich-existing', '--tokenizer-map', "$dir/map.json")
if ($old) { $scan += @('--base-index', $old) }
uv run --frozen python -m autoeval.reporting.process_backfill @scan --audit-output "$dir/preview.json"
if ($LASTEXITCODE -ne 0) { throw '先检查冲突与身份核验结果' }
# 核对 preview.md 和 preview.csv 后单独执行写入
uv run --frozen python -m autoeval.reporting.process_backfill @scan --apply --audit-output "$dir/applied.json"
if ($LASTEXITCODE -ne 0) { throw '停止切换' }
$next = (Get-Content "$dir/applied.json" -Raw -Encoding utf8 | ConvertFrom-Json).sha256
uv run --frozen python -m autoeval.reporting.process_backfill @scan --verify-index $next --audit-output "$dir/audit.json"
if ($LASTEXITCODE -ne 0) { throw '停止切换' }
```

- `--scan-all` 枚举所有报告版本，也计入旧版无 task_type 的精度报告。仅真实本地精度任务参与补充。原报告缺失、模拟或性能任务单列。已存在的索引默认取 API 同名环境设置，也可用 `--base-index` 指定。全量模式不能与 `--report-id` 合用。
- `--enrich-existing` 同时处理原报告内置指标和旧补充索引。对照报告、得分、样本、两种范围的尝试号、非空用量、指标覆盖及轮次。冲突或身份异常会使整批停止发布。原报告保留。不同报告或重复测评中同一份证据分别按版本展示，不能将清单直接相加作为实际费用。
- `--audit-output` 使用 .json 后缀。命令同时输出同名 CSV 和中文 Markdown。文件含内部报告标识，放在仓库外。读模式不会写数据库和对象存储。写模式按内容寻址并条件写入，已存在的对象也回读核验。再次用相同参数写入应得到同一摘要和 created=0。
- 仅传 `--verify-index <SHA>` 可独立核验已发布索引和逐例对象。不带映射时无法重新估算，完整复算需与写入时的参数保持一致。
- 切换前在独立 API 进程中设置 `AE_PROCESS_BACKFILL_SHA256=$next`，核对各版本成绩、审核、基线、榜单条件和两种范围的逐例分页。通过后让验收前端代理到该 API。回退时指回原 API，或恢复原进程的 `$old` 并重启。不要删除任一索引和证据对象。

## 单次预览和写入

```shell
uv run --frozen python -m autoeval.reporting.process_backfill
uv run --frozen python -m autoeval.reporting.process_backfill --apply
```

第一条只计算，第二条写入补充对象并按 SHA-256 回读。默认扫描本地真实任务的所有报告版本，包括非当前版本。可在两条命令后追加相同的 `--report-id <报告 UUID>`，多次指定可选择多个版本。**限定范围生成的是独立索引。** 切到该索引后，未选版本不会沿用另一份索引的补充内容。需要完整覆盖时重新生成全量索引。

检查末行 JSON 中的 `reports`（版本数）、`datasets`（数据集与测评序号分组数）、`counts`（各处理结果）、`created`（本次新写对象数）和 `sha256`（索引摘要）。预览的 `created` 为 0。相同输入重复执行时摘要相同，已有对象校验通过后复用。预览后若数据有变，核对写入结果后再启用。

| 输出 | 含义与排查 |
| --- | --- |
| `projected` | 至少一个分组生成了补充指标 |
| `no_eligible_cases` | 没有可用样本、分组没有归档或已有原生过程指标 |
| `unsupported` | 性能报告或不支持的类型 |
| `missing` / `unavailable` | 原始对象缺失或存储暂时不可访问，先检查证据桶和读权限 |
| `invalid` / `snapshot_mismatch` / `invalid_evidence` | 原报告、冻结快照、样本身份、历史尝试或证据结构无法核验 |

跳过的版本会打印 ID 和原因。若只有部分版本成功，索引仅包含成功版本。没有可回填版本时返回非零退出码。写入中断后，可核实环境再重试。已有索引继续生效，无需删除对象。

## AutomationBench 作业事件

默认扫描也会核对 AutomationBench 的 Harbor 试次。若旧版统一输出缺少用量，命令会在同一任务、报告生成时间以内的 `job-outputs` 归档中查找唯一对应的 `agent/events.jsonl`。无须提供模型地址。仅凭完整事件就能恢复原生输入、输出、推理 Token、轮次、结束原因以及有计时证据的推理耗时。判分耗时沿用 verifier 计时。

若还需要拆分输出，在确认模型别名与分词器的实际对应关系后，传入 `--automation-tokenizer MODEL SHA256 FILE`。以下是本次历史环境的示例。请将路径替换为本机已有的 [DeepSeek V4.1 Flash 1017 分词器](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017/blob/08c8657f02291e11b6f6b63e0e16014f8e748518/tokenizer.json)。仅当依赖已缓存时使用 `--offline`。

```powershell
$file = 'D:\tokenizers\1017.json'
$sha = 'c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b'
$options = @('--automation-tokenizer', 'deepseek-flash', $sha, $file)
uv run --frozen --offline --with tokenizers==0.23.3 python -m autoeval.reporting.process_backfill @options
# 核对预览的版本范围、分组计数与摘要后执行
uv run --frozen --offline --with tokenizers==0.23.3 python -m autoeval.reporting.process_backfill @options --apply
```

- 文件摘要不符或分词器启用了截断、填充时终止。仅对模型名一致、通道清晰且思考文本分词数与原生推理计数相符的轮次估算正文。全部轮次通过后，思考复用原生推理计数，其他用量取输出扣除思考与正文的余量。正文和其他标为估算，不改变总 Token。未绑定时保留原生指标。
- 末行 `automationbench.groups` 为进入索引的分组数，`without_events` 为未补入事件的分组数。`original` 和 `redacted` 分别按采纳的原始和脱敏试次计数，含历史尝试。计数为零的字段可能省略。
- `original` 要求事件摘要与 `completion.json` 一致。`redacted` 要求独立存储的文件通过归档长度和摘要校验，脱敏标记仅位于请求提示或工具结果，并核对 rollout 用量、轮次及两处独立记录中的逐轮正文和推理通道。两类均核对任务、试次、模型、事件序号、请求响应配对和终止事件。分组的 `automation_evidence` 保留清单与事件摘要，脱敏件不能证明原文件逐字节相同。
- 缺少结束记录、证据冲突、重复匹配或文件损坏时不使用该事件包。失败尝试缺少用量时，重试成功版可显示本版选中用量，累计用量仍可能显示「未采集」。保留失败记录，勿以成功版替换。

详见[真实回填复验](../acceptance/issue-14-automationbench.md)。在 `backend/` 运行 `uv run --frozen pytest -q tests/reporting/test_automation_backfill.py tests/reporting/test_process_backfill.py` 可验证回填及兼容性。

## 在隔离副本核对增量

1. 复制数据库和证据桶，固定原索引摘要。对同一批报告分别保留预览、写入、核验和重复写入的审计文件。每次使用不同的 `--audit-output` 路径。
2. 逐项比较覆盖和数值。报告的「完整恢复」「部分恢复」说明可生成的补充内容，实际新增观测看各指标的 `restored`。按范围和维度相加会重复涉及同一 Case。
3. 需要对照从零重建时，在独立进程清空 `AE_PROCESS_BACKFILL_SHA256` 并省略 `--base-index`。原报告内嵌指标仍保留。旧索引可能含有当前归档无法恢复的证据，核对差异前不要替换它。
4. 在隔离 API 分别加载旧、新、旧三个配置。每次重启后逐版本读取报告，分页取完 selected 和 cumulative。核对原报告摘要、正式成绩、审核和基线，回退后复核两种范围的逐例摘要。缺原对象的记录单列。

[63 份报告的隔离核验结果](../acceptance/issue-14-all.md#隔离回填与恢复验收)

## 启用与回退

把 **写入命令** 返回的 64 位小写十六进制 `sha256` 设为本地 API 进程的 `AE_PROCESS_BACKFILL_SHA256` 并重启 API。以下 PowerShell 示例在当前终端启动 API，端口按本地前端代理配置选择。

```powershell
$env:AE_PROCESS_BACKFILL_SHA256 = '<索引摘要>'
uv run --frozen uvicorn autoeval.entrypoints.api:app --host 127.0.0.1 --port 8000
```

在报告管理打开原报告，点击「查看过程指标」。逐项核对准确率、样本数和覆盖，切换「本版选中用量」与「截至本版累计用量」，点分桶后查看详情。接口路径与统计规则见[过程指标字典](process-metrics.md)。

回退时恢复旧摘要或移除该环境变量并重启 API。如也在 `.env` 中设置了该项，需同步恢复。仅关闭进程读开关即可，保留已有对象。原报告自带的过程指标仍然可见。

## 证据边界

- 支持单数据集 `gpqa-report.v1`、`planned-report.v1` 和 `task-report.v2`。先校验原报告和快照。v1 使用冻结样本身份与已归档尝试，兼容旧 GPQA 编号。v2 使用本版选中归档，按数据集和测评序号区分。续跑历史仅纳入报告发布前已经归档且不超过本版样本选中尝试号的记录。无法补全尝试链时跳过。
- 只从原生预测记录的样本身份、时间、用量和成功状态一致的唯一匹配读取推理耗时。旧 CLI 的原生文件可能在报告发布后才封存，不能由它新增尝试。Harbor 校验试次身份后读取原生计数与判分计时。完整轨迹按 Agent 步骤计算，推理 Token 优先使用完整逐轮之和。旧工具导出的零用量需要原生计数佐证。缺失不补零。
- 补充对象包含样本标识、计数、状态、得分和诊断元数据，不复制提示、回答、思考原文或轨迹文件。API 只在核验原报告后读取指定索引。索引、报告关联或摘要无效时保留原展示，逐例对象损坏时逐例查询返回证据不可用。常规模式跳过内置指标。只有通过显式增量核验的分组会在读取时覆盖展示。
- [专项测试](../../backend/tests/reporting/test_process_backfill.py) 可用 `uv run --frozen pytest -q tests/reporting/test_process_backfill.py` 执行。真实数据核验范围见[验收记录](../acceptance/issue-14-process-metrics.md#历史报告回填复验)。

## 已内嵌过程指标的单数据集报告

`planned-report.v1` 可能已有 `process_section`。使用 `--scan-all --enrich-existing` 时，以原分组和已有补充索引共同校验。只读预览不会发布对象。新补充必须明确声明 `enrich_existing`，匹配原报告摘要、任务、数据集、测评序号、正式准确率和样本总数。未启用、校验失败或回退索引时，继续显示原有分组。重试后即使本次没有选中结果，仍按本报告时间上限复算此前消耗。未执行、无证据和真实零值分开处理。
