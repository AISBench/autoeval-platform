#!/usr/bin/env bash
# 准备 Pier 场景镜像的构建期离线载荷（载荷不入库）：
#   wheels/   datacurve-pier==0.3.1 及依赖 wheelhouse，附 SHA256SUMS
#   miniswe/  harbor agent-deps 中已解析的 mini-swe-agent 2.4.6 环境，附 SHA256SUMS
#
# 用法：
#   prepare_payload.sh wheels [--requirements <锁文件> ...]
#   prepare_payload.sh miniswe <agent-deps 目录或 host-assets.tar.zst>
#   prepare_payload.sh verify
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WHEELS="$DIR/wheels"
MINISWE="$DIR/miniswe"
PIER_VERSION="0.3.1"
MINI_VERSION="2.4.6"

die() {
    printf '错误: %s\n' "$*" >&2
    exit 1
}

prepare_wheels() {
    local requirements=()
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --requirements)
                shift
                [ "$#" -gt 0 ] || die "--requirements 缺少锁文件路径"
                requirements+=("-r" "$1")
                ;;
            *)
                die "未知参数: $1"
                ;;
        esac
        shift
    done
    mkdir -p "$WHEELS"
    find "$WHEELS" -mindepth 1 ! -name .gitkeep -exec rm -rf {} +
    local index_args=()
    if [ -n "${PIP_INDEX_URL:-}" ]; then
        index_args=(-i "$PIP_INDEX_URL")
    fi
    if [ "${#requirements[@]}" -gt 0 ]; then
        python3 -m pip download --only-binary=:all: --require-hashes \
            --dest "$WHEELS" "${index_args[@]}" "${requirements[@]}"
    else
        python3 -m pip download --only-binary=:all: \
            --dest "$WHEELS" "${index_args[@]}" "datacurve-pier==${PIER_VERSION}"
    fi
    ls "$WHEELS"/datacurve_pier-"${PIER_VERSION}"-*.whl >/dev/null 2>&1 \
        || die "wheelhouse 缺少 datacurve-pier ${PIER_VERSION} wheel"
    (cd "$WHEELS" && sha256sum ./*.whl > SHA256SUMS)
    printf 'wheels 已准备：%s 个 wheel，摘要见 %s\n' \
        "$(find "$WHEELS" -maxdepth 1 -name '*.whl' | wc -l)" "$WHEELS/SHA256SUMS"
}

prepare_miniswe() {
    [ "$#" -eq 1 ] || die "用法: prepare_payload.sh miniswe <agent-deps 目录或 host-assets.tar.zst>"
    local source="$1"
    [ -e "$source" ] || die "输入不存在: $source"
    local staging
    staging="$(mktemp -d)"
    if [ -d "$source" ]; then
        cp -a "$source/." "$staging/"
    else
        case "$source" in
            *.tar.zst|*.tzst) tar --zstd -xf "$source" -C "$staging" ;;
            *.tar.gz|*.tgz) tar -xzf "$source" -C "$staging" ;;
            *) rm -rf "$staging"; die "不支持的归档格式: $source" ;;
        esac
    fi
    local payload=""
    if [ -f "$staging/mini-swe-agent/venv/bin/python3.11" ]; then
        payload="$staging/mini-swe-agent"
    elif [ -f "$staging/venv/bin/python3.11" ]; then
        payload="$staging"
    else
        rm -rf "$staging"
        die "未找到 mini-swe-agent/venv/bin/python3.11；请确认输入是 harbor host-assets 归档或 mini-swe-agent 资产目录"
    fi
    local required
    for required in python3.11 python3.11-lib libpython3.11.so.1.0 venv/bin/python3.11; do
        if [ ! -e "$payload/$required" ]; then
            rm -rf "$staging"
            die "mini-swe 载荷缺少 $required"
        fi
    done
    local metadata
    metadata="$(find "$payload/venv" -path '*/mini_swe_agent-*.dist-info/METADATA' -print -quit 2>/dev/null || true)"
    if [ -z "$metadata" ] || ! grep -q "^Version: ${MINI_VERSION}$" "$metadata"; then
        rm -rf "$staging"
        die "mini-swe-agent 版本不是 ${MINI_VERSION}（元数据: ${metadata:-缺失}）"
    fi
    mkdir -p "$MINISWE"
    find "$MINISWE" -mindepth 1 ! -name .gitkeep -exec rm -rf {} +
    cp -a "$payload/." "$MINISWE/"
    rm -f "$MINISWE/SHA256SUMS"
    (
        cd "$MINISWE"
        find . -type f ! -name .gitkeep ! -name SHA256SUMS -print0 \
            | LC_ALL=C sort -z \
            | xargs -0 sha256sum > SHA256SUMS
    )
    rm -rf "$staging"
    printf 'miniswe 已准备：%s 个文件，摘要见 %s\n' \
        "$(wc -l < "$MINISWE/SHA256SUMS")" "$MINISWE/SHA256SUMS"
}

verify_payload() {
    if [ -n "$(find "$WHEELS" -mindepth 1 ! -name .gitkeep -print -quit)" ]; then
        [ -f "$WHEELS/SHA256SUMS" ] || die "wheels 非空但缺少 SHA256SUMS"
        (cd "$WHEELS" && sha256sum --quiet -c SHA256SUMS)
        ls "$WHEELS"/datacurve_pier-"${PIER_VERSION}"-*.whl >/dev/null 2>&1 \
            || die "wheelhouse 缺少 datacurve-pier ${PIER_VERSION} wheel"
        echo "wheels: 校验通过"
    else
        echo "wheels: 空（构建将回退在线安装）"
    fi
    if [ -n "$(find "$MINISWE" -mindepth 1 ! -name .gitkeep -print -quit)" ]; then
        [ -f "$MINISWE/SHA256SUMS" ] || die "miniswe 非空但缺少 SHA256SUMS"
        (cd "$MINISWE" && sha256sum --quiet -c SHA256SUMS)
        local required
        for required in python3.11 python3.11-lib libpython3.11.so.1.0 venv/bin/python3.11; do
            [ -e "$MINISWE/$required" ] || die "miniswe 缺少 $required"
        done
        local metadata
        metadata="$(find "$MINISWE/venv" -path '*/mini_swe_agent-*.dist-info/METADATA' -print -quit 2>/dev/null || true)"
        if [ -z "$metadata" ] || ! grep -q "^Version: ${MINI_VERSION}$" "$metadata"; then
            die "mini-swe-agent 版本不是 ${MINI_VERSION}（元数据: ${metadata:-缺失}）"
        fi
        echo "miniswe: 校验通过"
    else
        echo "miniswe: 空（构建将回退在线安装）"
    fi
}

case "${1:-}" in
    wheels)
        shift
        prepare_wheels "$@"
        ;;
    miniswe)
        shift
        prepare_miniswe "$@"
        ;;
    verify)
        verify_payload
        ;;
    *)
        die "用法: prepare_payload.sh {wheels [--requirements <锁文件>...]|miniswe <输入>|verify}"
        ;;
esac
