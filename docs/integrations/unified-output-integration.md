# 新版标准输入与统一输出接入

本轮固定标准仓 `4d7e3620bb9a32011155defda33094777a3cd3c6`、适配器 `955089ab32ef696c231d628f5ad0d9da28f430c4`。测试夹具直接来自这些提交：原有六组标准加 MiniMax 三组标准，另含上游 GPQA 与 DeepSWE 输出样例。来源样例只用于契约验证，不导入为平台真实报告。上游仓库均为 Apache-2.0，来源为 SJTUyh/AutoEval-Standard 与 SJTUyh/AutoEval-Benchmark-Adaptor。

## 已实现

- 新版编译默认不生成 `--no-template`；Docker、容器、挂载等字段移入 `runtime_config`。旧版参数与不可变编译历史保留，新编译可显式选择旧提交。不会将旧配置原地升级。
- `adaptor_bridge.invocation` 生成独立提交键、作业目录及固定参数的调用计划；仅允许显式指定本作业输出目录收集，拒绝其他目录。它不连接服务器、不执行命令；尚未接到任务提交入口。
- 统一输出 v1 解析校验工具、子命令、case 数量、冻结样本身份、attempt、状态与数值类型，拒绝重复尝试和未知格式。Harbor 缺少 dataset 时必须提供冻结的默认数据集。
- 除 `ais_bench/harbor_agent` 外，统一输出也接受 `pier/pier_agent`（DeepSWE）。Pier 结果取自 `jobs/<job>/<trial>/result.json` 的 `verifier_result.rewards.reward`、`agent_result` token 与 `exception_info`；`tool` 与 `subcommand` 必须成对匹配。负数奖励、`apply_failed` 与尝试计数的判定口径与 Harbor Agent 相同。
- Harbor 的有限负奖励按 0 分记录，逐次尝试的 `score_raw` 保留原值，`diagnostics` 标记 `negative_reward`。上游聚合值按原值保存在 `upstream_total_score`。执行失败仍计入失败样本；预期清单完整且所有工具均为单次尝试（每个冻结样本恰好一条 `attempt = 1`）时，已观测失败样本在准确率中按 0 分计入（含全部失败的 `validity = failed`），缺测、多 trial / 同一样本多次尝试 / attempt-group 与 DeepSWE `apply_failed` 仍不补零。
- `archive_output` 对原文及逐尝试证据归档到对象存储；数据库记录索引、工具时间、token、诊断及原始分数来源。并发重复收集幂等，内容冲突拒绝；成功重试不覆盖旧失败。原文保留字节及 SHA-256。
- 平台 `created_at/finished_at` 是归档观测时间；`tool_metadata` 中的时间是工具报告值。缺失值保持空，时间异常仅作为诊断，不改变评分。token 合计包含当前收集的每次独立尝试，记录已知值与覆盖率；不跨多次收集叠加。
- 迁移 `0024_unified_outputs` 增加 case 元数据与不可变收集表，旧记录字段为 NULL。case 查询增加 `tool_metadata`；`GET /api/autoeval/v1/runs/{run_id}/unified-output` 返回最近一次收集摘要并重新验证原文证据，无收集返回 data=null。
- 任务 case 详情展示工具时间、耗时和 token；报告总览显示最近一次收集的 token 覆盖。原始报告、基线、榜单及门禁均不回写。上游分数保留为 `upstream_total_score`，初始解析标记 `metric_conversion=not_verified`；只有原始 `raw_accuracy/avg_score` 与冻结清单、Case 分布及原生计数核验一致时，才以 `verified_native_summary` 形成对应数据集的正式准确率。Harbor 多次尝试要求每个冻结样本收齐配置的试次数，并按全部试次核对原生错误数、奖励分布与平均分。已观测到的失败 Case 在预期样本完整（`missing_cases=0`）且所有工具均为单次尝试（每个冻结样本恰好一条 `attempt=1`）时按 0 分计入（含 `validity=failed` 的全失败场景），并以 `failed_as_zero_case_accuracy` 形成准确率，DeepSWE 挂载恢复沿用同一计分口径；缺测样本不会自动补零，也不会改成仅成功样本口径；多 trial、同一样本多次尝试、attempt-group 与 DeepSWE `apply_failed` 保持原口径。未核验来源、跨轮次合并结果和证据不可用结果仍不能作为正式成绩。
- Result Worker 注册 `collect_unified_output` 活动。活动只接受 run_id，从不可变快照读取 `unified_collection`，校验快照哈希、适配器版本与暂存对象归属，再归档；没有公开上传或直接运行适配器的前端接口。

