"""No weights, external requests, Docker or model execution in these tests."""

import json
import runpy
from pathlib import Path

import pytest

BEAM = Path(__file__).parents[3] / "deploy/executors/aisbench/beam"


@pytest.mark.parametrize(
    "key,value",
    [
        ("num_beams", 1),
        ("num_return_sequences", 2.0),
        ("do_sample", True),
        ("length_penalty", False),
        ("length_penalty", 0.5),
        ("output_scores", False),
        ("return_dict_in_generate", False),
        ("num_beam_groups", 2),
    ],
)
def test_native_beam_policy_is_frozen(key, value):
    validate = runpy.run_path(str(BEAM / "check.py"))["validate"]
    policy = json.loads((BEAM / "policy.json").read_bytes())
    validate(policy)
    policy["generation"][key] = value
    with pytest.raises(ValueError, match="beam configuration"):
        validate(policy)


def test_disconnected_preflight_uses_only_native_counts():
    verify = runpy.run_path(str(BEAM / "verify.py"))
    with pytest.raises(ValueError):
        verify["command"]("latest")
    image = "sha256:" + "a" * 64
    argv = verify["command"](image)
    assert "--network=none" in argv and "--pull=never" in argv
    assert "--read-only" in argv and argv[-2:] == [image, "-"]
    script = verify["payload"]()
    compile(script, "<beam-replay>", "exec")
    assert b"sequence_scores" in script and b"qwen_cpu_replay" in script


def test_offline_pack_rejects_unverified_wheel_before_writing(tmp_path):
    prepare = runpy.run_path(str(BEAM / "prepare.py"))["prepare"]
    wheel = tmp_path / "transformers-4.57.6-py3-none-any.whl"
    wheel.write_bytes(b"corrupt")
    target = tmp_path / "context"
    with pytest.raises(ValueError, match="digest"):
        prepare(tmp_path, tmp_path, target)
    assert not target.exists()
