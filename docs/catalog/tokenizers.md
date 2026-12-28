# 模型分词器管理

精度任务按所选模型服务对应的**模型版本**自动匹配分词器。普通 LLM 按完整回复及模板边界拆分。AutomationBench 与 Mini-SWE-Agent 通过可核验的响应通道计算正文及其他输出。Harbor 与 Pier 均可使用兼容的 Agent 证据。模型的输入、输出、推理用量仍来自原生计数，分项不再加到总量中。分词器不可用或分项校验失败时保留原生推理，整例分项留空。历史版本见[映射与回退](../reporting/process-backfill.md#全版本扫描与增量核验)。性能任务和正式计分保持原有行为。

## 登记、上传和切换

1. 更新前端、API 与[执行 Worker](../../backend/README.md#后台进程)。在 `backend/` 运行 `uv sync --frozen`，确保 API 可写入并读取持久化 S3，发布报告的 Worker 可读取同一桶。使用现有资产表，无新增数据库迁移。
2. 在控制台登记模型和模型版本。在已登记模型的「管理分词器」中选择模型版本。也可以从「数据工作台 → 模型列表」进入，或从「模型服务」的对应行直接管理该服务的模型版本。仅有外部成绩的模型须先登记。
3. 从该模型的确切发布版本取得可信的 **tokenizer.json**。上传单个 UTF-8 JSON 原文件，最大 20 MiB。使用非空基础词表，关闭 padding 和 truncation。平台只用固定版本的 `tokenizers` 解析文件，不加载 Python 脚本或模型权重。
4. 填写 1 至 80 个字符的版本号，以字母或数字开头，后续还可用点、下划线、加号和连字符。点击「上传版本」，核对大小和 SHA-256。上传成功后仍需点击「绑定」。相同模型下禁止覆盖同名版本。
5. 多个服务引用同一模型版本时共用绑定。点击「切换到此版本」可升级或切回旧版。「解除绑定」停止为新任务使用托管分词器，保留所有历史版本。如有并发修改，刷新并核对当前绑定后再操作。
6. 在精度测评中选择服务，检查提交摘要里的分词器。以提交成功时的「任务管理 → 配置快照」为准。提交后变更绑定不会影响该任务的续跑、重试、报告恢复或旧报告。无需为新任务运行历史回填。

## 新任务在脱敏前分词

提交前在模型管理中确认目标服务的**确切模型版本**已有绑定，并检查执行 Worker 的 S3 读权限。执行环境可以预装 `tokenizers==0.23.3`，也可以使用下方的离线包。预装时，在执行器和运行 AISBench 的 Python 环境中分别运行 `python -c "import tokenizers; print(tokenizers.__version__)"`。更新执行 Worker 后再提交新任务。只更新报告 API 无法改变已派发作业。

- Worker 根据快照从 S3 读取固定文件，核对模型版本、大小和摘要，随每个精度子作业通过标准输入发送。执行器再次校验摘要，使用作业私有文件，把模型名、版本摘要和私有路径提供给适配器及计数模块。文件内容不进入任务快照、落盘作业规格、命令行或报告。正常结束、中断和启动失败均有清理路径。
- 精度任务按 `llm_accuracy`、`harbor_agent` 和 `pier_agent` 路径采集，预览脱敏前核验响应。进入报告的分项只包含计数和来源信息。原始回复已经被上游替换、推理通道缺失、分词结果与原生计数不符时仍保留缺项。执行器日志出现 `Frozen tokenizer unavailable in executor` 时检查上述依赖和文件校验。
- 完成后在过程指标查看分词器摘要及覆盖情况。历史归档没有保存原件或计数时，事后绑定无法还原被替换的文本。详见[脱敏前采集复验](../acceptance/issue-14-all.md#新任务脱敏前采集复验)。

### 执行器离线依赖

精度镜像无法预装分词库时，支持从执行 Worker 随运行时下发固定 wheel。适用环境为 Linux x86_64、glibc 2.17 及以上、CPython 3.10 及以上，作业私有目录须允许加载动态库。

1. 从 `backend/uv.lock` 获取 `tokenizers==0.23.3` 的 `cp310-abi3-manylinux_2_17_x86_64` wheel。SHA-256 为 `376851d22bcf9d650a5c3090bb83e6cf9e895fbf0595369fa4cd43c1f69b5f87`。该摘要用于核验执行依赖，模型管理中仍上传各模型自己的 `tokenizer.json`。
2. 将运行进程的环境变量 `AE_EXECUTOR_TOKENIZERS_WHEEL` 设置为 Worker 本机的 wheel 绝对路径。API、规划和执行 Worker 使用同一配置并重新启动。运行时打包和执行器解压均校验完整文件摘要，超过 64 MiB 的包拒绝加载。文件缺失、不可读或摘要不符时，打包记录警告并跳过该包，预检和任务仍能使用镜像内依赖。镜像也缺依赖时不产生依赖分词器的估算，原生计数保留。部署脚本对显式配置的离线包仍会在停服前执行严格校验。
3. 已绑定的精度作业临时解压到私有目录，为当前进程和子进程提供导入路径。结束时清理临时目录。无需修改宿主机 Python 或原有镜像。未设置变量或平台不匹配时仍需在执行镜像中安装分词依赖。
4. 回退时移除该环境变量并重启相关进程。复用 Docker 容器时，后续作业会选择不带 wheel 的运行时目录。保留原分词器版本、模型绑定及历史报告。

在联网环境准备依赖文件，按下列命令下载，无需安装。把通过校验的文件复制到 Worker 可读的受保护目录。不要将文件提交到 Git。

```sh
python -m pip download --only-binary=:all: --no-deps --platform manylinux_2_17_x86_64 --implementation cp --python-version 3.10 --abi abi3 --dest wheelhouse tokenizers==0.23.3
```

在 `backend/` 对实际文件执行以下检查。将示例路径替换为进程可见的绝对路径。容器化 Worker 需要把文件只读挂载到对应位置。

```powershell
$env:AE_EXECUTOR_TOKENIZERS_WHEEL = 'D:\wheelhouse\tokenizers-0.23.3-cp310-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl'
uv run --frozen python -c "from autoeval.planning.planning_transport import WHEEL, runtime_files; print(WHEEL, len(runtime_files()[WHEEL]))"
```

```sh
export AE_EXECUTOR_TOKENIZERS_WHEEL=/opt/wheelhouse/tokenizers-0.23.3-cp310-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl
uv run --frozen python -c 'from autoeval.planning.planning_transport import WHEEL, runtime_files; print(WHEEL, len(runtime_files()[WHEEL]))'
```

预期输出文件名和 `3396193` 字节。通过后按[后台进程表](../../backend/README.md#后台进程)启动服务。在任务配置快照核对绑定，再到「过程指标」查看实际使用的分词器摘要、分项和覆盖。离线包只在已绑定的作业进程内生效，从空闲容器执行 `pip list` 无法验证该路径。

|现象|检查方法|
|---|---|
|打包失败、摘要不匹配|检查启动进程的环境变量、挂载路径、文件可读性及锁定摘要。不要修改校验值来适配其他包。|
|SSH 握手前断开|核对登记端点及获准的网络路径。仅 TCP 建连无法证明 SSH 已就绪。连接恢复后核对固定主机指纹与镜像 ID，再检查镜像内 Python。|
|运行时回读校验失败|检查容器工作目录的可写性、剩余容量和已有文件。所有文件的回读摘要都应匹配。|
|绑定正确但依赖不可用|核对架构、glibc、作业私有目录的动态库加载权限及子进程导入路径。平台不兼容时使用匹配的预装环境。|

## 匹配和排查

- 快照固定模型版本 ID、分词器 ID、版本号、绑定修订号、字节数和 SHA-256。文件以内容摘要归档到 `tokenizers/v1/<sha256>/tokenizer.json`，相同内容共用对象。备份及恢复时保留该前缀和资产表。Worker 按存储端、桶、摘要和大小缓存最近四份校验成功的分词器。
- 打开「报告管理 → 过程指标」核对任务分词器和完整摘要。「已使用」表示至少一次选中尝试有对应分词器的估算，各分项的覆盖单独计算。仅当事件模型与任务远端模型匹配、通道边界有效、思考分词数与原生 reasoning 一致，且分项不超过原生输出时才估算。其他输出为输出扣除推理和正文的余量。
- 若显示「分词器不可用」，检查 Worker 的依赖、桶、对象可读性和摘要。若显示「缺少匹配的完整事件」，检查远端模型名及 [AutomationBench 归档条件](../integrations/unified-output-integration.md#automationbench-新任务自动采集)。缺失值不补零，未核验的估算不会覆盖原生计数。
- 从未设置绑定的版本和旧快照沿用兼容的进程配置。显式解绑或冻结文件不可用时，发布报告不会切换到环境变量中的其他文件。平台按摘要排除不匹配的执行器估算。历史报告仍可按[本地回填说明](../reporting/process-backfill.md)单独处理。

## 接口

使用与模型登记相同的登录权限，路径前缀为 `/api/autoeval/v1/models/{model_id}`。路径 ID 使用登记记录 UUID。接口返回的 `data` 包含 `versions` 和 `bindings`。

| 方法和路径 | 用途 |
| --- | --- |
| `GET /tokenizers` | 查看本模型的版本列表和当前各模型版本的绑定修订号 |
| `POST /tokenizers?version=v1` | 请求体直接发送文件字节，Content-Type 为 `application/octet-stream` |
| `PUT /versions/{model_version_id}/tokenizer` | JSON 请求体含 `expected_revision` 和 `tokenizer_id`，首次修订号为 0，解除绑定时 ID 传 null |

拒绝跨模型引用。版本重名或绑定修订不符返回 409，过大返回 413，媒体类型错误返回 415，无法解析返回 422，归档校验失败返回 503。参见[真实数据复验](../acceptance/issue-14-tokenizers.md)。

## 网关和独立执行镜像

1. 给已绑定分词器的模型版本另建模型服务，选择网关实际返回的完整路由名。只将网关的 HTTPS 主机名加入本地 API 的允许列表，凭据通过凭据管理登记。保留原服务及历史任务快照。
2. DeepSWE 使用 Pier 时，为该编译版本登记独立的 Pier 评测配置。手工模板沿用已登记节点的 Rootless Docker 辅助程序，设置 `private_docker=true`、`shared_trial_workdir=true`、`offline_case_images=true`，单独指定 Pier 的镜像摘要、工具版本、只读任务目录和该样本镜像归档。预检与执行均使用镜像内声明的 Pier Python。不要把 Harbor 镜像填入 Pier 模板。
3. 模型服务名包含斜杠时，Mini-SWE-Agent 的 OpenAI 兼容调用保留整个路由。原始 Mini 配置和 ATIF 都记录同一冻结请求路由，且所有响应都来自同一部署时，允许返回的部署名和路由名不同。仍逐轮核对调用、工具、计数和分词结果。修复过的残缺 JSON 不走这条路径。
4. AISBench 有一种双通道输出会在推理与正文之间插入 `</think>`。只有独立正文与末尾完全一致、分隔符唯一且原生推理计数通过分词核对，才按此格式拆分。单独一个闭标签不能证明分界。缺起止时间的历史预测还须与派发清单、模型、样本、原生用量和请求计时一致。缺项仍留空。
5. 预检与执行均根据镜像中实际安装的适配器选择 CLI 参数。旧版 `955089a` 不接受 `--local`。编译版本和安装版本分别留存，要求精确匹配的过程指标适配器仍校验提交号。
6. 采用私有 Rootless Docker 的 Pier 模板时，平台只对该容器内的 `pier run` 修正日志属主映射。内部 UID 0 映射到启动私有 daemon 的普通用户。直接把外层 UID 写入内层会导致控制器无法读取补丁。切勿对整个输出目录开放写权限。

### 隔离网络与 AutomationBench 验收镜像

- Harbor 运行器能解析域名时，隔离的样本容器仍可能没有可用 DNS。任务的 `api_base` 使用 HTTPS 默认端口、未携带用户信息、查询参数或片段，且主机名明确列入冻结的 `extra_allowed_hosts` 时，平台将源站传给该作业的 `AE_DEEPSWE_MODEL_ORIGIN`。带有 [Harbor 网络辅助程序](../../deploy/executors/harbor/harbor_model_network.py) 的镜像再核对阶段白名单，通过后在运行器解析 IPv4，供网络控制容器和样本共享。请求仍使用原域名校验证书。先核对运行器的解析结果和阶段策略，切勿关闭 TLS 或放宽白名单。
- 使用 [AutomationBench 验收保护脚本](../../deploy/langfuse/acceptance/automationbench_budget_guard.py) 时，在样本镜像内将该文件安装为 Python 的 `sitecustomize.py`。运行器和样本镜像均需固定相同的 `AE_ACCEPTANCE_API_BASE`（含 API 路径）、`AE_ACCEPTANCE_MODEL`（完整路由）、`AE_ACCEPTANCE_EFFORT`、`AE_ACCEPTANCE_MAX_REQUESTS` 和 `AE_ACCEPTANCE_MAX_OUTPUT_TOKENS`。镜像内不写凭据。未指定地址时保护脚本沿用原直连默认值。网关任务应明确配置，原直连镜像会在预检拒绝其他地址。
- 更新模板时同时核对运行器镜像 ID、任务 Dockerfile 引用的镜像标签、只读镜像归档及其 ID。保留原模板供回退。预检通过后，官方 Agent 使用与任务相同的 `base_url`。保护脚本按进程限制请求数，拒绝重复请求和配置不符的请求，禁止跟随模型端点重定向。按 `budget-audit.jsonl` 核对请求与响应，再检查样本得分和终态。HTTP 成功不代表任务通过判分。
- 查看部分覆盖时，用逐轮记录核对原生推理和分词估算。已通过一致性检查的脱敏前计数可沿用，归档脱敏造成的空缺不会覆盖该计数。分词器与服务计数不一致的轮次仍标明原因。只有全部轮次通过时，三项分量才进入整例分布。独立判分耗时只接受与试次、样本、结束时间匹配且位于试次内的原生时间区间。

当网关返回的部署名与路由不同，AutomationBench 还须核对首个运行事件与完成记录的配置摘要、已冻结分词器对应的完整路由、每轮请求的显式模型名及唯一部署名。仅接受路由末段将点改为连字符并追加连字符和 6 至 8 位数字的形式。混用部署、缺少绑定或摘要不一致时，保留独立可核验的原生统计。详见[真实复验](../acceptance/issue-14-all.md#三项-agent-实测复验)。

### Pier 归档中断恢复

先核对原子任务、容器 ID、作业终态和挂载，再恢复原 Worker 的归档活动。新 Worker 会校验原容器并安装当前读取脚本。原有只包含路径和大小的受保护预览保持原状态，文件清单或内容冲突仍阻止归档。不要重新提交测评来重建证据。

开发或测试环境中，已有首次执行的 Pier 权限错误报告可通过 `autoeval.reporting.process_backfill` 的 `--enrich-existing` 预览恢复。只读取报告截止前同一子任务封存的工作区，核验试次、样本、两个原生轨迹的路径、大小与 SHA-256，并逐轮核对原生用量。补充索引只保存统计和证据摘要，不改变原有状态、分数或预览权限。缺少封存工作区时保留缺失。参见[真实执行与离线复核](../acceptance/issue-14-all.md#远端真实模型验收)。

AutomationBench 官方 Agent 需要显式设置 `agent_kwargs.base_url`，平台从已登记的 `api_base` 传入。启用直连请求预算保护的旧验收镜像不支持其他网关。遇到 `automationbench_sampling_mismatch` 时先核对服务地址、模型、输出上限与推理参数，选择允许目标服务的受控镜像。不要关闭预算检查。

预检只检查执行环境。正式请求遇到支付错误时，先核查模型服务的计费状态，再决定是否追加尝试。Linux 执行器在 CLI 退出后遮盖 `.adaptor/*.py`、运行目录 `configs/*.py` 和输出根目录 `adaptor.log` 中的当前凭据。执行期仍需限制宿主机目录权限，异常中断后应检查残留配置，勿直接分享作业目录。
