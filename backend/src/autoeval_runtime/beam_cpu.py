"""Opt-in, network-free GPQA execution with the pinned Qwen3 CPU image."""

import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from .process_observer import evaluation_phase
else:
    from process_observer import evaluation_phase

ROOT = Path("/opt/beam")
MODEL = "Qwen3-0.6B"
ENDPOINT = "https://beam.autoeval.invalid"
MODE = "transformers_beam_cpu"
SELECTOR = {"n": 2, "selector_version": "transformers-4.57.6-beam-search-lp1"}
ASSETS = {
    "model.safetensors": "f47f71177f32bcd101b7573ec9171e6a57f4f4d31148d38e382306f42996874b",
    "tokenizer.json": "aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4",
    "config.json": "660db3b73d788119c04535e48cf9be5f55bc3100841a718637ae695b442f27dd",
    "generation_config.json": "2325da0f15bb848e018c5ae071b7943332e9f871d6b60e2ed22ca97d4cb993d2",
    "tokenizer_config.json": "d5d09f07b48c3086c508b30d1c9114bd1189145b74e982a265350c923acd8101",
}


def validate(params, contract):
    if (
        params.get("model_type") != MODE
        or params.get("model") != MODEL
        or params.get("url") != ENDPOINT
        or params.get("best_of_n") != SELECTOR
        or type(params["best_of_n"]["n"]) is not int
        or type(params.get("max_out_len")) is not int
        or params["max_out_len"] != 128
        or params.get("datasets") != ["gpqa_gen_0_shot_cot_chat_prompt"]
        or params.get("generation_kwargs")
        or any(
            type(params.get(k)) is not int or params[k] != 1
            for k in ("retry", "batch_size", "max_num_workers")
        )
        or not contract
        or contract.get("dataset") != "GPQA"
        or contract.get("dataset_abbr") != "GPQA_diamond"
        or contract.get("model_abbr") != params.get("abbr")
        or not isinstance(params.get("abbr"), str)
        or not re.fullmatch(r"[\w-]+", params["abbr"])
        or contract.get("case_ids") != ["0"]
        or contract.get("sample_ids") != {"0": "gpqa_diamond:0"}
        or contract.get("slice_index_to_tool_id")
        or not isinstance(contract.get("sample_sha256"), str)
        or not re.fullmatch("[a-f0-9]{64}", contract["sample_sha256"])
    ):
        raise ValueError("Unsupported local beam model, policy or sample")


