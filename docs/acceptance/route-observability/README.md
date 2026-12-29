# 模型与精度测评配置路由核验

[提案 #27](https://github.com/AISBench/autoeval-platform/issues/27) 第二阶段从 [#9](https://github.com/AISBench/autoeval-platform/pull/9) 的 `88a5a88` 分出，随后同步其 `db8fe8f` 的实时回复定位与独立规划器修复，包含主干 `4a7400e`。本页记录候选版本的隔离验证。真实节点、固定镜像和付费模型的端到端验收仍待执行。

## 如何复核一个作业

1. 从任务详情打开「执行日志」。在「执行作业」选择数据集、轮次和测评序号。三个视图共享该作业，切换前记下完整 ID。
2. 在「平台执行日志」核对服务 ID、配置来源、版本、规则、清单和工具版本。区分配置冻结、路由确定、开始派发和派发回执。提交前被拒绝时查看解析接口的 `blocking_reasons`，此时没有作业 ID。
3. 在「AISBench 执行日志」核对模型、数据集、参数摘要、进程并发分配和原始工具输出。只有参数变化时才再写摘要。日志尾段可能截断。工具日志中的 `[AISBench route]` 标识进程内观测。
4. 在「路由匹配校验」查看双方取值、差异首次出现时间和受影响的去重样本数。样本序号相对本次派发清单从 1 开始。发现差异保留原生结果，不重发请求。历史任务、证据不全、采集异常或归档未通过校验时保留待核验。Harbor、Pier 和性能测评不在本期范围。

![紫色主题下的模拟并发差异和待核验字段](purple.png)

![金黄色主题下同一组模拟数据和键盘焦点](gold.png)

## 证据和边界

- [平台事件和校验](../../../backend/src/autoeval/evaluation/route_checks.py)按任务、作业和事件类型去重。首轮使用 DatasetExecution，续跑及单 Case 重试使用 ExecutionShard。独立表不改变 RunEvent 的状态顺序。
- [运行时扩展](../../../backend/src/autoeval_runtime/route_observer.py)仅在精度推理入口启用。OpenICLApiInferTask 提供总并发和进程分配。GenInferencer 提供样本上下文。两个发送方法在请求体构造完成后读取最终参数。采集排除预热，并以每个进程独立的日志记录变化和发送状态。最多保留 128 组参数，超过上限标记采集不完整。
- 服务地址只在受控执行路径比较。直连比较本次请求目标，网关比较本次授权网关入口。网关后端真正选用的部署、服务端改写参数以及远端最终生成所用的模型权重均超出客户端证据范围。
- 仅 GPQA 与 GPQA_diamond、MMMU-Pro 与 mmmu_pro 做明确别名映射。并发比较作业总量，输出长度比较 max_out_len 与 max_tokens。数值可按数值字符串归一化。缺失值不能由平台值补齐。发送中或发送失败的请求不会单独证明完整一致。
- [只读接口](../../../backend/src/autoeval/evaluation/executor_files.py)沿用任务权限。GET `/api/autoeval/v1/evaluation-tasks/{run_id}/route-events` 可传 `job_id`、`after`、`limit`，后续请求使用已读最大 seq。GET `/api/autoeval/v1/evaluation-tasks/{run_id}/jobs/{job_id}/route-check` 返回字段结论和来源。终态从持久化 S3 回读，校验内容摘要和任务、作业、启动清单身份。
- 未改上游 AISBench、工具锁或适配器。固定适配器 `955089ab` 的 build_env 在原 PYTHONPATH 前添加工具根目录，保留平台扩展。关闭采集时在执行 Worker 设置 `AE_ROUTE_OBSERVATION_ENABLED=false` 并重启，已派发作业沿用原设置。升级先在可恢复的数据库执行迁移，再同步 API、Worker、运行时和前端。回退应用时保留路由表与存储对象。

## 隔离验证记录

| 验收项 | 本次验证 | 仍需验证 |
| --- | --- | --- |
| RT-01、02、03 | 标准和自定义来源、GPQA 与 MMMU-Pro 别名、四项参数、请求前后证据及脱敏 | 固定镜像全链路和真实图片 |
| RT-04、05 | 模拟服务目标变化、参数差异、首次差异和去重计数 | 两个已登记服务的真实切换 |
| RT-06、07 | PostgreSQL 中 3 个首轮作业和 1 个单例重试分片，检查增量、作业过滤、错误归属、并发幂等 | 跨节点并行及实际中断续跑 |
| RT-08、12 | 缺失证据与模拟归档错误均为待核验，历史日志仍可读 | 升级后抽查实际历史任务 |
| RT-09 | Chrome 模拟接口，保持当前页签可见，切换响应后测到下一条日志出现的耗时 | 实际后台、执行节点和浏览器校时后逐条验证最大值 ≤ 60 秒 |
| RT-10、11 | 模拟敏感字段、分块日志、异常透传、不兼容签名、采集文件损坏及发送次数 | 镜像内异常注入与原生得分对照 |

### 可复现检查

- 在 `backend/` 运行 `uv run ruff check .`。对空白临时 PostgreSQL 16.6 运行 `uv run alembic upgrade head`。另外分别从 `0061_merge_runtime_custom`、`0062_merge_asset_report_heads`、`0063_merge_custom_asset` 升级，均到达唯一版本 `0064_job_route_events`。
- 按[测试前置条件](../../../backend/tests/README.md)启用 `AE_CORE_POSTGRES_TEST=1`，运行 `uv run pytest -q tests/evaluation/test_route_checks.py`。默认使用内存夹具模拟对象存储。持久化专项额外配置本机 S3 和独立的全新 `ae-route-test-` 前缀桶名，启用 `AE_ROUTE_STORAGE_TEST=1`。测试保留新桶中生成的隔离证据。
- 在 `frontend/` 运行 `npm run check:boundaries`、`npm run build`。按[浏览器专项说明](../../../backend/tests/browser_checks/README.md)启用本地前端和 Chrome，在 `backend/` 运行 `uv run pytest -q -s tests/browser_checks/test_route_logs.py tests/browser_checks/test_evaluation_follow_up.py`。截图使用模拟接口。
- 额外离线复核从 AISBench `525ed177` 取出原始请求构造、发送、单样本推理和并发分配方法，在隔离进程内使用本机 HTTP 接收器与模拟依赖。GPQA 和 MMMU-Pro 各运行关闭采集 2 次、开启采集 2 次，合计 8 个本地请求。两组开关前后请求内容相同，采集模型及参数与接收端一致，进程并发 4 + 4。此项没有启动完整 AISBench 或调用真实模型。

### 2026-12-29 实测数据

候选代码 `94ddd94` 在临时 PostgreSQL 上运行默认 pytest，747 项通过，66 项因外部环境、专项开关等前置条件跳过。[该版前后端检查](https://github.com/AISBench/autoeval-platform/actions/runs/52504095168)通过。路由、续跑界面与自定义版本专项合计 23 项通过。持久化 S3 的隔离夹具任务为 `e8d5eb91-780f-4348-9467-22d86ec4bd26`，作业为 `38e9a25a-7e2f-4a09-8855-2337ccb43f83`，回读 SHA-256 为 `f5cfbb3156a2927052f8c4c61ee22e076c963c521ab422fe77100d8b868a7dbb`。该任务由测试创建，未实际派发模型。

| Chrome 模拟接口 | 平台日志首次可见 | 所选作业工具日志首次可见 |
| --- | ---: | ---: |
| 紫色 | 3.44 秒 | 1.97 秒 |
| 金黄色 | 3.42 秒 | 2.42 秒 |

同一作业切换三个视图，另切换轮次、数据集和测评序号，验证历史回查、键盘焦点、选择器与比对表不重叠，以及 420 像素页面无横向溢出。每个主题各测一次。以上数值只覆盖浏览器与本地模拟接口。

### 集成注意事项

PR #25 的 `4f583db` 仍在独立开发。试合并显示执行器、任务监控、接口、前端和迁移历史存在重叠。合入顺序确定后，需合并迁移分支，保留两套进程扩展，重跑过程监控、回答质量、派发与路由专项。尚未在合并版实测。
