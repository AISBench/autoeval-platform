"""服务器资源模型。

资源来源分三层：

1. `servers`：目标服务器的 CPU / 内存 / 磁盘 / 可用 Docker 网段快照；
2. `tool_resource_defaults`：按 (tool, subcommand) 的默认资源画像；
3. `dataset_resources`：按数据集的资源画像（优先于工具默认）。

`mode=infinite` 时行为与旧版完全一致。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

from .capabilities import supported_capabilities
from .config import ResourceSpec
from .errors import ConfigError
from .library.db import Library, ResourceProfile, ServerSnapshot

INFINITE = 1_000_000.0
INFINITE_INT = 1_000_000

TOOL_DEFAULTS: dict[tuple[str, str], ResourceProfile] = {
    (capability.tool, capability.subcommand): ResourceProfile(
        cpu_base=capability.resources.cpu_base,
        mem_mb_base=capability.resources.mem_mb_base,
        cpu_per_case=capability.resources.cpu_per_case,
        mem_mb_per_case=capability.resources.mem_mb_per_case,
        disk_gb_per_case=capability.resources.disk_gb_per_case,
        networks_per_case=capability.resources.networks_per_case,
        source=capability.resources.source,
    )
    for capability in supported_capabilities()
}


@dataclass(frozen=True)
class ResourceCapacity:
    cpu_cores: float = INFINITE
    mem_mb: float = INFINITE
    disk_gb: float = INFINITE
    networks: int = INFINITE_INT
    max_parallel_tasks: int = INFINITE_INT
    max_case_concurrency: int = INFINITE_INT
    headroom: float = 0.0
    name: str = "infinite"
    captured_at: str | None = None
    source: str | None = None
    network_pool: str | None = None


@dataclass(frozen=True)
class CaseResources:
    cpu: float = 0.0
    mem_mb: float = 0.0
    disk_gb: float = 0.0
    network: int = 0
    cpu_base: float = 0.0
    mem_mb_base: float = 0.0
    source: str = "default"


class TaskRef(Protocol):
    task_id: str
    dataset_key: str
    task_type: str


class ResourceProvider(Protocol):
    def capacity(self) -> ResourceCapacity: ...

    def case_resources(self, task_id: str) -> CaseResources: ...


def capacity_for(provider: ResourceProvider, task_id: str) -> ResourceCapacity:
    getter = getattr(provider, "capacity_for", None)
    return getter(task_id) if callable(getter) else provider.capacity()


class InfiniteResourceProvider:
    def capacity(self) -> ResourceCapacity:
        return ResourceCapacity()

    def capacity_for(self, task_id: str) -> ResourceCapacity:
        return self.capacity()

    def case_resources(self, task_id: str) -> CaseResources:
        return CaseResources()


class ServerResourceProvider:
    def __init__(
        self,
        capacity: ResourceCapacity,
        profiles: Mapping[str, CaseResources],
        capacities: Mapping[str, ResourceCapacity] | None = None,
    ) -> None:
        self._capacity = capacity
        self._profiles = dict(profiles)
        self._capacities = dict(capacities or {})

    def capacity(self) -> ResourceCapacity:
        return self._capacity

    def capacity_for(self, task_id: str) -> ResourceCapacity:
        return self._capacities.get(task_id, self._capacity)

    def case_resources(self, task_id: str) -> CaseResources:
        return self._profiles.get(task_id, CaseResources())


def capacity_from_resource_dict(
    data: Mapping,
    *,
    headroom: float = 0.2,
    name: str = "selected",
) -> ResourceCapacity:
    """把预检资源快照字段转换为与 ServerSnapshot 相同口径的可用容量。"""
    factor = 1.0 - headroom
    disk = data.get("disk_gb")
    networks = data.get("network_available")
    return ResourceCapacity(
        cpu_cores=float(data.get("cpu_cores") or 0) * factor,
        mem_mb=float(data.get("mem_mb") or 0) * factor,
        disk_gb=float(disk) * factor if disk is not None else INFINITE,
        networks=int(networks) if networks is not None else INFINITE_INT,
        headroom=headroom,
        name=str(name),
        captured_at=data.get("captured_at"),
        source=data.get("source", "autoeval-preflight"),
    )


def build_provider(
    spec: ResourceSpec,
    library: Library,
    tasks: Iterable[TaskRef],
    *,
    task_capacities: Mapping[str, ResourceCapacity] | None = None,
) -> ResourceProvider:
    if spec.mode == "infinite":
        return InfiniteResourceProvider()
    if spec.mode != "server":
        raise ConfigError(f"暂不支持 resources.mode={spec.mode}")

    name = spec.server or ""
    snapshot = library.get_server(name)
    if snapshot is None:
        raise ConfigError(
            f"未找到服务器资源快照: {name}；请先执行 "
            f"`autoeval-planner resource probe --name {name} ...` 或 `resource set`"
        )

    capacity = _capacity_from_snapshot(snapshot, spec.headroom)
    profiles: dict[str, CaseResources] = {}
    for task in tasks:
        tool, subcommand = _split_task_type(task.task_type)
        default = library.get_tool_resources(tool, subcommand)
        if default is None:
            default = TOOL_DEFAULTS.get((tool, subcommand)) or ResourceProfile(
                cpu_base=0.0,
                mem_mb_base=0,
                cpu_per_case=0.0,
                mem_mb_per_case=0,
                networks_per_case=0,
                disk_gb_per_case=0.0,
                source="default",
            )
            library.upsert_tool_resources(tool, subcommand, default)

        profile = library.get_dataset_resources(task.dataset_key, task.task_type)
        if profile is None:
            profile = ResourceProfile(
                cpu_base=default.cpu_base,
                mem_mb_base=default.mem_mb_base,
                cpu_per_case=default.cpu_per_case,
                mem_mb_per_case=default.mem_mb_per_case,
                networks_per_case=default.networks_per_case,
                disk_gb_per_case=default.disk_gb_per_case,
                source="default",
            )
            library.upsert_dataset_resources(task.dataset_key, task.task_type, profile)

        profiles[task.task_id] = CaseResources(
            cpu=profile.cpu_per_case,
            mem_mb=profile.mem_mb_per_case,
            disk_gb=profile.disk_gb_per_case,
            network=profile.networks_per_case,
            cpu_base=profile.cpu_base,
            mem_mb_base=profile.mem_mb_base,
            source=profile.source,
        )
    return ServerResourceProvider(capacity, profiles, task_capacities)


def _capacity_from_snapshot(snapshot: ServerSnapshot, headroom: float) -> ResourceCapacity:
    factor = 1.0 - headroom
    return ResourceCapacity(
        cpu_cores=snapshot.cpu_cores * factor,
        mem_mb=snapshot.mem_mb * factor,
        disk_gb=(snapshot.disk_gb * factor if snapshot.disk_gb is not None else INFINITE),
        networks=(
            snapshot.network_available if snapshot.network_available is not None else INFINITE_INT
        ),
        headroom=headroom,
        name=snapshot.name,
        captured_at=snapshot.captured_at,
        source=snapshot.source,
        network_pool=snapshot.network_pool,
    )


def _split_task_type(task_type: str) -> tuple[str, str]:
    if "/" in task_type:
        tool, subcommand = task_type.split("/", 1)
        return tool, subcommand
    return task_type, ""


def resource_caps(
    tasks: Iterable[TaskRef],
    provider: ResourceProvider,
    *,
    max_case_concurrency: int = INFINITE_INT,
) -> dict[str, int]:
    """每个任务受资源限制的 case 并发上限；多节点按各自节点容量分别计算。"""
    task_list = list(tasks)
    groups: dict[ResourceCapacity, list[TaskRef]] = {}
    for task in task_list:
        capacity = capacity_for(provider, task.task_id)
        groups.setdefault(capacity, []).append(task)

    caps: dict[str, int] = {}
    for capacity, group in groups.items():
        # 同节点任务的基础资源会同时占用，先从该节点容量里扣除，避免 case 并发贴边。
        base_cpu = sum(provider.case_resources(task.task_id).cpu_base for task in group)
        base_mem = sum(provider.case_resources(task.task_id).mem_mb_base for task in group)
        cpu_budget = max(0.0, capacity.cpu_cores - base_cpu)
        mem_budget = max(0.0, capacity.mem_mb - base_mem)
        for task in group:
            case = provider.case_resources(task.task_id)
            limits: list[int] = [max_case_concurrency]
            if case.cpu > 0:
                limits.append(int(cpu_budget // case.cpu))
            if case.mem_mb > 0:
                limits.append(int(mem_budget // case.mem_mb))
            if case.disk_gb > 0:
                limits.append(int(capacity.disk_gb // case.disk_gb))
            if case.network > 0:
                limits.append(int(capacity.networks // case.network))
            caps[task.task_id] = max(1, min(limits))
    return caps


def dataset_cap(
    tasks: Iterable[TaskRef],
    provider: ResourceProvider,
) -> int:
    """数据集级并发上限（基础资源 × 各任务所属节点容量）。"""
    limit = provider.capacity().max_parallel_tasks
    for task in tasks:
        capacity = capacity_for(provider, task.task_id)
        limit = min(limit, capacity.max_parallel_tasks)
        case = provider.case_resources(task.task_id)
        if case.cpu_base > 0:
            limit = min(limit, int(capacity.cpu_cores // case.cpu_base))
        if case.mem_mb_base > 0:
            limit = min(limit, int(capacity.mem_mb // case.mem_mb_base))
    return max(1, limit)
