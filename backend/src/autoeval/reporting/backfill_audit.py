"""Read-only report inventory and reproducible, append-only supplement publication."""

import csv
import hashlib
import json
from collections import Counter
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from botocore.exceptions import ClientError
from sqlalchemy import select, text

from autoeval.catalog.datasets import canonical_manifest, read_manifest, storage
from autoeval.catalog.tokenizers import POINTER
from autoeval.evaluation.models import DatasetExecution, EvaluationReport
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.reporting.process_backfill import Supplements, build, evidence
from autoeval.reporting.process_metrics import split_error
from autoeval.reporting.process_supplements import LEGACY, _attach, embedded_sections, reference
from autoeval.reporting.report_integrity import verify_report_body_sync
from autoeval_runtime.automation_events import tokenizer_for


class Staged(Supplements):
    def __init__(self, settings, client):
        super().__init__(settings, client, False)
        self.pending = {}

    def save(self, raw):
        ref = super().save(raw)
        self.pending[ref["sha256"]] = raw
        return ref

    def read(self, sha):
        return read_manifest(self.settings, SimpleNamespace(**reference(sha)), client=self.client)

    def rows(self, entry):
        from autoeval.reporting.task_reports import lookup_chunks

        result = {}
        chunks = []
        for ref in entry.get("process_archives", []):
            raw = self.pending.get(ref["sha256"])
            part = (
                json.loads(raw)
                if raw
                else read_manifest(self.settings, SimpleNamespace(**ref), client=self.client)
            )
            chunks.append(canonical_manifest(part))
            for row in part["cases"]:
                if row["sample_id"] in result:
                    raise ValueError("Repeated sample")
                result[row["sample_id"]] = row
        if entry.get("process_lookup") is not None:
            for ref, expected in zip(entry["process_lookup"], lookup_chunks(chunks), strict=True):
                raw = self.pending.get(ref["sha256"])
                if raw is None:
                    raw = canonical_manifest(
                        read_manifest(self.settings, SimpleNamespace(**ref), client=self.client)
                    )
                if raw != expected:
                    raise ValueError("Process lookup differs from archived cases")
        return result

    def flush(self, verify):
        self.apply = not verify
        for key, raw in self.pending.items():
            if verify:
                self.read(key)
            else:
                super().save(raw)


def metrics(entry):
    proc = entry.get("process_metrics") or {}
    result = dict(proc.get("metrics", {}))
    for scope in ("selected", "cumulative"):
        for field in ("metrics", "case_token_distribution"):
            for name, m in proc.get(scope, {}).get(field, {}).items():
                result[f"{scope}.{field}.{name}"] = m
    return result


def differences(store, old, new):
    before, after = metrics(old), metrics(new)
    issues = []
    changes = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key, {}), after.get(key, {})
        n, m = a.get("observed", 0), b.get("observed", 0)
        if n > m or (
            n and (a.get("expected") != b.get("expected") or n == m and a["value"] != b["value"])
        ):
            issues.append(key)
        changes.append(
            {
                "metric": key,
                "previous": n,
                "previous_value": a.get("value"),
                "previous_expected": a.get("expected"),
                "observed": m,
                "expected": b.get("expected"),
                "value": b.get("value"),
                "restored": m - n,
                "source": b.get("source"),
                "reason": b.get("missing_reason"),
            }
        )
    left, right = store.rows(old), store.rows(new)
    if left and left.keys() != right.keys():
        issues.append("sample_identity")
    for sample in left.keys() & right.keys():
        a, b = left[sample], right[sample]
        if any(a.get(k) != b.get(k) for k in ("score", "failed", "repeat_index", "dataset_key")):
            issues.append("score_or_identity")
        for scope in ("selected", "cumulative"):
            x, y = a[scope], b[scope]
            if [t["attempt"] for t in x["attempts"]] != [t["attempt"] for t in y["attempts"]]:
                issues.append(scope + ".attempt_identity")
            for previous, current in zip(x["attempts"], y["attempts"], strict=False):
                for field, value in previous["usage"].items():
                    if value is not None and current["usage"].get(field) != value:
                        issues.append(scope + ".attempt." + field)
                for a_step, b_step in zip(previous["rounds"], current["rounds"], strict=False):
                    if any(v is not None and b_step.get(k) != v for k, v in a_step.items()):
                        issues.append(scope + ".round")
                if len(previous["rounds"]) > len(current["rounds"]):
                    issues.append(scope + ".round_count")
            for k in ("input", "output", "total", "reasoning", "think", "content", "other"):
                if x.get(k) is not None and x[k] != y.get(k):
                    issues.append(scope + "." + k)
    return changes, sorted(set(issues))


