"""按 JSON 资产规格构建并可选发布数据集资产。

规格示例见 ``backend/scripts/asset_specs/``；新数据集只需新增规格文件，无需修改脚本::

    uv run python scripts/publish_dataset_assets.py \
        --spec scripts/asset_specs/gpqa-full.json \
        --source-root /path/to/gpqa \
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
    build_asset_from_spec,
    publish_assets,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, required=True, help="资产规格 JSON 文件")
    parser.add_argument(
        "--source-root",
        type=Path,
        default=Path.cwd(),
        help="规格内相对源路径的根目录（默认当前目录）",
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--publish", action="store_true", help="上传 OBS 并刷新 release index")
    parser.add_argument("--entry-output", type=Path, default=None)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    entry = build_asset_from_spec(spec, output_dir, source_root=args.source_root.resolve())
    entry_path = args.entry_output or (
        output_dir / f"{entry['dataset_key']}-{entry['dataset_version']}-entry.json"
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
                "asset_scope": entry["asset_scope"],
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
