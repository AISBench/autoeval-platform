# AutoEval 文档索引

首次安装与提交从[仓库快速启动](../README.md#快速启动)进入。下表按操作目标列出现行指南。

| 操作目标 | 主要指南 | 相关操作 |
| --- | --- | --- |
| 登记配置与输入 | [标准仓输入接入](standard-inputs.md) | [登记模型服务](performance-evaluation.md#接入模型服务) |
| 提交精度测评 | [统一测评任务](unified-evaluation-tasks.md) | [任务规划与预检](task-planning.md) · [统一输出](unified-output-integration.md) |
| 提交性能测评 | [AISBench 普通推理与 AgentX](performance-evaluation.md) | [配置 SSH 执行节点](task-planning.md#ssh-资源池入口) |
| 取消、续跑与重试 | [轮次与样本选择](evaluation-task-resume.md) | [后端受理条件](../backend/README.md#续跑与单-case-重试) |
| 核对报告与榜单 | [任务报告与恢复归档](task-report-recovery.md) | [数据工作台评审](data-workbench.md) · [成绩展示规则](leaderboard-best-selection.md) |
| 部署与运维 | [部署入口](../deploy/README.md) | [平台升级](platform-update.md) · [存储恢复](development-recovery.md) · [Langfuse](langfuse-integration.md) |
| 运行回归 | [核心测试与前置条件](../backend/tests/README.md) | [浏览器运行与截图](../backend/tests/browser_checks/README.md) |

## 历史验收

| 日期或批次 | 已有证据 |
| --- | --- |
| 2026-11-13 | [内网部署](intranet-deployment-validation-2026-11-13.md)，涵盖无模型流程和恢复检查 |
| 2026-11-16 | [GPQA Lite 20 题真机验收](live-e2e-gpqa20-2026-11-16.md) · [服务器端复核](live-e2e-server-2026-11-16.md) · [吞吐探测](probe-live-acceptance-2026-11-16.md) |
| 2026-11-17 | [AutomationBench 单样本与 Langfuse 轨迹](automationbench-langfuse-acceptance-2026-11-17.md) · [预算验证](budget-enforcement-2026-11-17.md) |
| 2026-11-23 | [普通推理和 AgentX 两次 SSH smoke 作业](performance-acceptance-2026-11-23.md) |
| R13 | [多数据集、资源隔离与恢复](r13-acceptance.md)，各项记录分别注明固定产物、模拟接口或真机环境 |

[1.0.3 模拟界面导览](../deliverables/v1.0.3/README.md) · [历史验收录屏与证据](../deliverables/README.md#历史验收记录) · [部署用镜像清单](../deliverables/README.md#部署用镜像清单)