def sample_for(contract):
    sample = json.loads((ROOT / "sample.json").read_bytes())
    question = sample["native_sample"]
    encoded = json.dumps(
        question, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    if (
        sample["sample_id"] != contract["sample_ids"]["0"]
        or sample["sha256"] != contract["sample_sha256"]
        or hashlib.sha256(encoded).hexdigest() != sample["sha256"]
        or question["answer"] not in tuple("ABCD")
    ):
        raise ValueError("Beam sample differs from the frozen manifest")
    return question


def assets():
    from importlib.metadata import version

    if {port.name for port in Path("/sys/class/net").iterdir()} != {"lo"}:
        raise ValueError("Beam execution requires an isolated network namespace")
    if version("transformers") != "4.57.6":
        raise ValueError("Unexpected Transformers version")
    for name, digest in ASSETS.items():
        path = ROOT / "model" / name
        with path.open("rb") as file:
            if path.is_symlink() or hashlib.file_digest(file, "sha256").hexdigest() != digest:
                raise ValueError("Unverified local model asset")


def reserve(folder):
    journal = folder / "sample-dispatch"
    journal.mkdir(mode=0o700, exist_ok=True)
    (journal / "instrumented").touch(mode=0o600)
    with (journal / "0").open("xb") as file:
        os.fsync(file.fileno())
    if os.name == "posix":
        descriptor = os.open(journal, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def rank(scores):
    if (
        len(scores) != 2
        or any(type(v) not in (float, int) or not math.isfinite(v) for v in scores)
        or scores[0] < scores[1]
    ):
        raise ValueError("Invalid native beam ranking")
    return "0"


def score_selected(evaluator, prediction, reference, correct):
    """The official GPQA percentage covers only the previously selected prediction."""
    result = evaluator.score([prediction], [reference])
    accuracy = result.get("accuracy")
    if type(correct) is not bool or type(accuracy) not in (int, float) or accuracy != 100 * correct:
        raise ValueError("Inconsistent selected GPQA score")
    return accuracy


def grade(evaluator, predictions, reference, selection, row, *, folder):
    choice = selection["selected"]
    if len(predictions) != SELECTOR["n"] or row["prediction"] != predictions[int(choice)]:
        raise ValueError("Prediction differs from selected beam")
    # Direct score() calls bypass AISBench's evaluate() hook. Both score the same case.
    with evaluation_phase(folder):
        start = time.perf_counter()
        grading = evaluator().score(predictions, [reference] * len(predictions))
        grades = {str(i): g["correct"] for i, g in enumerate(grading["details"])}
        if set(grades) != {"0", "1"} or not all(type(value) is bool for value in grades.values()):
            raise ValueError("Incomplete GPQA candidate grades")
        accuracy = score_selected(evaluator(), row["prediction"], reference, grades[choice])
        elapsed = time.perf_counter() - start
    detail = {
        "correct": grades[choice],
        "judging_seconds": elapsed,
        "prompt": row["origin_prompt"],
        "origin_prediction": row["prediction"],
    }
    return {
        "accuracy": accuracy,
        "details": {"0": detail},
        "best_of_n": {**SELECTOR, "samples": {"0": {**selection, "candidates": grades}}},
    }


def run(folder, output, contract):
    import torch
    from ais_bench.benchmark.utils.postprocess.text_postprocessors import first_option_postprocess
    from autoeval_adaptor.tools.ais_bench.llm_results import collect_llm_results
    from transformers import AutoModelForCausalLM, AutoTokenizer

    sys.path.insert(0, str(ROOT))
    from check import validate as validate_policy
    from local_process_acceptance import GPQAEvaluator, dump, split

    assets()
    policy = json.loads((ROOT / "policy.json").read_bytes())
    validate_policy(policy)
    question = sample_for(contract)
    torch.set_num_threads(6)
    torch.manual_seed(14)
    tokenizer = AutoTokenizer.from_pretrained(ROOT / "model", local_files_only=True)
    model = (
        AutoModelForCausalLM.from_pretrained(
            ROOT / "model", local_files_only=True, use_safetensors=True, dtype=torch.float32
        )
        .cpu()
        .eval()
    )
    prompt = question["question"] + "\n" + "\n".join(k + ". " + question[k] for k in "ABCD")
    inputs = tokenizer.apply_chat_template(
        [{"role": "user", "content": prompt + "\nReply with only the correct option letter."}],
        tokenize=True,
        return_tensors="pt",
        add_generation_prompt=True,
        enable_thinking=False,
    )
    reserve(folder)
    start = time.perf_counter()
    with torch.inference_mode():
        result = model.generate(
            inputs,
            attention_mask=torch.ones_like(inputs),
            max_new_tokens=128,
            **policy["generation"],
        )
    elapsed = time.perf_counter() - start
    scores = result.sequences_scores.tolist()
    choice = rank(scores)
    selection = {"sequence_scores": scores, "selected": choice}
    dump(output / "beam-rank.json", selection)
    predictions, events, parts = [], [], []
    for i, sequence in enumerate(result.sequences):
        ids = sequence[inputs.size(1) :].tolist()
        end = next((j for j, token in enumerate(ids) if token in (151645, 151643)), None)
        if end is not None:
            ids = ids[: end + 1]
        elif len(ids) != 128:
            raise ValueError("Incomplete beam sequence")
        counts, answer = split(ids, tokenizer, False, end is not None)
        if not counts:
            answer = tokenizer.decode(ids, skip_special_tokens=True).strip()
        parts.append(counts)
        letter = first_option_postprocess(answer, options="ABCD")
        predictions.append(letter if letter in tuple("ABCD") else "")
        events.append(
            {
                "id": str(i),
                "output_tokens": len(ids),
                "finish_reason": "stop" if end is not None else "length",
            }
        )
    if len(events) != 2:
        raise ValueError("Missing candidate")
    dataset, abbr = contract["dataset_abbr"], contract["model_abbr"]
    # Only the postprocessed choice and the prompt digest are needed for stage matching.
    row = {
        "id": "0",
        "success": True,
        "uuid": folder.name,
        "data_abbr": dataset,
        "input_tokens": inputs.size(1),
        "output_tokens": sum(e["output_tokens"] for e in events),
        "inference_seconds": elapsed,
        "generations": events,
        "generations_complete": True,
        "origin_prompt": contract["sample_sha256"],
        "prediction": predictions[int(choice)],
    }
    if all(parts):
        row.update({name: sum(p[name] for p in parts) for name in parts[0]})
        row.update(
            reasoning_is_thinking=True,
            rule_version="qwen3-token-ids-v1",
            tokenizer_version="c1899de289a04d12100db370d81485cdf75e47ca",
        )
    path = output / "predictions" / abbr / (dataset + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    doc = grade(GPQAEvaluator, predictions, question["answer"], selection, row, folder=folder)
    dump(output / "results" / abbr / (dataset + ".json"), doc)
    prepared = SimpleNamespace(summary={"abbr": abbr}, tool="ais_bench", subcommand="llm_accuracy")
    unified = collect_llm_results(prepared, output)
    unified.pop("source", None)
    if unified.get("best_of_n") != doc["best_of_n"]:
        raise ValueError("Adapter did not preserve native selection")
    (summary,) = unified["summary"]["datasets"]
    if summary.get("raw_accuracy") != doc["accuracy"]:
        raise ValueError("Adapter did not preserve selected GPQA accuracy")
    dump(output / "unified_result.json", unified)


if __name__ == "__main__":
    run(Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3]))
