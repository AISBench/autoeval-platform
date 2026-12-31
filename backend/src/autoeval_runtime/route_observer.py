"""Observe the pinned AISBench chat path without touching payloads or scheduling."""

import hashlib
import inspect
import json
import math
import os
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import wraps
from itertools import count
from pathlib import Path
from urllib.parse import urljoin, urlsplit

_context = ContextVar("route_sample", default=None)
_warming = ContextVar("route_warmup", default=False)


def target_id(url, *, base=False):
    """Only the executor compares endpoints. Never export the URL or its digest."""
    if not isinstance(url, str) or not url:
        return None
    if base:
        url = urljoin(url.rstrip("/").removesuffix("/v1") + "/", "v1/chat/completions")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    identity = [
        parts.scheme,
        parts.hostname,
        parts.port or (443 if parts.scheme == "https" else 80),
        parts.path,
        parts.query,
    ]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?", value):
        return None
    if len(value) > 128 or re.search(
        r"(?i)sk-|bearer|password|secret|api[_-]?key|\d+\.\d+\.\d+\.\d+", value
    ):
        return None
    return value


def numeric(value):
    if type(value) not in (int, float, str):
        return None
    try:
        number = float(value)
        if math.isfinite(number) and abs(number) < 1e12:
            return int(number) if number.is_integer() else number
    except (ValueError, OverflowError):
        pass
    return None


def parameters(body):
    return {
        "model": label(body.get("model")),
        **{k: numeric(body.get(k)) for k in ("max_tokens", "temperature", "top_p")},
    }


def failed(folder):
    try:
        (Path(folder) / "failed").touch(mode=0o600)
    except OSError:
        pass


def install(inferencer, folder, contract, target):
    from ais_bench.benchmark.models import BaseAPIModel
    from ais_bench.benchmark.tasks.base import BaseTask

    patch(BaseTask, inferencer, BaseAPIModel, Path(folder), contract, target)


