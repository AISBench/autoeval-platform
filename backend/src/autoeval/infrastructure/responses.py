"""Shared response envelope models mirroring the current JSON contracts.

Field sets, nullability and pagination shapes must stay byte-compatible with
the hand-written dictionaries the routes used to return; dynamic payloads
(artifact/evidence bodies) intentionally stay ``dict`` so nothing is filtered.
"""

from fastapi import Request
from pydantic import BaseModel, Field


def envelope(data, request: Request):
    """Route-level response envelope shared by planning and evaluation tasks."""
    return {"data": data, "request_id": request.state.request_id}


class Accepted(BaseModel):
    accepted: bool


class SubmittedRun(BaseModel):
    run_id: str
    state: str


class TaskStatistics(BaseModel):
    total: int
    active: int
    completed: int
    failed_cancelled: int


class Envelope[T](BaseModel):
    data: T
    request_id: str


class PageEnvelope[T](BaseModel):
    data: list[T]
    next_offset: int | None
    request_id: str


class TotalPageEnvelope[T](BaseModel):
    data: list[T]
    next_offset: int | None
    total: int
    request_id: str


class ListFilters(BaseModel):
    """列表筛选可选项：创建人登录名与数据集名称。"""

    creators: list[str] = Field(default_factory=list)
    datasets: list[str] = Field(default_factory=list)


class TaskListEnvelope[T](BaseModel):
    data: list[T]
    statistics: TaskStatistics
    filters: ListFilters
    next_offset: int | None
    request_id: str


class LeaderboardEnvelope[T](BaseModel):
    data: list[T]
    excluded_unverified_reports: int
    request_id: str


class ObjectPageEnvelope[T](Envelope[T]):
    next_offset: int | None
