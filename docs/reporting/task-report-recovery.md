# 任务报告与恢复归档

## 业务约束

一次任务保留追加式报告版本，只有一份当前报告；`evaluation_report.version` 是报告版本，`execution_round` 是成绩所属的真实执行轮次。task-report.v2 内的 datasets 分别保存各数据集冻结参数、成绩、标准基线来源和证据引用；单数据集顶层 accuracy（含完整与续跑报告）均按各 repeat 的预期样本数加权汇总，多数据集仍为 null；任务详情“判分准确率”和报告“数据集结果”表同步展示加权、失败样本计零或原生总分说明。原 gpqa-report.v1、planned-report.v1 继续可读。

已观测到的失败 Case 在预期样本完整（`missing_cases = 0`）且所有工具均为单次尝试（每个冻结样本恰好一条 `attempt = 1`）时按 0 分计入准确性，包括全部样本失败的 `validity = failed` 场景；使用“成功 Case 得分总和 / 预期样本数”计算，并标记 `metric_conversion = failed_as_zero_case_accuracy` 与 `failed_samples_scored_zero = true`。`validity` 保留 partial / failed，失败 / 成功 / 预期样本数与 `upstream_total_score` 保留。缺测样本不补零，多 trial、同一样本多次尝试、attempt-group 与 DeepSWE `apply_failed` 保持原口径。可核验的 AISBench 原生汇总优先使用 `verified_native_summary`。报告完整性校验只信任带归档且重放成功的分组，按同一口径重放并核对顶层加权总分，同时兼容旧报告顶层空分；无修订重投沿用旧报告口径并返回原报告。

原始状态事件、Case 尝试、UnifiedCollection 不改写。明确执行恢复完成操作时，追加 results_recovered 事件保存旧状态和旧数据集摘要，再更新当前状态与监控投影。result_archive_revision 追加保存恢复结果，记录父归档 UUID / SHA-256、原快照哈希、恢复原因、操作者、方法版本以及每份评分源文件的 SHA-256。修订表示对同一次执行的证据恢复，不新增测评尝试。

恢复要求终态任务、样本身份 / trial 名称 / 结束时间一致，两份原生 accuracy 一致且无执行异常。拒绝缺失、额外 trial、来源哈希不一致、修改原执行事实。Harbor 未知 token 保持 null。DeepSWE 挂载恢复沿用同一 `scored_summary` 计分口径：无缺测的部分执行失败按 0 分计入并标记 `failed_as_zero_case_accuracy`，全部失败（`validity = failed`）、缺测或 `apply_failed` 仍拒绝。

报告发布显式选择修订 UUID，同内容重复发布幂等。已发布报告保持不可变。对已有首轮报告追加恢复版本时，必须提供当前报告的 SHA-256。平台保留原报告及其他测评的归档，只更新所选测评的证据与得分。已进入后续执行轮次的报告不能用首轮原始产物恢复。

## Badcase 对比与导出

从任务进入时默认读取当前报告。从报告详情进入时，对比、详情、审批和导出使用页面对应的报告 ID。`badcase-comparison` 和 `badcase-case` 的查询参数、`badcase-export` 的请求体均支持可选的 `report_id`，报告必须属于该任务。

历史对比兼容 task-report.v2 与历史 gpqa-report.v1、planned-report.v1、planned-run.v1 报告：旧快照按冻结 inputs.tasks 投影为单子任务上下文，多子任务历史报告分别匹配各自子任务的标准配置身份与数据集；历史候选直接从 RunSnapshot.canonical_body 构建并按当前报告数据集与子任务审核状态预筛选，再批量查询未缓存的标准配置身份，不再先读取全部历史报告正文。历史匹配按当前标准配置判定：standard_config.json 的 SHA-256（缺失摘要时按 UTF-8 原文计算，无法取得可靠摘要则不参与匹配）、source_model 与 benchmark/dataset 一致即可比较，不再比较 target_id、服务器地址或 concurrency；只有当前报告版本（is_current）、完整（validity=complete）、真实执行（execution_origin=real）且已审核（approved）的历史测量参与，待审核（pending）需先确认有效历史，已撤销（revoked）不参与；同一报告中已审核的重复测评作为独立测量分别计入样本历史。已审核历史优先按该报告版本的 archive/case_index 取分与 attempt，仅无归档或归档不可用的旧格式回退 case_execution_record 首轮记录；历史条目保留当次 remote_model 与解析后的 repeat_index。历史条目携带审核状态，报告数与有效历史数分别统计。

