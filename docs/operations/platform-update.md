# AutoEval 平台镜像与数据库升级

适用于已有数据的 Linux AMD64 / ARM64 内网单机 Compose 部署。[升级脚本](../../deploy/intranet/update-platform.sh)要求显式指定完整 Git 提交。前端、后端镜像和数据库迁移均从该提交构建。

## 一、构建平台包

在与目标架构一致的 Linux 构建机上，从 AutoEval 仓库根目录执行。需要 Git、Node.js 22+、Docker、uv 和 Python 3.12/pip；构建环境应与后端基础镜像的 Linux ABI 兼容，能够访问锁定的依赖与镜像。REL 为尚不存在的绝对目录。

```bash
git fetch origin main
export REV="$(git rev-parse origin/main)"  # 发布 PR 时改用已验收的完整提交 SHA
export REL="/srv/releases/platform-${REV:0:12}-$(uname -m)"
bash deploy/intranet/update-platform.sh build
```

记录 REV、该提交 frontend/package.json 的版本及最后输出的 SHA256SUMS 摘要并通过可信通道传递。将整个 REL 和升级脚本传到平台机，保留当前发布目录。两种平台架构分别构建。复用缓存或从 OBS 中转时使用同一份完整校验清单。

## 二、现场预检

平台机需要 Bash、Python 3、flock 及支持 `up --wait` 的 Docker Compose v2。按实际路径设置以下变量，在同一个 Shell 执行。API_CONTAINER 必须是当前线上 API 实例；脚本从其标签读取项目名、工作目录、有序 Compose 文件和启动时登记的环境文件，要求部署账户可写该工作目录。沿用启动时的环境变量、profiles 及环境文件。服务名和网关静态挂载按仓库标准布局；外置数据库、外部网关或自定义服务名需要先适配脚本。

```bash
docker ps --format '{{.Names}} {{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}}'
export REV=替换为构建时记录的40位提交
export REL="/srv/releases/platform-${REV:0:12}-$(uname -m)"
export API_CONTAINER=autoeval-platform-api-1
export SUMS_SHA256='替换为构建机记录的64位摘要'
SCRIPT=/opt/autoeval/update-platform.sh
bash "$SCRIPT" check
```

check 校验包、架构和提交，导入本地镜像，在新目录解包网页并验证网关配置；临时 API 容器读取当前迁移版本和目标 head。此阶段不切换服务。检查输出中的服务清单；运行中与 API 使用同一镜像的可选 Worker 会被纳入。其他需要同步升级的同项目角色在 check 前设置，例如 `export EXTRA_SERVICES=langfuse`。独立 Compose 项目中的进程需单独协调。

在执行 check 前完成以下准备。离线升级包必须携带本次源码的升级脚本。

