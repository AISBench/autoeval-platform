"""发布资产构建脚本的离线测试（不访问 OBS）。"""

from __future__ import annotations

import json
import shutil

import pytest

from autoeval.resources.dataset_assets_release import (
    archive_local_path,
    build_gpqa_asset,
    build_mmmu_pro_asset,
    merge_release_index,
    sha256_file,
)


@pytest.fixture(autouse=True)
def require_zstd():
    if shutil.which("zstd") is None:
        pytest.skip("需要本机 zstd 可执行文件")


def test_build_gpqa_asset_generates_archive_and_index_entry(tmp_path):
    source = tmp_path / "gpqa_diamond.csv"
    source.write_text("question,answer\nQ1,A\n", encoding="utf-8")
    entry = build_gpqa_asset(source, tmp_path / "release")
    assert entry["dataset_key"] == "gpqa"
    assert entry["dataset_version"] == "41d1213cd7a49986-7dc0ce231c63"
    assert entry["case_count"] == 198
    assert entry["file_count"] == 1
    assert entry["files"][0]["path"] == "gpqa_diamond.csv"
    assert entry["files"][0]["sha256"] == sha256_file(source)
    archive = entry["archives"][0]
    local = archive_local_path(tmp_path / "release", entry, archive)
    assert local.is_file()
    assert archive["size"] == local.stat().st_size
    assert archive["sha256"] == sha256_file(local)


def test_build_mmmu_asset_rewrites_tsv_and_packages_images(tmp_path):
    images = tmp_path / "raw-images"
    images.mkdir()
    (images / "test_History_1_0.png").write_bytes(b"png-bytes")
    raw = tmp_path / "MMMU_Pro_10c.tsv"
    raw.write_text(
        "index\tquestion\timage\timage_path\n"
        "1\tQ1\tYWJj\t['test_History_1_0.png']\n",
        encoding="utf-8",
    )
    entry = build_mmmu_pro_asset(raw, images, tmp_path / "release")
    assert entry["dataset_key"] == "mmmu_pro"
    assert entry["dataset_version"] == "options10-1730-vlmeval-2025-02-03"
    assert entry["case_count"] == 1730
    assert entry["file_count"] == 2
    assert [item["name"] for item in entry["bindings"]] == ["root", "images"]
    files = {item["path"]: item for item in entry["files"]}
    assert files["MMMU_Pro_10c.tsv"]["binding"] == "root"
    assert files["test_History_1_0.png"]["binding"] == "images"
    assert [item["object"] for item in entry["archives"]] == [
        "root.tar.zst",
        "images.tar.zst",
    ]
    for archive in entry["archives"]:
        local = archive_local_path(tmp_path / "release", entry, archive)
        assert local.is_file()
        assert archive["size"] == local.stat().st_size
        assert archive["sha256"] == sha256_file(local)


def test_merge_release_index_replaces_same_asset_and_keeps_other_fields(tmp_path):
    index = {
        "schema_version": 1,
        "releases": [{"manifest_sha256": "a" * 64}],
        "assets": [
            {
                "tool": "ais_bench",
                "scenario": "llm_accuracy",
                "dataset_key": "gpqa",
                "dataset_version": "smoke-v1",
                "manifest_sha256": "b" * 64,
            }
        ],
    }
    entry = {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "dataset_key": "gpqa",
        "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
        "manifest_sha256": "c" * 64,
    }
    merged = merge_release_index(index, [entry])
    assert merged["releases"] == index["releases"]
    assert [item["dataset_version"] for item in merged["assets"]] == [
        "41d1213cd7a49986-7dc0ce231c63",
        "smoke-v1",
    ]
    assert json.loads(json.dumps(merged))["assets"][0]["manifest_sha256"] == "c" * 64