历史审核按子任务粒度记录在 evaluation_report.subtask_reviews（dataset_key + repeat_index），读取历史时优先使用子任务状态，旧报告无子任务记录时回退报告级 review_status；同一报告内已审核的重复测评分别作为独立测量计入样本历史；报告级 review_status 仅作为聚合状态（全部 approved/revoked 才为 approved/revoked，其余为 pending）。`POST /reports/{id}/review` 增加可选 `dataset_key`、`repeat_index`：多子任务报告必须同时指定 `dataset_key` 和 `repeat_index`（否则 409 且不写入），单子任务报告可沿用旧的不带子任务参数调用；`pending` 子任务可直接排除为 `revoked`。报告详情根据已保存摘要与子任务身份提供逐子任务撤销/排除入口（不依赖 Badcase 归档可读），确认有效历史仍要求证据校验通过；Badcase 子任务卡片也提供逐个子任务确认/撤销/排除操作。对比路径增加历史 section 缓存、轻量 section case 缓存（剔除原始推理/轨迹大字段并受条数与总字节预算约束，详情和导出按需读取完整原文）、标准配置身份缓存与按数据集/标准身份复用的历史结果缓存，并并行执行当前报告校验与历史候选索引构建。

同一任务包含多个数据集或重复测评时，对比接口按子任务返回 `dataset_key`、`report_summary`、`history_coverage` 及历史审核统计；页面提供子任务总览对比卡片、可疑度分布条与配置摘要，并可点击筛选明细。同一子任务内的各次重复测评分别计入样本历史，报告数按报告 ID 去重。导出分析包时重复测评的历史证据目录为 `history/<报告 ID>-repeat-<测评序号>/`，单次测评沿用原路径；多子任务 case 目录带子任务前缀避免同名样本碰撞，manifest.json 的 `subtasks` 记录各子任务摘要。

## 本地部署与恢复入口

先备份目标数据库和对象，再应用新增迁移：

```powershell
cd backend
uv run alembic upgrade head
```

迁移仅新增 result_archive_revision。迁移环境先注册 FK 依赖，修复从旧版本升级时 ORM DDL 推导出 NullType 的问题，不改写旧迁移。

由受保护文件提供本次 trial -> {result.json: 原文, verifier/reward.json: 原文} 映射，不能填写人工成绩。运行环境使用已有数据库 / S3 配置：

```text
python -m autoeval.reporting.recover_results RUN_UUID /protected/native-score-files.json --reason "原始评分证据因内联额度丢失，从同次 Harbor 产物恢复"
```

AutomationBench 在同一任务内测评多次时，原生成绩恢复和 `autoeval.reporting.trace_recovery` 都需要传入 `--repeat-index`。序号从 1 开始，单次测评可省略。以下命令为第 2 次测评追加恢复版本，使用当前首轮报告的哈希校验来源。

```powershell
python -m autoeval.reporting.recover_results RUN_UUID /protected/second-trial.json --repeat-index 2 --expected-report-sha256 CURRENT_REPORT_SHA256 --reason "恢复第 2 次测评的原生证据"
```

命令不启动执行器、不调用模型、不更新任务终态；从原始 raw_result 对象核对输入，先追加 AutomationBench 修订，再为任务所有数据集生成一份报告。事务失败时回滚数据库；已上传的内容寻址对象不会引用为有效报告，后续重试可复用。

## AISBench 原生总分回补

迁移 `0050_report_execution_round` 将报告版本与执行轮次分开，避免为首轮追加报告版本后占用未来的续跑轮次。已有报告的 `execution_round` 按原 version 回填，旧 ID、对象和核验规则不变。

对于已有原始统一结果、但旧报告仅因部分 Case 失败而没有成绩的任务，可在 API 环境执行内部命令：

```text
python -m autoeval.reporting.recover_results RUN_UUID --republish-native-summary --expected-report-sha256 OLD_REPORT_SHA256 --reason "读取同次 AISBench 原生汇总，追加失败任务准确率报告"
```

该模式只接受 failed 终态、原始首轮、单数据集和 original 归档；存在后续执行轮次时拒绝回写。llm_accuracy 使用原生 `raw_accuracy`，Harbor 使用原生 `avg_score` 对应的 `total_score`，两者都必须与冻结清单、Case 分布和原生计数一致。只有 predictions 而没有可核验原生汇总时不出总分。

命令追加当前报告并记录旧报告 ID/SHA、原统一结果 SHA、原因和方法版本；相同输入重复执行幂等。它不从日志或 CSV 读取人工可改写的成绩，不启动执行器、适配器或模型，不新增 Case 尝试，也不改变失败状态、partial validity、异常 Case 空分、榜单或有效历史审批规则。

## 已取消的 DeepSWE 作业恢复

SSH 作业的统一结果先于可选文件预览入库。报告管理、任务详情和榜单按两位小数显示成绩，报告证据保留原始数值。

