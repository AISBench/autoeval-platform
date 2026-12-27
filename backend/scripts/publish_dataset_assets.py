"""构建并可选发布 GPQA/MMMU-Pro 全量数据集资产。

示例（仅构建，产物写入 --output-dir）::

    uv run python scripts/publish_dataset_assets.py \
        --dataset gpqa --source /path/gpqa_diamond.csv --output-dir /tmp/release-assets

    uv run python scripts/publish_dataset_assets.py \
        --dataset mmmu_pro \
        --raw-tsv /path/MMMU_Pro_10c.tsv \
        --images-dir /path/MMMU_Pro_options10_images \
        --output-dir /tmp/release-assets

追加 ``--publish`` 时从环境变量 ``AE_RELEASE_S3_ENDPOINT``、``AE_RELEASE_S3_BUCKET``、
``AE_RELEASE_S3_ACCESS_KEY``、``AE_RELEASE_S3_SECRET_KEY`` 读取 OBS 配置，上传归档、
回读校验后合并刷新 release index。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from autoeval.resources.dataset_assets_release import (
    build_gpqa_asset,
    build_mmmu_pro_asset,
    publish_assets,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=("gpqa", "mmmu_pro"), required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--source", type=Path, help="GPQA 的 gpqa_diamond.csv 路径")
    parser.add_argument("--raw-tsv", type=Path, help="MMMU-Pro 的原始 MMMU_Pro_10c.tsv")
    parser.add_argument(
        "--images-dir",
        type=Path,
        help="MMMU-Pro 原始图片目录（AISBench loader 解出的 MMMU_Pro_options10_images）",
    )
    parser.add_argument("--dataset-version", default=None)
    parser.add_argument("--manifest-sha256", default=None)
    parser.add_argument("--case-count", type=int, default=None)
    parser.add_argument("--source-label", default=None, help="写入资产条目的来源说明")
    parser.add_argument("--publish", action="store_true", help="上传 OBS 并刷新 release index")
    parser.add_argument("--entry-output", type=Path, default=None)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    common = {
        "dataset_version": args.dataset_version,
        "manifest_sha256": args.manifest_sha256,
        "case_count": args.case_count,
        "source": args.source_label,
    }
    if args.dataset == "gpqa":
        if args.source is None:
            raise SystemExit("--dataset gpqa 需要 --source 指向 gpqa_diamond.csv")
        entry = build_gpqa_asset(args.source, output_dir, **common)
    else:
        if args.raw_tsv is None or args.images_dir is None:
            raise SystemExit("--dataset mmmu_pro 需要 --raw-tsv 与 --images-dir")
        entry = build_mmmu_pro_asset(
            args.raw_tsv, args.images_dir, output_dir, **common
        )
    entry_path = args.entry_output or (
        output_dir / f"{args.dataset}-{entry['dataset_version']}-entry.json"
    )
    entry_path.parent.mkdir(parents=True, exist_ok=True)
    entry_path.write_text(
        json.dumps(entry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "dataset_key": entry["dataset_key"],
                "dataset_version": entry["dataset_version"],
                "case_count": entry["case_count"],
                "file_count": entry["file_count"],
                "archives": entry["archives"],
                "entry": str(entry_path),
            },
            ensure_ascii=False,
        )
    )
    if args.publish:
        required = (
            "AE_RELEASE_S3_ENDPOINT",
            "AE_RELEASE_S3_BUCKET",
            "AE_RELEASE_S3_ACCESS_KEY",
            "AE_RELEASE_S3_SECRET_KEY",
        )
        missing = [name for name in required if not os.environ.get(name)]
        if missing:
            raise SystemExit(f"缺少 OBS 环境变量: {', '.join(missing)}")
        updated = publish_assets(
            [entry],
            output_dir,
            endpoint=os.environ["AE_RELEASE_S3_ENDPOINT"],
            bucket=os.environ["AE_RELEASE_S3_BUCKET"],
            access_key=os.environ["AE_RELEASE_S3_ACCESS_KEY"],
            secret_key=os.environ["AE_RELEASE_S3_SECRET_KEY"],
        )
        print(f"published index assets={len(updated.get('assets') or [])}")


if __name__ == "__main__":
    main()
