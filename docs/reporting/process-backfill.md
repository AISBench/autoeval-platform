# 历史精度报告的过程指标回填

适用于本地开发和测试环境。命令读取既有 PostgreSQL 记录和持久化 S3 归档，生成独立的过程指标索引。无需启动执行 Worker、连接推理服务、重跑样本或重新判分。原报告的 ID、版本、摘要、有效性、审核状态和基线逻辑保持不变。

## 准备

在 `backend/` 目录运行。复用本地 API 的 `AE_DATABASE_URL`、`AE_S3_ENDPOINT`、`AE_S3_BUCKET` 和对象存储凭据。先核对数据库与证据桶属于同一环境，保留已有 `.env`。仅支持 `AE_ENVIRONMENT=development` 或 `test`。生产环境拒绝生成并忽略读取开关。

- 数据库只需查询权限。命令使用 PostgreSQL 可重复读、只读事务。没有数据库迁移。
- 预览需要读取原归档。写入还需要在同一桶的 `process-backfill/v2/` 下读写对象，S3 服务须支持 `If-None-Match: *` 条件写入。
- 若已有 `AE_PROCESS_BACKFILL_SHA256`，先记录原值以便回退。生成命令不会自动改动 API 配置。

## 预览和写入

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
- 补充对象包含样本标识、计数、状态、得分和诊断元数据，不复制提示、回答、思考原文或轨迹文件。API 只在核验原报告后读取指定索引。索引、报告关联或摘要无效时保留原展示，逐例对象损坏时逐例查询返回证据不可用。新索引不替换报告内已有指标。
- [专项测试](../../backend/tests/reporting/test_process_backfill.py) 可用 `uv run --frozen pytest -q tests/reporting/test_process_backfill.py` 执行。真实数据核验范围见[验收记录](../acceptance/issue-14-process-metrics.md#历史报告回填复验)。
