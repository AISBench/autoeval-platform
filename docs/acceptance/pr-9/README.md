# PR #9 同步主线与自定义配置验收

[控制台选择、保存到已有配置与 GPQA 复测（v1.2.6）](v1.2.6/README.md)

[提案 #27](https://github.com/AISBench/autoeval-platform/issues/27) · [修复提交 586300f](https://github.com/AISBench/autoeval-platform/pull/9/commits/586300f04c631f29aa5847d6287107f21b031c2e) · 前端 v1.2.4

## 四项复查结果

| 问题 | 本轮处理与实测 |
| --- | --- |
| 原 PR 与主线有 10 个文件冲突 | 合并 `6d2573f`，保留部署资产校验、实时样本和计分、回答质量和版本绑定。重新生成 OpenAPI 和前端类型。合并演练返回与修复提交相同的文件树，针对主线的 `git diff --check` 通过。 |
| 两个 Alembic head 阻断升级 | 追加 `0061_merge_runtime_custom`，保留已发布迁移。3 条 PostgreSQL 升级路径得到同一结构，详见下表。 |
| Pier 被写入不支持的精度参数 | 在 DeepSWE 标准输入中区分 Pier 和 Harbor。Pier 仅接收并发和范围，调用时写入 `n_concurrent`。提交额外生成参数时返回 422。 |
| 派生编译找不到原编译的专用规则 | 在临时库中只给原编译绑定 Profile。按派生 ID 单独查询时没有匹配项，使用已核验的版本绑定后成功解析 5 个 Lite 样本，并发为 3。规则摘要变化时拒绝继续。另用固定库存验证工具族不匹配、清单归档、资产版本错误均不可用。 |

## 迁移验收

在 PostgreSQL 16.6 的独立临时实例中建立 3 个空数据库。分别升级到指定起点并查询 `alembic_version`，随后从 `backend/` 执行 `uv run alembic upgrade head`。全程使用临时数据，未连接业务库。

| 起点 | 升级后的唯一版本 | 结构比较 |
| --- | --- | --- |
| 主线 `0060_merge_runtime_dataset_heads` | `0061_merge_runtime_custom` | 一致 |
| 原 PR `0057_merge_repeats_custom` | `0061_merge_runtime_custom` | 一致 |
| 空库 | `0061_merge_runtime_custom` | 一致 |

对 `pg_dump -s --no-owner --no-privileges` 输出排除反斜线开头的会话指令并统一换行，三份 SHA-256 均为 `bdb32d839af325540a135ab58352d53c1344c99ccd0c25ea1b0c590d2f1e93ad`。该检查验证结构及版本记录，未用生产历史数据演练恢复。

## 浏览器验收

Chrome 加载本地 Vite 生产构建，核对侧栏 v1.2.4。共 16 项通过，其中 10 项使用模拟接口，6 项通过进程内 FastAPI 和临时 PostgreSQL 验证关键业务接口。以下 ID 均为本次临时数据。合并和迁移问题通过 Git、Alembic 和 PostgreSQL 复现，没有对应的旧版页面截图。

### 1. 配置 Pier 并选择专用规则

在紫色和金黄色主题下分别新建 DeepSWE 配置，选择 Pier 标准输入、原编译专用规则和全量清单。表单只显示并发和范围，填写 3 后保存返回 201。

![金黄色主题下的 Pier 参数和 7 个样本](v1.2.4/pier-config.png)

### 2. 从版本进入控制台并预览资源

点击「发起测评」，解析返回 200，版本与保存回执一致，派生编译 ID 非空。紫色主题下版本 `ab7c037c` 对应编译 `8e8e59cd`，金黄色主题下版本 `fbf09a53` 对应编译 `ca3bca46`。实际资源预览接口返回 Pier 工具和挂载，控制台显示全量 7 个样本、并发 3、已配置 1/1。节点登记、模型服务列表、部署挂载和执行模板使用夹具，未点击环境检查或提交。

![紫色主题下的资源预览和任务摘要](v1.2.4/pier-console.png)

### 3. 复测 Harbor 和历史配置

Harbor 的温度、top_p 均预填为 1。主动将温度改为 0.6，保存返回 422，提示冲突路径，应用固定参数后保存返回 201，解析返回 200。两种主题下补全未绑定的历史配置时，验证原参数保持不变。

![Harbor 应用固定参数后的页面](v1.2.4/harbor.png)

### 4. 核对样本进度、回复及证据异常

固定任务 `48a3bc92` 在归档前显示已结束的 `sample-a`。两条轨迹只有第二条收到截断回调，展开后分别为 8 Token、stop 和 0 Token、length。模拟报告证据校验失败，接口返回 503，页面提示证据不可用。监控对象使用内存存储。

![已结束的样本](v1.2.4/progress.png)

![回复及结束原因](v1.2.4/replies.png)

![证据校验失败的提示](v1.2.4/unavailable.png)

### 5. 复测 Badcase 历史比较

打开固定报告 `73275e91`，展开「比较配置」。温度为 0 的历史报告 `81d44045` 被纳入，温度为 0.6 的 `272be872` 被排除，历史平均保留 0.00。报告页面外层和证据校验结果由夹具提供，实际比较接口执行配置筛选和历史聚合。

![仅纳入 1 份匹配报告](v1.2.4/badcase.png)

## 回归与限制

- 从 `backend/` 运行 `uv run ruff check .` 通过。临时 PostgreSQL 升级后启用 `AE_CORE_POSTGRES_TEST=1`，运行默认 pytest，394 项通过、49 项条件跳过、0 项失败。浏览器专项单独执行。默认跳过项包括未启用的浏览器、外部基础设施、真实流水线及平台相关用例。
- 从 `frontend/` 执行 `npm run check:boundaries` 和 `npm run build` 均通过。Vite 提示主包超过 500 kB。测试客户端存在依赖弃用警告。
- 按[浏览器回归说明](../../../backend/tests/browser_checks/README.md)启用浏览器测试、临时 PostgreSQL 和本地预览地址。在 `backend/` 执行以下命令复验。

```powershell
uv run pytest -q tests/browser_checks/test_custom_versions.py tests/browser_checks/test_harbor_quality.py tests/browser_checks/test_repeated_evaluation.py tests/browser_checks/test_monitor_jobs.py
```

本次覆盖本地页面、业务接口、真实 PostgreSQL 和固定结果文件。未使用持久化 S3、真实 SSH 节点、Temporal Worker 或真实模型，未执行生产部署或模型测评。

## 历史记录（v1.2.3）

[提案 #27](https://github.com/AISBench/autoeval-platform/issues/27) · [修复和回归用例 43c9e72](https://github.com/AISBench/autoeval-platform/pull/9/commits/43c9e7216599caa9c34fbd1d8ea6f8987f9c6d33) · 前端 v1.2.3

## 检视结论

旧版 `a747372` 的问题依据来自检视记录、固定输入和接口复现。未留存旧版浏览器截图。下方截图均来自修复后本地 Chrome 验收，包含主动触发的冲突和证据异常。

| 检视意见与触发条件 | 修复后的行为与回归依据 | 浏览器步骤 |
| --- | --- | --- |
| [R1 缺启动配置时解析受阻](https://github.com/AISBench/autoeval-platform/pull/9#discussion_r4997054785) | 自定义版本与标准入口均在环境解析前应用仓库模板。`test_repository_templates_and_agent_defaults` 验证 GPQA、DeepSWE 缺少启动文件时使用内置模板，已有启动文件时保留 3 个工作进程，并核对 DeepSWE 适配器和依赖路径。 | 1–2 |
| [R2 结果已写出但没有已结束样本](https://github.com/AISBench/autoeval-platform/pull/9#discussion_r4997054790) | `test_harbor_scan_to_published_sample_ids` 在本地子进程运行容器扫描脚本，检查去重、别名、清单过滤、投影保存及完成数相同而样本变化的情况。 | 3 |
| [R3 不同采样参数的报告混入历史](https://github.com/AISBench/autoeval-platform/pull/9#discussion_r4997054794) | `test_harbor_history_only_compares_matching_generation` 分别改变输出上限、温度、top_p，验证不同配置均被排除，保留温度 0 和零分。 | 6 |
| [R4 DeepSWE 默认值与模型参数冲突](https://github.com/AISBench/autoeval-platform/pull/9#discussion_r4997054798) | 固定值只取 Agent 采样和模型配置路径，忽略 verifier 同名字段。选择标准后预填新配置的初始值，已有版本可手动应用。验证冲突路径、修正、保存及重新解析。 | 1–2 |
| 回调缺项导致截断标记移位 | `test_partial_callbacks_cannot_move_a_truncation_to_another_reply` 验证只按唯一响应标识或可核对的时间匹配。不能可靠配对时保留单一来源。覆盖回调先到、文件暂时不完整、监控刷新和归档读取。 | 4 |
| 报告证据校验失败时尝试接口返回 500 | `test_quality_attempts_handles_unavailable_report` 注入清单校验错误，接口返回 503 和明确提示。 | 5 |

## 执行范围

- 从 `backend/` 在两个独立的临时 PostgreSQL 16.6 库上分别运行 `uv run alembic upgrade head`。启用 `AE_CORE_POSTGRES_TEST=1` 后，`uv run ruff check .` 通过，`uv run pytest -q` 通过 186 项、跳过 44 项、失败 0 项。默认未启用浏览器、外部基础设施和真实流水线专项，Windows 未运行 POSIX 专项。测试客户端有依赖弃用警告。
- 从 `frontend/` 运行 `npm run check:boundaries` 和 `npm run build` 均通过。Vite 提示主包超过 500 kB。用本地 Vite preview 加载这份构建，验收脚本核对侧栏版本。
- 按[浏览器前置条件](../../../backend/tests/browser_checks/README.md)启用 `AE_BROWSER_TEST=1`、`AE_CORE_POSTGRES_TEST=1` 并设置本地预览地址。以下四组用例共 12 项通过，失败 0 项。其中 8 项使用模拟接口，4 项把关键请求转至进程内 FastAPI 和临时 PostgreSQL。前端及 API 均来自修复提交对应的工作树。
- 未启动 Worker、Temporal 或 SSH 作业，未连接真实模型和持久化 S3。此记录覆盖本地页面、业务接口和固定产物。截图中的任务与报告标识均为临时测试数据。

在 `backend/` 复验浏览器专项可运行

```powershell
uv run pytest -q tests/browser_checks/test_custom_versions.py tests/browser_checks/test_repeated_evaluation.py tests/browser_checks/test_monitor_jobs.py tests/browser_checks/test_harbor_quality.py
```

## 浏览器验收

### 1. 选择标准输入并修正冲突

用紫色和金黄色分别新建 DeepSWE 配置，选择测试模型、缺少启动文件的标准输入及全量清单。温度与 top_p 均预填为 1。把温度改为 0.6 并保存，接口返回 422，抽屉内显示字段路径及两个值。点击「应用固定参数」后温度恢复为 1。

![紫色主题下的保存冲突](conflict.png)

![金黄色主题下恢复固定参数](defaults.png)

### 2. 保存版本并载入控制台

保存返回 201。从该版本点击「发起测评」，解析接口返回 200，编译标识非空、版本一致且无解析阻断。控制台显示 DeepSWE 全量 7 个样本、2048 Token、温度和 top_p 均为 1。模型列表、服务和资源使用夹具，验收停在待选主机，没有提交模型任务。

![控制台中的版本和清单](console.png)

### 3. 核对已结束样本

在测试任务 `acd9183f` 发布固定进度，工具标识 `datacurve/a` 映射到 `sample-a`。打开任务详情，归档前已结束列表只有该样本，样本执行记录仍为空。监控对象使用内存存储。

![归档前的完成列表](progress.png)

### 4. 核对部分回调和回答明细

写入两条轨迹，只给第二条写入模型回调。页面平均输出 4、最大输出 8 Token，截断和空答各占 1/2。点击平均输出，展开两条回复，第一条为 8 Token、stop，第二条为 0 Token、length。尝试累计 8 Token。

![回答质量汇总](quality.png)

![两条回复的结束原因](replies.png)

### 5. 模拟报告证据不可用

为同一样本写入尝试记录，模拟读取当前报告时证据校验失败。点击截断率，确认尝试接口返回 503，样本区域提示无法读取指标。

![报告证据不可用提示](unavailable.png)

### 6. 排除不同温度的历史报告

在临时库写入三份 AutomationBench 固定报告。报告外层页面及证据校验返回值使用夹具，Badcase 查询、配置比较、样本和历史聚合使用实际实现。打开报告 `7637e6f1` 的「Badcase 分析」，展开「比较配置」。接口仅纳入温度为 0 的 `c5dd28cb`，排除温度为 0.6 的 `9fab26d0`。页面显示有效历史 1 份、历史测评 1 次、历史平均 0.00。

![Badcase 同配置历史](badcase.png)
