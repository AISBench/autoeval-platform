"""Verify release inputs before unpacking any source or installing the build wheel."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys


def verify(path, expected):
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise ValueError(f"SHA-256 mismatch for {path.name}: {actual}")


def install():
    lock = json.loads(Path("/locks/aisbench-harbor-eb8e0522.json").read_text())
    packages = lock["sources"]
    for name, package in packages.items():
        verify(Path("/sources", name + ".pack"), package["sha256"])
    wheels = []
    for wheel in lock["runner_wheels"]:
        path = Path("/build-wheels", wheel["filename"])
        verify(path, wheel["sha256"])
        wheels.append(path)
    for name, package in packages.items():
        root = Path(package["root"])
        revision = package["revision"]
        subprocess.run(["git", "init", "-q", root], check=True)
        git = ["git", "-C", str(root)]
        with Path("/sources", name + ".pack").open("rb") as stream:
            subprocess.run([*git, "index-pack", "--stdin"], stdin=stream, check=True)
        if name != "adaptor":
            (root / ".git/shallow").write_text(revision + "\n")
        subprocess.run([*git, "checkout", "-q", "-B", "release", revision], check=True)
        subprocess.run(["git", "config", "--system", "--add", "safe.directory", root], check=True)
    pip = [sys.executable, "-m", "pip", "install", "--no-index", "--no-deps", "--no-build-isolation"]
    subprocess.run([*pip, *wheels], check=True)
    for name in ("harbor", "aisbench"):
        subprocess.run([*pip, "-e", packages[name]["root"]], check=True)
    adaptor = packages["adaptor"]
    subprocess.run([*pip, "--force-reinstall", f"git+file://{adaptor['root']}@{adaptor['revision']}"], check=True)


if __name__ == "__main__":
    install()
