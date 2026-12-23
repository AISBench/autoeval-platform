"""Private, per-job tokenizer delivery. This module also runs standalone on executors."""

import base64
import hashlib
import os
import re
from contextlib import contextmanager

FILE = ".process-tokenizer.json"
PREFIX = "AE_PROCESS_TOKENIZER_"
LIMIT = 20 * 1024 * 1024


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
            if configured_tokenizer() is None:
                # Never let a different global binding supply counts for a managed job.
                for key in keys:
                    os.environ.pop(key, None)
                print(
                    "Frozen tokenizer unavailable in executor, retaining native observations",
                    flush=True,
                )
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if spec.get("process_tokenizer"):
            path.unlink(missing_ok=True)
