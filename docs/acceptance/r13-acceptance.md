# R13 验收记录

## 2026-11-21 调整执行策略时复用环境检查

浏览器回归使用模拟接口。四个数据集预检通过后，调整数据集顺序并将 GPQA 样本并发改为 6，摘要持续显示「4/4 通过」，新增预检请求为 0。当前参数估算和最终提交均收到 GPQA 并发 6。将浏览器时钟推进至证据到期后，页面显示「已过期」并禁用提交，再调整执行策略即可触发预检。

本轮相关回归 61 项通过、9 项跳过；另行在独立 PostgreSQL 测试库运行统一任务专项通过。浏览器模拟和数据库专项均未调用真实模型。预检有效期、复用条件及提交时的容量校验见[任务规划说明](../planning/task-planning.md#查看预检进度与复用记录)。

## 2026-11-21 四数据集并行调度

| 验证环节 | 验证结果 |
| --- | --- |
| 控制台 | 浏览器接口模拟测试勾选 GPQA、MMMU-Pro、DeepSWE 和 AutomationBench，切换并行后显示 4，提交请求携带 `dataset_concurrency=4`。 |
| 规划与提交接口 | 两种请求模型都接受并发数 4，拒绝 0。按指定参数生成的四数据集计划保留并发数 4。 |
| Worker 调度 | 在独立 PostgreSQL 测试库配合模拟容器执行接口运行。四个不同子任务的容器创建事件全部出现在首次回收之前，随后记录四次回收。 |

本次验证覆盖从控制台提交参数到 Worker 调度的行为。四个正式容器在真实 SSH 主机上的同时运行时间及模型评分未在本次测量。下节记录真实主机的临时预检容器及其耗时。

## 2026-11-21 四数据集 SSH 预检与记录复用

控制台选择 GPQA、MMMU-Pro、DeepSWE 和 AutomationBench，使用同一 SSH 主机上的两条资源配置。页面显示一台主机和四个数据集执行节点。通过控制台再次检查相同配置，核对了两个预检任务的 Worker 事件和容器记录。

| 检查 | 预检任务 ID | 后台耗时（含排队） | 新建临时容器 | 复用记录 |
| --- | --- | ---: | ---: | ---: |
| 首次实检 | `77fb51f4-9b08-4c78-94ff-3cfd1e0ed409` | 87.4 秒 | 4 | 0 |
| 有效期内重新检查 | `2d4c23e3-8659-455b-b8e2-f38d7d8ca9c3` | 4.0 秒 | 0 | 4 |

首次实检产生四个不同的容器 ID。第二次返回的完整容器 ID、原始检查时间和来源任务逐项一致。两次都只执行环境预检，模型调用数为零。表中耗时来自这一对任务。

专项回归覆盖过期证据、模板变化、回收失败、组合快照有效期和控制台展示。运行结果为 32 项通过、7 项因专项环境未配置而跳过。

## 2026-11-19

- 独立 PostgreSQL 16.6 容器从空库执行 `alembic upgrade head` 成功，数据库当前版本为 `0038_cleanup_attempt_order`。验收容器随测试结束移除。
- 后端全量回归使用上述数据库，并开启本地真实容器契约测试。386 项通过、125 项跳过、1 项失败。唯一失败发生在 AgentX 契约夹具创建第二个容器时，`docker start` 超过测试的 20 秒等待上限。
- 随后单独复跑 R13 专项，启用同一 Python 镜像的真实容器夹具，13 项全部通过。夹具覆盖取消一侧、定向清理和另一侧继续完成。产物通过本地 Docker 命令读取。
- 真实 SSH 节点上的 AISBench、Harbor，以及 PEIR、AgentX 的专属工具失败和产物契约仍待验证。

### 回归复验

在 `165ef74` 上用独立 PostgreSQL 16.6 实例重新迁移空库。后端全量回归 387 项通过、131 项跳过。随后单独开启本地真实 Docker 夹具，R13 专项 15 项通过、4 项跳过。四项跳过为 SSH 生命周期及原生工具用例，待配置验收节点和作业。

### PEIR 与 AgentX 合同夹具

使用本地 Docker，为两个工具分别运行成功、取消和受控失败作业。测试替换容器内的工具入口为固定适配器夹具，保留生产容器生命周期和作业运行时。产物带工具名与子任务 ID，失败返回工具对应的固定原因码。专项结果为 17 项通过、4 项跳过。跳过项均依赖 SSH 验收配置。

### SSH 到 Docker 验收环境核对

现有本地 SSH 模拟器已通过 SSH/SFTP 协议测试，但缺少 Docker CLI。独立模拟器准备时，Docker Registry 的 HTTPS 请求收到 HTTP 响应，现有 Debian 软件包镜像端口也拒绝连接，本轮未获得可用于模拟器的 Linux Docker CLI。

| 验收项 | 当前证据 | 仍需验收 |
| --- | --- | --- |
| R13-01 节点匹配 | API 资源类型约束、工具版本匹配和预检快照测试 | 使用两个验收节点验证真实分配 |
| R13-02 原生调度 | AISBench 与 Harbor SSH 原生验收用例已加入 | 在固定镜像上执行并回收原生产物，核对 Harbor trial 资源 |
| R13-03 扩展工具契约 | PEIR 与 AgentX 固定适配器在本地 Docker 通过 | 经 SSH 运行相同夹具并通过 SFTP 回收产物 |
| R13-04 并发隔离 | 本地容器夹具覆盖取消和失败隔离 | 同一 SSH 节点上的并发与平台归档 |
| R13-05 容量与恢复 | 本地数据库迁移、回读失败重试与容器归属测试通过 | 真实 SSH Worker 中断和对象存储故障的端到端验收 |

### 已登记 SSH 节点的容器契约复验

通过已有资源绑定和受保护凭据引用生成临时验收配置。节点旧版 Docker 不支持 `docker create --pull`，修复后会核验本地不可变镜像 ID 再创建容器。PEIR 和 AgentX 两项远程固定适配器契约测试通过，覆盖状态查询、取消、失败、经 SFTP 回收专属产物及容器回收。两项用例共耗时约 184 秒。

### 原生工具预检

已从现有登记取得 GPQA 编译和工具档案，用已登记历史镜像启动独立 AISBench 容器。通过固定指纹 SSH 调用预检，结果显示 `adaptor_revision_mismatch`、`tool_identity_mismatch` 和 `no_supported_datasets`。本轮未提交模型作业，临时容器回收已确认。

历史 Harbor 镜像和验收目录仍可访问。镜像尚未证明具备 R13 所需的私有 Docker daemon。此前因轮询错过运行态而滞留的两个旧测试容器，已在核对容器 ID、归属标签和固定作业标识后回收，远端复查已确认不存在。

### AISBench 镜像差异定位

第二个预载 AISBench 镜像在独立容器中同样未通过适配器与工具身份预检，测试容器已回收。复查历史固定容器确认，它实际安装了当前锁定的适配器版本，且 GPQA 编译要求的工具目录和数据目录只在该容器内存在。宿主机对应的同路径目录不存在，历史容器也没有挂载项。原生验收需要将这些已核验的依赖以可重建的方式放入新镜像或登记只读挂载，再重新执行预检。

### AISBench 固定镜像构建及预检通过

在已登记 SSH 节点以本机已有 AISBench 基底镜像离线构建。构建上下文仅含两个固定提交的源码副本，未包含模型凭据或运行产物。适配器安装到专用路径，构建校验 Python 默认读取的适配器版本确实为锁定提交。验收镜像 ID 为 `sha256:6e074d466d3e24ee0121b47da0d6d7e06fa1a148d0ac724a80f865e62936edb3`。

使用匹配锁定版本的 GPQA 档案执行真实 SSH 隔离预检，执行就绪为 true，节点和数据集阻塞项均为空。预检容器和前一次失败构建的临时容器已回收。本次未提交 GPQA 作业或调用模型，仍需接入实际题目数据和受控响应后验收结果回收。

### AISBench 原生受控作业

在真实 SSH 节点用已核验的固定镜像创建独立容器，并断开容器的 Docker bridge。将历史固定执行器中的 GPQA CSV 定向复制到本次容器，复制前后 SHA-256 一致。用容器回环地址的固定响应服务替代模型入口，GPQA 范围固定为首个样本，批量和尝试次数均为 1。

首次夹具将 AISBench 的尝试次数设为 0，工具虽退出 0，但结果完整性未通过。将尝试次数改为 1 后，真实 AISBench 进程退出 0，SSH/SFTP 回收统一结果。按冻结样本映射及生产解析器核验，共 1 个样本、状态 success、完整性 complete。两次临时容器均已回收，外部模型调用为 0。Harbor 原生 trial 仍待验收。

### Harbor 私有 Docker 能力探测

历史 Harbor 固定镜像内含 Docker CLI 和 dockerd。隔离探测在不挂载宿主 Docker socket、断开外部网络的临时容器中进行。关闭默认 bridge 时私有 daemon 能响应，启用 bridge 时普通容器权限下出现 netlink `operation not permitted`。加入容器内网络管理能力后可成功创建和删除隔离 bridge，但向该 daemon 导入已预载 Alpine 镜像仍因 `unshare: operation not permitted` 失败。此结果尚不能证明可运行 trial。各探测容器已回收，未提交模型或 Harbor trial 作业。

### 全量回归复验

在 `100cfc8` 上使用独立 PostgreSQL 16.6 从空库迁移到最新版本。后端全量回归 392 项通过、132 项跳过。开启数据库专项后，容量测试 4 项通过，包括两个并发事务争抢最后一个名额。启用本机真实 Docker 后，R13 专项 20 项通过、4 项跳过。前端类型检查和生产构建通过。此前获得的真实 SSH 扩展工具与 AISBench 原生作业证据见上文。本轮尚未执行 Harbor 原生 trial。

### 同一 SSH 节点上的 AISBench 原生并发

在同一已登记 SSH 节点创建两个独立容器，使用同一固定镜像、相同的容器内数据路径及各自的回环响应服务。两个原生作业提交后，确认其中一个仍在运行并发起取消。取消侧进入 cancelled 并先完成容器回收。另一侧随后退出 0，通过 SFTP 回收并校验 1 个冻结样本，结果状态 success、完整性 complete。两侧容器均已确认回收，外部模型调用为 0。本用例验证了真实 SSH 容器及工具的并发隔离，平台数据库任务编排与 Harbor trial 附属资源仍需独立验收。

### Harbor 原生 trial 与资源回收

用户批准在已登记 R13 节点运行一只临时特权容器。容器使用历史固定 Harbor 镜像，外层网络为 none，未挂载宿主 Docker socket 或其他宿主目录。私有 Docker 导入预载 Alpine 后，成功运行独立子容器。Harbor 使用 nop 和固定 verifier 执行一个原生 trial，完成 1 项、异常 0 项、固定奖励 1.0。无外部模型调用。

经 SSH/SFTP 回读原生结果，校验值为 `5a9be5d15a641d98747aeeae505ed0c6c10d746a14b96ac6560db1e32b320a59`。私有 daemon 中剩余子容器、非默认网络和卷均为 0，临时外层容器也已按 ID 核验回收。该次证据覆盖 Harbor CLI、私有 daemon 与附属资源回收。经平台 Worker 提交 Harbor 原生作业仍待验证，生产节点权限配置需另行确定。

独立 PostgreSQL 16.6 迁移后，任务 API 与容量专项共 10 项通过，覆盖任务幂等、两个同节点子任务分别展示容器和清理状态，以及容量竞争。

### Harbor 镜像构建配方

`deploy/r13-harbor.Dockerfile` 将已验证的私有 daemon 启动参数封装进镜像。已在验收节点以历史镜像离线构建，产物 ID 为 `sha256:e48fd2612e31dbf64d7db9837db6510538f98d75e525eadc93fd702f9c039e91`。本轮验证了镜像构建与入口配置，未再次启动特权容器。该配方的工具依赖、节点权限与预载 trial 镜像仍需在平台 Worker 原生链路中复验。

### Worker 编排实机复验

PEIR、AgentX 两项真实 SSH 契约复跑均通过。独立数据库全量回归 393 项通过、132 项跳过，任务与容量专项 10 项通过，前端构建通过。

经用户批准，Worker 在已登记节点创建唯一一只离线临时特权 Harbor 容器。验收使用独立 PostgreSQL、临时 S3 协议服务和冻结的固定 trial。镜像内适配器版本、工具身份、数据集与私有 Docker 导入预检全部通过。作业终态为 failed，归档样本数为 0。容器回收确认成功、容量租约已释放，临时数据库与 S3 服务均已停止。此次未得到足以定位原生失败原因的持久证据，因此不将此前 Harbor CLI 通过等同于 Worker 原生成功验收。已补充结构化失败原因，并在真实 PostgreSQL 上验证其保留。

### Harbor Worker 镜像入口修复

对比上次 Worker 验收镜像与修复镜像。旧镜像的适配器包装器使用 `python -m autoeval_adaptor.cli`，锁定版本的 CLI 模块不会由此调用入口函数，执行 `--help` 时退出 0 且输出 0 字节。修复后显式调用 `main()`，输出 1,365 字节且包含 `--preflight-only`。构建门禁同时确认适配器来自锁定的 Git 提交。验收节点离线构建成功，镜像 ID 为 `sha256:bbdb046e2c3371545b8b12a8eb2e6506ebe087e43ad8cd31b68edb1c5fe8f7de`。本轮仅运行无网络的普通容器，Worker 原生作业仍需复验。

### 修复 CLI 后的 Worker 复验

经用户再次批准，用修复镜像启动一只无外网、无宿主挂载的临时特权容器。Worker 原生预检通过，远端作业退出记录为 succeeded，工具日志已产生。平台进入 archive_pending 后未在 240 秒内完成归档，临时容器和本地测试基础设施在退出时回收。未定位本次归档失败的确切位置。

已移除原生结果归档中重复调用的非必要进度读取，并保留首次归档错误类型。使用真实 PostgreSQL 注入进度读取和存储写入故障，验证结果能在存储恢复后完成归档、作业只提交一次，专项 10 项通过。本地回归不能证明远端归档已恢复，仍需复验。

### 归档传输分段复验

将远端工具日志和结果统一通过受限大小的 SFTP 暂存读取。两项真实 SSH 固定适配器用例均通过，分别回收超过 1 MiB 的完整日志尾部，并校验子任务专属末尾标识。另用真实 PostgreSQL 和独立 S3 协议服务验证固定 Harbor 成功产物，完成日志与样本归档、报告回读、回收确认和租约释放。后者使用固定远端响应。上述两段均已验证，但仍需真实 Harbor 作业的同次 Worker 归档复验来确认此前超时是否解决。

## 最终验收

修复归档传输后，Harbor Worker 原生作业在已批准的单个临时特权容器中通过。执行环境隔离外网且无宿主挂载，数据库和对象存储使用独立测试实例。Worker 预检通过，原生作业成功，父任务为 completed，子任务为 succeeded，归档了一个冻结样本，报告回读完整。容量租约释放，容器回收确认；远端复查两类验收归属标签下均为零。特权只用于验收夹具，生产执行模板仍由节点运行策略决定。

| 验收项 | 最终证据 |
| --- | --- |
| R13-01 SSH 资源与工具匹配 | 提交模型拒绝本地资源，覆盖所选池内版本匹配、缺少兼容模板，以及节点或挂载变更后预检失效。真实已登记节点通过固定指纹和镜像校验。 |
| R13-02 原生工具 | AISBench 通过真实 SSH 执行受控 GPQA 样本。Harbor 同次 Worker 完成原生离线作业及样本、报告归档。私有 daemon 的子容器、网络、卷回收另有原生试运行证据。 |
| R13-03 扩展工具 | PEIR、AgentX 的固定适配器在真实 SSH 节点通过启动、状态、取消、失败及产物和日志回读验证。 |
| R13-04 同节点并发 | 真实 SSH 节点上两个 AISBench 作业并发，取消一侧后另一侧完成。PostgreSQL 编排测试验证同一父任务内两个数据集的容器、租约和归档隔离。 |
| R13-05 容量与恢复 | PostgreSQL 并发争用只分配一个末位租约。故障注入覆盖丢失创建回执、Worker 中断、归档与回收失败，核对提交次数、容器身份、证据与租约。 |

最终后端全量回归 393 项通过、132 项跳过，启用独立 PostgreSQL 的任务和容量专项 10 项通过。前端类型检查及生产构建通过。修订后的 SFTP 测试桩覆盖大小边界、路径校验和暂存文件清理。

## 2026-12-02 Harbor 093778bf 候选重建验收

在独立工作树基于 `36513e0` 修改构建配方，以 `AISBench/harbor@093778bffdb8feff2a41ea5f9e4bad5e9df6ec14` 为固定源码。Ruff 全量检查通过；Harbor 相关后端回归为 **79 passed、13 skipped**。跳过项按各用例前置条件处理，未计为通过。

在 `179.214.2.3` 使用固定基镜像、源码 bundle 和 `uv_build 0.8.24` wheel 进行无网络构建。通用 Runner、DeepSWE 中间 Runner 和 host-socket Runner 的镜像 ID 分别为 `6b5f981f968191db8ecfa0f6391badf31cfaba81dd5f64dde8141ee782a3a023`、`991ae9733bfd23ba7b3722a3a8ddde8c1b22650bb1784a884a88a30ce08373fc`、`4888c8657b7ffeeb5e8a40d1aff15877cadbe8059cbf3aaa550738608b9e1349`。固定 egress sidecar 重建得到清单预期的 `4cf657021dad432abf9d8914b1dc52fc97f3b1c1a18b9044f7512e47110b422d`。

| 验证 | 实际结果 |
| --- | --- |
| 版本身份 | 三套镜像均为 `linux/amd64`，Harbor `0.21.0`、Git HEAD `093778bf`、AISBench `698ff2d1`、Adaptor `955089a`；实际模块位于 `/opt/autoeval-harbor-093778bf/src`，不再使用旧 `f59cb89` 路径。 |
| 断网导入与 CLI | AutomationBench Agent、相应 DeepSWE 离线 Agent、`DockerEnvironment`、Harbor CLI、Adaptor CLI 和 `/acceptance/runtime/bin/python` 均通过。 |
| DeepSWE 离线 Agent | 离线安装/复用、配置、命令构造和 AISLogger 异常分支通过；日志中的 `ValueError: original failure` 为测试主动注入。 |
| egress | 模拟模型的 1 秒和 18 秒响应成功，allowlist/no-network 拒绝生效，响应头 2 秒和建连 1 秒超时及字节数摘要均通过；未调用真实模型。 |
| host-socket 原生 Oracle | 113 个固定 Case 镜像 ID 全部匹配。`abs-module-cache-flags` 完成 1 个 trial、异常 0，reward=1，修复测试 20/20、回归测试 3/3。生产同样的 Compose 作用域规则用于本次原生检查。 |

候选与基镜像、现网镜像的 `pip check` 均返回完全相同的既有冲突：缺少 `pathlib`，以及 BFCL/tenacity、Google 系列包/protobuf、google-auth、setuptools 的版本约束冲突。该结果不是本次重建新增，但仍不满足本次发布门禁。因此通用私有 daemon 的完整 nop trial、候选资源灰度预检、Worker 同次归档和并发取消复验未继续执行，现网模板未切换，真实模型调用为 0。

## 2026-12-02 原生 DeepSWE 候选验收

在 Windows 工作站的 Docker Desktop Linux AMD64 引擎，按[构建入口](../integrations/deepswe/deepswe-task-deployment.md#原生-deepswe-构建)从上游 agent-runtime 构建三套候选。镜像的完整 ID、父镜像和实际导出的 tar SHA-256 见[候选制品清单](../../deploy/executors/deepswe/native/release.json)。

| 检查 | 实际结果 |
| --- | --- |
| 构建输入 | 三个源码包在 Windows 和 Linux 从同一组 Git 对象生成，逐字节一致。锁中两个构建/运行 wheel 按完整文件名及摘要校验。改动源码内容、替换同名 wheel、只提供其他版本 wheel 均在安装前被拒绝。 |
| 镜像身份 | 三个镜像均实测 AISBench `eb8e0522`、Harbor `093778bf`（0.21.0）、Adaptor `db6bf10c`。factory 均返回上游 `harbor.agents.installed.mini_swe_agent.MiniSweAgent`。没有从旧 DeepSWE 镜像复制代码或 wheel。 |
| 真实 Case、模拟模型 | 作业 `8d6ed5ed-78e1-4003-933c-f54f41b15e3f` 使用候选 host-socket 镜像、本地专用模板参数及固定的 `abs-module-cache-flags` Case 镜像（ID `85f743fa…`）。资源预检返回 `execution_ready=true`，数据集阻塞项为空，独立规划器未随本次直连试验装载。任务容器使用 Harbor 原生依赖包安装协议，加载 124 个锁定 Python 包。Agent 向 Case 自身回环地址的模拟服务发起一次 Chat Completions 请求。真实模型调用为 0。 |
| 计分与归档 | 模拟响应直接提交空改动。Adaptor 退出码 0，1 个 trial 完成，异常 0；原生 reward 为 0，修复测试 0/20、回归测试 3/3。通过平台归档函数写入独立 PostgreSQL 和持久化 MinIO；同键复投结果一致，回读原始字节 SHA-256 为 `cf7d752fa8e81e8c27ce669ad01a3868985bb8ecbd02b6b7157a182cb4918b2c`。按本作业的两个 Compose 标签复查，容器、网络和卷残留均为 0。 |
| 仓库回归 | 迁移隔离 PostgreSQL 后运行默认 pytest，同时提供锁定的上游 Adaptor checkout，630 项通过、241 项按前置条件跳过。另在隔离 PostgreSQL 与持久化 MinIO 上运行归档幂等专项，1 项通过。后端 Ruff、前端模块边界和生产构建通过。 |
| 发布门禁 | 基镜像与三套候选的 `pip check` 各返回同样的 11 项依赖问题，涉及 BFCL、tenacity、protobuf、google-auth 和 setuptools。候选保留为未晋级状态。SSH 节点部署、线上模板切换、真实模型及完整数据集测评均未执行。 |

历史 issue 38 制品镜像 ID 为 `sha256:31bd3acc6fdb13a9893b7570a511e4bdc9e4b6aed66a1dc674c1113cf72b0d17`，归档 SHA-256 为 `78c34c03a06382b859ac4a543846b001d564f1a881eeba96f096865412b8ef00`，供冻结任务追溯。
