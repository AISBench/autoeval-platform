"""Run on Linux with python3 -m unittest discover -s deploy/executors/deepswe/image-cache."""

import io
import json
import runpy
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from prepare import prepare

runtime = runpy.run_path(str(Path(__file__).with_name("docker")))
dispatch = runtime["dispatch"]


class OfflineCacheTests(unittest.TestCase):
    def test_export_and_load_only_requested_image(self):
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tags = ["repo:one", "repo:two"]
            configs = {tag: json.dumps({"tag": tag}).encode() for tag in tags}
            ids = {tag: hashlib.sha256(cfg).hexdigest() for tag, cfg in configs.items()}
            for i, tag in enumerate(tags):
                folder = root / "tasks" / str(i)
                folder.mkdir(parents=True)
                (folder / "task.toml").write_text(
                    f'[environment]\ndocker_image = "{tag}"'
                )

            def save(command, check):
                with tarfile.open(command[3], "w") as archive:

                    def add(name, data):
                        header = tarfile.TarInfo(name)
                        header.size = len(data)
                        archive.addfile(header, io.BytesIO(data))

                    rows = []
                    add("base/layer.tar", b"shared base")
                    for tag, config in configs.items():
                        name = ids[tag] + ".json"
                        add(name, config)
                        rows.append(
                            {
                                "Config": name,
                                "RepoTags": [tag],
                                "Layers": ["base/layer.tar"],
                            }
                        )
                    add("manifest.json", json.dumps(rows).encode())

            cache = root / "cache"
            with (
                patch(
                    "prepare.subprocess.check_output",
                    side_effect=lambda c, text: "sha256:" + ids[c[-1]],
                ),
                patch("prepare.subprocess.run", side_effect=save),
            ):
                prepare(root / "tasks", cache)
            index = json.loads((cache / "index.json").read_text())
            target = io.BytesIO()
            with (cache / "images.tar").open("rb") as bundle:
                runtime["stream_image"](bundle, index, index["images"][tags[1]], target)
            target.seek(0)
            with tarfile.open(fileobj=target) as archive:
                (row,) = json.load(archive.extractfile("manifest.json"))
                self.assertEqual(row["RepoTags"], [tags[1]])
                self.assertEqual(
                    archive.extractfile(row["Config"]).read(), configs[tags[1]]
                )
                self.assertEqual(
                    archive.extractfile(row["Layers"][0]).read(), b"shared base"
                )
                self.assertNotIn(ids[tags[0]] + ".json", archive.getnames())

    def test_compose_up_requires_image_even_if_os_probe_was_skipped(self):
        args = [
            "compose",
            "--project-directory",
            "/data/deep-swe/tasks/example/environment",
            "-f",
            "compose.yml",
            "up",
            "--wait",
        ]
        with patch.dict("os.environ", PREBUILT_IMAGE_NAME="repo:example"):
            with patch.dict(
                dispatch.__globals__,
                ensure=lambda tag: self.assertEqual(tag, "repo:example"),
            ):
                self.assertEqual(
                    dispatch(args)[1][-4:], ["up", "--pull", "never", "--wait"]
                )
            with (
                patch.dict(
                    dispatch.__globals__,
                    ensure=Mock(side_effect=ValueError("repo:example")),
                ),
                self.assertRaisesRegex(ValueError, "repo:example"),
            ):
                dispatch(args)
        other = ["compose", "--project-directory", "/other", "up"]
        with patch.dict("os.environ", PREBUILT_IMAGE_NAME=""):
            self.assertEqual(dispatch(other), (runtime["BASE_WRAPPER"], other))
