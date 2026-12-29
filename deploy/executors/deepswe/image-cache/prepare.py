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


def _normalized_config(config):
    """去掉 Docker 版本之间以默认值出现或被省略的空 Config 字段。"""
    if not isinstance(config, dict):
        return config
    return {
        key: value
        for key, value in config.items()
        if not (
            value is None
            or value is False
            or (isinstance(value, (str, list, dict)) and len(value) == 0)
        )
    }


def _content_id(document):
    config = document.get("Config")
    layers = (document.get("RootFS") or {}).get("Layers")
    if config is None or not isinstance(layers, list):
        raise ValueError("docker image inspect JSON 缺少 Config 或 RootFS.Layers")
    payload = {
        "architecture": document.get("Architecture"),
        "os": document.get("Os"),
        "created": document.get("Created"),
        "config": _normalized_config(config),
        "layers": layers,
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _inspect_document(tag):
    document = json.loads(
        subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{json .}}", "--", tag],
            text=True,
        )
    )
    if not isinstance(document, dict):
        raise TypeError(f"{tag}: docker image inspect 返回格式异常")
    return document


def _archive_matches_document(saved, document):
    return (
        saved.get("config") == document.get("Config")
        and saved.get("architecture") == document.get("Architecture")
        and saved.get("os") == document.get("Os")
        and saved.get("created") == document.get("Created")
        and (saved.get("rootfs") or {}).get("diff_ids")
        == (document.get("RootFS") or {}).get("Layers")
    )


def prepare(tasks, cache):
    images = {}
    documents = {}
    for path in sorted(tasks.glob("*/task.toml")):
        tag = tomllib.loads(path.read_text(encoding="utf-8"))["environment"][
            "docker_image"
        ]
        if tag not in images:
            document = _inspect_document(tag)
            image_id = _content_id(document)
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
                raise ValueError(f"{path}: unexpected image ID for {tag}")
            images[tag] = image_id
            documents[tag] = document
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
            raw = archive.extractfile(config).read()
            try:
                saved = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f"Image changed during export: {tag}") from exc
            if not _archive_matches_document(saved, documents[tag]):
                raise ValueError(f"Image changed during export: {tag}")
            for name in [config, *row["Layers"]]:
                if name not in members:
                    member = archive.getmember(name)
                    if not member.isfile():
                        raise ValueError(
                            f"Expected regular Docker archive member: {name}"
                        )
                    members[name] = [member.offset_data, member.size]
            entries[tag] = {
                "id": expected,
                "config_digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                "manifest": dict(row, RepoTags=[tag]),
            }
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
