# 交付与验收材料

## 当前版本导览

[AutoEval 1.0.3 界面导览与验收记录](v1.0.3/README.md)包含 11 张截图及本地取图步骤。页面使用模拟接口数据，覆盖配置登记、精度与性能任务提交、重试、证据和榜单评审。

## 历史验收记录

| 版本或日期 | 材料 | 环境与覆盖范围 |
| --- | --- | --- |
| 2026-11-16 | [GPQA Lite 录屏与清单](live-e2e/) | 本地及服务器端真实测评。20 题 Lite 清单答对 18 题。[GPQA 验收](../docs/acceptance/live-e2e-gpqa20-2026-11-16.md) · [服务器复核](../docs/acceptance/live-e2e-server-2026-11-16.md) |
| 2026-11-16 至 17 | [规划录屏、预检和预算记录](planning/) | 实测吞吐探测、资源预检与生命周期，预算专项的具体条件见各次记录。[吞吐探测](../docs/planning/records/probe-live-acceptance-2026-11-16.md) · [资源](../docs/evaluation/tasks/multi-resource-evaluation.md) · [预算](../docs/billing/records/budget-enforcement-2026-11-17.md) |
| 2026-11-17 | [AutomationBench 单样本验收记录](../docs/integrations/automationbench/records/automationbench-langfuse-acceptance-2026-11-17.md#检查与证据) | 真机执行的模型调用见[请求审计](automationbench/automationbench-request-audit-summary.json)，轨迹见[Trace 核对记录](automationbench/automationbench-real-trace-evidence.json)。原任务历史状态为失败，修复后的计分验证见[既有产物只读重解析](automationbench/automationbench-score-reparse-evidence.txt)。 |
| 2026-11-23 | [AISBench 性能验收](../docs/evaluation/performance/records/performance-acceptance-2026-11-23.md) | 两次真实 SSH smoke 作业，覆盖普通推理与 AgentX，原生 CSV 已核对 |

## 部署用镜像清单

2026-11-24 的[运行镜像说明](autoeval-runtime-images-20261124/README.md)记录了当时核对的交付范围。[镜像清单](autoeval-runtime-images-20261124/manifest.json)保留完整镜像 ID 和归档摘要，[Harbor egress 构建说明](../deploy/executors/harbor/egress/README.md#准备镜像)仍使用它核对基础镜像。

## 新增与清理材料

- 界面导览按版本放在 `v<版本>/`，截图随对应版本的 README 保存。发布新版时更新[仓库首页](../README.md)和[文档索引](../docs/README.md)的导览入口。
- 验收证据按任务归入现有目录，如 `live-e2e/`、`planning/` 或 `automationbench/`。从对应验收记录直接链接录屏、审计或计分文件，并注明是真实模型调用、模拟接口还是已有产物重解析。
- 部署镜像清单随交付批次保存。在使用该清单的部署说明中直接链接清单文件，方便按完整镜像 ID 和归档摘要复核。

清理旧材料前，从仓库根目录用 `rg --hidden -g '!.git' -F -- '实际文件名' .` 查找引用，再检查脚本是否按目录、通配符或任务 ID 读取文件，以及部署清单是否使用对应的镜像 ID 或摘要。仍用于验收复核或部署的材料继续保留。仅删除已过期且确认无引用的文件，随后核对相关文档的链接和标题锚点，并运行 `git diff --check`。

[文档索引](../docs/README.md)
