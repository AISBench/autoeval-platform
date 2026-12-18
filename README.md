# AutoEval Platform

AutoEval 为单团队提供精度与性能测评。精度任务按数据集和样本留存尝试、评分与证据，性能任务使用 AISBench 记录指定负载下的吞吐和延迟。两类任务共用控制台、任务管理和报告入口。

[快速启动](#快速启动) · [跑通首次测评](#跑通首次测评) · [1.0.3 界面导览](deliverables/v1.0.3/README.md) · [文档索引](docs/README.md)

## 快速启动

以下命令适用于 Windows 本地开发。准备 Python 3.12、uv、Node.js 22+、Docker 和 Compose。已有演示环境的用户可连接 VPN 打开 [AutoEval 控制台](https://179.214.2.3/)。

1. 从仓库根目录开始。新环境分别从 `deploy/local/.env.example` 和 `backend/.env.example` 建立对应的 `.env`，设置一致的数据库密码与存储凭据。使用本地持久化存储时，将后端 `AE_S3_ENDPOINT` 设为 `http://127.0.0.1:9002`。按安装说明创建首次安装所需的证据卷，启动 PostgreSQL、Temporal 和持久化 S3；已有环境使用原配置与卷。[本地安装](.skills/deploy-autoeval/references/windows.md) · [部署入口](deploy/README.md)
2. 确认 `AE_DATABASE_URL` 指向目标开发库，已有数据先备份。从仓库根目录打开 PowerShell，安装后端、迁移并启动 API。

```powershell
cd backend
uv sync --locked --python 3.12
uv run alembic upgrade head
uv run python -m autoeval.infrastructure.bootstrap storage
uv run uvicorn autoeval.entrypoints.api:app --host 127.0.0.1 --port 8000
```

3. 从仓库根目录打开另一终端启动前端。

```powershell
cd frontend
npm ci
npm run dev
```

打开[本地控制台](http://127.0.0.1:5173/)并检查侧栏版本。访问 [API 就绪检查](http://127.0.0.1:8000/health/ready)，HTTP 200 表示 API 可访问其依赖。返回 503 时，按响应检查数据库、Temporal 和对象存储。

4. 在 `backend/` 为下列常驻进程分别打开终端。所有进程读取同一份环境配置，API 和规划 Worker 使用一致的 `AE_PLANNING_CONTAINER_CONFIG`。

| 进程 | 命令 |
| --- | --- |
| 环境预检与规划 | `uv run python -m autoeval.planning.planning_worker` |
| 任务投递 | `uv run python -m autoeval.entrypoints.dispatcher` |
| 统一测评执行 | `uv run python -m autoeval.entrypoints.worker planning-execution` |
| 通用工作流队列 | `uv run python -m autoeval.entrypoints.worker workflow` |
| 状态对账 | `uv run python -m autoeval.entrypoints.reconciler` |

使用独立结果收集、分析或 Langfuse 导入时，按所用路径启动对应角色。[后端进程表](backend/README.md#后台进程)

## 跑通首次测评

1. **准备输入。** 在控制台登记或选择模型服务，选用匹配的 SSH 执行资源。精度任务还需要导入标准配置、编译输入快照、登记样本清单，并在「测评配置 → SSH 资源 → 部署测评镜像」下发对应场景 Runtime 与数据集资产（旧手工挂载流程见[跨环境测评资源](.skills/deploy-autoeval/references/evaluation-bootstrap.md)）。[模型服务接入](docs/evaluation/performance/performance-evaluation.md#接入模型服务) · [标准配置](docs/catalog/standard-inputs.md) · [部署入口](deploy/README.md#运行时镜像发布与平台部署) · [Runtime 与数据集资源部署](backend/README.md#runtime-与数据集资源部署)
2. **提交精度测评。** 在首页选择「发起精度测评」，选择服务、数据集、执行配置和清单。首次验证可选已登记的 Lite 清单。点击「环境检查」，核对通过的数据集、样本数和并发后，在授权范围内点击「提交测评」。[统一测评任务](docs/evaluation/tasks/unified-evaluation-tasks.md)
3. **提交性能测评。** 在「控制台 → 性能测评」选择服务和节点。普通推理需填写长度、并发和请求数；AgentX 需填写轨迹、并发档位和时长。完成「环境预检」后点击「提交性能测评」。[性能测评指南](docs/evaluation/performance/performance-evaluation.md)

## 查看任务与报告

在「任务管理」打开任务，按数据集查看执行状态和样本尝试。需要补跑时，先预览续跑或重试范围，再确认。报告按数据集列出清单、原生得分、可比基线和证据；性能结果另列吞吐、延迟和原生 CSV。管理员可在数据工作台提名证据可核验的完整报告，评审后发布至内部榜单。[续跑与重试](docs/evaluation/tasks/evaluation-task-resume.md) · [报告恢复](docs/reporting/task-report-recovery.md) · [榜单评审](docs/catalog/data-workbench.md)

![AutoEval 1.0.3 首页，任务与报告使用本地模拟数据](deliverables/v1.0.3/screenshots/home.png)

[1.0.3 图文导览与复现命令](deliverables/v1.0.3/README.md) · [历史验收记录](deliverables/README.md#历史验收记录) · [部署用镜像清单](deliverables/README.md#部署用镜像清单)

## 故障排查

| 现象 | 检查位置 |
| --- | --- |
| 页面可打开，任务停在“已接收” | 检查 dispatcher 投递、目标 Temporal 队列的 Worker、资源容量与对账记录。[后台进程](backend/README.md#后台进程) |
| 环境检查失败或启动探测时再次预检 | 对照 SSH 绑定、工具 revision、固定规划容器和记录有效期，核对 API 与规划 Worker 的配置。[任务规划](docs/planning/task-planning.md) |
| 单 Case 重试无法确认 | 核对数据集、样本 ID、远端作业状态和冻结资源。待核对状态可在预览中查看原因。[受理条件](backend/README.md#续跑与单-case-重试) |
| 缺成绩、无基线差值、无法入榜 | 查清单范围、评分来源、对象存储和证据状态；可比基线及入榜分别判定。[报告与证据](docs/reporting/task-report-recovery.md) |
| 找不到 Agent 轨迹 | 核对 Langfuse 导入 Worker、记录访问权限及浏览器证书。[Langfuse 接入](docs/integrations/langfuse/langfuse-integration.md) |

[开发指南](AGENTS.md) · [核心测试](backend/tests/README.md) · [部署与升级](deploy/README.md) · [专题文档](docs/README.md)

[标准配置与服务器校验重构](docs/standard-config-flow-refactor.md) · [标准输入](docs/catalog/standard-inputs.md) · [任务规划](docs/planning/task-planning.md)
