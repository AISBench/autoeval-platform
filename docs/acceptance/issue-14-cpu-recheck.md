# Issue 14 新一轮本机实测与原生归档复核

本次聚焦 [Issue #14](https://github.com/AISBench/autoeval-platform/issues/14) 的第 2、6、15、17 项。平台运行代码为 `4c1e744`，前端 v1.2.4。本次提交补充脱敏计数、自动化回放和验收记录。此前的 [28 项验收表](issue-14-audit.md)仍按当时的历史版本统计。

## 本次新生成的结果

| 指标 | 证据和结果 | 适用范围 |
| --- | --- | --- |
| 2 判分进度 | 算术 0/2 → 1/2 → 2/2，工具任务 0/1 → 1/1。共 3 次判分返回，包含一个合法零分 | 本机脚本在生成前冻结两份应判清单，使用真实判分器返回事件。平台按 Case 计数，候选数和轮数均不增加分母 |
| 6 选优准确率 | 两题各 2 个 beam，序列分分别约为 −0.30660、−0.31048 和 −0.30162、−0.30219。均由 Transformers 先选第 0 项，正确 1/2，即 50% | 两组候选分别全对、全错，可验证排名、选择身份及聚合，不能比较选择器优劣 |
| 15 尝试平均思考 Token | 算术第一题 115 + 115 = 230，第二题两个候选均到上限且无完整闭合边界。算术均值 230，覆盖 1/2。工具任务 93，覆盖 1/1 | 按模型返回的 Token ID 计数。两题输出共 496，截断题的 256 仍参与输出统计。未用未闭合片段估算思考量 |
| 17 每轮正文 Token 均值 | 工具任务两轮正文 2 和 3，均值 2.5，覆盖 2/2。输入 66，输出 102，总计 168 | 输出分项为思考 93、正文 5、其他 4。推理与思考同义，只计一次 |

### 运行方式与留存

- 本机 CPU 6 线程，PyTorch 2.8.0+cpu，Transformers 4.57.6，tokenizers 0.22.2。[Qwen3-0.6B](https://huggingface.co/Qwen/Qwen3-0.6B/tree/c1899de289a04d12100db370d81485cdf75e47ca) 本地离线加载，脚本核对模型和分词器摘要。四次 generate 返回 6 条序列，输出分别为 120、120、128、128、3、99，共 598 Token。未重试，未调用付费服务。
- 复用[适配器本机脚本](https://github.com/llauren48/AutoEval-Benchmark-Adaptor/blob/dab837b8d14c4c71944478563616dbdcb7f15a72/examples/local_process_acceptance.py)，在本地调用时将第二题换为 1 + 1，首题仍为 2 + 3，两题上限均为 128。只读任务按固定流程读取数字卡片，首轮上限 20，第二轮 128。模型输出不作命令执行。生成前保存计划，分段函数返回时只记计数，判分时在 [GPQAEvaluator.score](https://github.com/SJTUyh/benchmark/blob/eb8e0522b50c33e4d6a7bb6e5482f0de7e2f562c/ais_bench/benchmark/datasets/gpqa.py) 调用前后单独计时，剔除外层日志写入耗时。没有保存回答、思考原文或 Token ID。
- 由适配器候选提交 `dab837b` 的 LLM 和 Harbor 格式读取器转换，在独立本机验收环境向 PostgreSQL、MinIO 追加一份报告。新建运行只回放已生成结果和阶段事件，未经过远端调度。监控的采集时间是回放时间，来源表示导入的文件格式，未运行 Harbor 容器。两份阶段序列共 14 帧，去除未变化的相邻快照后，从对象存储回读 7 和 5 条记录。新报告及两个数据集的 API 核验均为 `verified`，原报告未覆盖。
- 新报告 SHA-256 为 `6e3756ffef4ecaf3c7b246cc0ef23f0f5ae2a8c89b96a2904a8c6905628a0049`。浏览器从监控快照展开两个作业，再在报告中分别核对选优、思考分布、截断样本和工具逐轮明细。见 [PR 截图](https://github.com/AISBench/autoeval-platform/pull/25#issuecomment-7905892125)。

## 已有原生证据

| 核对范围 | 发现及处理 |
| --- | --- |
| 10 份旧 CLI 归档 | 4 份 GPQA 有独立判分终态、预测和详情，每份 5 条，原始判分监控的完成数和总数均为空。逐条匹配后，历史报告仍仅显示已判 5 例 |
| 真实判分器隔离回放 | 对上述 4 份归档，按各自冻结样本 ID 校验 5 条详情，取已有预测和参考答案，在内存中用锁定的 [AISBench BaseEvaluator.evaluate](https://github.com/SJTUyh/benchmark/blob/eb8e0522b50c33e4d6a7bb6e5482f0de7e2f562c/ais_bench/benchmark/openicl/icl_evaluator/icl_base_evaluator.py) 和 GPQAEvaluator 执行。阶段观察器记录运行及成功，逐组 5/5，20 条判定均与原记录一致。分母来自回放输入，不回写历史任务 |
| 10 份规划原生归档 | 22 条预测只有思考结束标签，缺开始边界。3 份关联快照未找到匹配的模板和分词器版本，不能用本机 Qwen 的分词器替代 |
| 39 份历史统一输出 | 找到 19 条 Harbor 轨迹及 823 个 Agent 步骤，786 步含推理字段。缺可信正文计数、思考同义声明和选择器证据。按归档扫描，与按报告版本统计的轮次不同 |
| Harbor 原生 ATIF | 复核固定 Harbor `093778bf` 与已有成功、失败两份轨迹。成功轨迹的 47 个 Agent 步骤有推理字段，无正文计数或完整思考标签。失败轨迹也无可用分项 |

本机原生 beam 选优与只读任务已验证。远端 AISBench CLI 的原生选优、Harbor 容器内多轮正文边界和远端连续判分仍需实际运行环境。历史记录缺分母或缺边界时继续保留缺失。

## 回归

- 在 `backend/` 执行 `uv run --frozen pytest -q tests/reporting/test_process_cpu_replay.py tests/reporting/test_monitor_counts.py tests/reporting/test_process_acceptance.py`，13 通过。[新增测试](../../backend/tests/reporting/test_process_cpu_replay.py)使用[本轮脱敏计数](../../backend/tests/fixtures/process_metrics/qwen_cpu.json)，默认不加载模型。
- 本地 Ruff 通过，后端默认 pytest 201 通过，55 跳过。按[浏览器说明](../../backend/tests/browser_checks/README.md)设置真实只读环境并指定本次新报告，导航和归档检查 2 项通过。未启用会提交新作业的流水线。
- 适配器独立环境启用 tokenizers 0.23.3 后，全部 120 项测试通过。该版本用于可选估算测试，实测分项使用生成时的 Token ID。
