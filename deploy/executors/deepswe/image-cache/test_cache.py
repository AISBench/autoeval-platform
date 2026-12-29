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
            layer = "sha256:" + "1" * 64
            configs = {}
            docs = {}
            ids = {}
            for tag in tags:
                saved = {
                    "architecture": "amd64",
                    "os": "linux",
                    "created": "2026-01-01T00:00:00Z",
                    "config": {"Tag": tag},
                    "rootfs": {"type": "layers", "diff_ids": [layer]},
                }
                configs[tag] = json.dumps(saved).encode()
                ids[tag] = hashlib.sha256(configs[tag]).hexdigest()
                docs[tag] = {
                    "Id": "sha256:" + ids[tag],
                    "Architecture": "amd64",
                    "Os": "linux",
                    "Created": "2026-01-01T00:00:00Z",
                    "Config": {"Tag": tag},
                    "RootFS": {"Type": "layers", "Layers": [layer]},
                }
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
                    side_effect=lambda c, text: json.dumps(docs[c[-1]]),
                ),
                patch("prepare.subprocess.run", side_effect=save),
            ):
                prepare(root / "tasks", cache)
            index = json.loads((cache / "index.json").read_text())
            for tag in tags:
                expected_id = index["images"][tag]["id"]
                self.assertRegex(expected_id, r"^sha256:[0-9a-f]{64}$")
                self.assertNotEqual(expected_id, "sha256:" + ids[tag])
                self.assertEqual(
                    index["images"][tag]["config_digest"], "sha256:" + ids[tag]
                )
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

    def test_installed_accepts_manifest_digest_and_content_id(self):
        layer = "sha256:" + "2" * 64
        doc = {
            "Id": "sha256:" + "a" * 64,
            "Architecture": "amd64",
            "Os": "linux",
            "Created": "2026-01-01T00:00:00Z",
            "Config": {"Cmd": ["sh"]},
            "RootFS": {"Type": "layers", "Layers": [layer]},
        }
        content_id = runtime["image_content_id"](doc)
        with patch.dict(runtime["installed"].__globals__, inspect_image=lambda tag: doc):
            self.assertTrue(runtime["installed"]("repo:one", doc["Id"]))
            self.assertTrue(runtime["installed"]("repo:one", content_id))
            self.assertFalse(
                runtime["installed"]("repo:one", "sha256:" + "b" * 64)
            )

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
