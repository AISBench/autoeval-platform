"""固定规划容器的登记与一致性校验。

客户 SSH 资源的探测/规划必须使用 ``AE_PLANNING_CONTAINER_CONFIG`` 中登记的固定
规划容器。资源部署成功后由平台按资源 UUID 创建确定性命名的容器并原子写入配置，
预检和实际 ``transport()`` 共用同一份绑定与校验逻辑，避免出现预检通过但探测失败。
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import tempfile
import threading
import uuid
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows 本地开发环境
    fcntl = None

from autoeval.resources.node_inventory import planning_config, planning_config_path

PLANNING_CONTAINER_PREFIX = "autoeval-planning-"
_CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_CONFIG_WRITE_LOCK = threading.Lock()


class PlanningContainerError(ValueError):
    """固定规划容器绑定缺失或身份不一致。"""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def planning_container_name(resource_id) -> str:
    """按资源 UUID 生成确定性规划容器名。"""
    value = resource_id if isinstance(resource_id, uuid.UUID) else uuid.UUID(str(resource_id))
    return f"{PLANNING_CONTAINER_PREFIX}{value.hex[:8]}"


def pinned_planning_binding(settings, resource_id) -> dict:
    """读取并验证资源配置对应的固定规划容器登记。"""
    key = str(resource_id)
    try:
        config = planning_config(settings)
    except (OSError, ValueError) as exc:
        raise PlanningContainerError(
            "planning_container_missing",
            "Selected SSH resource has no pinned planning container",
            {"resource_id": key, "reason": "planning_config_unavailable"},
        ) from exc
    entry = config.get(key) if isinstance(config, dict) else None
    if not isinstance(entry, dict):
        raise PlanningContainerError(
            "planning_container_missing",
            "Selected SSH resource has no pinned planning container",
            {"resource_id": key},
        )
    container_id = str(entry.get("container_id") or "").strip()
    image_id = str(entry.get("image_id") or "").strip()
    if not container_id or not image_id:
        raise PlanningContainerError(
            "planning_container_missing",
            "Selected SSH resource has no pinned planning container",
            {
                "resource_id": key,
                "container_id": container_id or None,
                "image_id": image_id or None,
            },
        )
    if not _CONTAINER_ID_RE.fullmatch(container_id):
        raise PlanningContainerError(
            "planning_container_identity_mismatch",
            "Pinned planning container identity is invalid",
            {"resource_id": key, "expected_container_id": container_id},
        )
    if not _IMAGE_ID_RE.fullmatch(image_id):
        raise PlanningContainerError(
            "planning_container_identity_mismatch",
            "Pinned planning container image identity is invalid",
            {"resource_id": key, "expected_image_id": image_id},
        )
    binding = {"container_id": container_id, "image_id": image_id}
    if entry.get("runtime_root"):
        binding["runtime_root"] = entry["runtime_root"]
    return binding


def planning_container_identity_error(binding: dict, identity: dict | None) -> PlanningContainerError | None:
    """比较配置中的容器身份与远端 Docker inspect 结果。"""
    expected_id = binding["container_id"]
    expected_image = binding["image_id"]
    if not isinstance(identity, dict):
        return PlanningContainerError(
            "planning_container_identity_mismatch",
            "Pinned planning container is missing",
            {"expected_container_id": expected_id},
        )
    actual_id = str(identity.get("Id") or "").strip()
    if actual_id != expected_id:
        return PlanningContainerError(
            "planning_container_identity_mismatch",
            "Pinned planning container identity mismatch",
            {"expected_container_id": expected_id, "actual_container_id": actual_id or None},
        )
    state = identity.get("State") if isinstance(identity.get("State"), dict) else {}
    if state and not state.get("Running"):
        return PlanningContainerError(
            "planning_container_identity_mismatch",
            "Pinned planning container is not running",
            {"expected_container_id": expected_id, "status": state.get("Status")},
        )
    actual_image = str(identity.get("Image") or "").strip()
    if actual_image != expected_image:
        return PlanningContainerError(
            "planning_container_image_mismatch",
            "Pinned planning container image mismatch",
            {"expected_image_id": expected_image, "actual_image_id": actual_image or None},
        )
    return None


def _inspect_container(connection, reference: str) -> dict | None:
    from autoeval.resources.deployment_execution import SSHNodeTransport

    node = SSHNodeTransport(connection, scope="planning-check")
    return node.container_identity(reference)


def _inspect_pinned(settings, resource_id, connection) -> PlanningContainerError | None:
    try:
        binding = pinned_planning_binding(settings, resource_id)
    except PlanningContainerError as exc:
        return exc
    try:
        identity = _inspect_container(connection, binding["container_id"])
    except Exception as exc:  # noqa: BLE001 -- SSH/远端错误统一映射为身份不可核实
        return PlanningContainerError(
            "planning_container_identity_mismatch",
            "Pinned planning container could not be verified",
            {
                "resource_id": str(resource_id),
                "expected_container_id": binding["container_id"],
                "error_type": type(exc).__name__,
            },
        )
    problem = planning_container_identity_error(binding, identity)
    if problem is not None:
        problem.details.setdefault("resource_id", str(resource_id))
    return problem


async def check_planning_container_binding(session, settings, resource_id) -> PlanningContainerError | None:
    """预检使用的固定规划容器绑定检查；与 ``transport()`` 使用同一绑定。"""
    from autoeval.resources.models import SSHResourceBinding
    from autoeval.resources.ssh_resources import connection_for

    if not planning_config_path(settings):
        # 未配置固定规划容器映射的环境保持旧行为，由实际 probe/plan 的 transport 决定。
        return None
    try:
        row = await session.get(SSHResourceBinding, resource_id)
    except (TypeError, ValueError):
        row = None
    if row is None:
        return PlanningContainerError(
            "planning_container_missing",
            "Selected SSH resource has no pinned planning container",
            {"resource_id": str(resource_id), "reason": "ssh_binding_missing"},
        )
    try:
        connection = connection_for(row, settings)
        return await asyncio.to_thread(_inspect_pinned, settings, row.id, connection)
    except Exception as exc:  # noqa: BLE001 -- 配置/凭据/SSH 异常统一变成明确阻塞项
        return PlanningContainerError(
            "planning_container_identity_mismatch",
            "Pinned planning container could not be verified",
            {"resource_id": str(resource_id), "error_type": type(exc).__name__},
        )


def _normalize_image_id(image_id: str) -> str:
    value = str(image_id or "").strip()
    if "@" in value:
        value = value.rsplit("@", 1)[1]
    if not _IMAGE_ID_RE.fullmatch(value):
        raise PlanningContainerError(
            "planning_container_image_mismatch",
            "Invalid planning container image identity",
            {"image_id": value or None},
        )
    return value


def _acquire_config_locks(target: Path) -> tuple[int | None, int | None]:
    """对配置写入加跨进程排他锁。

    普通目录下先锁目录内永不参与替换的稳定锁文件 ``.<name>.lock``，覆盖首次创建与
    ``os.replace()`` 导致的目标 inode 变化；目标已存在时再锁目标文件本身，以覆盖单
    文件 bind mount（父目录在各容器独立）场景下的跨容器并发。
    """
    if fcntl is None:
        return None, None
    lock_path = target.parent / f".{target.name}.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(lock_fd)
        raise
    target_fd = None
    if target.exists():
        target_fd = os.open(target, os.O_RDWR)
        try:
            fcntl.flock(target_fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(target_fd)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
            raise
    return lock_fd, target_fd


def _release_config_locks(lock_fd: int | None, target_fd: int | None) -> None:
    if target_fd is not None:
        try:
            if fcntl is not None:
                fcntl.flock(target_fd, fcntl.LOCK_UN)
        finally:
            os.close(target_fd)
    if lock_fd is not None:
        try:
            if fcntl is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _write_locked_fd(fd: int, payload: str) -> None:
    data = payload.encode("utf-8")
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write to planning container config")
        view = view[written:]
    os.ftruncate(fd, len(data))
    os.fsync(fd)


def _write_config_payload(target: Path, payload: str, locked_fd: int | None) -> None:
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        try:
            os.replace(temp_name, target)
            return
        except OSError as exc:
            # 单文件 bind mount 时 /app 与挂载目标不在同一文件系统，os.replace 返回 EXDEV。
            # 此时已在 _mutate_config 中对目标文件本身持有 fcntl.flock 排他锁，锁内原地
            # 截断写入并 fsync；可保证并发写入互斥，但崩溃时的原子性弱于同文件系统 rename。
            if exc.errno != errno.EXDEV:
                raise
        if locked_fd is not None:
            _write_locked_fd(locked_fd, payload)
        else:
            with target.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        try:
            os.unlink(temp_name)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _mutate_config(settings, mutate) -> bool:
    path = planning_config_path(settings)
    if not path:
        raise OSError("planning container config path is not configured")
    target = Path(path)
    with _CONFIG_WRITE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_fd, target_fd = _acquire_config_locks(target)
        try:
            try:
                raw = target.read_text(encoding="utf-8-sig")
                config = json.loads(raw) if raw.strip() else {}
            except FileNotFoundError:
                config = {}
            if not isinstance(config, dict):
                raise TypeError("planning container config must be a JSON object")
            updated = mutate(config)
            if updated is None:
                return False
            payload = json.dumps(updated, ensure_ascii=False, indent=2) + "\n"
            _write_config_payload(target, payload, target_fd)
            return True
        finally:
            _release_config_locks(lock_fd, target_fd)


def _atomic_update_config(
    settings,
    resource_id: uuid.UUID,
    *,
    container_id: str,
    image_id: str,
) -> str:
    """仅更新当前资源条目，不做跨资源清理（避免部署乱序用旧集合删除新绑定）。"""
    path = planning_config_path(settings)
    if not path:
        raise OSError("planning container config path is not configured")

    def mutate(config: dict) -> dict:
        key = str(resource_id)
        current = config.get(key)
        entry = dict(current) if isinstance(current, dict) else {}
        entry["container_id"] = container_id
        entry["image_id"] = image_id
        config[key] = entry
        return config

    _mutate_config(settings, mutate)
    return str(Path(path))


def prune_planning_container_bindings(
    settings, inactive_resource_ids: set[str]
) -> list[str]:
    """显式清理已核实失效的资源条目；仅供资源注销/独立对账流程调用。"""
    targets = sorted(str(item) for item in inactive_resource_ids)
    if not targets:
        return []

    def mutate(config: dict) -> dict | None:
        removed = [key for key in targets if key in config]
        if not removed:
            return None
        for key in removed:
            config.pop(key, None)
        return config

    return targets if _mutate_config(settings, mutate) else []


def ensure_planning_container(
    node,
    settings,
    resource_id: uuid.UUID,
    image_id: str,
    *,
    active_resource_ids: set[str] | None = None,
) -> dict:
    """确保资源拥有确定性命名的固定规划容器，并登记到 planning config。

    已有同名容器且镜像与本次部署 Runtime 一致时复用（未运行时拉起）；镜像不一致
    时先移除旧容器再按新 Runtime 镜像重建，保证固定规划容器与已部署 Runtime 身份
    一致。容器不存在时从已部署 Runtime 镜像创建。配置写入失败会作为结果返回而不是
    丢弃容器身份，由调用方记录明确告警，并由预检阻止后续探测/规划。

    ``active_resource_ids`` 仅为兼容旧调用保留：部署只更新当前资源条目，不再按启动
    时快照清理其他绑定；失效条目由资源注销/对账流程核实后调用
    ``prune_planning_container_bindings()`` 或 ``remove_planning_container_binding()``。
    """
    resource_key = str(resource_id)
    normalized_image = _normalize_image_id(image_id)
    name = planning_container_name(resource_id)
    identity = node.container_identity(name)
    created = False
    recreated = False
    if identity is not None:
        labels = (identity.get("Config") or {}).get("Labels") or {}
        owner = labels.get("autoeval.planning.resource_id") if isinstance(labels, dict) else None
        if owner and str(owner) != resource_key:
            raise PlanningContainerError(
                "planning_container_identity_mismatch",
                "Planning container belongs to another resource",
                {"resource_id": resource_key, "name": name, "owner": str(owner)},
            )
        actual_image = str(identity.get("Image") or "").strip()
        if actual_image != normalized_image:
            node.run(["docker", "rm", "-f", name], timeout=60)
            identity = None
            recreated = True
        else:
            state = identity.get("State") if isinstance(identity.get("State"), dict) else {}
            if state and not state.get("Running"):
                node.run(["docker", "start", name], timeout=60)
                identity = node.container_identity(name)
    if identity is None:
        node.run(
            [
                "docker",
                "run",
                "-d",
                "--pull",
                "never",
                "--restart",
                "unless-stopped",
                "--network",
                "host",
                "--name",
                name,
                "--label",
                f"autoeval.planning.resource_id={resource_key}",
                "--entrypoint",
                "python3",
                normalized_image,
                "-c",
                "import time; time.sleep(10**8)",
            ],
            timeout=300,
        )
        created = True
        identity = node.container_identity(name)
    if not isinstance(identity, dict):
        raise PlanningContainerError(
            "planning_container_identity_mismatch",
            "Planning container is missing after creation",
            {"resource_id": resource_key, "name": name},
        )
    labels = (identity.get("Config") or {}).get("Labels") or {}
    owner = labels.get("autoeval.planning.resource_id") if isinstance(labels, dict) else None
    if owner and str(owner) != resource_key:
        raise PlanningContainerError(
            "planning_container_identity_mismatch",
            "Planning container belongs to another resource",
            {"resource_id": resource_key, "name": name, "owner": str(owner)},
        )
    actual_id = str(identity.get("Id") or "").strip()
    actual_image = str(identity.get("Image") or "").strip()
    if not _CONTAINER_ID_RE.fullmatch(actual_id) or not _IMAGE_ID_RE.fullmatch(actual_image):
        raise PlanningContainerError(
            "planning_container_identity_mismatch",
            "Planning container identity is invalid",
            {"resource_id": resource_key, "name": name, "container_id": actual_id or None,
             "image_id": actual_image or None},
        )
    state = identity.get("State") if isinstance(identity.get("State"), dict) else {}
    if state and not state.get("Running"):
        raise PlanningContainerError(
            "planning_container_identity_mismatch",
            "Planning container is not running",
            {"resource_id": resource_key, "name": name},
        )
    result = {
        "name": name,
        "container_id": actual_id,
        "image_id": actual_image,
        "created": created,
        "recreated": recreated,
        "registered": False,
        "config_path": planning_config_path(settings),
        "registration_error": None,
    }
    try:
        _atomic_update_config(
            settings,
            resource_id,
            container_id=actual_id,
            image_id=actual_image,
        )
        result["registered"] = True
    except Exception as exc:  # noqa: BLE001 -- 保留容器身份，由预检明确阻塞并提示登记失败
        result["registration_error"] = f"{type(exc).__name__}: {exc}"[:400]
    # 创建完成后再次核对 Docker 与登记文件的身份一致。
    if result["registered"]:
        try:
            config = planning_config(settings)
            saved = config.get(resource_key) if isinstance(config, dict) else None
            saved_binding = (
                {
                    "container_id": saved.get("container_id"),
                    "image_id": saved.get("image_id"),
                }
                if isinstance(saved, dict)
                else {"container_id": None, "image_id": None}
            )
            saved_identity = {
                "Id": actual_id,
                "Image": actual_image,
                "State": {"Running": True},
            }
            if planning_container_identity_error(saved_binding, saved_identity) is not None:
                result["registered"] = False
                result["registration_error"] = "config identity verification failed"
        except (OSError, ValueError):
            result["registered"] = False
            result["registration_error"] = "config identity verification failed"
    return result


def remove_planning_container_binding(settings, resource_id: uuid.UUID) -> bool:
    """从 planning config 中移除指定资源条目。"""
    path = planning_config_path(settings)
    if not path or not Path(path).exists():
        return False

    def mutate(config: dict) -> dict | None:
        key = str(resource_id)
        if key not in config:
            return None
        config.pop(key)
        return config

    return _mutate_config(settings, mutate)
