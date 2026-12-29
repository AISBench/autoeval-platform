# Pier 场景镜像构建

`Dockerfile` 从 `adaptor/` 作为构建上下文构建 `pier/pier_agent` 场景镜像（Pier 0.3.1 +
DeepSeek `dsh-minimal.patch` + 离线 mini-swe-agent 2.4.6）。

## 干净检出直接构建

仓库不提交二进制载荷，`wheels/` 与 `miniswe/` 只保留 `.gitkeep`。干净检出可直接构建，
缺少离线载荷时在构建阶段按固定版本在线安装（需要 `HTTP_PROXY`/`HTTPS_PROXY` 或
`PIP_INDEX_URL`）：

```bash
docker build -f adaptor/docker/pier/pier_agent/Dockerfile \
  --build-arg HTTP_PROXY="$HTTP_PROXY" --build-arg HTTPS_PROXY="$HTTPS_PROXY" \
  -t autoeval/pier-pier_agent:dev adaptor
docker run --rm --entrypoint python3 autoeval/pier-pier_agent:dev \
  /opt/pier-controller/pier_smoke.py
```

`pier_smoke.py` 在构建末尾执行，也可对已构建镜像单独运行，核对 `datacurve-pier==0.3.1`、
DeepSeek patch 导入（`dsh_minimal` 与 `parallelism_env`）、`mini-swe-agent==2.4.6`
以及运行期世界可读权限。

## 离线可复现载荷

需要不访问外网构建时，先在构建机准备载荷并生成摘要清单：

```bash
cd adaptor/docker/pier/pier_agent
# 1) Pier 依赖 wheelhouse（固定 datacurve-pier==0.3.1）；可用 --requirements 传入带 hash 的锁文件
./prepare_payload.sh wheels
# 2) 从 Harbor agent-deps 归档或已解包的 mini-swe-agent 资产目录复制 mini-swe 2.4.6 环境
./prepare_payload.sh miniswe /path/to/host-assets.tar.zst
# 3) 校验版本与 SHA-256 清单
./prepare_payload.sh verify
```

两个目录各自生成 `SHA256SUMS`；Dockerfile 检测到非空载荷时强制校验摘要和固定版本，
校验失败即中止构建。载荷目录被 `.gitignore` 忽略，只保留 `.gitkeep`，不要提交到仓库。
