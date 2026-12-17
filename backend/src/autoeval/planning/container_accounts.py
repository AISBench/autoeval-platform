"""Prepare read-only account files for numeric Docker users on the SSH node."""

import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


def account_file(original, database, uid, gid):
    """Preserve image entries, including an existing name for the requested ID."""
    number = str(uid if database == "passwd" else gid).encode("ascii")
    rows = [line.split(b":") for line in original.splitlines()]
    if any(len(row) > 2 and row[2] == number for row in rows):
        return original
    names = {row[0] for row in rows}
    name = b"autoeval-" + number
    while name in names:
        name += b"-"
    fields = [name, b"x", number]
    if database == "passwd":
        fields.extend([str(gid).encode("ascii"), b"AutoEval", b"/tmp", b"/bin/false"])
    else:
        fields.append(b"")
    prefix = b"\n" if original and not original.endswith(b"\n") else b""
    return original + prefix + b":".join(fields) + b"\n"


def prepare(root, image, identity):
    import fcntl

    uid, gid = os.getuid(), os.getgid()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image) or identity != f"{uid}:{gid}":
        raise ValueError("Unexpected image or SSH identity")
    cache = root / f".aisbench-accounts-{uid}"
    cache.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Unsafe account cache")
        fcntl.flock(fd, fcntl.LOCK_EX)
        target = cache / f"v1-{image[7:]}-{gid}"
        if not target.exists():
            # No host mounts, image entrypoint or network access during extraction.
            script = (
                "from pathlib import Path; import sys; "
                "files = [Path('/etc/passwd'), Path('/etc/group')]; "
                "sys.stdout.buffer.write(b'\\0'.join("
                "p.read_bytes() if p.exists() else b'' for p in files))"
            )
            data = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--read-only",
                    "--user",
                    identity,
                    "--entrypoint",
                    "python3",
                    image,
                    "-I",
                    "-S",
                    "-c",
                    script,
                ],
                check=True,
                capture_output=True,
                timeout=30,
            ).stdout
            passwd, group = data.split(b"\0")
            with tempfile.TemporaryDirectory(dir=cache) as staging:
                files = Path(staging) / "accounts"
                files.mkdir(mode=0o700)
                for db, original in (("passwd", passwd), ("group", group)):
                    path = files / db
                    path.write_bytes(account_file(original, db, uid, gid))
                    path.chmod(0o444)
                files.rename(target)
        return target
    finally:
        os.close(fd)


if __name__ == "__main__":
    print(prepare(Path(sys.argv[1]), sys.argv[2], sys.argv[3]))