DeepSWE 的 `harbor_agent` 样本若在同一 trial 的 `verifier/reward.json` 或 `result.json` 的 `verifier_result.rewards` 中报告 `apply_failed=1`，表示测试在应用补丁时中止。平台归档该次尝试及原生 reward，以 `DEEPSWE_VERIFIER_APPLY_FAILED` 标记失败，有效得分留空。报告仍按冻结清单检查完整性。正常运行测试得到的零分继续计分。续跑时会重新检查归档中的原生标记；已发布报告按发布时的计分口径校验。补丁应用失败的现场原因需结合该 trial 的补丁和 checkout 判断。

冻结快照的内部收集契约：

```json
{
  "unified_collection": {
    "adaptor_revision": "955089ab32ef696c231d628f5ad0d9da28f430c4",
    "collection_key": "attempt-1",
    "artifact": {"object_key": "unified-staging/<run_id>/unified_result.json", "sha256": "<原文字节SHA-256>"},
    "expected_cases": {"GPQA_diamond": ["<冻结清单样本ID>"]},
    "default_dataset": "GPQA_diamond"
  }
}
```

该契约是未来执行桥接写入新运行快照的输入，**不能修改历史快照补入**。已有 GPQA 工作流没有此字段，也没有自动调度该收集活动；旧路径不会因此改变。真实 AISBench/数据集标识到平台 manifest 的映射尚需联调锁定，不能从实际输出反推必测清单。

## 开放边界与待完成项

远程提交、SFTP 原生产物打包、工作流收集活动调度、取消与清理的真实适配器闭环尚未接通，不能称为远程执行已验收。需先提供 `179.214.2.3` 的端口、用户、批准指纹、目录、容器及受保护凭据路径，核实 AISBench 改造提交，再批准模型、样本范围与预算。仅有适配器提交号不能替代运行环境版本校验。当前不新增可执行任务入口，执行保持关闭。

task-plan 本轮不实现，继续显示“暂无可靠估算”。真实 GPQA、MMMU-Pro 和 DeepSWE 分别联调，不能用样例解析通过替代评分正确性或实际资源验收。

## 验证

从 `backend/` 运行 `uv run pytest -q -rs tests/reporting/test_unified_outputs.py tests/configuration/test_standard_inputs.py`，验证固定样本解析、尝试历史和配置契约。在已迁移的隔离 PostgreSQL 和测试 S3 上，归档专项目标为 `tests/reporting/test_unified_outputs.py::test_archive_idempotency_conflict_and_original_bytes`，启用条件见[核心测试说明](../../backend/tests/README.md)。

浏览器在本地 Vite 上运行 `uv run pytest -q tests/browser_checks/test_mocked_flows.py`，使用 `AE_BROWSER_TEST=1` 和本地前端 URL，验证报告图表、证据与样本明细导航。[浏览器检查](../../backend/tests/browser_checks/README.md)

## 精度过程指标扩展

[过程指标字典与查询](../reporting/process-metrics.md)列出可选字段、范围和历史语义。旧版统一输出可继续解析。相邻适配器仓库的新增能力需随工具镜像更新后才会进入远端执行链，本文开头的历史固定版本不包含这些扩展。

