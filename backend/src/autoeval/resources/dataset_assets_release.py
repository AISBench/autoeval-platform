"""按发布规格构建并上传数据集资产归档。

规格文件（JSON）描述工具/场景、数据集版本、绑定、归档文件与 case 范围；构建器
通用地打包 ``*.tar.zst``、生成文件大小与 SHA-256、归档摘要以及 release index
条目，并支持上传 OBS、回读校验和合并刷新 ``index.json``。示例规格见
``backend/scripts/asset_specs/``，CLI 见 ``backend/scripts/publish_dataset_assets.py``。
"""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Mapping
from pathlib import Path

RELEASE_ROOT = "images/autoeval_benchmark_runtimes"
RELEASE_ASSET_PREFIX = f"{RELEASE_ROOT}/assets"
RELEASE_INDEX_KEY = f"{RELEASE_ROOT}/index.json"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_tar_zst(files: list[tuple[str, Path]], output: Path) -> None:
    """把 ``(归档内路径, 本地文件)`` 列表以确定性元数据打成 tar.zst。"""
    if not files:
        raise ValueError("归档至少需要一个文件")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(output.name + ".tmp")
    zstd = shutil.which("zstd")
    if not zstd:
        raise RuntimeError("未找到 zstd 可执行文件，请先安装 zstd")
    process = subprocess.Popen(
        [zstd, "-q", "-f", "-T0", "-o", str(temp)],
        stdin=subprocess.PIPE,
    )
    try:
        with tarfile.open(fileobj=process.stdin, mode="w|") as archive:
            for name, source in sorted(files, key=lambda item: item[0]):
                path = Path(source)
                info = tarfile.TarInfo(name)
                info.size = path.stat().st_size
                info.mtime = 0
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                with path.open("rb") as handle:
                    archive.addfile(info, handle)
    finally:
        if process.stdin and not process.stdin.closed:
            process.stdin.close()
    code = process.wait()
    if code != 0:
        temp.unlink(missing_ok=True)
        raise RuntimeError(f"zstd 打包失败，退出码 {code}")
    temp.replace(output)


def _archive_entry(
    binding: str, object_name: str, path: Path, sha256: str | None = None
) -> dict:
    return {
        "binding": binding,
        "object": object_name,
        "size": path.stat().st_size,
        "sha256": sha256 or sha256_file(path),
    }


def _file_entry(binding: str, relative: str, path: Path, sha256: str | None = None) -> dict:
    return {
        "binding": binding,
        "path": relative,
        "size": path.stat().st_size,
        "sha256": sha256 or sha256_file(path),
    }


def _prepare_tsv_image_dataset(
    prepare: Mapping, source_root: Path, prepared_dir: Path
) -> None:
    """通用 TSV 图片数据集预处理：去掉内嵌 base64 列并改写 image_path。

    适用于 MMMU-Pro 等“TSV + 图片目录”数据集；新数据集只需在规格中配置列名、
    源路径与容器挂载前缀，无需新增平台或脚本代码。
    """
    csv.field_size_limit(100 * 1024 * 1024)
    source = source_root / str(prepare.get("source") or "")
    images_dir = source_root / str(prepare.get("images_dir") or "")
    if not source.is_file():
        raise FileNotFoundError(f"TSV 数据文件不存在: {source}")
    if not images_dir.is_dir():
        raise FileNotFoundError(f"图片目录不存在: {images_dir}")
    output_tsv = prepared_dir / str(prepare.get("output_tsv") or source.name)
    output_images = str(prepare.get("output_images_dir") or "img").strip("/")
    drop_columns = [str(item) for item in prepare.get("drop_columns") or []]
    image_path_column = str(prepare.get("image_path_column") or "image_path")
    prefix = str(prepare.get("container_image_prefix") or "/autoeval/images/")
    if not prefix.endswith("/"):
        prefix += "/"
    with source.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle, delimiter="\t")
        header = next(reader)
        rows = [row for row in reader]
    missing_columns = [
        name
        for name in [*drop_columns, image_path_column]
        if name not in header
    ]
    if missing_columns:
        raise ValueError(f"TSV 缺少列: {', '.join(missing_columns)}")
    path_index = header.index(image_path_column)
    keep = [
        index
        for index in range(len(header))
        if header[index] not in set(drop_columns)
    ]
    new_header = [header[index] for index in keep]
    output_rows: list[list[str]] = []
    referenced: set[str] = set()
    for row in rows:
        raw = row[path_index].strip()
        try:
            parsed = ast.literal_eval(raw)
        except (SyntaxError, ValueError):
            parsed = raw
        names = parsed if isinstance(parsed, list) else [parsed]
        fixed: list[str] = []
        for name in names:
            filename = Path(str(name)).name
            if not filename or filename in {".", ".."}:
                raise ValueError(f"非法图片文件名: {name!r}")
            if not (images_dir / filename).is_file():
                raise FileNotFoundError(f"图片不存在: {filename}")
            referenced.add(filename)
            fixed.append(f"{prefix}{filename}")
        image_path = fixed[0] if len(fixed) == 1 else repr(fixed)
        output_rows.append(
            [
                image_path if index == path_index else row[index]
                for index in keep
            ]
        )
    output_tsv.parent.mkdir(parents=True, exist_ok=True)
    with output_tsv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(new_header)
        writer.writerows(output_rows)
    target_images = prepared_dir / output_images
    target_images.mkdir(parents=True, exist_ok=True)
    for name in sorted(referenced):
        shutil.copy2(images_dir / name, target_images / name)