def export(path, result):
    target = Path(path)
    if target.suffix.lower() != ".json":
        raise ValueError("Audit file must have .json extension")
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    items = []
    lines = [
        "# 历史报告过程指标核验",
        "",
        f"共 {len(result['reports'])} 份报告，索引覆盖 {result['indexed']} 份。",
        "",
        f"索引 SHA-256 `{result['sha256']}`",
        "",
        " · ".join(f"{k} {v} 份" for k, v in result["counts"].items()),
        "",
        "|报告|版本|分组|结果|",
        "|---|---|---|---|",
    ]
    for r in result["reports"]:
        lines.append(f"|{r['id']}|{r['version']}|{len(r['groups'])}|{r['status']}|")
        for key, group in (r["groups"] or {"": {}}).items():
            if group:
                lines.append(f"| | |{key}|{group['diagnosis']}|")
            for metric in group.get("metrics") or [{}]:
                items.append(
                    dict(
                        id=r["id"],
                        version=r["version"],
                        status=r["status"],
                        group=key,
                        original_sha256=r["sha256"],
                        score_sha256=r["score_sha256"],
                        evidence_status=r.get("evidence_status"),
                        diagnosis=group.get("diagnosis"),
                        **metric,
                    )
                )
    with target.with_suffix(".csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f, fieldnames=list(dict.fromkeys(k for item in items for k in item))
        )
        writer.writeheader()
        writer.writerows(items)
    target.with_suffix(".md").write_text("\n".join(lines) + "\n", encoding="utf8")


def bindings(path):
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf8"))
    return {name: tokenizer_for(name, item["sha256"], item["file"]) for name, item in data.items()}


async def inspect_report(session, store, row, index, options, tokens, audit):
    report, run, snapshot = row
    rid = str(report.id)
    if report.execution_origin != "real":
        return "模拟或未核验来源"
    if (
        not snapshot
        or not run
        or run.trigger_scope not in ("local-operator:evaluation", "local-operator:orchestration")
    ):
        return "身份不匹配"
    frozen = snapshot.canonical_body
    if frozen.get("task_type") == "performance":
        return "性能测评不适用"
    status, body = verify_report_body_sync(store.settings, *row, client=store.client)
    audit["evidence_status"] = status
    if status != "verified":
        return "原报告对象缺失" if status == "missing" else status
    identity = {"report_id": rid, "report_sha256": report.sha256, "run_id": str(report.run_id)}
    prior = {}
    if rid in index:
        extra = store.read(index[rid])
        if any(extra.get(k) != v for k, v in identity.items()):
            return "身份不匹配"
        prior = extra["datasets"]
        if not options.enrich_existing:
            sections = {
                f"{s.get('repeat_index', 1)}:{s['dataset_key']}": s
                for s in embedded_sections(body)
                if s.get("dataset_key")
            }
            for key, entry in prior.items():
                section = sections.get(key)
                if body["schema_version"] in LEGACY and not body.get("process_section"):
                    section = {"dataset_key": entry["dataset_key"], "summary": body["summary"]}
                if not section or _attach(section, prior) is section:
                    return "身份不匹配"
                previous = store.rows(entry)
                if len(previous) != section["summary"]["expected_samples"]:
                    return "身份不匹配"
            return "无需变更"
    embedded = {
        f"{s.get('repeat_index', 1)}:{s['dataset_key']}": s
        for s in embedded_sections(body)
        if s.get("process_metrics")
    }
    records, artifacts = await evidence(session, report)
    binding = tokens.get(frozen.get("remote_model")) if POINTER not in frozen else None
    workspaces = {}
    if options.enrich_existing and any(
        t.get("compilation", {}).get("config", {}).get("subcommand") == "pier_agent"
        for t in frozen.get("inputs", {}).get("tasks", [])
    ):
        jobs = await session.scalars(
            select(DatasetExecution).where(
                DatasetExecution.run_id == report.run_id,
                DatasetExecution.finished_at <= report.created_at,
                DatasetExecution.workspace_sha256.is_not(None),
            )
        )
        workspaces = {str(job.id): job for job in jobs}
    reason, entries = build(
        store,
        row,
        records,
        artifacts,
        tokenizer=binding,
        existing=options.enrich_existing,
        workspaces=workspaces,
    )
    if not entries:
        audit["unavailable"] = [
            {
                "dataset": d.get("dataset_key") or d.get("dataset"),
                "repeat_index": d.get("repeat_index", 1),
                "reason": "未执行或无尝试" if d.get("archive") else "缺少可读取的执行归档",
            }
            for d in body.get("datasets", [])
        ]
        return "未执行或没有可核验尝试" if reason == "no_eligible_cases" else reason
    for key, entry in entries.items():
        old = prior.get(key) or embedded.get(key) or {}
        if key in embedded:
            entry["enrich_existing"] = True
        entry["process_metrics"]["observation_rule"] = "native-v3"
        if binding or frozen.get(POINTER):
            entry["tokenizer"] = {
                "sha256": binding[1].removeprefix("sha256-")
                if binding
                else frozen[POINTER]["sha256"],
                "basis": "explicit_model_map" if binding else "snapshot",
            }
        delta, issues = differences(store, old, entry)
        if key in embedded and key in prior:
            _, original_conflicts = differences(store, embedded[key], entry)
            issues.extend(original_conflicts)
        proofs = entry.get("agent_evidence") or entry.get("automation_evidence") or []
        counts = Counter()
        for sample in store.rows(entry).values():
            for attempt in sample["selected"]["attempts"]:
                for step in attempt["rounds"]:
                    counts[split_error(step) or "verified"] += 1
        if counts.get("verified"):
            note = f"拆分覆盖 {counts['verified']}/{sum(counts.values())} 轮，脱敏 {counts['redacted']} 轮，分词不一致 {counts['token_mismatch']} 轮"
        elif entry["process_metrics"]["agent"]:
            note = "缺少能与试次匹配的完整模型响应或分项"
        else:
            note = "逐项核验预测与原生计时，缺失的生成或用量字段留空"
        audit["groups"][key] = {
            "diagnosis": note,
            "rounds": dict(counts),
            "evidence": proofs,
            "metrics": delta,
            "conflicts": issues,
            "tokenizer": entry.get("tokenizer"),
        }
    if any(g["conflicts"] for g in audit["groups"].values()):
        return "指标冲突"
    obj = dict(**identity, datasets={**prior, **entries})
    digest = store.save(canonical_manifest(obj))["sha256"]
    same = index.get(rid) == digest
    index[rid] = digest
    if same or (
        prior and all(not m["restored"] for g in audit["groups"].values() for m in g["metrics"])
    ):
        return "无需变更"
    partial = any(
        m["expected"] and m["observed"] < m["expected"]
        for g in audit["groups"].values()
        for m in g["metrics"]
    )
    return "部分恢复" if partial else "完整恢复"


