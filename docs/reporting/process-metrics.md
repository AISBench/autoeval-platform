# 精度测评过程指标与诊断

对应 [Issue #14](https://github.com/AISBench/autoeval-platform/issues/14)。适用于精度任务的 task-report.v2 数据集结果。性能报告和正式计分沿用原规则。

## 查看过程

在任务运行概览的「指标概览」切换报告版本、数据集与测评序号，选择本版选中用量或截至本版累计用量。点击「查看过程指标」进入报告。也可以从报告的「数据集结果」进入数据集详情。

点击柱形按左闭右开区间筛选，再点一次取消。按 Token 数升降序查看样本，展开详情核对尝试和轮次。历次执行证据是任务级历史，可能包含其他版本。版本内统计只读该份报告归档的计数。旧报告没有过程指标时沿用原页面。

## 指标字典

| RFC 编号 | 字段 | 计算依据 |
| --- | --- | --- |
| 1～4 | stages.inference、stages.judging | 分阶段终态 Case 去重，状态由原生事件提供。应判清单缺失时仅显示完成数 |
| 5、7 | accuracy、mean_score | 核验后的准确率和原生均分，合法零分保留。等权且计分单位完整时允许复算均分 |
| 6 | best_of_n_accuracy | 仅对冻结 N 和选择器版本与原生记录一致、候选和选中结果齐全的 LLM 样本计分 |
| 8～10 | case_failure_rate、case_timeout_rate、attempt_error_rate | 每项单独计算可判定终态分母。判分超时保留已知主模型用量 |
| 11、12 | truncated_case_rate、mean_case_truncation_rate | 截断 Case 占比与逐例截断比例的等权均值。生成记录不全时只接受明确命中 |
| 13～15 | mean_input_tokens_per_attempt、mean_output_tokens_per_attempt、mean_think_tokens_per_attempt | 各分项按有效尝试统计，估算分列 |
| 16、19、21 | mean_total_tokens_per_case、mean_output_tokens_per_case、mean_reasoning_tokens_per_case | 各分项先汇总同一 Case 的全部选中试次，再计算完整 Case 均值 |
| 17、18、20 | mean_content_tokens_per_iteration、mean_output_tokens_per_iteration、mean_reasoning_tokens_per_iteration | 按有对应计数的原生 Agent 轮次统计 |
| 22 | mean_first_prompt_tokens_per_case | 先平均每例各次尝试的首轮输入，再对 Case 平均 |
| 23、24 | mean_inference_seconds、mean_judging_seconds | 阶段明示秒数或同一阶段配对时间，缺失时留空。LLM 可用原生 generate 计时，包含请求准备和重试，不用 Agent 或任务总时长 |
| 25～27 | mean_iterations_per_case、max_iterations_per_case、min_iterations_per_case | 完整轨迹按试次与原生轮 ID 去重，逐例合计后统计 |
| 28 | case_token_distribution | 每个维度单独计算覆盖、均值、P50、P90、P95 和区间计数。分位数按升序取第 ceil(p × n) 个值 |

百分比返回 0～100。每项含 value、unit、observed、expected、numerator、denominator、source 和 missing_reason。缺失不补零，输入缺失不影响输出。已确认的总量优先，输入和输出都完整时可相加。思考、正文、其他属于输出分项。已归档的旧适配器零值无法追溯区分，不做历史推算。

## 版本与接口

过程统计 v2 为思考、正文、其他分别记录来源，兼容 v1 的单一来源。分布键以 `_estimated` 区分估算。同一维度累计时若混有原生与估算来源，该例该维度留空，其他维度仍可统计。原生 reasoning 与同义思考只计一次。逐例展开可核对生成次数、截断次数、分词器及拆分规则、事件摘要和选优证据。极短耗时在页面换算为毫秒或微秒，接口仍返回秒。

选优只取本版选中尝试对应的候选组。选中答案错误时，即使其他候选正确，该例也记为选错。单例重试不增加候选数，补判同一次生成不重复计入累计用量。逐例 selection 保留 n、selector_version、selected、correct 和可选 sequence_scores。缺少任一应评样本的有效选优证据，准确率留空，observed 仍列出可核验的样本数。续跑从选中证据重建选优组，校验归档时复核同一映射。

原生均分只在本版全部选中尝试来自同一份原生归档、该归档覆盖完整冻结清单且逐条内容匹配时复用。按原任务重新核验原生汇总，保留源文件摘要和评分来源。跨轮次混合、旧尝试缺来源或缺少可回读归档时，不沿用旧总分。等权分数完整时按选中记录复算，否则显示未采集。该核验只影响过程指标，不修改续跑正式成绩与有效性。

- `GET /api/autoeval/v1/reports/{report_id}` 在已核验的数据集结果中返回可选 `process_metrics`。原归档含 `case_index` 时，数据集仍返回选中尝试索引，兼容原有导出。内部过程分块和查找索引不随详情返回。共同指标在 metrics 下，用量指标及分布按 selected 和 cumulative 隔离。版本列表由 versions 提供。
- `GET /api/autoeval/v1/reports/{report_id}/process-metrics/cases?dataset_key=GPQA&repeat_index=1&scope=selected&dimension=total&lower=0&upper=20000&order=desc&offset=0&limit=20` 返回 items、total。每行的可选字段 `score` 来自本版核验时读取的选中样本。普通问答取选中尝试的得分，Harbor 多试次取完整成功组的算术平均。合法零分保留，失败、缺分或试次不全时留空。切换累计用量不会改变得分。最多每页 100 条。未设区间时保留缺值样本并置尾。分项和估算字段以对应范围的分布键为准。
- 报告 ID 绑定不可变摘要和 S3 对象摘要。逐例记录独立分块，详情接口按需读回、校验后筛选分页。明细不可用时返回错误，禁止用最新收集替代。极端单例超过分块预算时保留各项合计并标记 detail_unavailable。
- `GET /api/autoeval/v1/runs/{run_id}/monitor` 的数据集观测可含 stages。推理和判分各自提供 status、finish_count、total_count、failed_count、timeout_count、cancelled_count、source 和 observed_at。保留原 snapshot_kind、stale 及样本归档进度。
- 终态真实任务的监控响应可以附带 `quality` 数组。每组绑定当前已核验的 `report_id`、`dataset_key` 和 `repeat_index`。开发环境也可读取已启用的历史补充归档。`counts` 分别列出执行失败、超时、尝试错误与截断的命中数 `hits`、可判断数 `observed` 和应观察数 `expected`。尝试错误按试次计，其余按 Case 计。比例使用可判断数作分母，覆盖使用应观察数作分母。缺少可核验的报告时省略该数组。监控快照的作业链接打开对应版本和测评序号的过程指标。
- 旧版 GPQA 的 `cli-native-v1` 归档在读取时校验原生对象、文件摘要、运行身份和冻结清单。预测终态按样本去重，判分详情还要匹配原提示和回答。两个阶段分别读取各自的终态文件，缺应判计划时只显示已知完成数。页面标注「原生归档」，不把归档读取时间当作事件时间，不回写快照。适用范围和实测数量见[历史观测复验](../acceptance/issue-14-audit.md)。
- 数据集、测评序号、样本 ID 和平台归档尝试号共同标识消耗。续跑复用未选样本，重新判分复用原尝试身份。正式成绩、基线、门禁和榜单不读取过程指标。

## 验证入口

在 backend 目录运行 `uv run pytest -q tests/reporting/test_report_process_metrics.py tests/reporting/test_process_acceptance.py`。浏览器按[浏览器回归说明](../../backend/tests/browser_checks/README.md)运行 test_process_metrics.py。跨版本和 S3 验收按[测试前置条件](../../backend/tests/README.md)运行 test_resume_postgres.py。固定产物可验证基础指标，原生分段、选优、逐轮记录与阶段事件仍需按部署工具版本分别验收。

## 分布与样本详情

桌面宽度下，左侧直方图和右侧每例 Token 构成并排展示。右侧合计使用当前数据集、测评序号和范围内有完整总量的样本，横条按各项有效样本均值绘制。部分分项可核验时，构成图及明细按下方规则显示。没有有效分项时表格保留「—」并说明缺失原因。估算与原生分开标注。点击分桶仅筛选下方 Case 明细，打开右侧样本详情可查看用量、尝试和历次执行证据。按 Esc 或返回列表后保留区间、排序和页码。

每页默认 20 例，可选 5、20、50、100 例。更换页大小后回到当前区间的第一页，保留排序。样本抽屉按尝试显示已知的输出分项和来源，独立标明估算值。

对缺少过程指标的既有报告，可在开发或测试环境执行[离线回填](process-backfill.md)，按报告版本读取独立补充归档。

## 部分用量与整例分布

前端 v1.4.1 复用报告版本中已有的计数，所有精度数据集采用同一展示规则。切换「本版选中用量」和「截至本版累计用量」时，表格、构成图和详情同时切换。

- Case 明细及详情的星号表示可核验部分的小计。悬停查看来源、覆盖率和原因。某轮思考、正文、其他均可核验且与已知输出一致才进入小计。原生推理独立保留，不能直接替代思考。真实零值参与计算。
- 按轮次显示有效数、已记录数和百分比。若有尝试缺少轮次记录，仅给出已记录轮次的覆盖数，同时标出缺记录的尝试数。没有逐轮数据时按尝试展示。无分项证据时不补零。
- 单样本的构成图可显示带星号的部分计数。多样本保持原有整例均值，在报告提供一致的逐轮观测数和精确分子时，另外显示全部样本已核验轮次的合计。筛选和分页不改变该合计。
- 部分小计只在页面展示。逐例分布、均值、分位数、排序和区间筛选继续使用后端核验的整例字段。数据不足时不会因此新增分布维度。无需重跑或重新回填历史报告。

## 逐轮诊断与缺失解释

- `process_metrics.observation_rule` 标识历史补充规则。Case 接口可返回 `round_coverage`，包括核验轮次 observed、应观测轮次 expected 及 missing 原因计数。所选范围内每个试次的 rounds 保留逐轮计数、finish_reason、inference_seconds 及 split_reason。
- `mean_think_tokens_per_iteration_verified` 为通过通道核验的原生思考均值，`mean_content_tokens_per_iteration_estimated` 和 `mean_other_tokens_per_iteration_estimated` 为正文和其他估算均值。输出中三项互斥，原生 reasoning 单列，不重复加到输出。分母仅取有效轮次，同时展示覆盖。分项覆盖不全时不产生整例分项和对应分布。
- 缺失原因包括 redacted（脱敏）、token_mismatch（计数不一致）、missing_channel（回复边界不足）、no_tokenizer（无绑定）、model_mismatch（模型不匹配）、tokenizer_error（分词失败）。无结束原因或计时显示具体缺项。未启用原生选优时不计算 Best-of-N。普通 LLM 没有 Agent 迭代指标。
- 示例与实际验收范围见[全数据集验收](../acceptance/issue-14-all.md)。新版只读补充可通过[增量核验](process-backfill.md#全版本扫描与增量核验)更新。

## v1.5.2 概览下钻与阶段时间

任务和报告的概览可进入已评分、执行失败或超时样本。点击输入、输出或总量卡片中的分布链接，直接选择该维度。报告总览和结果分析从本版选中用量开始，任务入口保留当前用量范围。报告的逐例查询支持可选参数 `outcome`，取值为 `all`、`scored`、`correct`（得分 1）、`zero`（得分 0）、`failed`、`timeout`、`truncated`、`selection_verified`、`selection_correct`、`selection_wrong`。选优筛选仅使用本版已核验的原生选择记录，缺失记录不算错，正式得分单列。服务端先校验报告并筛选，再排序和分页。缺失得分不算零分。仅在完整的二元单试次得分与正式准确率一致时新增正确数，旧报告沿用原摘要。

从「过程指标」切到「样本明细」时保留当前版本、测评序号、Token 范围、维度、区间、结果筛选和页码。下方任务历次执行记录可能含其他版本，独立筛选。点击概览重新下钻会重置直方图区间与分页。

当平台心跳与远端时钟不同步时，优先采用已有合法样本计数的原生实时快照，包括尚未完成首例的 0/N。支持阶段回调的执行器记录 UTC 起止时间。浏览器显示本地时间。短阶段即使在两次查询间完成，仍可从终态核对起止时间。多试次展示最早开始至最后结束的时间范围。该范围包含等待，不能当作模型请求耗时。缺失起止证据的历史快照保留原计数。

标准输入的普通问答配置可在「高级参数调整」中启用原生 Best-of-N 核验并填写候选数和选择器版本。显式指定选优策略且未指定适配器版本时自动选用过程指标适配器。执行端必须安装匹配版本，并自行支持原生候选生成和选择。配置只声明证据要求，不会增加平台重试。缺少候选或选择记录时选优准确率留空。

### 原生选优证据的完整性

选优样本组可只覆盖冻结清单的一部分。平台将切片编号还原为工具样本 ID，再映射到报告样本 ID。只有身份唯一、候选齐全且与冻结策略一致的记录才能下钻。缺少任一应评样本时，显示覆盖数并留空整组选优准确率。清单外 ID 或多个键映射到同一样本时，整组选优证据不可用。正式评分独立保留。

[Transformers 4.57.6 示例](https://github.com/llauren48/AutoEval-Benchmark-Adaptor/blob/5d78e6b5eac8ce652b4477459858c08c8082a1d6/examples/local_process_acceptance.py#L101-L116)使用 `transformers-4.57.6-beam-search-lp1`，固定两个候选，长度惩罚为 1。记录两个序列分和判分前的首位选择，平台核对首位是否为最高分。仅设置聊天接口的 `n=2` 无法证明发生过选优。

## v1.5.3 判分门禁与观测校验

在任务规划的数据集行勾选「必测项」，或在该任务输入传入 `required_for_gate: true`。提交后按数据集和测评序号冻结。未勾选时不写入新字段，沿用原请求摘要。必测样本缺分、判分异常、判分超时或试次不全时，报告与相应数据集的 `gate_status` 为 `PENDING`。续跑按新版本所选证据重新检查，合法零分有效。恢复后解除待定，沿用 `not_applicable`，不自动批准审核或发布。原有评分、有效性和入榜规则保持不变。

推理分母来自本轮实际派发的冻结清单。判分按核验通过的应判清单计数，无清单时只列已知数量。同一样本重复终态去重，冲突终态不计完成，也不显示该阶段成功。单例重试没有返回结果时，选中范围留空，累计用量保留该报告截止前已归档的旧尝试。

同一试次内相同轮次 ID 的冲突记录只占一个未观测位置。原生与估算分项均按思考加正文加其他等于输出核验，总量冲突时保留可独立核验的输入和输出。报告和任务卡片显示部分覆盖的原因。可在「过程指标 → Case 明细 → 查看详情 → 筛选轮次 → 拆分失败」核对具体轮次。

新归档按每块最多 128 例及 12 MiB 切分，多块时另存不含逐轮数据的筛选索引。分页根据筛选索引定位明细块，读取后再次核对样本和排序值。完整评分核验与普通摘要隔离缓存。旧归档没有索引时按原方式读取，查询参数、访问控制和 S3 摘要核验不变。