def patch(task_base, inferencer, model, folder, contract, target):
    """sitecustomize runs before __main__ defines OpenICLApiInferTask."""
    initialize = task_base.__init__
    request = inferencer.do_request
    warmup = inferencer.warmup
    methods = {name: getattr(model, name) for name in ("text_infer", "stream_infer")}
    # Validate every hook before installing any of them. Unknown APIs keep
    # their own inference path and sitecustomize marks the job as unobserved.
    if not all(inspect.iscoroutinefunction(fn) for fn in (request, warmup, *methods.values())):
        raise TypeError("Unsupported async inference hooks")
    for fn in methods.values():
        if list(inspect.signature(fn).parameters) != ["self", "request_body", "output"]:
            raise TypeError("Unsupported chat transport")
    if list(inspect.signature(request).parameters)[:2] != ["self", "data"]:
        raise TypeError("Unsupported inference request")
    indices = {v: i for i, v in enumerate(contract["case_ids"])}
    folder.mkdir(mode=0o700, exist_ok=True)
    last = {}
    serial = count()

    def emit(row):
        try:
            # One file per process. One synchronous write per event on its event loop.
            pid = os.getpid()
            values = row.get("values")
            if values and last.get(pid) == values:
                del row["values"]
            with (folder / f"{pid}.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(dict(row, at=datetime.now(UTC).isoformat())) + "\n")
            if values:
                last[pid] = values
        except Exception:  # noqa: BLE001 - telemetry must not change execution
            failed(folder)

    @wraps(initialize)
    def init(self, *args, **kwargs):
        result = initialize(self, *args, **kwargs)
        try:
            cls = type(self)
            if cls.__name__ == "OpenICLApiInferTask" and not getattr(cls, "_route_hook", False):
                allocate = cls._deliver_concurrency_for_workers

                @wraps(allocate)
                def allocation(task, *args, **kwargs):
                    workers = allocate(task, *args, **kwargs)
                    try:
                        emit(
                            {
                                "workers": [numeric(n) for n in workers],
                                "concurrency": numeric(task.concurrency),
                                "dataset": label(task.dataset_cfgs[0].get("abbr")),
                            }
                        )
                    except Exception:  # noqa: BLE001 - telemetry must not change execution
                        failed(folder)
                    return workers

                cls._deliver_concurrency_for_workers = allocation
                cls._route_hook = True
        except Exception:  # noqa: BLE001 - telemetry must not change execution
            failed(folder)
        return result

    @wraps(warmup)
    async def warm(self, *args, **kwargs):
        token = _warming.set(True)
        try:
            return await warmup(self, *args, **kwargs)
        finally:
            _warming.reset(token)

    @wraps(request)
    async def formal(self, data, *args, **kwargs):
        value = None
        if not _warming.get():
            try:
                index = str(data.get("index"))
                case = contract.get("slice_index_to_tool_id", {}).get(index, index)
                value = (indices[case], label(data.get("data_abbr")))
            except Exception:  # noqa: BLE001 - telemetry must not change execution
                failed(folder)
        token = _context.set(value)
        try:
            return await request(self, data, *args, **kwargs)
        finally:
            _context.reset(token)

    def observe(send):
        @wraps(send)
        async def wrapped(self, request_body, output):
            sample = _context.get()
            values = None
            if sample:
                try:
                    # Both transport methods receive the final get_request_body result.
                    destination = target_id(self.url)
                    values = dict(
                        parameters(request_body),
                        dataset=sample[1],
                        service=destination == target if destination and target else None,
                    )
                except Exception:  # noqa: BLE001 - telemetry must not change execution
                    failed(folder)
            if values is None:
                return await send(self, request_body, output)
            sequence = next(serial)
            emit({"index": sample[0], "values": values, "sequence": sequence})
            succeeded = False
            try:
                result = await send(self, request_body, output)
                # AISBench can return normally after a non-200 response.
                try:
                    succeeded = getattr(output, "success", None) is True
                except Exception:  # noqa: BLE001 - telemetry must not change execution
                    failed(folder)
                return result
            finally:
                emit({"completion": sequence, "returned": succeeded})

        return wrapped

    task_base.__init__ = init
    inferencer.warmup = warm
    inferencer.do_request = formal
    for name, method in methods.items():
        setattr(model, name, observe(method))
    (folder / "installed").touch(mode=0o600)


def snapshot(folder, total, final=False):
    """Compact per-process deltas into bounded groups, retaining unique sample positions."""
    folder = Path(folder)
    bad = (folder / "failed").exists() or (final and not (folder / "installed").exists())
    groups = {}
    allocation = None
    for file in folder.glob("*.jsonl"):
        if file.is_symlink() or file.stat().st_size > 8 * 1024 * 1024:
            bad = True
            continue
        current = None
        pending = {}
        with file.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.endswith("\n"):
                    bad |= final
                    break
                row = json.loads(line)
                if "completion" in row:
                    group = pending.pop(row["completion"], None)
                    if group is not None:
                        group["sending"] -= 1
                        group["errors"] += row.get("returned") is not True
                    continue
                if "workers" in row:
                    workers = row["workers"]
                    if (
                        not workers
                        or len(workers) > 256
                        or not all(type(n) is int and 0 < n <= 256 for n in workers)
                        or sum(workers) != row["concurrency"]
                    ):
                        bad = True
                        continue
                    data = {
                        "workers": workers,
                        "concurrency": sum(workers),
                        "dataset": label(row.get("dataset")),
                    }
                    if allocation and allocation != data:
                        bad = True
                    allocation = data
                    continue
                index = row["index"]
                if type(index) is not int or not 0 <= index < total:
                    bad = True
                    continue
                if "values" in row:
                    body = row["values"]
                    match = body.get("service")
                    current = dict(
                        parameters(body),
                        dataset=label(body.get("dataset")),
                        service=match if type(match) is bool else None,
                    )
                if current is None:
                    bad = True
                    continue
                key = tuple(current.values())
                if key not in groups and len(groups) >= 128:
                    bad = True
                    continue
                stamp = datetime.fromisoformat(row["at"]).isoformat()
                group = groups.setdefault(
                    key,
                    {
                        "values": current,
                        "first": stamp,
                        "indices": set(),
                        "requests": 0,
                        "errors": 0,
                        "sending": 0,
                        "first_index": index,
                    },
                )
                if stamp < group["first"]:
                    group.update(first=stamp, first_index=index)
                group["indices"].add(index)
                group["requests"] += 1
                group["sending"] += 1
                pending[row["sequence"]] = group

    ordered = sorted(groups.values(), key=lambda g: g["first"])
    for group in ordered:
        group["indices"] = sorted(group["indices"])
    return {"failed": bad, "allocation": allocation, "groups": ordered, "final": final}


def publish(folder, total, final, log, seen):
    """No observation or logging error may control the benchmark's exit code."""
    try:
        data = snapshot(folder, total, final)
        for group in data["groups"]:
            values = group["values"]
            identity = tuple(values.values())
            if identity not in seen:
                record = dict(at=group["first"], **values, allocation=data["allocation"])
                log.write(("\n[AISBench route] " + json.dumps(record) + "\n").encode())
                log.flush()
                seen.add(identity)
        if data["failed"] and "failed" not in seen:
            log.write(b"\n[AISBench route] observation unavailable\n")
            log.flush()
            seen.add("failed")
        return data
    except Exception:  # noqa: BLE001 - telemetry must not change execution
        return {"failed": True, "final": final, "groups": [], "allocation": None}
