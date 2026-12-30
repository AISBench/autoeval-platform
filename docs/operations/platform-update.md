# AutoEval 平台镜像与数据库升级

适用于已有数据的 Linux AMD64 / ARM64 内网单机 Compose 部署。[升级脚本](../../deploy/intranet/update-platform.sh)要求显式指定完整 Git 提交。前端、后端镜像和数据库迁移均从该提交构建。

### 已部署模型服务版本的数据库

从 `0055_target_versions` 升级时，保留原迁移记录。新版本通过 `0061_merge_site_targets` 汇合模型服务版本与运行时、数据集重复测评两条迁移线。再由 `0062_merge_reviews_targets` 汇合子任务审核分支。已应用任一 0061 迁移的环境仍需执行升级。请先在隔离副本运行 `alembic current`、`alembic heads`、`alembic upgrade head`，确认升级后只有一个目标版本。不要通过手动 stamp 跳过迁移。核对旧模型服务 ID、历史任务中的绑定和报告摘要，确认旧样本的 `repeat_index` 为 1。旧快照没有 `target_version_id` 时按原 `target_id` 解析，编辑服务后的新任务会固定新版本。

### v1.5.4 升级兼容性

- **迁移**　唯一终点为 `0067_merge_metrics_routes`，汇合过程指标与自定义配置的 `0066_merge_metrics_custom` 和路由事件的 `0064_job_route_events`。合并迁移不执行 DDL。已有 `0065_merge_metrics_planner` 的环境会补建路由事件表，已有路由事件表的环境会补齐过程指标等未应用的迁移。从 0063 升级时会先补齐资产范围和容器挂载目标两列，从主分支升级时会补齐模型版本、自定义配置等未应用的迁移。与 [PR #9](https://github.com/AISBench/autoeval-platform/pull/9) 共用同一份 `0055_target_versions` 及后续自定义配置迁移。保留已部署的 revision，不再新增同义迁移。未应用 `0056_custom_config_versions` 的环境会增加两个可空外键列和一个索引，已有行无须填值。合并其他分支后再次检查单终点。
- **服务 ID**　从「管理模型服务 → 编辑服务」复制固定 ID，或使用 `GET /api/autoeval/v1/target-bindings` 返回的 `id`。脚本、收藏链接、新任务和 `AE_ANALYSIS_TARGET_ID` 都使用这个根 ID。后继版本的 `target_version_id` 只供已冻结任务回读。旧脚本误存版本 ID 时，改用对应的固定 ID。
- **重新编译**　只改服务名称可继续使用原执行配置和曲线。修改地址、来源、远程模型或密钥会创建后继版本。新任务不再展示旧吞吐曲线，旧编译标记为不可用，直接提交返回 409。请按新版本重新编译各数据集并重新探测吞吐。已冻结的任务、历史报告及探测记录仍指向原版本，避免旧输入使用新凭据。
- **AutomationBench**　标准编译从模型服务填写 `params.api_base`，官方 Agent 默认复用该地址。手写配置须提供顶层地址，删除冲突的 `agent_kwargs.base_url` 或改成相同地址。即使未启用请求预算，缺失或冲突也会阻止预检，避免将凭据发往默认站点。
- **历史补充**　`AE_PROCESS_BACKFILL_SHA256` 仅在 development 和 test 生效。预发及生产只读取报告自身的正式数据和内嵌指标。详见[历史补充指南](../reporting/process-backfill.md)。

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

启用[执行器离线分词依赖](../catalog/tokenizers.md#执行器离线依赖)时，在运行 `check` 和 `apply` 的同一主机上导出 `AE_EXECUTOR_TOKENIZERS_WHEEL`，指向持久保存、容器运行用户可读的 Linux wheel 绝对路径。该文件不包含模型词表。脚本为本次更新中启用的 API、planning、planning-execution、monitored、probe、result 和 reconciler 配置只读挂载，并在停服前通过 API 容器校验运行时打包和文件摘要。未指定时沿用已有配置。取消挂载时须同步移除原 Compose 覆盖文件中的挂载和环境变量。自定义 Compose 拓扑请按同样原则单独适配，尤其要核对实际承担任务的 Worker。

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

## 四、失败处理

回滚时核对上一次生效的 Compose 文件顺序和挂载来源。若同一发布目录已更新，用备份中的 override 和对应旧版 web 目录恢复原站点配置，同时核对外层网关认证。check 失败时，按报错核对发布摘要、平台架构、现网项目文件、受保护配置和数据库身份。apply 在停服务后出错会中止并保留现场；先确认备份是否完整、迁移执行到了哪一步，以及新应用是否已开始写入。若迁移尚未开始，可用旧 Compose 和旧网页恢复原服务。迁移已开始且兼容性未知时，将同一备份点恢复到独立空卷，核对旧版本业务库、Temporal、S3 和报告后再切回。不要直接降级数据库或覆盖故障卷。脚本的 pg_restore 目录检查不替代隔离恢复演练。
