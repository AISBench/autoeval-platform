"""把 DeepSeek dsh-minimal.patch 应用到已安装的 pier 包。

镜像内没有 GNU patch 时的纯 Python 兜底（依赖 patch-ng）。
"""

import sys
from pathlib import Path

import patch_ng


def main() -> int:
    patch_path = Path(sys.argv[1])
    package_root = Path(sys.argv[2])
    strip = int(sys.argv[3]) if len(sys.argv) > 3 else 2
    if not patch_path.is_file():
        raise SystemExit(f"patch 不存在: {patch_path}")
    if not (package_root / "pier").is_dir():
        raise SystemExit(f"pier 包目录不存在: {package_root}")

    parsed = patch_ng.fromfile(str(patch_path), strip=strip)
    if not parsed or not parsed.items():
        raise SystemExit("patch 解析失败：未找到任何 hunk")
    if not parsed.apply(root=str(package_root)):
        raise SystemExit("patch 应用失败")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