- 在受保护的 API 环境文件明确设置 `AE_AUTH_MODE`，检查旧 Compose 的 `environment` 是否覆盖了 `env_file`。生产环境使用 HTTPS，按[后端身份配置](../../backend/README.md#生产-oauth-与诊断接口)配置前端和回调地址。OAuth 站点选择 `oauth`，升级前验证提供方可访问且已完成管理员登录。AiClusterHub 子应用选择 `aiclusterhub` 并核对透传令牌与管理员原生登录。
- 隔离内网选择 `password`。已有超管时，先在原系统创建、提升并验证密码超管。仅在尚无任何超管的首次部署或旧系统升级时，在 check 和 apply 前设置 `export BOOTSTRAP_ADMIN=site-admin`，按现场需要替换用户名。apply 在数据库升级后、服务启动前通过交互终端收取密码，完成后执行 `unset BOOTSTRAP_ADMIN`。不得把密码写入脚本或环境变量。未指定初始化用户名时，密码模式会在停机前检查现有密码超管。详见[离线建号](../../backend/README.md#隔离内网的首位超级管理员)。
- check 和 apply 都要求当前网关运行。脚本复制容器的 `/etc/nginx/conf.d/default.conf`，只迁移旧试用版 Basic 认证。自定义 Basic 规则会中止升级，先逐域名和路由核对。新网关只读挂载本次发布目录下的配置，修改原部署目录的 nginx.conf 不再生效。保留原配置、挂载目录和外层网关设置用于回滚，平台登录验证后再解除外层 Basic。

## 三、维护窗口内升级

1. 关闭新任务入口、暂停定时提交，等待在途任务和远程执行结束。保存旧镜像、网页、有效 Compose、受保护配置及历史报告标识。按恢复手册备份并验证可还原的业务库、Temporal 和 S3 对象。检查可用磁盘空间；确认新镜像中的 API 所连接的数据库就是 Compose 的 postgres 服务与下方 DB_NAME 对应的数据库。[备份与隔离恢复](https://github.com/llauren48/AutoEval-Platform/blob/8912940/.skills/deploy-autoeval/references/acceptance-recovery.md)
2. 在同一维护窗口仅运行一次 apply，保持外层入口处于维护状态。脚本停止网关和列出的业务进程，再新增一份业务库转储并检查归档目录，运行迁移，核对 current 与 head，重建 API、Worker 和网关。基础设施复用现有容器与卷。

```bash
export DB_USER=autoeval DB_NAME=autoeval
export BACKUP_DIR="/srv/backups/platform-${REV:0:12}-$(date +%Y%m%d-%H%M%S)"
bash "$SCRIPT" apply
```

3. 将 `$REL/platform.override.json` 作为最后一个 Compose 文件加入日常启动配置。该路径仅在网关启动成功后原子更新。重复 apply 会先把旧文件备份到 `$BACKUP_DIR/platform.override.json`。保留 REL 内本次生成的 web 目录，网关持续挂载其中的 dist 和 nginx.conf。用真实客户端登录并核对侧栏版本与构建时记录的前端版本一致、API readiness、原 Temporal 命名空间中的 Worker 轮询、历史报告与证据对象。已有 Langfuse 的环境另验导入 Worker 和历史 Trace。用无会话浏览器验证首页直接进入“登录工作空间”，匿名请求 auth/me 和 admin/config 返回 401 且无 Basic 挑战。平台内登录验证通过后开放提交。

## 四、运行时镜像与数据集资产升级

上述步骤只升级平台服务与业务库。执行节点上的测评 Runtime（如 `ais_bench/llm_accuracy`、`ais_bench/harbor_agent`、`pier/pier_agent`）、宿主机辅助资产与数据集资产通过平台部署页下发，不随平台升级自动更换。

1. 在控制台或 API 环境配置发布源：`AE_RELEASE_S3_ENDPOINT`、`AE_RELEASE_S3_BUCKET`、`AE_RELEASE_S3_ACCESS_KEY`、`AE_RELEASE_S3_SECRET_KEY`（例如 `https://obs.cn-north-4.myhuaweicloud.com`、`aisbench`）；未配置时复用 `AE_S3_*`。发布索引为 `images/autoeval_benchmark_runtimes/index.json`，场景对象位于 `images/autoeval_benchmark_runtimes/<tool>/<scenario>/<runtime_version>/<arch>/`。发布端先执行 `autoeval-environment release verify --release-dir <dir>`，再 `release publish --release-dir <dir> --index <index.json>`；同一版本已登记不同摘要时拒绝覆盖，需要更新版本号而不是覆盖旧版本。详见[部署入口](../../deploy/README.md#运行时镜像发布与平台部署)与 [Adaptor 环境契约](../../adaptor/README.md#14-环境契约autoevalenvironmentv1)。
2. 在「测评配置 → SSH 资源 → 部署测评镜像」选择节点与场景，架构与下载方式（直连 / 受管代理 / 中转），按需勾选 Runtime、宿主辅助资产与数据集资产；也可调用 `POST /api/autoeval/v1/ssh-resources/{binding_id}/deployments`。平台按组件（`runtime` / `host_asset` / `dataset`）后台执行，进度、日志持久化，失败组件可 `POST /api/autoeval/v1/deployments/{id}/retry` 单独重试，下载对象按摘要缓存在 `AE_DEPLOYMENT_CACHE_DIR`（默认 `/tmp/autoeval-deploy-cache`）。数据集资产只核对节点文件摘要、目录布局与 case 镜像，不下载题目数据；下载方式可用 `/deployment-connectivity` 预探测。
3. 部署回执复验后写入 `runtime_inventory` 与 `asset_inventory`，`resources/runtime_selection.py` 按库存解析唯一 Runtime 与资产，`resources/deployment_templates.py` 自动合成执行模板。可用 `POST /api/autoeval/v1/ssh-resources/{binding_id}/runtime-default` 切换默认 Runtime。已提交任务在冻结快照中保存 Runtime 与资产身份，派发前由 `evaluation/freeze.py` 复核；库存变化导致漂移时任务被阻塞并报告漂移项，需通过新的部署恢复一致或让任务使用冻结身份对应的库存。
4. 当前迁移头包含 `0055_runtime_deployments` 至 `0059_asset_bindings`：分别用于部署记录、宿主机辅助资产、部署回执、数据集资产绑定与资产绑定。升级 API 与 Worker 前先执行 `uv run alembic upgrade head`（工作目录 `backend/`），并确认 API 与规划/执行 Worker 读取同一份发布源配置。

## 五、失败处理

回滚时核对上一次生效的 Compose 文件顺序和挂载来源。若同一发布目录已更新，用备份中的 override 和对应旧版 web 目录恢复原站点配置，同时核对外层网关认证。check 失败时，按报错核对发布摘要、平台架构、现网项目文件、受保护配置和数据库身份。apply 在停服务后出错会中止并保留现场；先确认备份是否完整、迁移执行到了哪一步，以及新应用是否已开始写入。若迁移尚未开始，可用旧 Compose 和旧网页恢复原服务。迁移已开始且兼容性未知时，将同一备份点恢复到独立空卷，核对旧版本业务库、Temporal、S3 和报告后再切回。不要直接降级数据库或覆盖故障卷。脚本的 pg_restore 目录检查不替代隔离恢复演练。
