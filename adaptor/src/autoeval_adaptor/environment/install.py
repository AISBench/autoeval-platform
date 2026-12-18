"""宿主机安装：镜像导入、镜像身份复核与辅助资产落盘校验。

对应 ``autoeval-environment env import/inspect/check-install``：平台按发布清单把
``image.docker.tar.zst`` 与可选的 ``host-assets.tar.zst`` 传到目标机后调用，返回可对账的
安装记录。所有函数都接受可注入的命令执行器与解包器，便于在无 Docker 的测试环境验证。
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .image_identity import (
    actual_image_id,
    image_identity_matches,
    inspect_document,
    loaded_image_reference,
)
from .protocol import ContractError, ErrorCode

CommandResult = subprocess.CompletedProcess
Runner = Callable[..., CommandResult]
Extractor = Callable[[Path, Path], None]


def run_command(argv: Sequence[str], *, timeout: int | None = None) -> CommandResult:
    return subprocess.run(
        list(argv), capture_output=True, timeout=timeout, check=False
    )


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tail(raw: bytes, limit: int = 400) -> str:
    return raw.decode("utf-8", "replace").strip()[-limit:]


def image_digest(image_id: str) -> str:
    """从 ``repo:tag@sha256:...`` 或 ``sha256:...`` 中取出摘要。"""
    text = str(image_id or "").strip()
    digest = text.split("@")[-1]
    if not digest.startswith("sha256:") or len(digest) != 71:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            "image_id 必须是完整镜像身份（含 sha256 摘要）",
            {"image_id": image_id},
        )
    return digest


def inspect_image(reference: str, *, runner: Runner = run_command) -> str | None:
    """返回目标机上的完整镜像摘要；不存在或命令失败时返回 ``None``。"""
    return actual_image_id(inspect_document(reference, runner=runner))


@dataclass(frozen=True)
class HostAssetInstall:
    """目标机上待落盘的宿主机辅助资产。"""

    archive: str
    target_dir: str
    sha256: str
    asset_key: str
    asset_version: str
    object: str = "host-assets.tar.zst"

    def to_dict(self) -> dict:
        return {
            "asset_key": self.asset_key,
            "asset_version": self.asset_version,
            "object": self.object,
            "archive": self.archive,
            "target_dir": self.target_dir,
            "sha256": self.sha256,
        }


def extract_archive(archive: Path, target_dir: Path) -> None:
    """解包 ``.tar.zst`` 到目标目录；缺失 zstd 或解包失败都转为可定位错误。"""
    target = Path(target_dir)
    target.mkdir(parents=True, exist_ok=True)
    completed = run_command(["tar", "--zstd", "-xf", str(archive), "-C", str(target)])
    if completed.returncode != 0:
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产解包失败",
            {"archive": str(archive), "stderr": _tail(completed.stderr)},
        )


def import_image(
    archive: Path,
    expected_image_id: str,
    *,
    manifest_sha256: str | None = None,
    runner: Runner = run_command,
) -> dict:
    """``docker load`` 指定归档，并按清单记录的完整镜像身份复核。"""
    archive = Path(archive)
    expected = image_digest(expected_image_id)
    if not archive.is_file():
        raise ContractError(
            ErrorCode.RUNTIME_MISSING,
            "镜像归档不存在",
            {"archive": str(archive)},
        )

    archive_sha256 = file_sha256(archive)
    completed = runner(["docker", "load", "-i", str(archive)])
    if completed.returncode != 0:
        raise ContractError(
            ErrorCode.RUNTIME_MISSING,
            "docker load 失败",
            {"archive": str(archive), "stderr": _tail(completed.stderr)},
        )

    reference = loaded_image_reference(completed.stdout) or expected_image_id
    document = inspect_document(reference, runner=runner)
    if document is None or not image_identity_matches(document, expected_image_id):
        raise ContractError(
            ErrorCode.RELEASE_REJECTED,
            "导入后镜像身份与清单不一致",
            {"expected": expected, "actual": actual_image_id(document)},
        )
    actual = actual_image_id(document)
    return {
        "image_id": expected_image_id,
        "image_digest": actual,
        "archive": str(archive),
        "archive_size": archive.stat().st_size,
        "archive_sha256": archive_sha256,
        "manifest_sha256": manifest_sha256,
        "loaded": True,
    }


def _check_host_asset(
    install: HostAssetInstall,
    *,
    extractor: Extractor | None,
) -> dict:
    archive = Path(install.archive)
    if not archive.is_file():
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产归档不存在",
            {"asset_key": install.asset_key, "archive": install.archive},
        )
    actual = file_sha256(archive)
    if actual != install.sha256:
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产摘要与清单不一致",
            {
                "asset_key": install.asset_key,
                "expected": install.sha256,
                "actual": actual,
            },
        )

    target = Path(install.target_dir)
    if extractor is not None:
        extractor(archive, target)
    if not target.is_dir():
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产目标目录不存在",
            {"asset_key": install.asset_key, "target_dir": install.target_dir},
        )
    return {
        "asset_key": install.asset_key,
        "asset_version": install.asset_version,
        "object": install.object,
        "path": str(target),
        "sha256": actual,
        "unpacked": extractor is not None,
    }


def check_install(
    expected_image_id: str,
    *,
    host_assets: HostAssetInstall | None = None,
    runner: Runner = run_command,
    extractor: Extractor | None = extract_archive,
    manifest_sha256: str | None = None,
) -> dict:
    """只读或落盘校验：镜像身份必须匹配；辅助资产按需校验并解包。"""
    expected = image_digest(expected_image_id)
    document = inspect_document(expected_image_id, runner=runner)
    if document is None:
        raise ContractError(
            ErrorCode.RUNTIME_MISSING,
            "目标机未安装该镜像",
            {"image_id": expected_image_id},
        )
    if not image_identity_matches(document, expected_image_id):
        raise ContractError(
            ErrorCode.RELEASE_REJECTED,
            "目标机镜像身份与清单不一致",
            {"expected": expected, "actual": actual_image_id(document)},
        )
    actual = actual_image_id(document)

    record: dict[str, Any] = {
        "image_id": expected_image_id,
        "image_digest": actual,
        "manifest_sha256": manifest_sha256,
        "present": True,
        "host_assets": None,
    }
    if host_assets is not None:
        record["host_assets"] = _check_host_asset(host_assets, extractor=extractor)
    return record
