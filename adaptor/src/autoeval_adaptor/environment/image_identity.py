"""跨 Docker 存储后端稳定的镜像身份核对。

containerd image store 下 ``docker image inspect .Id`` 是 manifest/index digest，
传统 overlay2 下是 config digest；同一镜像在两台机器上的 ``.Id`` 可能不同。
校验使用规范化后的公共内容字段（Config、RootFS.Layers 等）计算内容指纹，
同时兼容原有 Id / Descriptor.digest / RepoDigests，避免跨后端误判。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Sequence

Runner = Callable[..., subprocess.CompletedProcess]
DockerCommand = Sequence[str]

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _run_command(argv: Sequence[str], *, timeout: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, timeout=timeout, check=False)


def _normalized_image_config(config):
    """去掉 Docker 版本之间以默认值出现或被省略的空 Config 字段。"""
    if not isinstance(config, dict):
        return config
    normalized = {}
    for key, value in config.items():
        if value is None or value is False:
            continue
        if isinstance(value, (str, list, dict)) and len(value) == 0:
            continue
        normalized[key] = value
    return normalized


def image_content_id(document: dict | None) -> str | None:
    """由各 Docker 后端一致暴露的镜像内容字段计算内容指纹。"""
    if not isinstance(document, dict):
        return None
    config = document.get("Config")
    layers = (document.get("RootFS") or {}).get("Layers")
    if config is None or not isinstance(layers, list):
        return None
    payload = {
        "architecture": document.get("Architecture"),
        "os": document.get("Os"),
        "created": document.get("Created"),
        "config": _normalized_image_config(config),
        "layers": layers,
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def image_identity_digests(document: dict | None) -> set[str]:
    if not isinstance(document, dict):
        return set()
    digests: set[str] = set()

    def add(value) -> None:
        if not isinstance(value, str):
            return
        text = value.strip()
        if _DIGEST_RE.fullmatch(text):
            digests.add(text)
            return
        if "@sha256:" in text:
            digest = text.rsplit("@", 1)[1]
            if _DIGEST_RE.fullmatch(digest):
                digests.add(digest)

    add(document.get("Id"))
    descriptor = document.get("Descriptor")
    if isinstance(descriptor, dict):
        add(descriptor.get("digest"))
    for item in document.get("RepoDigests") or []:
        add(item)
    content = image_content_id(document)
    if content:
        digests.add(content)
    return digests


def actual_image_id(document: dict | None) -> str | None:
    if not isinstance(document, dict):
        return None
    value = document.get("Id")
    return value.strip() if isinstance(value, str) and value.strip() else None


def image_identity_matches(document: dict | None, expected_image_id: str) -> bool:
    if not isinstance(document, dict):
        return False
    expected = str(expected_image_id).strip().split("@")[-1]
    if expected in image_identity_digests(document):
        return True
    actual = actual_image_id(document)
    return actual is not None and actual == expected


def inspect_document(
    reference: str,
    *,
    runner: Runner = _run_command,
    docker: DockerCommand = ("docker",),
) -> dict | None:
    """读取完整 inspect JSON；无法解析或不存在的镜像返回 ``None``。"""
    completed = runner(
        [*docker, "image", "inspect", "--format", "{{json .}}", "--", reference]
    )
    if completed.returncode != 0:
        return None
    text = completed.stdout.decode("utf-8", "replace").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        # 兼容旧测试/旧命令仅返回单个 Id 输出
        first = text.splitlines()[0].strip()
        return {"Id": first} if _DIGEST_RE.fullmatch(first) else None
    return payload if isinstance(payload, dict) else None


def loaded_image_reference(output: object) -> str | None:
    """解析 ``docker load`` 输出中最后加载的镜像引用或 ID。"""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    if not isinstance(output, str):
        return None
    for line in reversed(output.splitlines()):
        text = line.strip()
        for prefix in ("Loaded image ID:", "Loaded image:"):
            if text.startswith(prefix):
                reference = text[len(prefix) :].strip()
                if reference:
                    return reference
    return None
