"""Prepare a clean offline context from the locked Git history and verified wheels."""

import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK = HERE.parents[3] / "backend/tool-locks/process-adaptor.json"


def prepare(checkout, wheels, target):
    revision = json.loads(LOCK.read_bytes())["revision"]
    files = {}
    for line in (HERE / "requirements.txt").read_text().splitlines():
        package, digest = line.split(" --hash=sha256:")
        name, version = package.split("==")
        (wheel,) = wheels.glob(f"{name}-{version}-*.whl")
        if hashlib.sha256(wheel.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Unexpected digest for {name}")
        files[wheel.name] = wheel
    git = ["git", "--no-replace-objects", "-C", str(checkout)]
    pack = subprocess.check_output(
        [*git, "pack-objects", "--stdout", "--revs"], input=revision.encode() + b"\n"
    )
    target.mkdir(parents=True, exist_ok=False)
    (target / "revision").write_text(revision, encoding="ascii")
    (target / "source.pack").write_bytes(pack)
    for name in ("Dockerfile", "requirements.txt", "policy.json", "check.py"):
        shutil.copyfile(HERE / name, target / name)
    for name, wheel in files.items():
        shutil.copyfile(wheel, target / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("checkout", "wheels", "target"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    prepare(args.checkout, args.wheels, args.target)
