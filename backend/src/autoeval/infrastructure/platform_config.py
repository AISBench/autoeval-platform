"""Admin-managed platform configuration persisted in PostgreSQL.

Stored values are overlaid onto the runtime ``Settings`` instance (the same
object shared by ``app.state.settings`` and ``get_settings()``) at startup and
after every update, so request-time consumers — the budget middleware and
Langfuse link builders — pick up changes without a restart.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, String, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.models import Base, Record

logger = logging.getLogger("autoeval.platform_config")


class PlatformConfig(Record, Base):
    """One row per managed key; ``value`` wraps the payload as ``{"value": ...}``."""

    __tablename__ = "platform_config"
    key: Mapped[str] = mapped_column(String(64), unique=True)
    value: Mapped[dict] = mapped_column(JSONB)
    updated_by: Mapped[str] = mapped_column(String(256))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


def _as_bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise TypeError("必须是布尔值")
    return value


def _as_str_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("必须是字符串或 null")
    return value


# Whitelist of keys admins may change; converter validates and normalizes raw payloads.
MANAGED_KEYS: dict[str, Callable[[Any], Any]] = {
    "enforce_task_budget": _as_bool,
    "evaluation_follow_up_enabled": _as_bool,
    "langfuse_browser_url": _as_str_or_none,
    "langfuse_host": _as_str_or_none,
    "langfuse_project_id": _as_str_or_none,
}


def apply_value(settings: Settings, key: str, value: Any) -> Any:
    """Convert, assign onto the runtime settings and return the stored value."""
    converter = MANAGED_KEYS.get(key)
    if converter is None:
        return None  # unknown keys are ignored (forward compatibility)
    converted = converter(value)
    setattr(settings, key, converted)
    return converted


def effective_value(settings: Settings, key: str) -> Any:
    """Current effective value for a managed key."""
    return getattr(settings, key)


async def load_config_overlay(sessions, settings: Settings) -> bool:
    """Restore stored values onto settings at startup; failures keep defaults.

    返回是否成功完成一次加载：``False`` 表示本次未取得有效配置，调用方应
    安排重试，并在成功前对依赖配置判断的操作采取保守策略（如预算入口
    失败关闭），避免库中已开启的预算管控按默认值 False 执行。

    数据库不可达或驱动抛任意异常（asyncpg 连接失败为 OSError/TimeoutError，
    不一定是 SQLAlchemyError）都不允许拖垮应用启动。
    """
    try:
        async with sessions() as session:
            rows = (await session.scalars(select(PlatformConfig))).all()
    except Exception:  # 启动覆盖尽力而为：任何失败都回退默认值，不拖垮应用启动
        logger.warning("load platform_config failed; runtime defaults kept", exc_info=True)
        return False
    for row in rows:
        payload = row.value.get("value") if isinstance(row.value, dict) else None
        try:
            apply_value(settings, row.key, payload)
        except (TypeError, ValueError):
            logger.warning("ignore invalid stored config key=%s", row.key, exc_info=True)
    return True


def validate_config_updates(updates: dict) -> dict[str, Any]:
    """校验并转换待保存的平台配置，返回 JSON 安全的转换值。

    TypeError/ValueError 在写库前抛出，保证校验失败时内存与存储都不变。
    """
    converted: dict[str, Any] = {}
    for key, raw in updates.items():
        if key not in MANAGED_KEYS:
            raise ValueError(f"未知配置项: {key}")
        converted[key] = MANAGED_KEYS[key](raw)
    return converted


async def persist_config_values(session, converted: dict[str, Any], actor: str) -> dict[str, Any]:
    """把已转换的配置写入当前事务；不提交，由调用方与审计记录同事务提交。"""
    applied: dict[str, Any] = {}
    for key, value in converted.items():
        stored = (
            await session.execute(select(PlatformConfig).where(PlatformConfig.key == key))
        ).scalar_one_or_none()
        if stored is None:
            session.add(PlatformConfig(key=key, value={"value": value}, updated_by=actor))
        else:
            stored.value = {"value": value}
            stored.updated_by = actor
        applied[key] = value
    return applied


def apply_config_values(settings: Settings, converted: dict[str, Any]) -> None:
    """事务提交成功后把新值应用到运行中的 Settings。

    与写库分离：任何一步失败都不会出现"内存已生效但存储未提交"的中间态。
    """
    for key, value in converted.items():
        setattr(settings, key, value)
