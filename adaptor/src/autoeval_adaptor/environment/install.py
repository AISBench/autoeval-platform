"""宿主机安装：镜像导入、镜像身份复核与辅助资产落盘校验。

对应 ``autoeval-environment env import/inspect/check-install``：平台按发布清单把
``image.docker.tar.zst`` 与可选的 ``host-assets.tar.zst`` 传到目标机后调用，返回可对账的
安装记录。所有函数都接受可注入的命令执行器与解包器，便于在无 Docker 的测试环境验证。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tarfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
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

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ASSET_KEY_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,127}$")
_ASSET_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")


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
    allowed_root: str | None = None

    def validate(self) -> "HostAssetInstall":
        if not _ASSET_KEY_RE.fullmatch(self.asset_key or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"asset_key 非法: {self.asset_key!r}",
                {"field": "asset_key", "value": self.asset_key},
            )
        if not _ASSET_VERSION_RE.fullmatch(self.asset_version or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"asset_version 非法: {self.asset_version!r}",
                {"field": "asset_version", "value": self.asset_version},
            )
        if not _HEX64_RE.fullmatch(str(self.sha256 or "")):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "宿主机辅助资产 sha256 必须是 64 位十六进制",
                {"field": "sha256", "value": self.sha256},
            )
        target = Path(self.target_dir or "")
        if (
            not self.target_dir
            or not target.is_absolute()
            or target.parent == target
            or ".." in target.parts
            or os.path.normpath(self.target_dir) != self.target_dir
        ):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "宿主机辅助资产 target_dir 必须是规范化的绝对路径",
                {"field": "target_dir", "value": self.target_dir},
            )
        if self.allowed_root:
            root = Path(self.allowed_root)
            if not root.is_absolute() or ".." in root.parts:
                raise ContractError(
                    ErrorCode.INVALID_REQUEST,
                    "host_assets_allowed_root 必须是绝对路径",
                    {"field": "allowed_root", "value": self.allowed_root},
                )
            root_text = os.path.normpath(str(root))
            target_text = os.path.normpath(str(target))
            if os.path.commonpath([root_text, target_text]) != root_text:
                raise ContractError(
                    ErrorCode.INVALID_REQUEST,
                    "宿主机辅助资产 target_dir 不在允许的根目录内",
                    {
                        "field": "target_dir",
                        "value": self.target_dir,
                        "allowed_root": self.allowed_root,
                    },
                )
        return self

    def to_dict(self) -> dict:
        return {
            "asset_key": self.asset_key,
            "asset_version": self.asset_version,
            "object": self.object,
            "archive": self.archive,
            "target_dir": self.target_dir,
            "sha256": self.sha256,
        }


def _validate_member(member: tarfile.TarInfo) -> None:
    name = str(member.name or "")
    if not name or name.startswith("/") or name.startswith("\\"):
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产包含绝对路径成员",
            {"member": name},
        )
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产包含越界路径成员",
            {"member": name},
        )
    if member.ischr() or member.isblk() or member.isfifo() or member.isdev():
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产包含设备/管道成员",
            {"member": name},
        )
    if member.mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产包含 setuid/setgid/sticky 权限",
            {"member": name, "mode": oct(member.mode)},
        )
    if member.issym():
        link = PurePosixPath(str(member.linkname or ""))
        if link.is_absolute() or ".." in link.parts:
            raise ContractError(
                ErrorCode.ASSET_MISSING,
                "宿主机辅助资产包含越界符号链接",
                {"member": name, "link": member.linkname},
            )
    elif member.islnk():
        link = PurePosixPath(str(member.linkname or ""))
        if link.is_absolute() or ".." in link.parts:
            raise ContractError(
                ErrorCode.ASSET_MISSING,
                "宿主机辅助资产包含越界硬链接",
                {"member": name, "link": member.linkname},
            )
    elif not (member.isfile() or member.isdir()):
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产包含不支持的成员类型",
            {"member": name},
        )


def extract_archive(archive: Path, target_dir: Path) -> None:
    """安全解包 ``.tar.zst`` 到目标目录：校验成员路径、类型与权限。"""
    archive = Path(archive)
    target = Path(target_dir)
    if not archive.is_file():
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产归档不存在",
            {"archive": str(archive)},
        )
    target.mkdir(parents=True, exist_ok=True)
    zstd = shutil.which("zstd")
    if zstd is None:
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产解包失败：未找到 zstd",
            {"archive": str(archive)},
        )
    process = subprocess.Popen(
        [zstd, "-dc", str(archive)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        with tarfile.open(fileobj=process.stdout, mode="r|") as handle:
            for member in handle:
                _validate_member(member)
                handle.extract(member, path=str(target), set_attrs=False)
                destination = target / member.name
                try:
                    if member.isfile() or member.isdir():
                        os.chmod(destination, member.mode & 0o777)
                except OSError:
                    pass
        stderr = process.stderr.read() if process.stderr is not None else b""
        code = process.wait(timeout=30)
    except Exception:
        process.kill()
        try:
            process.wait(timeout=5)
        except Exception:
            pass
        raise
    if code != 0:
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            "宿主机辅助资产解包失败",
            {"archive": str(archive), "stderr": _tail(stderr)},
        )


def tree_sha256(root: Path) -> str:
    """目录内容指纹：路径、类型、权限与文件内容（含符号链接目标）。"""
    root = Path(root)
    digest = hashlib.sha256()
    if not root.is_dir():
        return digest.hexdigest()
    for path in sorted(
        root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()
    ):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            digest.update(f"L\0{relative}\0{os.readlink(path)}\0".encode("utf-8"))
        elif path.is_dir():
            digest.update(f"D\0{relative}\0".encode("utf-8"))
        elif path.is_file():
            mode = path.stat().st_mode & 0o777
            digest.update(f"F\0{relative}\0{mode:o}\0".encode("utf-8"))
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
    return digest.hexdigest()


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
    install.validate()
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
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.parent / f".{target.name}.staging-{uuid.uuid4().hex}"
        backup = None
        try:
            extractor(archive, staging)
            if not staging.is_dir():
                raise ContractError(
                    ErrorCode.ASSET_MISSING,
                    "宿主机辅助资产解包结果不是目录",
                    {"asset_key": install.asset_key, "target_dir": install.target_dir},
                )
            tree_sha256(staging)
            if target.exists() or target.is_symlink():
                backup = target.parent / f".{target.name}.backup-{uuid.uuid4().hex}"
                os.replace(target, backup)
            os.replace(staging, target)
            if backup is not None:
                if backup.is_dir() and not backup.is_symlink():
                    shutil.rmtree(backup, ignore_errors=True)
                else:
                    backup.unlink(missing_ok=True)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            if backup is not None and backup.exists() and not target.exists():
                try:
                    os.replace(backup, target)
                except OSError:
                    pass
            raise
    elif not target.is_dir():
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
        "tree_sha256": tree_sha256(target),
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
