# AISBench llm_accuracy 运行环境
#
# 底座为 AISBench 官方 benchmark 镜像（openEuler 24.03 + Python 3.11）。
# 底座已包含指定版本的 AISBench 与数据集配置，构建只叠加 autoeval-adaptor，
# 不重新安装 benchmark，避免联网与二次依赖解析。
ARG BASE_IMAGE=ghcr.io/aisbench/aisbench_benchmark:v3.1-20261207-master-openeuler24.03-py311-x86_64
FROM ${BASE_IMAGE}

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONPATH=/opt/autoeval-adaptor/src

COPY pyproject.toml /opt/autoeval-adaptor/pyproject.toml
COPY src /opt/autoeval-adaptor/src

# 入口自检：AISBench 可导入、adaptor CLI 可运行
RUN python3 -c "import ais_bench" \
    && python3 -m autoeval_adaptor --help >/dev/null

WORKDIR /benchmark

CMD ["sleep", "infinity"]
