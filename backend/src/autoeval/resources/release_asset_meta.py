"""发布资产条目的数据驱动元信息读取。

新发布资产在 release index 条目中显式声明 ``asset_scope``、``platform`` 与
``bindings[].container_target``；旧条目缺少这些字段时按既有版本命名/目录表回退，
保证历史索引仍可部署，新数据集与新绑定无需修改平台代码。
"""

from __future__ import annotations

from collections.abc import Mapping


def asset_scope(entry: Mapping | None) -> str:
    """返回 ``full`` / ``smoke``；优先读取条目声明，缺省按历史版本名回退。"""
    data = entry or {}
    scope = str(
        data.get("asset_scope") or data.get("release_scope") or ""
    ).strip().lower()
    if scope in {"full", "smoke"}:
        return scope
    version = str(data.get("dataset_version") or "").strip().lower()
    if version == "smoke" or version.startswith(("smoke-", "smoke_")):
        return "smoke"
    return "full"


def is_smoke_asset(entry: Mapping | None) -> bool:
    return asset_scope(entry) == "smoke"


def catalog_metadata(entry: Mapping | None) -> dict:
    value = (entry or {}).get("platform")
    return dict(value) if isinstance(value, Mapping) else {}


def binding_container_targets(entry: Mapping | None) -> dict[str, str]:
    """读取条目各绑定声明的容器挂载点（仅包含显式声明的绑定）。"""
    result: dict[str, str] = {}
    for binding in (entry or {}).get("bindings") or []:
        if not isinstance(binding, Mapping):
            continue
        name = str(binding.get("name") or "").strip()
        target = str(
            binding.get("container_target") or binding.get("target") or ""
        ).strip()
        if name and target:
            result[name] = target
    return result
