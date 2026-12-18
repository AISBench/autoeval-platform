# AutoEval 文档索引

首次安装与提交从[仓库快速启动](../README.md#快速启动)进入。下表按操作目标列出现行指南。

| 操作目标 | 主要指南 | 相关操作 |
| --- | --- | --- |
| 登记配置与输入 | [标准仓输入接入](catalog/standard-inputs.md) | [登记模型服务](evaluation/performance/performance-evaluation.md#接入模型服务) |
| 提交精度测评 | [统一测评任务](evaluation/tasks/unified-evaluation-tasks.md) | [任务规划与预检](planning/task-planning.md) · [统一输出](integrations/unified-output-integration.md) |
| 提交性能测评 | [AISBench 普通推理与 AgentX](evaluation/performance/performance-evaluation.md) | [配置 SSH 执行节点](planning/task-planning.md#ssh-资源池入口) |
| 取消、续跑与重试 | [轮次与样本选择](evaluation/tasks/evaluation-task-resume.md) | [后端受理条件](../backend/README.md#续跑与单-case-重试) |
| 核对报告与榜单 | [任务报告与恢复归档](reporting/task-report-recovery.md) | [数据工作台评审](catalog/data-workbench.md) · [成绩展示规则](reporting/leaderboard-best-selection.md) |
| 部署与运维 | [部署入口](../deploy/README.md) | [运行时镜像发布与部署](../deploy/README.md#运行时镜像发布与平台部署) · [Runtime 与数据集资源部署](../backend/README.md#runtime-与数据集资源部署) · [平台升级](operations/platform-update.md) · [存储恢复](operations/development-recovery.md) · [Langfuse](integrations/langfuse/langfuse-integration.md) |
| 运行回归 | [核心测试与前置条件](../backend/tests/README.md) | [浏览器运行与截图](../backend/tests/browser_checks/README.md) |

## 按模块查阅

模块目录存放使用指南与规则，`records/` 收录该模块的验收、排障和阶段记录。涉及多个模块的端到端验收集中在 `acceptance/`。

| 功能模块 | 指南与规则 | 验收与排障记录 |
| --- | --- | --- |
| 平台架构与研发 | [数据契约与实体关系](platform/architecture/backend-data-model.md) | [后端开发与联调计划](platform/architecture/records/backend-development-plan.md) · [重构职责与回归基线](platform/architecture/records/refactor-inventory.md) |
| 前端整体体验 | — | [静态前端需求对照](platform/frontend/records/workflow-requirements.md) · [页面业务信息补充](platform/frontend/records/frontend-business-completion.md) · [响应式布局复查](platform/frontend/records/responsive-audit.md) |
| 标准输入与数据工作台 | [标准仓输入接入](catalog/standard-inputs.md) · [数据工作台与评审](catalog/data-workbench.md) | — |
| 模型价格与预算 | [模型价格与独立额度](billing/model-billing.md) | [请求级预算控制](billing/records/budget-enforcement-2026-11-17.md) |
| 测评任务与执行 | [统一测评任务](evaluation/tasks/unified-evaluation-tasks.md) · [多资源执行](evaluation/tasks/multi-resource-evaluation.md) · [取消、续跑与单 Case 重试](evaluation/tasks/evaluation-task-resume.md) | — |
| 预检、规划与吞吐 | [任务规划与 SSH 资源池](planning/task-planning.md) | [GPQA SSH 预检修复](planning/records/gpqa-preflight-repair-2026-11-13.md) · [Planner 吞吐探测](planning/records/planner-real-acceptance-2026-11-13.md) · [规划到入榜首次失败](planning/records/planning-live-e2e-2026-11-13.md) · [同日修复后通过](planning/records/planning-live-acceptance-2026-11-13.md) · [服务器耗时规划](planning/records/planning-server-validation-2026-11-16.md) · [吞吐探测与历史异常](planning/records/probe-live-acceptance-2026-11-16.md) · [探测 Worker 部署修复](planning/records/probe-worker-deployment-2026-11-17.md) |
| 运行监控与进度 | — | [AISBench 运行监控](evaluation/monitoring/records/aisbench-monitor-validation-2026-11-12.md) · [GPQA 进度录屏](evaluation/monitoring/records/gpqa-progress-recording-2026-11-12.md) · [阶段进度与耗时](evaluation/monitoring/records/stage-elapsed-recording-2026-11-12.md) · [进度显示复核](evaluation/monitoring/records/progress-display-review-2026-11-12.md) · [Case 原文展示](evaluation/monitoring/records/monitor-case-evidence-fix-2026-11-12.md) · [样本进度与模型输入输出](evaluation/monitoring/records/progress-native-fix-2026-11-16.md) · [默认监控与失败恢复](evaluation/monitoring/records/default-monitor-recovery-2026-11-17.md) |
| 性能测评 | [普通推理与 AgentX](evaluation/performance/performance-evaluation.md) | [性能测评页签与 SSH 作业](evaluation/performance/records/performance-acceptance-2026-11-23.md) |
| 通用适配器 | [标准输入与统一输出契约](integrations/unified-output-integration.md) | [独立适配器部署与收集](integrations/records/remote-adaptor-validation-2026-11-12.md) |
| AISBench | — | [原生适配核验](integrations/aisbench/records/aisbench-integration.md) · [GPQA Lite 输出上限复测](integrations/aisbench/records/gpqa-output2048-validation-2026-11-12.md) |
| AutomationBench 与 Harbor | [统一入口接入](integrations/automationbench/automationbench-integration.md) | [Harbor 与适配器安装](integrations/automationbench/records/harbor-adapter-install-2026-11-16.md) · [配置排障与清理](integrations/automationbench/records/automationbench-config-cleanup-2026-11-17.md) · [单样本与 Langfuse 轨迹](integrations/automationbench/records/automationbench-langfuse-acceptance-2026-11-17.md) · [评分缺失排查](integrations/automationbench/records/automationbench-missing-scores-2026-11-18.md) |
| DeepSWE | [数据部署与原生构建](integrations/deepswe/deepswe-task-deployment.md) | — |
| Langfuse 轨迹 | [Harbor 轨迹接入](integrations/langfuse/langfuse-integration.md) · [4ddc14d 部署指南](integrations/langfuse/langfuse-deployment-4ddc14d.md) | [服务器部署验证](integrations/langfuse/records/langfuse-server-validation-2026-11-16.md) · [AutomationBench 历史轨迹恢复](integrations/langfuse/records/trace-recovery-2026-11-18.md) |
| 报告、评分与榜单 | [任务报告与恢复归档](reporting/task-report-recovery.md) · [Case 有效指标与历史视图](reporting/case-metrics-projection.md) · [榜单最优成绩](reporting/leaderboard-best-selection.md) | [报告分析真实模型验收](reporting/records/analysis-real-validation-2026-11-13.md) · [恢复报告部署验收](reporting/records/task-report-recovery-deployment-2026-11-18.md) |
| 平台部署与运维 | [平台镜像与数据库升级](operations/platform-update.md) · [AiClusterHub 认证部署](operations/aiclusterhub-auth-mode.md) · [本机持久化与恢复](operations/development-recovery.md) | [运行时镜像发布与部署](../deploy/README.md#运行时镜像发布与平台部署) · [Runtime 与数据集资源部署](../backend/README.md#runtime-与数据集资源部署) · [内网部署验收](operations/records/intranet-deployment-validation-2026-11-13.md) |
| 跨模块验收 | — | [11 月 11 日收口验证](acceptance/validation-2026-11-11.md) · [固定产物归档](acceptance/platform-fixture-validation-2026-11-12.md) · [GPQA Lite 20 题真机验收](acceptance/live-e2e-gpqa20-2026-11-16.md) · [服务器已有任务录屏复核](acceptance/live-e2e-server-2026-11-16.md) · [R13 多资源、隔离与恢复](acceptance/r13-acceptance.md) |

[官方成绩与模型卡来源](official-data/)按采集批次存放，见[模型成绩补录说明](official-data/2026-11-11/latest-models/README.md)和 [DeepSWE 元数据核查](official-data/2026-11-11/deepswe/metadata-review.md)。[界面截图](screenshots/)包含[正式版页面截图](screenshots/v1.0.0/)。

## 历史验收

| 日期或批次 | 记录与验证范围 |
| --- | --- |
| 2026-11-12 | [固定产物归档](acceptance/platform-fixture-validation-2026-11-12.md)从既有产物采集到报告展示，全程无模型调用 |
| 2026-11-13 | [内网部署](operations/records/intranet-deployment-validation-2026-11-13.md)，涵盖无模型流程和恢复检查 |
| 2026-11-16 | [GPQA Lite 20 题](acceptance/live-e2e-gpqa20-2026-11-16.md)使用真实模型。[服务器端复核](acceptance/live-e2e-server-2026-11-16.md)回看已有 5 题任务。[吞吐探测](planning/records/probe-live-acceptance-2026-11-16.md)验证 SSH 容器探测与估时。 |
| 2026-11-17 | [AutomationBench 单样本](integrations/automationbench/records/automationbench-langfuse-acceptance-2026-11-17.md)验证真实执行与 Langfuse 轨迹。[预算验证](billing/records/budget-enforcement-2026-11-17.md)使用真实 PostgreSQL 与模拟 HTTP 上游。 |
| 2026-11-23 | [普通推理和 AgentX 两次 SSH smoke 作业](evaluation/performance/records/performance-acceptance-2026-11-23.md) |
| R13 | [多数据集、资源隔离与恢复](acceptance/r13-acceptance.md)，各项记录分别注明固定产物、模拟接口或真机环境 |

[1.0.3 模拟界面导览](../deliverables/v1.0.3/README.md) · [历史验收录屏与证据](../deliverables/README.md#历史验收记录) · [部署用镜像清单](../deliverables/README.md#部署用镜像清单)