可在标准输入编译请求中显式传入 [process-adaptor.json](../../backend/tool-locks/process-adaptor.json) 的完整 `revision` 作为 `adaptor_revision`。默认编译版本不变。新版本支持 `--local`，执行环境需能从安装包的 direct_url.json 读取同一提交，否则预检返回 `process_adaptor_mismatch`。原生选优参数只允许在此版本编译。DeepSWE 的构建步骤见[过程指标候选镜像](deepswe/deepswe-task-deployment.md#过程指标候选镜像)。

AISBench LLM 预测行的 `data_abbr`、`uuid`、布尔 `success` 与 `prediction` 齐全时，适配器可读取 [generate 调用的 start_time 与 end_time](https://github.com/SJTUyh/benchmark/blob/698ff2d1e027c07df37bdd158b62aace2a41ae3b/ais_bench/benchmark/models/api_models/base_api.py#L435-L490)。计时包含请求准备、内部重试与响应处理，排除判分。显式 inference 字段优先，时间缺少时区或倒置则排除。单次响应的 `usage.completion_tokens_details` 或 `usage.output_tokens_details` 可补充 reasoning_tokens，两处冲突时留空。

- 单次尝试可附带 process，包含 total_tokens、reasoning_tokens、think_tokens、content_tokens、other_tokens、inference_seconds、judging_seconds、timeout 和 timeout_stage。缺失用量留空。Agent 轨迹按原生轮次先后提供 iterations，保留 id、input_tokens、output_tokens、reasoning_tokens 和 content_tokens，完整时声明 iterations_complete。
- generations 按生成 ID 保留 finish_reason。仅在有完整生成集合时声明 generations_complete。原始模型输出的分片仅在适配器内合并。采用 think-v1 模板时，上游提供同一次生成的 answer_fragments、token_offsets 和记录级 tokenizer_version。也可在适配器环境配置 AE_PROCESS_TOKENIZER_JSON、AE_PROCESS_TOKENIZER_VERSION 和可选 tokenizers 0.23.3 包进行本地分词。分词器版本须匹配。每次生成可用 iteration_id 关联迭代，non_answer_tokens 仅计与回答区域互斥的工具参数或控制符。仅对可靠对齐、分项合计匹配的结果输出估算，保留规则与分词器版本。禁止传入提示词、工具参数或引用示例作为回答区域。
- 原生选优由结果文件中的 best_of_n 提供 n、selector_version 和按样本 ID 索引的 samples。每例提供候选 ID 到正确性布尔值的 candidates 映射及 selected 候选 ID。冻结编译参数 params.best_of_n 必须有一致的 n 和 selector_version。没有该契约的工具保留缺失状态。
- [GPQA 断网束搜索](../../deploy/executors/aisbench/beam/README.md#从控制台提交-gpqa-首例)在判分前冻结 `sequence_scores` 和 `selected`，再判定两个候选的正确性。仅对选中答案调用独立的正式评分，结果 JSON 的 `accuracy` 由适配器转换成百分制 `summary.datasets[0].raw_accuracy`。单例报告按现有规则与 Case 分数交叉核验。两个候选的平均正确率不能用于正式计分。两条生成各自记录结束原因，输入按一次请求计，输出为两条序列的合计。
- 作业进度可提供 stages.inference、stages.judging。每项可附带 status、planned_ids 和 events，事件仅使用 sample_id、status。平台按冻结清单过滤，分别统计 succeeded、failed、timeout、cancelled 终态。推理状态不依据判分、归档或工具退出状态推断。

规划执行器核对预测文件摘要、数据集、切片 ID 及冻结清单。判分详情只接受唯一的 `results/<模型>/<数据集>.json`，逐例核对预测行的提示和原始回答，布尔判分为假也算完成。未提供应判清单时只显示完成数。旧版 GPQA CLI 的 `monitor-final.json` 和 `monitor-final.json.evaluation` 分别提供两阶段终态，需唯一匹配当前任务。只有状态时，逐例进度留空。

[GPQA 离线束搜索](../../deploy/executors/aisbench/beam/README.md)使用冻结的首例清单。直接调用两次 `score()` 的执行器将候选评分和正式判分记为同一阶段，通过 `phase-progress/evaluation` 发布开始及成功、失败、超时或取消事件。应判数按样本计，N=2 时仍为 1。旧作业仅有逐例成功事件时，`GET /runs/{run_id}/monitor` 核验封存的执行配置、作业身份、原生预测、判分详情和终态事件。全部匹配后在任务及数据集视图标注 `workspace-native-v1`。证据不足时不根据准确率推断终态，不改写原快照。

### 候选版本的原生观测

候选适配器和运行时按[版本锁](../../backend/tool-locks/process-adaptor.json)配套。AutomationBench 旧镜像使用下文的执行器兼容路径。过程字段均为可选。已核验和未覆盖的场景见[验收记录](../acceptance/issue-14-process-metrics.md)。

- AISBench 的单选 API 响应按请求合并流式结束原因与 reasoning_tokens，遇到多选、不同响应或冲突时不拼接。推理时间围绕 generate 采集。一次判分只有在单个样本、完整预测和匹配判分详情一致时才使用该次耗时。归档补评分单独记录实际判分耗时。
- 判分器进入 evaluate 并确认单副本、完整批次且预测全部匹配后，才采用该次应判清单。多样本判分失败只有阶段状态，不能据此将每例标为失败。Harbor 记录单步任务 Agent 和 verifier 的独立阶段状态。全部计划试次终止才累计一个完成 Case，无法确认应判清单时保留空分母。
- AutomationBench 对同一试次内 completion.json 和 events.jsonl 验证身份、冻结点、摘要与请求配对。单次模型调用采用 duration_ms 或成对的请求响应时间差。正文估算优先使用[模型版本绑定的分词器](../catalog/tokenizers.md)。未托管的旧部署也可在采集进程配置 AE_PROCESS_TOKENIZER_MODEL、AE_PROCESS_TOKENIZER_JSON 和 AE_PROCESS_TOKENIZER_VERSION。版本值为 `sha256-` 加本地只读文件的完整小写摘要，模型版本需与执行记录一致。原生 reasoning 与对应通道分词数量对齐后，正文及剩余输出按 estimated_fields 标明估算来源。仅传递计数和来源。
- 选择器 `transformers-4.57.6-beam-search-lp1` 要求零起始候选编号、sequence_scores 和排名首位的 selected。只接受首位分数最高的结果。其他原生选择器沿用已声明的候选契约。平台不会自动生成候选。使用本地权重时可参考 [Transformers 4.57.6 独立执行器及断网回放](../../deploy/executors/aisbench/beam/README.md)。

### 全数据集原生过程采集

[候选适配器](../../backend/tool-locks/process-adaptor.json) 固定为 `5d78e6b5eac8ce652b4477459858c08c8082a1d6`。已冻结的 `3b9d0b0` 和 `dab837b` 仍可使用。平台运行时随执行任务分发独立解析器，读取统一结果时先提取计数，再处理作业文件预览。无需在当前绑定缺失时下载其他模型或分词器。

|命令|证据与边界|
|---|---|
|llm_accuracy|使用冻结清单及工具样本 ID 关联 predictions 目录的 JSON、JSONL 和评估结果。保留请求边界计时和原生结束原因。多模态输入用原生计数。已有预测缺少可核验时间或身份时不能跨尝试推断。|
|harbor_agent|优先读官方事件或同试次的 Mini 响应、ATIF 轨迹及 verifier 时间。同步且非流式的 LiteLLM 调用可按响应 ID 摘要关联单调时钟耗时。工具等待、整场执行时长都不能代替模型耗时。|
|pier_agent|复用兼容的 result、verifier、ATIF 和 Mini 响应。阶段状态和计时按下述规则独立核验。|

Harbor 和 Pier 按冻结的工具样本 ID、试次目录及原生试次身份去重，达到计划试次数才计入该例终态。推理可使用显式 Agent 状态、明确超时，或用本试次范围内完整的 `agent_execution` 起止时间和 `agent_result` 核验成功。判分独立核对 verifier 奖励（包括 0）和超时。只有各例均明确启用 verifier 且试次齐全才从结果文件给出判分分母。

运行中，平台从 AISBench 的单任务 Agent 主进程、Harbor 子进程或独立 Pier 的单任务回调读取阶段事件。判分前等待、判分中和判分完成分别记录。实时阶段和原生结果文件通过一次容器命令读取。短于轮询间隔的阶段可能直接显示完成，不能根据完成时间推断用户曾看到运行中状态。

终态任务查询监控时，平台可从作业归档中的 AISBench `progress.json` 或 Agent `result.json` 补充缺失阶段。需匹配任务、子作业、测评序号、冻结输入和样本集合，并校验索引与对象的 SHA-256。来源为 `workspace-native-v1`，页面标记「作业归档」。已标为最后观测的终态，只有归档状态和各项计数一致时才确认来源。证据不全或冲突时保留原观测。查询不写回历史快照或报告。

### Mini-SWE-Agent 请求计时

仅适用于 Mini-SWE-Agent 2.4.6 与 LiteLLM 1.96.2 的独立虚拟环境。安装脚本核对版本和调用位置，在同步 `_query` 边界用单调时钟计时。一次 `query` 只有一个成功返回且响应 ID 匹配时，才在原生响应中补充 `duration_ms`。已有计时优先。统计不使用工具耗时、相邻轮次间隔或整个 Agent 阶段时间。旧轨迹缺少请求计时时保持缺失。

- Harbor 按 [DeepSWE 镜像构建说明](deepswe/deepswe-task-deployment.md) 重建含 `mini_timing.py` 的原生依赖包。若任务模板挂载外部依赖包，还需更新只读挂载并核对摘要。
- 独立 Pier 从已核验且本地可用的固定基础镜像派生，在仓库根目录执行以下命令。先将 `PIER_BASE` 设为该镜像的固定引用，确认虚拟环境为 `/opt/venvs/mini-swe-agent`。验收后按新镜像 ID 登记，保留旧模板供回滚。

```sh
docker build --network=none --pull=false --build-arg BASE="$PIER_BASE" \
  -f deploy/executors/deepswe/native/Dockerfile.pier-timing \
  -t autoeval/pier:mini-timing deploy/executors/deepswe/native
```

Mini 的两份文件分别为 `agent/mini-swe-agent.trajectory.json` 和 `agent/trajectory.json`。逐轮核对试次、步数、模型、唯一响应、工具 ID、消息与原生计数。历史文件只有出现脱敏标记且能逐条独立解析并与 ATIF 交叉验证时才可恢复。单份 JSON 解析上限为 64 MiB。作业 JSON/JSONL 按解码后的字段脱敏并校验，失败时保护文件。补充对象只含诊断所需的身份、摘要和计数，不复制提示、思考原文或参数。

阶段事件和结束原因缺失时保留缺项。仅确认整批结束不能推断逐例判分耗时。分词器来源和缺项规则见[指标字典](../reporting/process-metrics.md)与[验收记录](../acceptance/issue-14-all.md)。

### 精度执行器的分词顺序

[绑定分词器](../catalog/tokenizers.md#新任务在脱敏前分词)后，Worker 向精度作业下发冻结文件。适配器和兼容采集模块在独立作业进程中使用同一组 `AE_PROCESS_TOKENIZER_MODEL`、`AE_PROCESS_TOKENIZER_VERSION`、`AE_PROCESS_TOKENIZER_JSON`。显式解绑或冻结对象读取失败时清除继承的配置。性能作业不走此通道。

|原生证据|预览脱敏前处理|
|---|---|
|普通精度及多模态预测|同一生成的片段只在请求期间拼接。可识别的独立思考与正文用 `channels-v1`，带标签的完整回复用 `think-v1`。预测行可带 `ae_split` 数值和版本信息。执行器核对样本、模型、分词器摘要、原生计数和总量。取消后补评分还需匹配原预测文件摘要。输入沿用原生计数。|
|Harbor 与 Pier 的 Mini-SWE-Agent|对照 ATIF 步骤、原生响应、工具调用和计数逐轮核验。保留完整原生推理及有效拆分，未核验的轮次不参加整例拆分。|
|AutomationBench 官方事件|核验完成标志、试次、事件摘要和原生计数。适配器已记录相同摘要但缺少分词结果时，执行器仍可读取原件补充分项。|

原生计数优先。分项不能完整核验时不补零，不用相邻轮次估算。只有独立的脱敏副本用于预览，已核验的分项不会因其他样本触发归档回读而被覆盖。可参考[验收记录](../acceptance/issue-14-all.md#新任务脱敏前采集复验)。

## AutomationBench 新任务自动采集

新任务使用更新后的 [Planning execution Worker](../../backend/README.md#后台进程) 和运行时包。更新 API 和负责该队列的执行 Worker 后再提交任务，保留资源已登记的镜像、数据集及其工具身份。**无需设置历史补充索引，也无需对每份新报告运行回填命令。**

1. [候选适配器](https://github.com/SJTUyh/AutoEval-Benchmark-Adaptor/pull/3) 的 `3b9d0b0` 将核验通过的逐轮用量按输入、输出两个维度独立求和，写入统一结果和过程字段。选择候选镜像时，编译版本与安装版本必须完全匹配。工具锁仍接受已冻结的 `dab837b`，已发布的镜像不自动替换。
2. 使用原适配器 `955089a` 的任务由平台下发的运行时在归档脱敏前读取本试次原生文件。仅对官方 Agent 采纳匹配的事件。优先保留评分证据，再采集计数，最后附加可选轨迹。已有事件摘要时不重复计数。官方 Agent 的推理和判分阶段观测也对旧版适配器开启，要求有冻结派发清单和兼容的 Harbor 阶段方法。
3. 生成首版、恢复版及续跑版报告时，若缺少事件或分项，可使用本任务截止当时唯一匹配的作业归档。脱敏件额外要求存储摘要、脱敏位置、rollout 和 ATIF 核对通过。仅补分项时还须匹配事件摘要及各轮原生计数，保留原计时与结束原因。报告写入独立过程明细并冻结，后续查询不重新解析轨迹。此时只补充报告指标，原始统一输出保持原样。
4. 如需思考、正文、其他分项，先在模型管理中[上传并绑定分词器](../catalog/tokenizers.md)，再提交任务。平台已锁定 `tokenizers==0.23.3`。发布报告的 Worker 根据快照从 S3 加载并校验文件，不需要配置本地路径。请保留可复核的完整作业归档。
5. 从未设置绑定的模型版本和旧任务仍兼容下列**进程环境变量**。独立执行器使用此方式时需另装 `tokenizers==0.23.3`。执行器可直接校验脱敏前的原件。仅配置 Worker 时，必须保留可复核的完整作业归档。没有分词器时仍采集原生推理用量、轮次、时延和截断等有证据的指标。不要将分词器路径或别名放在用户任务参数中。

以下 PowerShell 示例适用于已经核实该模型别名与[分词器](../reporting/process-backfill.md#automationbench-作业事件)对应的环境。使用已有本地文件并从 `backend/` 启动负责该任务的 Worker，路径按部署修改。

```powershell
$env:AE_PROCESS_TOKENIZER_MODEL = 'deepseek-flash'
$env:AE_PROCESS_TOKENIZER_JSON = 'D:\tokenizers\1017.json'
$env:AE_PROCESS_TOKENIZER_VERSION = 'sha256-c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b'
uv run --frozen python -m autoeval.entrypoints.worker planning-execution
```

验收时打开新报告「过程指标 → 查看详情」，检查试次、首轮输入、输出分项、事件摘要和截断分母。查看重试版时切换本版与累计范围。缺少响应、存在冲突或首轮消耗未知时，相关维度保留缺失。参见[自动采集复验](../acceptance/issue-14-automation-live.md)。

## 过程证据与续跑兼容

续跑合并后的统一输出、报告清单和过程指标补充对象按单个对象 64 MiB 校验。过程明细通常按 128 例、12 MiB 拆页。单例无法再拆分时，在清单上限内保留完整尝试，超过上限时省略尝试明细并标记 `detail_unavailable`，保留计数和正式成绩。执行器单次传输及预览仍使用各自的大小限制。

归档预览时先脱敏，再计算脱敏件摘要。原生证据写入前同时检查路由凭据和模型凭据，含 JSON、JSONL 中的转义内容。短凭据按完整值或独立片段检查，文件与冻结契约中的合法摘要按元数据处理。发现凭据残留时拒绝写入该证据对象，错误信息不包含凭据值。

`pier_agent` 首次、续跑及取消恢复的统一输出均使用 `tool=pier`。旧 Harbor 适配器的零用量须由相同任务、试次和完成时间的 `result.json` 或完整轨迹佐证。执行器在合并 Mini-SWE-Agent 轨迹前清理无证据占位零，当前过程适配器的原生零值保留。历史补充和在线报告采用同一校验。轮次冲突、总量冲突和分项超出输出分别报告 `conflicting_round`、`inconsistent_total`、`mismatch`。参见[过程指标和门禁](../reporting/process-metrics.md)。

### 过程指标回放与执行约束

- 中断后按冻结的工具样本 ID 和原生预测文件摘要恢复已观测用量。成功预测独立补判，失败预测保留可验证的异常、耗时与零用量。正式准确率沿用原生口径，已评分样本覆盖与下钻只计完整且全部成功、有分的试次组。
- DeepSWE 的历史 Pier 报告仅允许与旧版成对出现的适配器和试次计分标签差异。回填会复核判分附件中的 `apply_failed` 状态。多块明细附带分页索引时，`--verify-index` 回读并逐项核对索引内容与位置。
- 续跑与单例重试按本轮实际执行分片显示推理和判分阶段。AutomationBench 判分起止时间均须含时区且落在同一试次内，越界时耗时留空。
- 离线 Beam 每并发按 6 核、4096 MiB 申请可用容量，包含本地 FP32 权重和运行时余量，仍受节点容量预留比例限制。API 任务沿用原估算。
- 强制计量且任务未忽略预算时，AutomationBench Pier 的 HTTPS 要求与当前私网 HTTP 计量网关不兼容。预检和新任务提交返回 422，拒绝在此组合下执行，不自动回退到直连。

### AutomationBench × Pier 请求预算耗尽

官方 Worker 因请求额度耗尽退出时，原生计数可能为空，统一输出中的占位 0 不进入统计。执行器在脱敏前核对同一试次的请求审计、成功响应、事件序号和结束异常。仅在审计逐条匹配且末条明确拦截超额请求时，按 `automationbench-budget-v1` 累计有响应的轮次。被拦截的请求不计入生成次数，预算耗尽不代表输出截断。保留失败状态和原得分，证据不完整时保留缺失。参见[三例验收](../acceptance/issue-14-all.md#automationbench--pier-三例实测)。
