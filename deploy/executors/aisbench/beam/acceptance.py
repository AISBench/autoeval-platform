"""Run one offline GPQA Lite sample and two arithmetic prompts with the pinned beam image."""

import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import torch
from ais_bench.benchmark.utils.postprocess.text_postprocessors import first_option_postprocess
from autoeval_adaptor.tools.ais_bench.llm_results import collect_llm_results
from transformers import AutoModelForCausalLM, AutoTokenizer

sys.path.insert(0, "/opt/beam")
from check import validate
from local_process_acceptance import POLICY, QUESTIONS, GPQAEvaluator, dump, split


def run(model_dir, manifest, out):
    policy = json.loads(Path("/opt/beam/policy.json").read_bytes())
    validate(policy)
    sample = json.loads(manifest.read_bytes())
    question = sample["native_sample"]
    canonical = json.dumps(question, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if sample["sample_id"] != "gpqa_diamond:0" or hashlib.sha256(
        canonical.encode()
    ).hexdigest() != ("88ee75e28cc4a7eebb3e4a38060d9a773baf1fac0e7ebb4cfa890cd4f12f20a1"):
        raise ValueError("Unexpected GPQA Lite first sample")
    for name, digest in {
        "model.safetensors": "f47f71177f32bcd101b7573ec9171e6a57f4f4d31148d38e382306f42996874b",
        "tokenizer.json": "aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4",
    }.items():
        with (model_dir / name).open("rb") as data:
            if hashlib.file_digest(data, "sha256").hexdigest() != digest:
                raise ValueError("Unverified model assets")
    torch.set_num_threads(6)
    torch.manual_seed(14)
    tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
    model = (
        AutoModelForCausalLM.from_pretrained(
            model_dir, local_files_only=True, use_safetensors=True, dtype=torch.float32
        )
        .cpu()
        .eval()
    )
    prompt = question["question"] + "\n" + "\n".join(k + ". " + question[k] for k in "ABCD")
    prompts = [("gpqa_diamond", "0", prompt + "\nReply with only the correct option letter.")]
    prompts.extend(("arithmetic", str(i), q) for i, (q, _, _) in enumerate(QUESTIONS))
    if len(prompts) != 3:
        raise ValueError("Unexpected number of tasks")
    out.mkdir(exist_ok=False)
    dump(out / "plan.json", {"policy": policy, "sample": sample["sha256"], "limit": 128})
    for pos, (dataset, key, text) in enumerate(prompts):
        inputs = tokenizer.apply_chat_template(
            [{"role": "user", "content": text}],
            tokenize=True,
            return_tensors="pt",
            add_generation_prompt=True,
            enable_thinking=False,
        )
        dump(out / f"reserved-{pos}.json", {"dataset": dataset, "id": key})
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
        if len(scores) != 2 or len(result.sequences) != 2 or scores[0] != max(scores):
            raise ValueError("Incomplete beam evidence")
        choice = "0"
        dump(out / f"rank-{pos}.json", {"sequence_scores": scores, "selected": choice})
        predictions, events, parts = [], [], []
        for i, sequence in enumerate(result.sequences):
            ids = sequence[inputs.size(1) :].tolist()
            end = next((j for j, token in enumerate(ids) if token in (151645, 151643)), None)
            if end is not None:
                ids = ids[: end + 1]
            elif len(ids) != 128:
                raise ValueError("Unverified sequence boundary")
            counts, answer = split(ids, tokenizer, False, end is not None)
            if not counts:
                answer = tokenizer.decode(ids, skip_special_tokens=True).strip()
            parts.append(counts)
            predictions.append(answer)
            events.append(
                {
                    "id": str(i),
                    "output_tokens": len(ids),
                    "finish_reason": "stop" if end is not None else "length",
                }
            )
        started = time.perf_counter()
        if dataset == "gpqa_diamond":
            predictions = [first_option_postprocess(p, options="ABCD") for p in predictions]
            reference = question["answer"]
        else:
            reference = QUESTIONS[int(key)][1]
        result = GPQAEvaluator().score(predictions, [reference] * 2)
        judging = time.perf_counter() - started
        grades = {str(i): v["correct"] for i, v in enumerate(result["details"])}
        row = {
            "id": key,
            "success": True,
            "uuid": f"beam-{pos}",
            "data_abbr": dataset,
            "input_tokens": inputs.size(1),
            "output_tokens": sum(e["output_tokens"] for e in events),
            "inference_seconds": elapsed,
            "generations": events,
            "generations_complete": True,
        }
        if all(parts):
            row.update({name: sum(p[name] for p in parts) for name in parts[0]})
            row.update(
                reasoning_is_thinking=True,
                rule_version="qwen3-token-ids-v1",
                tokenizer_version="c1899de289a04d12100db370d81485cdf75e47ca",
            )
        work = out / dataset
        path = work / "results/local" / f"{dataset}.json"
        doc = (
            json.loads(path.read_bytes())
            if path.exists()
            else {"details": {}, "best_of_n": {**POLICY, "samples": {}}}
        )
        doc["details"][key] = {"correct": grades[choice], "judging_seconds": judging}
        doc["best_of_n"]["samples"][key] = {
            "candidates": grades,
            "selected": choice,
            "sequence_scores": scores,
        }
        dump(path, doc)
        path = work / "predictions/local" / f"{dataset}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf8") as file:
            file.write(json.dumps(row) + "\n")
        prepared = SimpleNamespace(
            summary={"abbr": "local"}, tool="ais_bench", subcommand="llm_accuracy"
        )
        output = collect_llm_results(prepared, work)
        output.pop("source", None)
        dump(work / "unified.json", output)


if __name__ == "__main__":
    run(*map(Path, sys.argv[1:]))
