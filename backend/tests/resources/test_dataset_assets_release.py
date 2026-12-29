"""发布资产构建脚本的离线测试（不访问 OBS）。"""

from __future__ import annotations

import json
import shutil

import pytest

from autoeval.resources.dataset_assets_release import (
    archive_local_path,
    build_asset_from_spec,
    merge_release_index,
    sha256_file,
)


@pytest.fixture(autouse=True)
def require_zstd():
    if shutil.which("zstd") is None:
        pytest.skip("需要本机 zstd 可执行文件")


def _gpqa_spec() -> dict:
    return {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "dataset_key": "gpqa",
        "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
        "manifest_sha256": "e3f3a0a96bfaa2d9b9834bcc0a21467fda791fc089411071f585aee36db0e764",
        "asset_scope": "full",
        "bindings": [
            {
                "name": "root",
                "default_path": "{workdir}/assets/llm_accuracy/gpqa/41d1213cd7a49986-7dc0ce231c63",
            }
        ],
        "archives": [
            {
                "binding": "root",
                "object": "data.tar.zst",
                "files": [{"source": "gpqa_diamond.csv", "path": "gpqa_diamond.csv"}],
            }
        ],
        "case_id_format": "gpqa_diamond:{index}",
        "case_count": 198,
        "platform": {
            "catalog_asset_key": "gpqa-diamond",
            "profile_dataset_name": "GPQA",
        },
    }


def test_build_gpqa_spec_generates_archive_and_index_entry(tmp_path):
    source = tmp_path / "gpqa_diamond.csv"
    source.write_text("question,answer\nQ1,A\n", encoding="utf-8")
    entry = build_asset_from_spec(_gpqa_spec(), tmp_path / "release", source_root=tmp_path)
    assert entry["dataset_key"] == "gpqa"
    assert entry["dataset_version"] == "41d1213cd7a49986-7dc0ce231c63"
    assert entry["asset_scope"] == "full"
    assert entry["case_count"] == 198
    assert entry["file_count"] == 1
    assert entry["files"][0]["path"] == "gpqa_diamond.csv"
    assert entry["files"][0]["sha256"] == sha256_file(source)
    assert entry["platform"]["profile_dataset_name"] == "GPQA"
    archive = entry["archives"][0]
    local = archive_local_path(tmp_path / "release", entry, archive)
    assert local.is_file()
    assert archive["size"] == local.stat().st_size
    assert archive["sha256"] == sha256_file(local)


def test_build_tsv_image_spec_rewrites_columns_and_packages_images(tmp_path):
    images = tmp_path / "raw-images"
    images.mkdir()
    (images / "test_History_1_0.png").write_bytes(b"png-bytes")
    raw = tmp_path / "MMMU_Pro_10c.tsv"
    raw.write_text(
        "index\tquestion\timage\timage_path\n"
        "1\tQ1\tYWJj\t['test_History_1_0.png']\n",
        encoding="utf-8",
    )
    spec = {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "dataset_key": "mmmu_pro",
        "dataset_version": "options10-1730-vlmeval-2025-02-03",
        "manifest_sha256": "dd68df09e83cb19d4d1a9c93c1d17fb655be9a837d9d3cddc99aef02fb1b39e2",
        "asset_scope": "full",
        "bindings": [
            {"name": "root", "default_path": "{workdir}/root"},
            {
                "name": "images",
                "default_path": "{workdir}/root/img",
                "container_target": "/smoke/img",
            },
        ],
        "prepare": {
            "kind": "tsv_image_dataset",
            "source": "MMMU_Pro_10c.tsv",
            "images_dir": "raw-images",
            "output_tsv": "MMMU_Pro_10c.tsv",
            "output_images_dir": "img",
            "drop_columns": ["image"],
            "image_path_column": "image_path",
            "container_image_prefix": "/smoke/img/",
        },
        "archives": [
            {
                "binding": "root",
                "object": "root.tar.zst",
                "root": "prepared",
                "files": [{"source": "MMMU_Pro_10c.tsv", "path": "MMMU_Pro_10c.tsv"}],
            },
            {
                "binding": "images",
                "object": "images.tar.zst",
                "root": "prepared",
                "include_dir": {"source": "img"},
            },
        ],
        "case_id_format": "mmmu-pro-{index:04d}",
        "case_count": 1730,
    }
    entry = build_asset_from_spec(spec, tmp_path / "release", source_root=tmp_path)
    assert entry["dataset_key"] == "mmmu_pro"
    assert entry["case_count"] == 1730
    assert entry["file_count"] == 2
    assert [item["name"] for item in entry["bindings"]] == ["root", "images"]
    assert entry["bindings"][1]["container_target"] == "/smoke/img"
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


def test_new_dataset_and_tool_need_only_spec_and_source_files(tmp_path):
    source = tmp_path / "custom.jsonl"
    source.write_text('{"id": 1}\n', encoding="utf-8")
    spec = {
        "tool": "new_tool",
        "scenario": "new_scenario",
        "dataset_key": "custom_dataset",
        "dataset_version": "2026-12-27",
        "manifest_sha256": "a" * 64,
        "asset_scope": "full",
        "bindings": [
            {
                "name": "root",
                "default_path": "{workdir}/assets/custom",
                "container_target": "/custom/root",
            }
        ],
        "archives": [
            {
                "binding": "root",
                "object": "data.tar.zst",
                "files": [{"source": "custom.jsonl", "path": "custom.jsonl"}],
            }
        ],
        "cases": [{"case_id": "case-0"}],
        "platform": {
            "catalog_asset_key": "custom-dataset",
            "catalog_name": "Custom Dataset",
            "profile_dataset_name": "Custom",
            "family": "new_family",
        },
    }
    entry = build_asset_from_spec(spec, tmp_path / "release", source_root=tmp_path)
    assert entry["tool"] == "new_tool"
    assert entry["scenario"] == "new_scenario"
    assert entry["dataset_key"] == "custom_dataset"
    assert entry["platform"]["family"] == "new_family"
    assert entry["bindings"][0]["container_target"] == "/custom/root"
    assert entry["case_count"] == 1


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