async def scan(settings, options):
    if settings.environment not in ("development", "test"):
        raise ValueError("Local development or test only")
    if options.audit_output and Path(options.audit_output).suffix.lower() != ".json":
        raise ValueError("Audit file must have .json extension")
    tokens = bindings(options.tokenizer_map)
    base = options.base_index or settings.process_backfill_sha256
    if options.verify_index and not options.enrich_existing and not options.base_index:
        base = options.verify_index
    engine, sessions = create_database(settings)
    query = (
        select(EvaluationReport, EvaluationRun, RunSnapshot)
        .outerjoin(EvaluationRun, EvaluationRun.id == EvaluationReport.run_id)
        .outerjoin(RunSnapshot, RunSnapshot.run_id == EvaluationReport.run_id)
        .order_by(EvaluationReport.id)
    )
    try:
        with closing(storage(settings)) as client:
            store = Staged(settings, client)
            index = dict(store.read(base)) if base else {}
            reports = []
            async with sessions() as session, session.begin():
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
                for row in await session.execute(query):
                    r = row[0]
                    audit = {
                        "id": str(r.id),
                        "version": r.version,
                        "sha256": r.sha256,
                        "validity": r.validity,
                        "review_status": r.review_status,
                        "score_sha256": hashlib.sha256(canonical_manifest(r.summary)).hexdigest(),
                        "accuracy": r.summary.get("accuracy"),
                        "groups": {},
                    }
                    try:
                        status = await inspect_report(
                            session, store, row, index, options, tokens, audit
                        )
                    except ClientError as exc:
                        if exc.response["Error"]["Code"] not in ("404", "NoSuchKey"):
                            raise
                        status = "证据对象缺失"
                    except (ValueError, KeyError, TypeError, AttributeError) as exc:
                        status = "证据校验失败"
                        audit["error"] = type(exc).__name__
                    audit["status"] = status
                    reports.append(audit)
            counts = Counter(r["status"] for r in reports)
            allowed = {"未执行或没有可核验尝试", "部分恢复", "完整恢复", "无需变更"}
            safe = (
                bool(index)
                and all(
                    r["status"] in allowed
                    or (
                        r["id"] not in index
                        and r["status"] in ("原报告对象缺失", "模拟或未核验来源", "性能测评不适用")
                    )
                    for r in reports
                )
                and set(index) <= {r["id"] for r in reports}
            )
            digest = store.save(canonical_manifest(index))["sha256"]
            if options.verify_index and options.verify_index != digest:
                safe = False
            if safe and (options.apply or options.verify_index):
                store.flush(options.verify_index)
            result = {
                "base": base,
                "sha256": digest,
                "counts": counts,
                "approved": safe,
                "indexed": len(index),
                "created": store.created,
            }
            print(json.dumps(result, ensure_ascii=False))
            if options.audit_output:
                export(options.audit_output, dict(**result, reports=reports))
            return safe
    finally:
        await engine.dispose()
