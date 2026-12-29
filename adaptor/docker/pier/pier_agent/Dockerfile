# Pier 0.3.1 + DeepSeek dsh-minimal.patch 运行环境
#
# 只服务 pier/pier_agent 场景：Pier 控制端、DeepSeek patch 与 mini-swe-agent 全部内置。
# 构建期允许通过代理安装依赖；镜像构建完成后，部署与评测阶段不访问外网。
ARG BASE_IMAGE=ghcr.io/aisbench/agent-runtime:v3.1-20261119-master-ubuntu24.04-py312-x86_64
FROM ${BASE_IMAGE}

# 仅在构建阶段注入，不写入最终镜像的 ENV
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY=127.0.0.1,localhost
ARG PIP_INDEX_URL

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONPATH=/opt/autoeval-adaptor/src \
    MINI_VENV=/opt/venvs/mini-swe-agent \
    LITELLM_LOCAL_MODEL_COST_MAP=True

COPY docker/pier/pier_agent/dsh-minimal.patch /tmp/dsh-minimal.patch
COPY docker/pier/pier_agent/apply_patch.py /tmp/apply_patch.py
COPY docker/pier/pier_agent/controller /opt/pier-controller
# 构建期离线载荷：wheelhouse（Pier 依赖）与 harbor agent-deps 中已解析的 mini-swe 环境。
# 载荷目录不入库，仅保留 .gitkeep；由 prepare_payload.sh 准备并生成 SHA256SUMS。
# 干净检出时目录为空，构建阶段回退为固定版本在线安装（需代理或 PIP_INDEX_URL）。
COPY docker/pier/pier_agent/wheels /tmp/wheels
COPY docker/pier/pier_agent/miniswe /opt/miniswe
COPY pyproject.toml /opt/autoeval-adaptor/pyproject.toml
COPY src /opt/autoeval-adaptor/src

# Pier 0.3.1 + DeepSeek patch：新增 dsh-minimal agent、runtime constraints、
# test-runner 并发上限与 IPv6 loopback（DeepSWE verifier 依赖这三项运行时修复）
RUN set -eux; \
    export http_proxy="${HTTP_PROXY:-}" https_proxy="${HTTPS_PROXY:-}" \
           HTTP_PROXY="${HTTP_PROXY:-}" HTTPS_PROXY="${HTTPS_PROXY:-}" \
           no_proxy="${NO_PROXY}" NO_PROXY="${NO_PROXY}"; \
    docker --version; \
    docker compose version; \
    python3 -V; \
    if find /tmp/wheels -mindepth 1 ! -name .gitkeep | grep -q .; then \
        test -f /tmp/wheels/SHA256SUMS; \
        (cd /tmp/wheels && sha256sum --quiet -c SHA256SUMS); \
        ls /tmp/wheels/datacurve_pier-0.3.1-*.whl >/dev/null; \
        export PIP_ARGS="--no-index --find-links=/tmp/wheels"; \
    else \
        echo "未提供 wheelhouse，回退在线安装 datacurve-pier==0.3.1"; \
        export PIP_ARGS="--retries 10 --timeout 180"; \
    fi; \
    python3 -m venv /opt/venvs/pier; \
    /opt/venvs/pier/bin/pip install --no-cache-dir $PIP_ARGS \
        ${PIP_INDEX_URL:+-i "${PIP_INDEX_URL}"} \
        'datacurve-pier==0.3.1'; \
    site_packages="$(/opt/venvs/pier/bin/python -c \
        'import pathlib, pier; print(pathlib.Path(pier.__file__).parent.parent)')"; \
    tr -d '\r' < /tmp/dsh-minimal.patch > /tmp/dsh-minimal.lf.patch; \
    mv /tmp/dsh-minimal.lf.patch /tmp/dsh-minimal.patch; \
    if command -v patch >/dev/null 2>&1; then \
        (cd "$site_packages" \
            && patch -p2 --dry-run < /tmp/dsh-minimal.patch \
            && patch -p2 < /tmp/dsh-minimal.patch); \
    elif command -v git >/dev/null 2>&1; then \
        (cd "$site_packages" \
            && git apply -p2 --whitespace=nowarn /tmp/dsh-minimal.patch); \
    else \
        /opt/venvs/pier/bin/pip install --no-cache-dir $PIP_ARGS \
            ${PIP_INDEX_URL:+-i "${PIP_INDEX_URL}"} 'patch-ng==1.19.0'; \
        /opt/venvs/pier/bin/python /tmp/apply_patch.py \
            /tmp/dsh-minimal.patch "$site_packages" 2; \
    fi

