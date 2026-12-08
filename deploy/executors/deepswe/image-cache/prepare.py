"""Export the dataset's exact prebuilt images from local Docker into a new cache."""

import argparse
import hashlib
import json
import re
import subprocess
import tarfile
from pathlib import Path

try:
    import tomllib
except ImportError:  # Linux nodes with Python 3.9
    try:
        import tomli as tomllib
    except ImportError:
        from pip._vendor import tomli as tomllib


def prepare(tasks, cache):
    images = {}
    for path in sorted(tasks.glob("*/task.toml")):
        tag = tomllib.loads(path.read_text(encoding="utf-8"))["environment"][
            "docker_image"
        ]
        if tag not in images:
            image_id = subprocess.check_output(
                ["docker", "image", "inspect", "--format", "{{.Id}}", "--", tag],
                text=True,
            ).strip()
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
                raise ValueError(f"{path}: unexpected image ID for {tag}")
            images[tag] = image_id
    if not images:
        raise ValueError(f"No DeepSWE cases under {tasks}")
    cache.mkdir(mode=0o700, parents=True, exist_ok=False)
    # A single docker save stores common base layers once across all case tags.
    bundle = cache / "images.tar"
    subprocess.run(
        ["docker", "save", "-o", str(bundle), "--", *sorted(images)], check=True
    )
    with tarfile.open(bundle, "r:") as archive:
        rows = json.load(archive.extractfile("manifest.json"))
        by_tag = {tag: row for row in rows for tag in row.get("RepoTags") or []}
        members = {}
        entries = {}
        for tag, expected in images.items():
            row = by_tag[tag]
            config = row["Config"]
            actual = hashlib.sha256(archive.extractfile(config).read()).hexdigest()
            if expected != "sha256:" + actual:
                raise ValueError(f"Image changed during export: {tag}")
            for name in [config, *row["Layers"]]:
                if name not in members:
                    member = archive.getmember(name)
                    if not member.isfile():
                        raise ValueError(
                            f"Expected regular Docker archive member: {name}"
                        )
                    members[name] = [member.offset_data, member.size]
            entries[tag] = {"id": expected, "manifest": dict(row, RepoTags=[tag])}
    index = cache / "index.tmp"
    index.write_text(
        json.dumps({"members": members, "images": entries}, sort_keys=True)
    )
    index.replace(cache / "index.json")
    print(f"Prepared {len(images)} image tags in {cache}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("tasks", type=Path)
    parser.add_argument("new_cache", type=Path)
    args = parser.parse_args()
    prepare(args.tasks, args.new_cache)
