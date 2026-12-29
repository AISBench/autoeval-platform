# AISBench harbor_agent 运行环境
#
# 底座为 AISBench 官方 agent-runtime 镜像（ubuntu24.04 + py3.12 + harbor venv）。
# 构建只叠加 autoeval-adaptor，并校验 harbor venv 与 AISBench 可用。
ARG BASE_IMAGE=ghcr.io/aisbench/agent-runtime:v3.1-20261119-master-ubuntu24.04-py312-x86_64
FROM ${BASE_IMAGE}

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONPATH=/opt/autoeval-adaptor/src

COPY pyproject.toml /opt/autoeval-adaptor/pyproject.toml
COPY src /opt/autoeval-adaptor/src

# harbor venv 与 wrapper 是 agent-runtime 镜像的关键组成，构建时确保存在
RUN test -x /opt/venvs/harbor/bin/ais_bench \
    && /opt/venvs/harbor/bin/python -c "import harbor; print('harbor', harbor.__version__)" \
    && python3 -c "import ais_bench" \
    && python3 -m autoeval_adaptor --help >/dev/null

WORKDIR /benchmark

CMD ["sleep", "infinity"]