def _prepare_workspace(spec: Mapping, source_root: Path, prepared_dir: Path) -> None:
    prepare = spec.get("prepare")
    if not isinstance(prepare, Mapping):
        return
    kind = str(prepare.get("kind") or "none").strip().lower()
    if kind in {"", "none"}:
        return
    if kind == "tsv_image_dataset":
        _prepare_tsv_image_dataset(prepare, source_root, prepared_dir)
        return
    raise ValueError(f"未知的预处理类型: {kind}")


def _archive_files(
    archive: Mapping, *, source_root: Path, prepared_dir: Path
) -> list[tuple[str, Path]]:
    base = prepared_dir if archive.get("root") == "prepared" else source_root
    pairs: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for item in archive.get("files") or []:
        source = base / str(item.get("source") or "")
        if not source.is_file():
            raise FileNotFoundError(f"归档源文件不存在: {source}")
        arcname = str(item.get("path") or source.name)
        if arcname in seen:
            raise ValueError(f"归档内路径重复: {arcname}")
        seen.add(arcname)
        pairs.append((arcname, source))
    include_dir = archive.get("include_dir")
    if isinstance(include_dir, Mapping):
        directory = base / str(include_dir.get("source") or "")
        if not directory.is_dir():
            raise FileNotFoundError(f"归档源目录不存在: {directory}")
        prefix = str(include_dir.get("prefix") or "")
        for path in sorted(directory.rglob("*")):
            if not path.is_file():
                continue
            arcname = prefix + path.relative_to(directory).as_posix()
            if arcname in seen:
                raise ValueError(f"归档内路径重复: {arcname}")
            seen.add(arcname)
            pairs.append((arcname, path))
    if not pairs:
        raise ValueError("归档规格至少需要一个文件或 include_dir")
    return pairs


def build_asset_from_spec(
    spec: Mapping,
    output_dir: Path,
    *,
    source_root: Path | None = None,
) -> dict:
    """按通用规格构建归档与 release index 条目。"""
    required = ("tool", "scenario", "dataset_key", "dataset_version", "manifest_sha256")
    missing = [key for key in required if not str(spec.get(key) or "").strip()]
    if missing:
        raise ValueError(f"资产规格缺少字段: {', '.join(missing)}")
    output_dir = Path(output_dir)
    source_root = Path(source_root or Path.cwd())
    bindings = [dict(item) for item in spec.get("bindings") or []]
    if not bindings:
        raise ValueError("资产规格至少需要一个绑定")
    binding_names = [str(item.get("name") or "") for item in bindings]
    if any(not name for name in binding_names) or len(set(binding_names)) != len(binding_names):
        raise ValueError("绑定名不能为空或重复")
    archives_spec = list(spec.get("archives") or [])
    if not archives_spec:
        raise ValueError("资产规格至少需要一个归档")
    dataset_key = str(spec["dataset_key"])
    dataset_version = str(spec["dataset_version"])
    with tempfile.TemporaryDirectory(prefix="asset-build-") as temp_dir:
        prepared_dir = Path(temp_dir) / "prepared"
        prepared_dir.mkdir(parents=True, exist_ok=True)
        _prepare_workspace(spec, source_root, prepared_dir)
        files: list[dict] = []
        archives: list[dict] = []
        for archive in archives_spec:
            binding = str(archive.get("binding") or "")
            if binding not in binding_names:
                raise ValueError(f"归档引用了未声明的绑定: {binding}")
            object_name = str(archive.get("object") or "")
            if not object_name:
                raise ValueError("归档缺少 object 名称")
            pairs = _archive_files(
                archive, source_root=source_root, prepared_dir=prepared_dir
            )
            output = output_dir / dataset_key / dataset_version / object_name
            build_tar_zst(pairs, output)
            archives.append(_archive_entry(binding, object_name, output))
            for arcname, path in pairs:
                files.append(_file_entry(binding, arcname, path))
    if isinstance(spec.get("cases"), list):
        cases = [dict(item) for item in spec["cases"]]
    else:
        count = int(spec.get("case_count") or 0)
        case_format = str(spec.get("case_id_format") or "")
        if count and not case_format:
            raise ValueError("声明 case_count 时必须提供 case_id_format 或 cases")
        cases = [
            {"case_id": case_format.format(index=index)}
            for index in range(count)
        ]
    entry = {
        "tool": str(spec["tool"]),
        "scenario": str(spec["scenario"]),
        "dataset_key": dataset_key,
        "dataset_version": dataset_version,
        "manifest_sha256": str(spec["manifest_sha256"]),
        "asset_scope": str(spec.get("asset_scope") or "full"),
        "architectures": list(spec.get("architectures") or ["x86_64", "aarch64"]),
        "bindings": bindings,
        "files": files,
        "directories": [dict(item) for item in spec.get("directories") or []],
        "cases": cases,
        "case_count": len(cases),
        "file_count": len(files),
        "archives": archives,
        "loader": str(spec.get("loader") or ""),
        "source": str(spec.get("source") or ""),
        "available": bool(spec.get("available", True)),
        "unavailable_reason": spec.get("unavailable_reason"),
    }
    if isinstance(spec.get("platform"), Mapping):
        entry["platform"] = dict(spec["platform"])
    return entry


