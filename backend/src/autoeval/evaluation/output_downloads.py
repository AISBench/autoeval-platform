"""Verified, job-scoped file snapshots for attachment downloads."""

import asyncio
import base64
import codecs
import hashlib
import mmap
import re
from contextlib import closing
from tempfile import TemporaryFile
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from autoeval.catalog.datasets import storage
from autoeval.evaluation.download_redaction import write_redacted
from autoeval_runtime.debug_files import ANSI, redact_json

BLOCK = 256 * 1024
# A backslash can introduce an escaped JSON field name.
FIELD_HINT = re.compile(
    rb"key|token|pass|secret|credential|authorization|bearer|basic|\\|[\x80-\xff]", re.IGNORECASE
)
CONTROL = re.compile(rb"[\x00-\x06\x08\x0b\x0c\x0e-\x1a\x1c-\x1f]")
ESCAPE = re.compile(rb"[\x1b\x07]")
TERMINAL_CODE = re.compile(ANSI.pattern.encode())


def strip_terminal_codes(data, output):
    cursor = 0
    for code in TERMINAL_CODE.finditer(data):
        while cursor < code.start():
            end = min(cursor + BLOCK, code.start())
            output.write(data[cursor:end])
            cursor = end
        cursor = code.end()
    while cursor < len(data):
        output.write(data[cursor : cursor + BLOCK])
        cursor += BLOCK


def sanitized_file(source, binary_allowed, secrets=()):
    """Take ownership of the temporary file. Scan the whole snapshot before serving bytes."""
    try:
        size = source.seek(0, 2)
        source.seek(0)
        binary = False
        escapes = False
        decoder = codecs.getincrementaldecoder("utf8")()
        for chunk in iter(lambda: source.read(BLOCK), b""):
            escapes = escapes or ESCAPE.search(chunk) is not None
            if CONTROL.search(chunk):
                binary = True
                break
            try:
                decoder.decode(chunk)
            except UnicodeError:
                binary = True
                break
        if not binary:
            try:
                decoder.decode(b"", final=True)
            except UnicodeError:
                binary = True
        if size:
            with mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
                if data.find(b"PRIVATE KEY-----") >= 0:
                    source.close()
                    return {"state": "protected", "size": size}
                if escapes and not binary:
                    pos = 0
                    while marker := ESCAPE.search(data, pos):
                        code = TERMINAL_CODE.match(data, marker.start())
                        if code is None:
                            binary = True
                            break
                        pos = code.end()
                if binary and not binary_allowed:
                    source.close()
                    return {"state": "binary", "size": size}
                literals = [s.encode() for s in secrets if s and data.find(s.encode()) >= 0]
                clean = None
                if escapes and not binary:
                    clean = TemporaryFile()  # noqa: SIM115 - ownership transfers to sanitized_file
                    try:
                        strip_terminal_codes(data, clean)
                        source.close()
                        return sanitized_file(clean, binary_allowed, secrets)
                    except BaseException:
                        clean.close()
                        raise
                if literals or FIELD_HINT.search(data):
                    clean = TemporaryFile()  # noqa: SIM115 - ownership moves to the response
                    try:
                        write_redacted(data, clean, literals)
                    except BaseException:
                        clean.close()
                        raise
            if clean is not None:
                source.close()
                source = clean
                size = source.tell()
        source.seek(0)
        return {"state": "file", "stream": source, "size": size, "binary": binary}
    except BaseException:
        source.close()
        raise


def structured_file(source, name, secrets):
    with source:
        source.seek(0)
        raw = source.read(64 * 1024 * 1024 + 1)
        try:
            safe = redact_json(raw, name, secrets)
        except (ValueError, RecursionError, OverflowError):
            return {"state": "protected", "preview_error": "invalid_or_oversize_json"}
        stream = TemporaryFile()  # noqa: SIM115 - ownership transfers to archive writer
        stream.write(safe)
        stream.seek(0)
        return {
            "state": "file",
            "stream": stream,
            "size": len(safe),
            "binary": False,
            "original_sha256": hashlib.sha256(raw).hexdigest(),
            "redaction_rule": "json-v1",
        }


