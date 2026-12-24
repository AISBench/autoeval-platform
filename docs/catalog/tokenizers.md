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
2. 将运行进程的环境变量 `AE_EXECUTOR_TOKENIZERS_WHEEL` 设置为 Worker 本机的 wheel 绝对路径。API、规划和执行 Worker 使用同一配置并重新启动。运行时打包和执行器解压均校验摘要，配置错误会阻止该包使用。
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