def asset_key(item: dict) -> tuple[str, str, str, str]:
    return tuple(
        str(item.get(key) or "")
        for key in ("tool", "scenario", "dataset_key", "dataset_version")
    )


def merge_release_index(index: dict, entries: list[dict]) -> dict:
    """按资产身份合并条目，保留 releases 等其它顶层字段。"""
    merged = {asset_key(item): item for item in index.get("assets") or []}
    for item in entries:
        merged[asset_key(item)] = item
    updated = dict(index)
    updated["assets"] = [merged[key] for key in sorted(merged)]
    updated.setdefault("schema_version", 1)
    return updated


def archive_object_key(entry: dict, archive: dict) -> str:
    return (
        f"{RELEASE_ASSET_PREFIX}/{entry['tool']}/{entry['scenario']}/"
        f"{entry['dataset_key']}/{entry['dataset_version']}/{archive['object']}"
    )


def archive_local_path(output_dir: Path, entry: dict, archive: dict) -> Path:
    return Path(output_dir) / entry["dataset_key"] / entry["dataset_version"] / archive["object"]


def publish_assets(
    entries: list[dict],
    output_dir: Path,
    *,
    endpoint: str,
    bucket: str,
    access_key: str,
    secret_key: str,
    index_key: str = RELEASE_INDEX_KEY,
) -> dict:
    """上传归档并回读校验，再合并刷新 OBS release index。"""
    import boto3
    from boto3.s3.transfer import TransferConfig
    from botocore.config import Config

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="us-east-1",
        config=Config(
            connect_timeout=10,
            read_timeout=600,
            retries={"max_attempts": 4},
            max_pool_connections=16,
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )
    transfer = TransferConfig(
        multipart_threshold=64 * 1024 * 1024,
        multipart_chunksize=32 * 1024 * 1024,
        max_concurrency=4,
    )
    for entry in entries:
        for archive in entry.get("archives") or []:
            local = archive_local_path(output_dir, entry, archive)
            if not local.is_file():
                raise FileNotFoundError(f"归档不存在: {local}")
            actual = sha256_file(local)
            if actual != archive["sha256"] or local.stat().st_size != int(archive["size"]):
                raise ValueError(f"归档摘要/大小与条目不一致: {local}")
            key = archive_object_key(entry, archive)
            client.upload_file(str(local), bucket, key, Config=transfer)
            head = client.head_object(Bucket=bucket, Key=key)
            if int(head["ContentLength"]) != int(archive["size"]):
                raise ValueError(f"OBS 对象大小不一致: {key}")
            body = client.get_object(Bucket=bucket, Key=key)["Body"]
            digest = hashlib.sha256()
            for chunk in iter(lambda body=body: body.read(8 * 1024 * 1024), b""):
                digest.update(chunk)
            if digest.hexdigest() != archive["sha256"]:
                raise ValueError(f"OBS 对象摘要不一致: {key}")
    index = json.loads(
        client.get_object(Bucket=bucket, Key=index_key)["Body"].read()
    )
    updated = merge_release_index(index, entries)
    payload = (
        json.dumps(updated, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    client.put_object(
        Bucket=bucket,
        Key=index_key,
        Body=payload,
        ContentType="application/json",
    )
    return updated