# mini-swe-agent 2.4.6：优先直接复用 harbor agent-deps 归档里已解析的 venv 与 Debian 12 的
# CPython 3.11 运行时；未提供离线载荷时按同一固定版本在线安装。
# venv 必须放在 /opt 下并全局可读：平台按节点用户（非 root）启动作业容器。
RUN set -eux; \
    export http_proxy="${HTTP_PROXY:-}" https_proxy="${HTTPS_PROXY:-}" \
           HTTP_PROXY="${HTTP_PROXY:-}" HTTPS_PROXY="${HTTPS_PROXY:-}" \
           no_proxy="${NO_PROXY}" NO_PROXY="${NO_PROXY}"; \
    if [ -f /opt/miniswe/venv/bin/python3.11 ]; then \
        test -f /opt/miniswe/SHA256SUMS; \
        (cd /opt/miniswe && sha256sum --quiet -c SHA256SUMS); \
        test -x /opt/miniswe/venv/bin/python3.11; \
        install -d /usr/lib/x86_64-linux-gnu /opt/venvs; \
        cp -a /opt/miniswe/python3.11 /usr/bin/python3.11; \
        cp -a /opt/miniswe/python3.11-lib /usr/lib/python3.11; \
        cp -a /opt/miniswe/libpython3.11.so.1.0 /usr/lib/x86_64-linux-gnu/; \
        cp -a /opt/miniswe/venv "${MINI_VENV}"; \
        ln -sf /usr/bin/python3.11 "${MINI_VENV}/bin/python"; \
        ln -sf python "${MINI_VENV}/bin/python3"; \
        ln -sf python "${MINI_VENV}/bin/python3.11"; \
        sed -i "s#^home = .*#home = /usr/bin#" "${MINI_VENV}/pyvenv.cfg"; \
        find "${MINI_VENV}/bin" -maxdepth 1 -type f \
            -exec sed -i "1s#^\#![^[:space:]]*#\#!${MINI_VENV}/bin/python#" {} + ; \
        "${MINI_VENV}/bin/python" -c \
            "import importlib.metadata as m, minisweagent; print('mini-swe-agent', m.version('mini-swe-agent'))"; \
        chmod -R a+rX "${MINI_VENV}" /usr/lib/python3.11 /usr/bin/python3.11 /usr/lib/x86_64-linux-gnu/libpython3.11.so.1.0; \
    else \
        if find /opt/miniswe -mindepth 1 ! -name .gitkeep | grep -q .; then \
            echo "miniswe 载荷不完整：缺少 venv/bin/python3.11，请重新运行 prepare_payload.sh" >&2; \
            exit 1; \
        fi; \
        echo "未提供 miniswe 载荷，回退在线安装 mini-swe-agent==2.4.6"; \
        install -d /opt/venvs; \
        python3 -m venv "${MINI_VENV}"; \
        "${MINI_VENV}/bin/pip" install --no-cache-dir --retries 10 --timeout 180 \
            ${PIP_INDEX_URL:+-i "${PIP_INDEX_URL}"} \
            'mini-swe-agent==2.4.6' 'litellm==1.96.2'; \
        chmod -R a+rX "${MINI_VENV}"; \
    fi; \
    rm -rf /opt/miniswe /tmp/wheels

# 源码以 PYTHONPATH 挂载时也需要分发元数据：规划预检据此判定适配器可用
# （harbor 场景镜像同样通过 *.egg-info 提供该身份）
RUN set -eux; \
    site=/opt/autoeval-adaptor/src; \
    mkdir -p "$site/autoeval_benchmark_adaptor.egg-info"; \
    printf 'Metadata-Version: 2.1\nName: autoeval-benchmark-adaptor\nVersion: 0.1.0\n' \
        > "$site/autoeval_benchmark_adaptor.egg-info/PKG-INFO"; \
    printf 'autoeval_adaptor\n' \
        > "$site/autoeval_benchmark_adaptor.egg-info/top_level.txt"; \
    python3 -c "import importlib.metadata as m; print('adaptor', m.version('autoeval-benchmark-adaptor'))"

# 自检与离线断言：依赖齐全、patch 生效、镜像内不留代理与私有源
RUN set -eux; \
    python3 /opt/pier-controller/pier_smoke.py; \
    python3 -m autoeval_adaptor --help >/dev/null; \
    rm -f /tmp/dsh-minimal.patch /tmp/apply_patch.py; \
    test -z "$(env | grep -iE '^(http|https|all)_proxy=.+' || true)"

WORKDIR /opt/pier-controller

CMD ["sleep", "infinity"]
