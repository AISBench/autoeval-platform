"""Build the three offline candidates and record their actual Docker identities."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

from source_lock import FILENAME, LOCKS, source_lock

ROOT = Path(__file__).resolve().parents[4]
EXECUTORS = ROOT / "deploy/executors"


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def image_id(image):
    return subprocess.check_output(["docker", "image", "inspect", "-f", "{{.Id}}", image], text=True).strip()


def build(name, parent, directory, dockerfile, args, contexts):
    # BuildKit resolves a local named image on the Docker driver. The content-specific
    # tag is checked against the image ID and never reused for a different parent.
    tag = "autoeval/build-parent:" + parent.removeprefix("sha256:")
    subprocess.run(["docker", "tag", parent, tag], check=True)
    if image_id(tag) != parent:
        raise ValueError("Parent image changed")
    command = ["docker", "buildx", "build", "--load", "--pull=false",
               "--network", "none", "--platform", "linux/amd64", "--provenance=false",
               "--build-arg", "BASE=" + tag, "--build-arg", "BASE_ID=" + parent]
    for key, path in contexts.items():
        command.extend(["--build-context", f"{key}={path}"])
    for key, value in args.items():
        command.extend(["--build-arg", f"{key}={value}"])
    subprocess.run([*command, "-t", name, "-f", directory / dockerfile, directory], check=True)
    return image_id(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--tasks", required=True, help="absolute task directory on the Linux execution node")
    parser.add_argument("--process-metrics", action="store_true", help="use the pinned candidate in separate directories")
    args = parser.parse_args()
    lock = source_lock(args.process_metrics)
    if args.process_metrics:
        args.inputs = args.inputs / "process-metrics"
    if not args.tasks.startswith("/") or ".." in args.tasks.split("/"):
        parser.error("--tasks requires an absolute Linux path")
    inputs = args.inputs.resolve()
    for path, expected in lock["platform_files"].items():
        if digest(ROOT / path) != expected:
            raise ValueError(f"Platform file differs from lock: {path}")
    parent = lock["base_image"]["image_id"]
    if image_id(parent) != parent:
        raise ValueError("Clean upstream base image missing")
    options = {key: os.environ[key] for key in ("RUNNER_UID", "RUNNER_GID", "DEEPSWE_MODEL_ORIGIN")
               if key in os.environ}
    locks = LOCKS
    suffix = ""
    if args.process_metrics:
        args.output = args.output / "process-metrics"
        locks = args.output / "tool-locks"
        locks.mkdir(parents=True, exist_ok=True)
        (locks / FILENAME).write_text(json.dumps(lock, indent=2) + "\n")
        suffix = "-process-" + lock["sources"]["adaptor"]["revision"][:8]
    chain = [
        ("autoeval/r13-harbor:eb8e0522-093778bf", "harbor", "Dockerfile.r13-runner", options,
         {"sources": inputs / "sources", "build-wheels": inputs / "build-wheels", "tool-locks": locks}),
        ("autoeval/deepswe:eb8e0522-093778bf", "deepswe/native", "Dockerfile", {},
         {"agent-wheels": inputs / "agent-wheels"}),
        ("autoeval/deepswe:eb8e0522-093778bf-host-socket", "deepswe/host-socket", "Dockerfile",
         {"TASKS": args.tasks}, {}),
    ]
    args.output.mkdir(parents=True, exist_ok=True)
    results = []
    for tag, directory, dockerfile, options, contexts in chain:
        tag += suffix
        child = build(tag, parent, EXECUTORS / directory, dockerfile, options, contexts)
        results.append({"tag": tag, "image_id": child, "parent_id": parent,
                        "archive": directory.replace("/", "-") + ".tar"})
        parent = child
    for result in results:
        archive = args.output / result["archive"]
        if image_id(result["tag"]) != result["image_id"]:
            raise ValueError("Candidate tag changed before export")
        subprocess.run(["docker", "save", "-o", archive, result["tag"]], check=True)
        result["archive_sha256"] = digest(archive)
    output = args.output / "images.json"
    output.write_text(json.dumps(results, indent=2) + "\n")
    print(output)


if __name__ == "__main__":
    main()
