"""Offline preflight. Never load a tokenizer, weights or a model instance."""

import json
from importlib.metadata import distribution
from pathlib import Path

HERE = Path(__file__).resolve().parent


def validate(policy):
    expected = {"n": 2, "selector_version": "transformers-4.57.6-beam-search-lp1"}
    if (
        set(policy) != {"best_of_n", "generation"}
        or policy.get("best_of_n") != expected
        or type(policy["best_of_n"]["n"]) is not int
    ):
        raise ValueError("Unexpected selector policy")
    config = policy["generation"]
    if (
        len(config) != 6
        or type(config.get("num_beams")) is not int
        or type(config.get("num_return_sequences")) is not int
        or config.get("num_beams") != 2
        or config.get("num_return_sequences") != 2
        or config.get("do_sample") is not False
        or type(config.get("length_penalty")) not in (int, float)
        or config.get("length_penalty") != 1.0
        or config.get("return_dict_in_generate") is not True
        or config.get("output_scores") is not True
    ):
        raise ValueError("Unexpected beam configuration")


def main():
    import huggingface_hub
    import tokenizers
    import torch
    import transformers
    from autoeval_adaptor.tools.ais_bench.process import selection
    from local_process_acceptance import POLICY, GPQAEvaluator
    from transformers import GenerationConfig, Qwen3ForCausalLM

    policy = json.loads((HERE / "policy.json").read_bytes())
    validate(policy)
    versions = (transformers.__version__, tokenizers.__version__, huggingface_hub.__version__)
    if versions != ("4.57.6", "0.22.2", "0.36.0"):
        raise RuntimeError(f"Incorrect beam dependencies: {versions}")
    package = distribution("autoeval-benchmark-adaptor")
    revision = json.loads(package.read_text("direct_url.json"))["vcs_info"]["commit_id"]
    if revision != (HERE / "revision").read_text() or policy["best_of_n"] != POLICY:
        raise RuntimeError("Adaptor or policy mismatch")
    mode = GenerationConfig(**policy["generation"]).get_generation_mode().value
    if mode != "beam_search" or not callable(Qwen3ForCausalLM.generate):
        raise RuntimeError("Beam search unavailable")
    if not callable(GPQAEvaluator.score) or not callable(selection):
        raise TypeError("Scorer or selection parser unavailable")
    print(
        json.dumps(
            {"versions": versions, "torch": torch.__version__, "adaptor": revision, "mode": mode}
        )
    )


if __name__ == "__main__":
    main()
