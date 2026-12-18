# AutoEval 部署入口

以下命令从仓库根目录执行。先按目标选择入口，只有准备或更新某种执行资源时才需要构建对应镜像。

| 目标 | 操作入口 |
| --- | --- |
| 启动本地平台 | 首次安装按 [Windows 本地部署](../.skills/deploy-autoeval/references/windows.md) 配置环境和证据卷。在仓库根运行 `docker compose --env-file deploy/local/.env -f deploy/local/compose.yaml up -d postgres temporal`，再用 `docker compose --env-file backend/.env -f deploy/local/compose.storage-durable.yaml up -d storage` 启动持久化存储。API、Worker 与前端见[快速启动](../README.md#快速启动)。 |
| 升级内网平台 | 按[升级手册](../docs/operations/platform-update.md)选择提交、目标架构和新发布目录，再运行 `bash deploy/intranet/update-platform.sh build`。首次安装走[离线发布流程](../.skills/deploy-autoeval/references/intranet.md)。 |
| 准备执行节点 | 优先在控制台「测评配置 → SSH 资源 → 部署测评镜像」选择目标节点与场景，平台按发布索引下载 Runtime/数据集并自动合成执行模板；也可调用 `POST /api/autoeval/v1/ssh-resources/{id}/deployments`。发布索引与对象可独立指向 OBS（`AE_RELEASE_S3_*`），未配置时复用 `AE_S3_*`；详见[后端 Runtime 与数据集资源部署](../backend/README.md#runtime-与数据集资源部署)与[运行时镜像发布](#运行时镜像发布与平台部署)。旧版手工挂载/模板流程见[资源准备](../.skills/deploy-autoeval/references/evaluation-bootstrap.md)，仅用于历史快照回放。 |
| 接入 Langfuse | 按[接入说明](../docs/integrations/langfuse/langfuse-integration.md)配置服务端与客户端。[验收脚本](langfuse/acceptance/)按任务授权执行，[历史耗时回填](langfuse/maintenance/backfill-timing.py)独立运行。 |
| 使用本地 SSH 夹具 | 从仓库根构建 `docker build -f deploy/fixtures/ssh-sim/ssh-sim.Dockerfile -t autoeval-ssh-sim:local deploy/fixtures/ssh-sim`。启动标记为 `autoeval.role=ssh-simulator` 的 `autoeval-ssh-sim` 容器，仅映射 `127.0.0.1:2222:22`。然后在 `backend/` 运行 `uv run python ../deploy/fixtures/ssh-sim/setup_ssh_sim.py`。[本地恢复说明](../docs/operations/development-recovery.md) |

已有开发环境可继续用 `--env-file deploy/.env` 调用新位置的开发 Compose。新环境从 [local/.env.example](local/.env.example) 建立 `deploy/local/.env`。开发项目 `autoeval-demo` 的 Moto 位于 9000；独立项目 `autoeval-durable` 使用外部卷 `autoeval-evidence-persistent`，在 9002 提供业务证据存储。宿主机需代 Docker 获取镜像时可使用 [pull_image_via_host.py](tools/pull_image_via_host.py)。

## 镜像配方

表内路径相对仓库根。`IMAGE` 表示本行构建产物的标签或完整 ID。单条镜像校验命令在构建后的镜像内执行，例如 `docker run --rm --network none --entrypoint sh "$IMAGE" -ec 'pip check'`。服务就绪和完整业务验收按对应手册另行执行。

| 配方及用途 | 构建上下文与输入 | 产物与验证 |
| --- | --- | --- |
| [本地后端](local/backend.Dockerfile) | 仓库根；Python 3.12、backend 源码和依赖锁 | API 与 Worker 共用的开发镜像。运行 `docker compose --env-file deploy/local/.env -f deploy/local/compose.yaml build api` 构建；镜像内运行 `python -c 'import autoeval.entrypoints.api'`。 |
| [内网后端](intranet/backend.offline.Dockerfile) | 发布源码根；固定 Python 镜像、`backend/wheels/SHA256SUMS` 及对应 wheels、迁移和工具锁 | 平台离线后端。运行 `alembic heads` 和 `pip check`，发布包同时记录提交与镜像 ID。 |
| [AISBench 精度 Runtime](../adaptor/docker/ais_bench/llm_accuracy/Dockerfile) | `adaptor/`；AISBench 官方 benchmark 底座（openEuler 24.03 / Python 3.11） | `ais_bench/llm_accuracy` 场景 Runtime，叠加 `autoeval-adaptor`；`adaptor/docker/ais_bench/llm_accuracy/build.sh` 通过 `autoeval-adaptor --build-env` 构建。 |
| [Harbor Agent Runtime](../adaptor/docker/ais_bench/harbor_agent/Dockerfile) | `adaptor/`；AISBench 官方 agent-runtime 底座（ubuntu24.04 / py3.12，内含 `/opt/venvs/harbor`） | `ais_bench/harbor_agent` 场景 Runtime；镜像内含 `autoeval-adaptor` 与 Harbor venv、AISBench 校验。 |
| [Pier Agent Runtime](../adaptor/docker/pier/pier_agent/Dockerfile) | `adaptor/` + `docker/pier/pier_agent/{controller,dsh-minimal.patch,apply_patch.py}`；底座 `ghcr.io/aisbench/agent-runtime:v3.1-20261119-master-ubuntu24.04-py312-x86_64` | `pier/pier_agent` 场景 Runtime：Pier 0.3.1 + DeepSeek `dsh-minimal.patch` + mini-swe-agent 2.4.6 离线环境 + 控制器（`MINISWE_MODEL_KWARGS`、`NO_PROXY` 直连、8 次重试），仅支持 DeepSWE 与 x86_64。`docker/pier/pier_agent/wheels/`（Pier 依赖 wheelhouse）与 `miniswe/`（harbor agent-deps 解出的 mini-swe venv 与 Python 3.11）被 `.gitignore` 忽略，需在构建前补齐。在 `adaptor/` 执行 `docker build -f docker/pier/pier_agent/Dockerfile -t autoeval/pier-pier_agent:0.3.1-ds41-patch-ubuntu24.04-py312-x86_64 .`，产出 smoke 证据后按发布流程打包。 |
| [R13 准确率](executors/aisbench/r13-aisbench.Dockerfile) | 暂存目录含 `aisbench/.git`（525ed177）和 `adaptor/.git`（955089ab）；传入 `AISBENCH_BASE`。使用[源码准备脚本](executors/aisbench/prepare_r13_aisbench_source.py)核对锁定文件 | 携带固定 adaptor 的 AISBench 镜像，供下游作为 `ADAPTOR_IMAGE`。构建时校验两份源码及已安装 adaptor 的提交，镜像内运行 `autoeval-adaptor --help`。 |
| [性能评测](executors/aisbench/performance.Dockerfile) | 带 `.git` 的 AISBench 842d0dd6 checkout；配方指定含 AgentX 的基础镜像 | `autoeval/performance:842d0dd6`。运行 `python3 -m ais_bench.benchmark.cli.main --help`。完整命令见[性能测评](../docs/evaluation/performance/performance-evaluation.md)。 |
| [Harbor Agent 适配](executors/harbor/Dockerfile.aisbench-harbor-agent) | `deploy/executors/harbor`；固定的 accuracy-platform-linux 与 agent-platform-linux 镜像 | `autoeval/aisbench-harbor:d97a8e7-f59cb89-agent-container-fix`。运行 `/opt/venvs/harbor/bin/python -c 'from automationbench_adapter.agent import AutomationBenchOfficialAgent'`。 |
| [R13 基础 runner](executors/harbor/Dockerfile.r13-base) | 仓库根；传入带私有 daemon 的 `HARBOR_BASE` 和 R13 的 `ADAPTOR_IMAGE` | 派生配方使用 `autoeval/r13-harbor:locked-cli-runtime-path`。运行 `autoeval-adaptor --help`，检查含 `--preflight-only`。[后端说明](../backend/README.md) |
| [原生 DeepSWE](executors/deepswe/native/Dockerfile) | 锁定的上游运行时、AISBench、Harbor 和 Adaptor。基镜像、源码与 wheels 均按摘要校验 | 通用、DeepSWE、host-socket 三套镜像。见[离线构建与预检](../docs/integrations/deepswe/deepswe-task-deployment.md#原生-deepswe-构建)。 |
| [egress sidecar](executors/harbor/egress/sidecar/Dockerfile) | [build_sidecar.py](executors/harbor/egress/build_sidecar.py) 从同目录清单核对基础镜像 ID，以 `sidecar/` 的副本为上下文并固定时间戳 | `autoeval/harbor-egress:timeouts-v1-amd64`。运行 `python deploy/executors/harbor/egress/build_sidecar.py`，输出 ID 须与清单相符。 |
| [SSH 模拟器](fixtures/ssh-sim/ssh-sim.Dockerfile) | `deploy/fixtures/ssh-sim`；Python 3.12 镜像及系统 OpenSSH 软件包 | 本地开发镜像 `autoeval-ssh-sim:local`。模拟器启动后运行 `docker exec autoeval-ssh-sim sshd -t`。 |

### R13 Harbor 的构建顺序

历史 R13 Harbor 执行器使用上游 agent-runtime 构建通用 Runner，加入离线 Agent 依赖包，再派生 host-socket Runner；安装到节点时按构建输出 `images.json` 核对完整镜像 ID 和归档摘要。新的 Harbor 部署优先使用 `adaptor/docker/ais_bench/harbor_agent/` 场景 Runtime 与平台托管部署；`deploy/executors/` 配方继续保留给历史 R13 环境与离线复现。

## 运行时镜像发布与平台部署

场景 Runtime 与数据集资产通过发布索引分发，平台只做编排与库存：

1. **发布目录**：每个 `tool/scenario/runtime_version/arch` 对应一个发布目录，至少包含 `manifest.json`、`manifest.sig`、`image.docker.tar.zst`、`smoke-report.json`、`smoke-logs.tar.zst`，按需包含 `host-assets.tar.zst`。`manifest.objects[]` 登记有效载荷的大小与 SHA-256；`manifest.json` 记录 `schema_version/protocol/tool/scenario/runtime_version/os/arch/image_id/base_image/base_digest/build_commit/node_protocol_version/min_node_protocol_version/smoke/objects`，带宿主机辅助资产时另有 `host_assets`（`asset_key/asset_version/target_dir/object/acquisition`）。`smoke-report.json` 须 `ok=true`，且 `arch/image_id/scenario` 与清单一致、`checks[]` 全部 `pass`。
2. **核验与登记**：在发布目录执行 `autoeval-environment release verify --release-dir <dir>`，通过后 `autoeval-environment release publish --release-dir <dir> --index <index.json>`；同一版本已登记不同摘要时拒绝覆盖。核验顺序为 `manifest → manifest_digest → signature → objects → smoke`（见 [Adaptor 环境契约](../adaptor/README.md#14-环境契约autoevalenvironmentv1)）。节点侧可用 `autoeval-environment handshake`、`scenarios`、`describe`、`env inspect`、`assets check` 做只读核对，用 `env import` 导入镜像。
3. **发布索引与对象**：发布到 `obs://aisbench/images/autoeval_benchmark_runtimes/<tool>/<scenario>/<runtime_version>/<arch>/`，并更新 `images/autoeval_benchmark_runtimes/index.json`（`releases` 与 `assets` 条目）。平台通过 `AE_RELEASE_S3_ENDPOINT/BUCKET/ACCESS_KEY/SECRET_KEY` 读取该索引与对象；未配置时复用 `AE_S3_*`（本地 Moto 部署可继续使用本地桶）。
4. **平台部署**：打开控制台「测评配置 → SSH 资源 → 部署测评镜像」（或调用 `POST /ssh-resources/{binding_id}/deployments`），选择场景、架构与 Runtime 版本，按需勾选数据集资产与宿主机辅助资产；平台按组件（runtime / host_asset / dataset）下载、经 SSH 传输、导入并复核镜像 ID，数据集只核对文件摘要、目录布局与 case 镜像，不下载题目数据。部署可用直连 / 受管代理 / 中转三种探测方式，失败组件可单独重试并查看日志。
5. **模板与冻结**：部署通过后写入 `runtime_inventory` / `asset_inventory`，平台据此合成执行模板（`deployment_templates.py`），预检按库存解析唯一 Runtime 与资产；任务提交时冻结身份，派发前复核漂移。历史手工 `executors` 模板只用于旧快照回放。
