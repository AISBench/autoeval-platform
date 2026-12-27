"""构建并发布 GPQA/MMMU-Pro 全量数据集资产。

把原始数据集文件打包成 ``*.tar.zst`` 归档，生成与 release index 一致的资产条目
（文件大小与 SHA-256、case 样本范围、绑定目录），并支持上传 OBS、合并刷新
``index.json``。发布脚本见 ``backend/scripts/publish_dataset_assets.py``。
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
from pathlib import Path

RELEASE_ROOT = "images/autoeval_benchmark_runtimes"
RELEASE_ASSET_PREFIX = f"{RELEASE_ROOT}/assets"
RELEASE_INDEX_KEY = f"{RELEASE_ROOT}/index.json"

DATASET_DEFAULTS = {
    "gpqa": {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
        "manifest_sha256": "e3f3a0a96bfaa2d9b9834bcc0a21467fda791fc089411071f585aee36db0e764",
        "case_count": 198,
        "loader": "llm_accuracy: ais_bench/datasets/gpqa/gpqa_diamond.csv",
        "source": "AISBench GPQA Diamond 全量（198 样本）",
    },
    "mmmu_pro": {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "dataset_version": "options10-1730-vlmeval-2025-02-03",
        "manifest_sha256": "dd68df09e83cb19d4d1a9c93c1d17fb655be9a837d9d3cddc99aef02fb1b39e2",
        "case_count": 1730,
        "loader": "llm_accuracy: ais_bench/datasets/mmmu_pro/MMMU_Pro_10c.tsv，image_path 指向挂载后的 img 目录",
        "source": "OpenCompass VLMEval MMMU_Pro_10c.tsv（1730 样本）",
    },
}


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


def build_gpqa_asset(
    csv_path: Path,
    output_dir: Path,
    *,
    dataset_version: str | None = None,
    manifest_sha256: str | None = None,
    case_count: int | None = None,
    source: str | None = None,
) -> dict:
    """打包 GPQA Diamond 全量 CSV，返回可直接合并进 release index 的条目。"""
    csv_path = Path(csv_path)
    if not csv_path.is_file():
        raise FileNotFoundError(f"GPQA 数据文件不存在: {csv_path}")
    defaults = DATASET_DEFAULTS["gpqa"]
    version = str(dataset_version or defaults["dataset_version"])
    manifest = str(manifest_sha256 or defaults["manifest_sha256"])
    cases = int(case_count or defaults["case_count"])
    archive_path = Path(output_dir) / "gpqa" / version / "data.tar.zst"
    build_tar_zst([("gpqa_diamond.csv", csv_path)], archive_path)
    files = [_file_entry("root", "gpqa_diamond.csv", csv_path)]
    return {
        "tool": defaults["tool"],
        "scenario": defaults["scenario"],
        "dataset_key": "gpqa",
        "dataset_version": version,
        "manifest_sha256": manifest,
        "architectures": ["x86_64", "aarch64"],
        "bindings": [
            {
                "name": "root",
                "default_path": f"{{workdir}}/assets/llm_accuracy/gpqa/{version}",
            }
        ],
        "files": files,
        "directories": [],
        "cases": [{"case_id": f"gpqa_diamond:{index}"} for index in range(cases)],
        "case_count": cases,
        "file_count": len(files),
        "archives": [_archive_entry("root", "data.tar.zst", archive_path)],
        "loader": defaults["loader"],
        "source": source or defaults["source"],
        "available": True,
        "unavailable_reason": None,
    }


def _prepare_mmmu_tsv(
    raw_tsv: Path, images_dir: Path, target_tsv: Path
) -> list[tuple[str, Path]]:
    """去掉 TSV 的 base64 图片列并把 ``image_path`` 改写到容器挂载点。"""
    csv.field_size_limit(100 * 1024 * 1024)
    referenced: set[str] = set()
    rows: list[list[str]] = []
    with Path(raw_tsv).open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle, delimiter="\t")
        header = next(reader)
        rows = [row for row in reader]
    if "image" not in header or "image_path" not in header:
        raise ValueError("MMMU-Pro TSV 缺少 image/image_path 列")
    image_index = header.index("image")
    path_index = header.index("image_path")
    keep = [index for index in range(len(header)) if index != image_index]
    new_header = [header[index] for index in keep]
    output_rows: list[list[str]] = []
    for row in rows:
        names = ast.literal_eval(row[path_index])
        if not isinstance(names, list):
            names = [names]
        fixed: list[str] = []
        for name in names:
            filename = Path(str(name)).name
            if not filename or filename in {".", ".."}:
                raise ValueError(f"非法图片文件名: {name!r}")
            if not (Path(images_dir) / filename).is_file():
                raise FileNotFoundError(f"MMMU-Pro 图片不存在: {filename}")
            referenced.add(filename)
            fixed.append(f"/smoke/img/{filename}")
        image_path = fixed[0] if len(fixed) == 1 else repr(fixed)
        new_row: list[str] = []
        for index in keep:
            new_row.append(image_path if index == path_index else row[index])
        output_rows.append(new_row)
    target_tsv.parent.mkdir(parents=True, exist_ok=True)
    with target_tsv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(new_header)
        writer.writerows(output_rows)
    return [(name, Path(images_dir) / name) for name in sorted(referenced)]


def build_mmmu_pro_asset(
    raw_tsv: Path,
    images_dir: Path,
    output_dir: Path,
    *,
    dataset_version: str | None = None,
    manifest_sha256: str | None = None,
    case_count: int | None = None,
    source: str | None = None,
) -> dict:
    """处理 MMMU-Pro 全量 TSV 与图片，生成 root/images 两个归档与资产条目。"""
    raw_tsv = Path(raw_tsv)
    images_dir = Path(images_dir)
    if not raw_tsv.is_file():
        raise FileNotFoundError(f"MMMU-Pro TSV 不存在: {raw_tsv}")
    if not images_dir.is_dir():
        raise FileNotFoundError(f"MMMU-Pro 图片目录不存在: {images_dir}")
    defaults = DATASET_DEFAULTS["mmmu_pro"]
    version = str(dataset_version or defaults["dataset_version"])
    manifest = str(manifest_sha256 or defaults["manifest_sha256"])
    cases = int(case_count or defaults["case_count"])
    target_dir = Path(output_dir) / "mmmu_pro" / version
    with tempfile.TemporaryDirectory(prefix="mmmu-pro-build-") as temp_dir:
        processed_tsv = Path(temp_dir) / "MMMU_Pro_10c.tsv"
        image_files = _prepare_mmmu_tsv(raw_tsv, images_dir, processed_tsv)
        root_archive = target_dir / "root.tar.zst"
        images_archive = target_dir / "images.tar.zst"
        build_tar_zst([("MMMU_Pro_10c.tsv", processed_tsv)], root_archive)
        build_tar_zst(image_files, images_archive)
        files = [_file_entry("root", "MMMU_Pro_10c.tsv", processed_tsv)]
        for name, path in image_files:
            files.append(_file_entry("images", name, path))
    return {
        "tool": defaults["tool"],
        "scenario": defaults["scenario"],
        "dataset_key": "mmmu_pro",
        "dataset_version": version,
        "manifest_sha256": manifest,
        "architectures": ["x86_64", "aarch64"],
        "bindings": [
            {
                "name": "root",
                "default_path": f"{{workdir}}/assets/llm_accuracy/mmmu_pro/{version}",
            },
            {
                "name": "images",
                "default_path": f"{{workdir}}/assets/llm_accuracy/mmmu_pro/{version}/img",
            },
        ],
        "files": files,
        "directories": [],
        "cases": [{"case_id": f"mmmu-pro-{index:04d}"} for index in range(cases)],
        "case_count": cases,
        "file_count": len(files),
        "archives": [
            _archive_entry("root", "root.tar.zst", root_archive),
            _archive_entry("images", "images.tar.zst", images_archive),
        ],
        "loader": defaults["loader"],
        "source": source or defaults["source"],
        "available": True,
        "unavailable_reason": None,
    }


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
            for chunk in iter(lambda body=body: body.read(8 * 1024 * 1024), b""):                digest.update(chunk)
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
