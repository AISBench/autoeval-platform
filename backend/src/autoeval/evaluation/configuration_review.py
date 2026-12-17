"""Public configuration and sample selection from the original accepted run."""

from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select

from autoeval.catalog.models import DatasetManifest, TestConfigVersion
from autoeval.catalog.standard_inputs import CompilationDisplayName
from autoeval.evaluation.sample_progress import planned_sample_count


class ConfigDifference(BaseModel):
    field: str
    before: object = None
    after: object = None


class ExecutionBinding(BaseModel):
    config_name: str | None
    version_label: str | None
    version_id: str | None
    service_name: str | None
    service_version: str | None
    remote_model: str | None
    standard_input: str | None
    standard_revision: str | None
    manifest_name: str | None
    manifest_id: str | None
    sample_count: int | None


class DatasetConfigDetail(BaseModel):
    binding: ExecutionBinding
    fields: dict[str, int | float | str | None]
    parameters: dict
    differences: list[ConfigDifference]


class RoundDatasetConfig(BaseModel):
    repeat_index: int = 1
    repeat_count: int = 1
    dataset: str | None
    name: str | None
    version: str | None
    selected: list[str]
    dispatched: list[str] | None
    status: str


class FrozenDatasetSelection(BaseModel):
    repeat_index: int = 1
    repeat_count: int = 1
    dataset: str | None
    config_name: str | None
    version_label: str | None
    version_id: str | None
    scope: str | None
    manifest_name: str | None
    manifest_id: str | None
    sample_count: int | None
    output_limit: int | None = None


class FrozenConfigurationReview(BaseModel):
    service_name: str | None
    target_version_id: str | None
    remote_model: str | None
    datasets: list[FrozenDatasetSelection]


async def capture_display_labels(session, tasks):
    """Save presentation fields separately from the planning and dispatch identities."""
    labels = {}
    for task in tasks:
        manifest_id = task.get("manifest_id")
        if not manifest_id:
            continue
        manifest_name = await session.scalar(
            select(DatasetManifest.manifest_key).where(DatasetManifest.id == manifest_id)
        )
        config_name = None
        if task.get("compilation_id") and not task["compilation"].get("custom_version"):
            config_name = await session.scalar(
                select(CompilationDisplayName.name).where(
                    CompilationDisplayName.compilation_id == task["compilation_id"]
                )
            )
        labels[task["dataset"]] = {"manifest_name": manifest_name, "config_name": config_name}
    return labels


def dataset_selection(task, labels):
    compiled = task.get("compilation") or {}
    custom = compiled.get("custom_version") or {}
    standard = task.get("standard_baseline_source") or {}
    source_name = " / ".join(
        filter(None, (standard.get("source_model"), standard.get("benchmark")))
    )
    samples = task.get("samples")
    return FrozenDatasetSelection(
        dataset=task.get("dataset"),
        repeat_index=task.get("repeat_index", 1),
        repeat_count=task.get("repeat_count", 1),
        output_limit=generation_fields(task)["output_limit"],
        config_name=custom.get("name") or labels.get("config_name") or source_name or None,
        version_label=(
            custom.get("version_label")
            or compiled.get("standard_version_name")
            or compiled.get("source_revision")
            or standard.get("revision")
            or compiled.get("template_version")
        ),
        version_id=custom.get("id") or task.get("compilation_id"),
        scope=task.get("subset_scope"),
        manifest_name=labels.get("manifest_name"),
        manifest_id=task.get("manifest_id"),
        sample_count=len(samples) if isinstance(samples, list) else None,
    )


async def configuration_review(session, snapshot):
    body = snapshot.canonical_body
    inputs = body.get("inputs") or {}
    rows = []
    if body.get("task_type") != "performance" and not inputs.get("performance"):
        labels = body.get("dataset_display_labels") or {}
        if "tasks" in inputs:
            rows = [
                dataset_selection(t, labels.get(t.get("dataset"), {}))
                for t in inputs["tasks"]
                if (t.get("compilation", {}).get("config") or {}).get("subcommand")
                not in {"llm_perf", "agentx"}
            ]
        elif body.get("config_version_id") or body.get("manifest_id"):
            # Legacy single-dataset submissions pinned a TestConfigVersion and its content hash.
            config = None
            try:
                config_id = UUID(str(body.get("config_version_id")))
            except ValueError:
                config_id = None
            if config_id and body.get("config_sha256"):
                config = await session.scalar(
                    select(TestConfigVersion).where(
                        TestConfigVersion.id == config_id,
                        TestConfigVersion.content_hash == body["config_sha256"],
                    )
                )
            dataset = body.get("dataset_key")
            if not dataset and snapshot.schema_version in {"gpqa-cli.v1", "gpqa-run.v1"}:
                dataset = "GPQA"
            rows.append(
                FrozenDatasetSelection(
                    dataset=dataset,
                    output_limit=(body.get("parameters") or {}).get("output"),
                    config_name=config.display_name if config else None,
                    version_label=config.version_label if config else None,
                    version_id=body.get("config_version_id"),
                    scope=(body.get("parameters") or {}).get("scope"),
                    manifest_id=body.get("manifest_id"),
                    manifest_name=body.get("manifest_name"),
                    sample_count=planned_sample_count(body),
                )
            )
    return FrozenConfigurationReview(
        service_name=body.get("service_name"),
        target_version_id=body.get("target_version_id") or body.get("target_id"),
        remote_model=body.get("remote_model"),
        datasets=rows,
    )


def generation_fields(task):
    config = (task.get("compilation") or {}).get("config") or {}
    params = config.get("params") or {}
    agent = config.get("subcommand") == "harbor_agent"
    if agent:
        # AutomationBench stores its sampling defaults on the agent. Console
        # overrides may specify just one field, including a zero temperature.
        sampling = (params.get("agent_kwargs") or {}).get("sampling_args")
        generation = dict(sampling) if isinstance(sampling, dict) else {}
        generation.update(
            {k: v for k, v in (params.get("llm_kwargs") or {}).items() if v is not None}
        )
        limit = generation.get("max_tokens")
    else:
        generation = (params.get("model_overrides") or {}).get(
            "generation_kwargs", params.get("generation_kwargs")
        ) or {}
        limit = generation.get("max_tokens", params.get("max_out_len"))
    tool = task.get("tool") or {}
    return {
        "output_limit": limit,
        "temperature": generation.get("temperature"),
        "top_p": generation.get("top_p"),
        "concurrency": task.get("concurrency"),
        "attempts": task.get("attempts"),
        "tool": tool.get("family") or config.get("tool"),
        "revision": tool.get("revision"),
    }


def _private_parameter(name):
    # Headers and environment variables can also be arrays of opaque strings.
    # Hide the whole container, including aliases such as extraHeaders and verifier_env.
    key = "".join(c for c in name.casefold() if c.isalnum())
    return (
        key in {"apibase", "url", "baseurl", "token", "key"}
        or key.endswith(("env", "headers"))
        or any(
            part in key
            for part in (
                "secret",
                "password",
                "credential",
                "apikey",
                "authorization",
                "accesstoken",
                "apitoken",
                "authtoken",
                "privatekey",
                "environment",
            )
        )
    )


def public_parameters(value):
    if isinstance(value, list):
        return [public_parameters(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        name: "已隐藏" if _private_parameter(name) else public_parameters(item)
        for name, item in value.items()
    }