async def collect_file(read, binary_allowed, secrets=(), *, name=""):
    target = TemporaryFile()  # noqa: SIM115 - returned to the response or archive writer
    version = {}
    offset = 0
    try:
        while True:
            part = await read({"view": "download-part", "offset": offset, **version})
            if part["state"] != "part":
                target.close()
                return part
            end, size = part["end"], part["size"]
            if (version and part["version"] != version["version"]) or not (
                offset <= end <= size and (end > offset or end == size)
            ):
                raise ValueError("Inconsistent output snapshot")
            target.write(base64.b64decode(part["data"], validate=True))
            if end == size:
                break
            offset = end
            version = {"version": part["version"]}
        if name.lower().endswith((".json", ".jsonl")):
            return await asyncio.to_thread(structured_file, target, name, secrets)
        return await asyncio.to_thread(sanitized_file, target, binary_allowed, secrets)
    except BaseException:
        target.close()
        raise


def save_file(settings, run_id, job_id, file):
    with file["stream"] as stream, closing(storage(settings)) as client:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        key = f"job-outputs/{run_id}/{job_id}/files/{sha}"
        client.upload_fileobj(stream, settings.s3_bucket, key)
    verified_file(settings, key, sha, file["size"]).close()
    return {
        **{k: file[k] for k in ("original_sha256", "redaction_rule") if k in file},
        "file_sha256": sha,
        "file_size": file["size"],
        "file_binary": file["binary"],
    }


def verified_file(settings, key, sha, size):
    target = TemporaryFile()  # noqa: SIM115 - caller owns the verified snapshot
    try:
        with closing(storage(settings)) as client:
            client.download_fileobj(settings.s3_bucket, key, target)
        if target.seek(0, 2) != size:
            raise ValueError("Output size mismatch")
        target.seek(0)
        if hashlib.file_digest(target, "sha256").hexdigest() != sha:
            raise ValueError("Output checksum mismatch")
        target.seek(0)
        return target
    except BaseException:
        target.close()
        raise


def inline_file(raw, binary_allowed):
    stream = TemporaryFile()  # noqa: SIM115 - ownership transfers to sanitized_file
    try:
        stream.write(raw)
        return sanitized_file(stream, binary_allowed)
    except BaseException:
        stream.close()
        raise


def stored_file(settings, run_id, job_id, entry):
    sha = entry["file_sha256"]
    if not re.fullmatch("[0-9a-f]{64}", sha):
        raise ValueError("Invalid output digest")
    binary, size = entry["file_binary"], entry["file_size"]
    if binary and settings.environment not in {"development", "test"}:
        return {"state": "binary", "size": size}
    key = f"job-outputs/{run_id}/{job_id}/files/{sha}"
    stream = verified_file(settings, key, sha, size)
    return {"state": "file", "stream": stream, "size": size}


def attachment(file, path):
    state = file["state"]
    if state != "file":
        code = {
            "protected": 403,
            "forbidden": 403,
            "binary": 403,
            "changed": 409,
            "unavailable": 503,
            "unverified": 503,
            "wrong_storage": 503,
        }.get(state, 404)
        raise HTTPException(code, "完整文件不可用，请刷新后重试")
    stream = file["stream"]

    def chunks():
        try:
            yield from iter(lambda: stream.read(BLOCK), b"")
        finally:
            stream.close()

    return StreamingResponse(
        chunks(),
        media_type="application/octet-stream",
        headers={
            "Content-Length": str(file["size"]),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "attachment; filename*=UTF-8''"
            + quote(path.rsplit("/", 1)[-1], safe=""),
        },
        background=BackgroundTask(stream.close),
    )
