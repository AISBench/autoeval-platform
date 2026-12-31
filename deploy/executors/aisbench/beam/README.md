# Transformers 原生选优的离线候选镜像

适用于 Linux x86_64 的 R13 AISBench 镜像。该镜像给本地权重执行器准备 CPU 束搜索依赖。使用 [策略文件](policy.json) 核对 N=2、长度惩罚 1、关闭采样、返回两个序列及序列分。选择器为 `transformers-4.57.6-beam-search-lp1`，按照原生排名先选择首位，再读取其判分。

此环境与聊天 API 分开。普通 AISBench 的 `llm_accuracy` 不会因声明 `best_of_n` 自动切换模型后端。即使使用该镜像，也不能通过火山 API 参数让远端服务返回本地 Transformers 的束搜索分数。

## 从控制台提交 GPQA 首例

此模式限定 GPQA Lite 首例 `gpqa_diamond:0`、Qwen3-0.6B 和固定选择器。使用独立 SSH 执行配置。不要替换已有在线任务的默认镜像。

1. 按下文构建镜像，登记其完整镜像 ID 和锁定的 AISBench revision。API、规划 Worker 和执行 Worker 使用相同的 `AE_PLANNING_CONTAINER_CONFIG`。保留 AISBench 数据集挂载，另将权重目录和下文的样本文件分别只读挂载到 `/opt/beam/model` 和 `/opt/beam/sample.json`。文件摘要见 [beam_cpu.py](../../../../backend/src/autoeval_runtime/beam_cpu.py)。
2. 在模型管理登记本地服务，模型名为 `Qwen3-0.6B`，不填 API 密钥，使用保留地址 `https://beam.autoeval.invalid` 标识离线服务。执行器通过本地文件加载权重，Docker 使用 `--network=none`。预检核对镜像、依赖、权重、分词器、清单中的样本身份和摘要。
3. 在 GPQA 标准输入中使用下列参数，保留工具目录和标准输入的其他必需字段，移除自定义 `generation_kwargs`。指定 [process-adaptor.json](../../../../backend/tool-locks/process-adaptor.json) 的完整 revision 编译，绑定该资源与仅含首例的 Lite 清单。

```json
{
  "model_type": "transformers_beam_cpu",
  "datasets": ["gpqa_gen_0_shot_cot_chat_prompt"],
  "batch_size": 1,
  "max_num_workers": 1,
  "retry": 1,
  "max_out_len": 128,
  "best_of_n": {"n": 2, "selector_version": "transformers-4.57.6-beam-search-lp1"}
}
```

