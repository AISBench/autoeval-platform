"""Private, per-job tokenizer delivery. This module also runs standalone on executors."""

import base64
import hashlib
import io
import os
import platform
import re
import sys
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

FILE = ".process-tokenizer.json"
PREFIX = "AE_PROCESS_TOKENIZER_"
LIMIT = 20 * 1024 * 1024
WHEEL = "tokenizers-0.23.3-cp310-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"
WHEEL_SHA256 = "376851d22bcf9d650a5c3090bb83e6cf9e895fbf0595369fa4cd43c1f69b5f87"


def verified_wheel(path):
    file = Path(path)
    if not file.is_file():
        raise ValueError("Executor tokenizer wheel is not a regular file")
    with file.open("rb") as stream:
        data = stream.read(64 * 1024 * 1024 + 1)
    if len(data) > 64 * 1024 * 1024:
        raise ValueError("Executor tokenizer wheel exceeds the transport limit")
    if hashlib.sha256(data).hexdigest() != WHEEL_SHA256:
        raise ValueError("Executor tokenizer wheel differs from uv.lock")
    return data


@contextmanager
def offline_dependency(private, wheel):
    """Keep the pinned wheel private to this job and its child interpreters."""
    if (
        not wheel.is_file()
        or sys.platform != "linux"
        or platform.machine() != "x86_64"
        or sys.implementation.name != "cpython"
        or sys.version_info < (3, 10)
    ):
        yield
        return
    libc, version = platform.libc_ver()
    match = re.match(r"^(\d+)\.(\d+)", version)
    if libc != "glibc" or not match or tuple(map(int, match.groups())) < (2, 17):
        yield
        return
    with tempfile.TemporaryDirectory(dir=private, prefix=".tokenizers-") as directory:
        with zipfile.ZipFile(io.BytesIO(verified_wheel(wheel))) as archive:
            archive.extractall(directory)
        previous = os.environ.get("PYTHONPATH")
        sys.path.insert(0, directory)
        os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, (directory, previous)))
        try:
            yield
        finally:
            sys.path.remove(directory)
            if previous is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = previous


def unpack(spec):
    """Remove the transport payload before hashing or writing the public job specification."""
    ref = spec.get("process_tokenizer")
    if ref is None:
        return None
    encoded = ref.pop("data")
    if (
        set(ref) != {"model", "sha256", "size"}
        or not isinstance(ref["model"], str)
        or not ref["model"]
        or "\x00" in ref["model"]
        or not re.fullmatch("[0-9a-f]{64}", ref["sha256"])
        or type(ref["size"]) is not int
        or not 0 < ref["size"] <= LIMIT
        or len(encoded) != 4 * ((ref["size"] + 2) // 3)
    ):
        raise ValueError("Invalid job tokenizer")
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) != ref["size"] or hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError("Job tokenizer verification failed")
    return raw


def stage(private, raw):
    if raw is None:
        return
    path = private / FILE
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
    except OSError:
        path.unlink(missing_ok=True)
        raise


@contextmanager
def activate(private, spec):
    """Only called in the dedicated job child. The adaptor inherits the same pinned binding."""
    if "process_tokenizer" not in spec:
        yield
        return
    path = private / FILE
    keys = [PREFIX + suffix for suffix in ("MODEL", "VERSION", "JSON")]
    previous = {key: os.environ.pop(key, None) for key in keys}
    try:
        ref = spec["process_tokenizer"]
        if ref:
            if __package__:
                from .automation_events import configured_tokenizer
            else:
                from automation_events import configured_tokenizer
            if path.is_symlink() or path.stat().st_size != ref["size"]:
                raise ValueError("Invalid staged tokenizer")
            os.environ.update(
                zip(
                    keys,
                    (ref["model"], "sha256-" + ref["sha256"], str(path.absolute())),
                    strict=True,
                )
            )
            with offline_dependency(private, Path(__file__).with_name(WHEEL)):
                if configured_tokenizer() is None:
                    # Never let a different global binding supply counts for a managed job.
                    for key in keys:
                        os.environ.pop(key, None)
                    print(
                        "Frozen tokenizer unavailable in executor, retaining native observations",
                        flush=True,
                    )
                yield
        else:
            yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if spec.get("process_tokenizer"):
            path.unlink(missing_ok=True)
