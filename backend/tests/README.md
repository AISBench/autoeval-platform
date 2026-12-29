# 核心业务回归

所有后端命令在 `backend/` 运行。默认 pytest 收集服务端测试和浏览器测试。浏览器、数据库和跨服务专项按下表的环境条件启用，使用 `-rs` 查看跳过原因。

按目录可单独运行一类用例，例如 `uv run pytest -q tests/recovery/`。

| 目录 | 覆盖范围 |
| --- | --- |
| [configuration/](configuration/) | 标准输入、模型服务登记与绑定 |
| [identity/](identity/) | 会话、角色与普通用户功能权限 |
| [evaluation/](evaluation/) | 精度与性能任务、资源预检缓存 |
| [recovery/](recovery/) | 样本执行结果、中断恢复、续跑派发与单 Case 重试 |
| [reporting/](reporting/) | 统一输出解析、任务报告、证据完整性与基线比较 |
| [leaderboards/](leaderboards/) | 榜单分组、候选成绩评审与发布 |
| [pipelines/](pipelines/) | 固定产物与原生数据的跨服务流水线 |
| [planning/](planning/) | 内置 Task Planner、运行时打包、重复执行规划与环境检查自动寻优回归 |
| [browser_checks/](browser_checks/README.md) | 页面交互与浏览器端流程回归 |

共享 pytest 夹具位于 `conftest.py`，固定样本位于 [fixtures/](fixtures/)。

| 流程 | 主要用例 | 核对的业务结果 |
| --- | --- | --- |
| 标准配置与模型服务 | [标准输入](configuration/test_standard_inputs.py)、[模型绑定](configuration/test_targets.py)、[服务登记页面](browser_checks/test_model_service_sources.py) | 预览、重复导入、冻结配置、登记后选择服务 |
| 精度提交与取消 | [任务提交](evaluation/test_evaluation_tasks.py)、[预检复用](evaluation/test_preflight_cache.py)、[浏览器主流程](browser_checks/test_accuracy_journey.py) | 预检阻断、实际提交的清单、并发去重、运行状态和取消意图 |
| 性能测评 | [性能任务与原生 CSV](evaluation/test_performance_tasks.py)、[普通推理与 AgentX 页面](browser_checks/test_console_performance.py) | 配置与预检一致，任务关联报告，固定输出的指标、CSV 和缺测语义 |
| 续跑与单 Case 重试 | [轮次与派发](recovery/test_resume_postgres.py)、[队列继承](recovery/test_follow_up_dispatch.py)、[远端回执与恢复](recovery/test_evaluation_recovery.py)、[样本执行结果](recovery/test_case_execution_outcomes.py) | 重复确认只受理一轮，按数据集和样本核对派发集合，旧报告和尝试仍可读取 |
| 报告与榜单 | [报告计分](reporting/test_task_reports.py)、[证据完整性](reporting/test_report_integrity.py)、[可比基线](reporting/test_report_baselines.py)、[入榜评审](leaderboards/test_data_workbench.py) | 原清单分母、合法零分、证据缺失、候选评审与发布 |

## 运行与 CI

```powershell
uv sync --locked --python 3.12
uv run --no-sync pytest --collect-only -q
uv run --no-sync ruff check .
uv run --no-sync pytest -q -rs
```

PR 使用 PostgreSQL 16.6。要在本机复现，将 `AE_DATABASE_URL` 设为**可丢弃的测试库**的 SQLAlchemy asyncpg URL，账号需要能创建和删除该实例内的临时测试库。确认目标后执行下列命令。CI 在此环境运行 SQL、事务与 API，执行器使用固定响应。[PR 检查](../../.github/workflows/pr-checks.yml)

```powershell
$env:AE_CORE_POSTGRES_TEST = '1'
uv run --no-sync alembic upgrade head
uv run --no-sync pytest -q -rs
```

## 额外前置条件

| 专项 | 如何启用 |
| --- | --- |
| 模拟浏览器、真实只读页面、固定产物提交页面 | 见[浏览器运行说明](browser_checks/README.md)。模拟测试仅需本地 Vite 和浏览器。 |
| S3 归档、冲突和原文回读 | 在独立 PostgreSQL 和测试 S3 配好桶及凭据，仅针对 `reporting/test_unified_outputs.py::test_archive_idempotency_conflict_and_original_bytes` 设置 `AE_INFRA_TEST=1`。 |
| 样本级归档重试、S3 故障与恢复 | `recovery/test_case_execution_outcomes.py::test_execute_and_retry_archived_case` 另需 `AE_INFRA_DATABASE_URL` 指向同一隔离库。轮次用例 `recovery/test_resume_postgres.py` 另用 `AE_R12_S3_TEST=1` 启用 S3 参数组，`AE_R12_TEMPORAL_TEST=1` 启用真实工作流分支。S3 指向回环测试端点。 |
| 固定产物流水线与恢复 | `pipelines/test_fixture_pipeline.py` 的两个跨服务用例需要 PostgreSQL、S3、受保护的夹具配置和已归档的源产物，按[固定产物验收](../../.skills/deploy-autoeval/references/acceptance-recovery.md)设置后对该文件启用 `AE_INFRA_TEST=1`。 |
| 原生数据与工作流 | `pipelines/test_evaluation_pipeline_live.py` 使用 `AE_GPQA_PIPELINE_TEST=1`，需要已导入的原生数据、PostgreSQL、S3 和 Temporal，模型和计分调用由测试接管。 |

[本次收集数量、运行结果与跳过项](../../deliverables/v1.0.3/README.md#验收记录)
