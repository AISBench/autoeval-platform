"""Fetch only the immutable inputs named by the DeepSWE release locks."""
import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request

from source_lock import source_lock

NATIVE = Path(__file__).resolve().parent


def matches(path, digest):
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def fetch_wheel(entry):
    filename, digest, directory = entry
    path = directory / filename
    if matches(path, digest):
        return
    name, version = filename.split("-")[:2]
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as response:
        files = json.load(response)["urls"]
    url, = (item["url"] for item in files
            if item["filename"] == filename and item["digests"]["sha256"] == digest)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        download = Path(tmp.name)
    try:
        with urllib.request.urlopen(url, timeout=120) as response, download.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        if not matches(download, digest):
            raise ValueError(f"Downloaded content mismatch for {filename}")
        download.replace(path)
    finally:
        download.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("--process-metrics", action="store_true", help="use the pinned candidate in separate directories")
    args = parser.parse_args()
    lock = source_lock(args.process_metrics)
    if args.process_metrics:
        args.inputs = args.inputs / "process-metrics"
    sources = args.inputs / "sources"
    sources.mkdir(parents=True, exist_ok=True)
    for name, package in lock["sources"].items():
        output = sources / (name + ".pack")
        if matches(output, package["sha256"]):
            continue
        with tempfile.TemporaryDirectory() as repo:
            subprocess.run(["git", "init", "-q", repo], check=True)
            depth = [] if name == "adaptor" else ["--depth=1"]
            subprocess.run(["git", "-C", repo, "fetch", *depth, package["repository"],
                            package["revision"]], check=True)
            subprocess.run([sys.executable, NATIVE.parents[1] / "harbor/prepare_source.py",
                            repo, package["revision"], output, *(["--history"] if name == "adaptor" else [])], check=True)
        if not matches(output, package["sha256"]):
            raise ValueError(f"Source archive differs from lock: {name}")
    agent_dir = args.inputs / "agent-wheels"
    agent_dir.mkdir(exist_ok=True)
    files = []
    for line in (NATIVE / "wheels.sha256").read_text().splitlines():
        expected, path = line.split()
        files.append((Path(path).name, expected, agent_dir))
    build_dir = args.inputs / "build-wheels"
    build_dir.mkdir(exist_ok=True)
    files.extend((w["filename"], w["sha256"], build_dir) for w in lock["runner_wheels"])
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch_wheel, files))
    subprocess.run(["docker", "pull", "--platform=linux/amd64", lock["base_image"]["reference"]], check=True)


if __name__ == "__main__":
    main()
