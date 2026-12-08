"""Build and tag the pinned Linux AMD64 sidecar from the offline base image."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
EPOCH = 1795910400


def image_id(tag):
    return subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag], text=True
    ).strip()


def main():
    release = json.loads((HERE / "release.json").read_text())
    if image_id(release["base_tag"]) != release["base_id"]:
        raise SystemExit("Base image ID differs from release.json")

    with tempfile.TemporaryDirectory() as tmp:
        context = Path(tmp) / "sidecar"
        shutil.copytree(HERE / "sidecar", context)
        # COPY records the input timestamp in the layer. Normalize fresh checkouts.
        os.utime(context / "entrypoint.sh", (EPOCH, EPOCH))
        iid = Path(tmp) / "iid"
        subprocess.run(
            [
                "docker",
                "buildx",
                "build",
                "--platform",
                release["platform"],
                "--network",
                "none",
                "--pull=false",
                "--provenance=false",
                "--load",
                "--build-arg",
                f"SOURCE_DATE_EPOCH={EPOCH}",
                "--iidfile",
                str(iid),
                str(context),
            ],
            check=True,
        )
        if iid.read_text().strip() != release["image_id"]:
            raise SystemExit("Build ID differs from release.json")

    tag = release["tag"]
    existing = subprocess.check_output(["docker", "image", "ls", "-q", tag], text=True).strip()
    if existing and image_id(tag) != release["image_id"]:
        raise SystemExit(f"Another image already uses {tag}")
    subprocess.run(["docker", "tag", release["image_id"], tag], check=True)
    print(f"{tag} {image_id(tag)}")


if __name__ == "__main__":
    main()
