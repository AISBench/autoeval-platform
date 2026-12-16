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
    python3 -m venv /opt/venvs/pier; \
    /opt/venvs/pier/bin/pip install --no-cache-dir \
        ${PIP_INDEX_URL:+-i "${PIP_INDEX_URL}"} \
        'datacurve-pier==0.3.1'; \
    site_packages="$(/opt/venvs/pier/bin/python -c \
        'import pathlib, pier; print(pathlib.Path(pier.__file__).parent.parent)')"; \
    if command -v patch >/dev/null 2>&1; then \
        (cd "$site_packages" \
            && patch -p2 --dry-run < /tmp/dsh-minimal.patch \
            && patch -p2 < /tmp/dsh-minimal.patch); \
    else \
        /opt/venvs/pier/bin/pip install --no-cache-dir \
            ${PIP_INDEX_URL:+-i "${PIP_INDEX_URL}"} 'patch-ng==1.19.0'; \
        /opt/venvs/pier/bin/python /tmp/apply_patch.py \
            /tmp/dsh-minimal.patch "$site_packages" 2; \
    fi; \
    python3 -m venv /opt/venvs/mini-swe-agent; \
    /opt/venvs/mini-swe-agent/bin/pip install --no-cache-dir \
        ${PIP_INDEX_URL:+-i "${PIP_INDEX_URL}"} \
        'mini-swe-agent==2.4.6' 'litellm==1.96.2'

# 自检与离线断言：依赖齐全、patch 生效、镜像内不留代理与私有源
RUN set -eux; \
    /opt/venvs/pier/bin/python -c \
        "import importlib.metadata as m; print('datacurve-pier', m.version('datacurve-pier'))"; \
    /opt/venvs/pier/bin/python -c \
        "from pier.environments.docker.parallelism import parallelism_env; print('parallelism clamp ok')"; \
    /opt/venvs/pier/bin/python -c \
        "from pier.agents.installed.dsh_minimal import DshMinimal; print('dsh-minimal ok')"; \
    /opt/venvs/mini-swe-agent/bin/python -c \
        "import importlib.metadata as m, minisweagent; print('mini-swe-agent', m.version('mini-swe-agent'))"; \
    python3 -m autoeval_adaptor --help >/dev/null; \
    rm -f /tmp/dsh-minimal.patch /tmp/apply_patch.py; \
    test -z "$(env | grep -iE '^(http|https|all)_proxy=' || true)"

WORKDIR /opt/pier-controller

CMD ["sleep", "infinity"]
