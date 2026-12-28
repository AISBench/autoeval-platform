# Transformers 原生选优的离线候选镜像

适用于 Linux x86_64 的 R13 AISBench 镜像。该镜像给本地权重执行器准备 CPU 束搜索依赖。使用 [策略文件](policy.json) 核对 N=2、长度惩罚 1、关闭采样、返回两个序列及序列分。选择器为 `transformers-4.57.6-beam-search-lp1`，按照原生排名先选择首位，再读取其判分。

此环境与聊天 API 分开。普通 AISBench 的 `llm_accuracy` 不会因声明 `best_of_n` 自动切换模型后端。即使使用该镜像，也不能通过火山 API 参数让远端服务返回本地 Transformers 的束搜索分数。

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