4. 控制台选择该模型服务、单独绑定的执行配置、GPQA 快照和 Lite 单例，测评次数填 1。确认页面显示「Best-of-N · 离线束搜索」，环境检查通过后提交。控制台跳过在线吞吐探测。每份作业只调用一次 `generate`，分派记录已存在时拒绝重复执行。
5. 在「任务详情 → 运行概览」核对推理和判分。两个候选属于同一个样本，候选评分和选中答案的正式判分共用一个判分阶段。正常完成后两阶段均显示 1/1。即使答案得 0 分，判分仍可成功。毫秒级判分可能在两次轮询之间结束。
6. 在报告的「过程指标」查看选优准确率，打开 Case 详情核对选择器、排名分和选中 ID。正式准确率来自 AISBench 对选中答案的独立判分。若旧报告缺少 `raw_accuracy`，查看[实测与回放的区别](../../../../docs/acceptance/issue-14-all.md#网页原生选优与预算耗尽验收)。

更新 API 后，旧任务的运行概览可从已核验的作业归档恢复判分进度，页面标明「作业归档」。原监控快照和报告保持不变。新任务需使用携带新版 `beam_cpu.py` 和 `process_observer.py` 的执行 Worker。归档缺失或身份冲突时保留未知项，详见[阶段证据规则](../../../../docs/integrations/unified-output-integration.md)。

## 准备与构建

在平台仓库根目录操作。准备机需 Python 3.12、Git 和含有[锁定提交](../../../../backend/tool-locks/process-adaptor.json)完整历史的相邻适配器仓库。依赖下载仅访问软件包源。已备齐三个 wheel 时可跳过下载。构建目录必须为新目录，放在仓库之外。

```bash
beam=deploy/executors/aisbench/beam
python -m pip download --no-deps --only-binary=:all: --require-hashes \
  --platform manylinux2014_x86_64 --implementation cp --python-version 312 --abi abi3 \
  -r "$beam/requirements.txt" -d ../beam-wheels
python "$beam/prepare.py" ../AutoEval-Benchmark-Adaptor ../beam-wheels ../beam-context
```

准备脚本检查 wheel 摘要，只打包锁定提交可达的 Git 对象和构建文件。将生成的目录传到已登记执行器。执行器须预置 Python 3.12、CPU PyTorch、Git、pip、setuptools 及 AISBench 依赖的基础镜像。先核对基础镜像 ID 和执行模板，使用独立标签。以下命令以验收环境的基础镜像为例。

```bash
set -eu
base=autoeval/r13-aisbench:525ed17-locked
test "$(docker image inspect --format '{{.Id}}' "$base")" = sha256:6e074d466d3e24ee0121b47da0d6d7e06fa1a148d0ac724a80f865e62936edb3
docker build --network=none --pull=false --build-arg AISBENCH_BASE="$base" \
  -t autoeval/aisbench-beam:local-check ../beam-context
image=$(docker image inspect --format '{{.Id}}' autoeval/aisbench-beam:local-check)
python3 deploy/executors/aisbench/beam/verify.py "$image"
```

最后一条命令从当前仓库读取平台执行器代码和 [Qwen CPU 固定产物](../../../../backend/tests/fixtures/process_metrics/qwen_cpu.json)。在有权访问执行器 Docker 的环境执行。也可通过已有受控 SSH 连接，使用 `verify.command(image)` 作为参数列表、`verify.payload()` 作为标准输入。验证容器禁网、只读、退出自动回收，不挂载权重或密钥。检查适配器 Git 安装元数据、CLI、AISBench 提交、GPQA 判分器摘要、Qwen3 类和生成模式，并复算两组候选及篡改反例。期望 `verified=2`、`correct=1`、`tamper_rejected=true`。构建和验证均不调用模型。

## 启用边界

候选镜像包含 `/opt/beam/policy.json` 和锁定适配器的 `/opt/beam/local_process_acceptance.py`。后者是需要独立授权的本地模型示例，会执行两道算术题和一个工具任务，不能充当 GPQA 数据集验收。未附带模型或分词器资产。独立实测使用匹配的本地权重和分词器，核对模型版本与示例内的 SHA-256。平台真实任务需要能生成原生候选并接入统一输出的工具或路由。

不替换现有模板、不自动派发任务。未启用候选时无需回滚平台或数据库。若单独登记了候选模板，停用前先确认没有在途任务，恢复原镜像 ID 和适配器版本。

## 三题独立验收

[acceptance.py](acceptance.py) 是真实生成入口。仅在明确授权后运行。镜像无需重建，将此脚本、固定模型目录及已核验的 GPQA Diamond 第一条原生样本 JSON 以只读方式挂载，输出目录单独可写。JSON 取自完整数据包中的 `samples[0]`，保留打乱后的选项顺序、`native_sample`、`sample_id` 和 `sha256`。不使用重排后的 Lite CSV。

在断网的固定镜像内运行以下命令。非标准 UID 需要显式提供 USER 和 LOGNAME，HOME 指向可写临时目录。输出子目录必须不存在。

```bash
USER=autoeval LOGNAME=autoeval HOME=/tmp python3 /work/acceptance.py /work/model /work/sample.json /out/verified
```

依次执行 GPQA 首例和两道算术题，每题生成一次、两条序列，每条最多 128 个新 Token。先核对 `reserved-*.json` 与 `rank-*.json`，再查各数据集的 `unified.json`。若中断，先检查保留的预约记录，禁止自动重投。脚本不会生成平台正式报告。

仅回放[脱敏实测数据](../../../../backend/tests/fixtures/process_metrics/remote_beam.json)时，从 `backend/` 运行 `uv run pytest -q tests/reporting/test_process_cpu_replay.py`，无需模型或执行器。