首轮单数据集任务因 `recorded_container_missing` 取消、旧报告没有结果归档时，可以使用原 SSH 节点的持久化输出恢复。在完成目标库与对象存储备份后，为一次性恢复进程提供平台 API 环境，并将原节点的 `/data/autoeval/outputs/<run_uuid>` **按相同绝对路径只读挂载**。目录应包含子作业目录和同级隐藏归属回执。取原始报告完整 SHA-256，然后从后端环境执行：

```text
python -m autoeval.reporting.recover_results RUN_UUID --recover-mounted-output --expected-report-sha256 OLD_REPORT_SHA256 --reason "从同一次 DeepSWE 作业的持久化输出恢复"
```

恢复核对数据库登记的路径、归属回执、冻结样本及结构化评分，按原轮次归档 Case 并追加报告。原任务保持已取消，旧报告可按 ID 查阅。缺少统一结果、存在后续轮次或不能核验成绩时，事务回滚。核对新报告的证据状态、已归档样本数及准确率后，可移除恢复进程的只读挂载。

## 查询和页面

- `/reports`、`/reports/{id}`：一任务一行，dataset_results 返回各数据集成绩及独立基线比较。
- `/evaluation-tasks/{id}/report`：优先读取正式任务报告；旧任务兼容原归档。
- `/runs/{id}/monitor/log?dataset_key=...`：按数据集查询日志，多数据集不传筛选返回 409，避免任取一份日志。
- `/runs/{id}/case-executions?dataset_key=...`：原始 Case 历史不变。
- `/runs/{id}/result-revisions` 和 `/runs/{id}/result-revisions/{revision}/cases`：显式查看恢复版本，支持分页、数据集、样本及状态筛选。
- 任务与报告页面均提供 Case 数据集筛选和原始 / 恢复证据切换；恢复证据展示父归档、文件哈希和来源，不伪造 Trace。
- 候选榜单按每个数据集的冻结条件独立分组；同一报告可包含多个数据集候选，无综合分。人工提名使用 `report-{报告UUID}:{dataset_key}` 区分同报告数据集，正式审批流程保持不变。

## 验证范围（2026-11-18）

本地 PostgreSQL 16.6：迁移通过；事务内恢复 / 发布、重复导入唯一性、拒绝覆盖正式报告、保留旧状态与归档通过，测试记录最终回滚。对象存储在此项数据库测试中使用受控替身。

本地浏览器：固定产物验证多数据集报告图表、Case 数据集筛选、恢复版本选择通过，无模型调用。服务器现有真实产物只读试算：600 条评分完整，1200 个评分文件哈希，349/600 = 58.1667%；未知 token 未填零。现已部署并写入正式恢复报告及两条已审批榜单；详见 [部署与恢复验收记录](records/task-report-recovery-deployment-2026-11-18.md)。

回补只增加报告版本，执行轮次仍为首轮。随后第一次单 Case 重试从首轮执行记录继承未选样本。任务详情保留每个数据集的实际执行状态；概览和数据集表中的准确率读取已校验报告，证据缺失或校验失败时显示「—」。

## SSH 任务执行结束后归档待重试

当执行器已有终态而数据集摘要含 `archive_pending` 时，保留该作业的 Runner 和输出挂载。核对冻结的作业 ID、容器 ID、终态回执和文件归属。隔离执行器的 `output/` 逻辑路径使用已登记的宿主机挂载，历史作业沿用原作业目录。

同一次执行活动内，归档失败后依次等待 4 秒、8 秒。连续确定性校验错误达到三次时暂停自动归档，临时错误会清零连续校验失败次数，重试间隔最多 300 秒。普通附件预览不可用时保留附件状态并继续归档评分；存储归属不匹配时拒绝归档。任务详情的数据集诊断显示重试或暂停原因。修复原因后，在确认该 Worker 上其他活动可安全交接的前提下切换 planning-execution Worker，让 Temporal 重试原执行活动。核对原 child 的样本、报告、对象哈希和环境回收后完成恢复。

归档暂停期间仍核对远端状态。若用户取消任务，确认远端已结束后再尝试一次归档。归档仍失败时，子任务记录为已取消，保留归档待处理诊断。隔离 Runner 按现有回收流程保存作业现场，保存失败时保留容器和租约等待回收重试。

## 报告列表与证据校验

报告管理和首页通过 `GET /api/autoeval/v1/reports?summary_only=true&evidence_check=deferred` 读取归档摘要。列表中的归档准确率对应报告生成时的成绩，证据状态为 `not_checked`（待校验）。详情和录入有效历史时会实时读取并核验证据。默认查询模式 `live` 返回当前校验结果，数据工作台继续使用该模式。列表还支持 `creator`（创建人登录名）和 `dataset`（数据集名称）筛选；`filters.creators` 与 `filters.datasets` 返回当前范围内的可选项，数据集名称取自归档摘要、冻结任务与根数据集标识；历史单数据集报告缺少归档摘要时，选项与筛选沿用列表显示名，按样本前缀推导为 GPQA-Diamond。
