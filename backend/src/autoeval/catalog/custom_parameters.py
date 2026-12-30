"""Map versioned user controls into the selected adapter contract."""

from autoeval.catalog.standard_compilation import leaves, merge, validate_config


def agent_settings(params):
    """Only these Agent paths configure model generation."""
    kwargs = params.get("agent_kwargs") or {}
    for path in ("sampling_args", "config.model.model_kwargs"):
        settings = kwargs
        for key in path.split("."):
            settings = settings.get(key) if isinstance(settings, dict) else None
        if isinstance(settings, dict):
            yield path, settings


def agent_defaults(files):
    from autoeval.catalog.standard_compilation import read_repository_config

    params = {}
    for name in ("benchmark_config.json", "standard_config.json"):
        if files.get(name):
            try:
                params = merge(params, read_repository_config(files[name])["params"])
            except (KeyError, TypeError, ValueError):
                # Invalid historical inputs must not hide other selectable versions.
                return {}
    return {
        "output" if key == "max_tokens" else key: values[key]
        for _, values in agent_settings(params)
        for key in ("temperature", "top_p", "max_tokens")
        if type(values.get(key)) in (int, float)
    }


def generation_parameters(config):
    params = config.get("params") or {}
    if config.get("subcommand") == "harbor_agent":
        generation = {}
        for source in [
            params.get("sampling_args"),
            *(settings for _, settings in agent_settings(params)),
            params.get("llm_kwargs"),
        ]:
            if isinstance(source, dict):
                generation.update({k: v for k, v in source.items() if v is not None})
        output = generation.get("max_tokens")
    else:
        generation = (params.get("model_overrides") or {}).get(
            "generation_kwargs", params.get("generation_kwargs", params.get("sampling_args"))
        ) or {}
        output = generation.get("max_tokens", params.get("max_out_len"))
    return {
        "output": output,
        "temperature": generation.get("temperature"),
        "top_p": generation.get("top_p"),
    }


def parameter_overlay(standard, values):
    subcommand = standard["subcommand"]
    if not 1 <= values["concurrency"] <= 256:
        raise ValueError("默认样本并发必须在 1 到 256 之间")
    if subcommand == "pier_agent":
        if values.keys() - {"scope", "concurrency"}:
            raise ValueError("Pier 仅支持样本并发和数据范围，请重新选择标准输入")
        return {"params": {"n_concurrent": values["concurrency"]}}
    if subcommand not in {"harbor_agent", "llm_accuracy"}:
        raise ValueError("该工具不支持自定义参数")
    if not {"output", "temperature", "top_p"} <= values.keys():
        raise ValueError("缺少输出上限或采样参数")
    sampling = {"temperature": values["temperature"], "top_p": values["top_p"]}
    params_in = standard["params"]
    capacity = (params_in.get("model_info") or {}).get("max_output_tokens")
    if isinstance(capacity, int) and values["output"] > capacity:
        raise ValueError("输出上限超过 params.model_info.max_output_tokens")
    if subcommand == "harbor_agent":
        sampling["max_tokens"] = values["output"]
        params = {"llm_kwargs": sampling, "n_concurrent_trials": values["concurrency"]}
        # Agent-specific model settings may independently own these values.
        for path, settings in agent_settings(params_in):
            for field, selected in sampling.items():
                fixed = settings.get(field)
                if fixed is not None and fixed != selected:
                    raise ValueError(
                        f"params.agent_kwargs.{path}.{field} 固定为 {fixed}，"
                        f"与通用参数 {field}={selected} 冲突"
                    )
    else:
        generation_cap = (params_in.get("generation_kwargs") or {}).get("max_tokens")
        if generation_cap is not None and generation_cap != values["output"]:
            raise ValueError("params.generation_kwargs.max_tokens 与通用输出上限冲突")
        params = {
            "max_out_len": values["output"],
            "generation_kwargs": sampling,
            "batch_size": values["concurrency"],
        }
    overlay = {"params": params}
    full = values.get("adapter_input")
    if full is not None:
        fixed, editable, provided = leaves(standard), leaves(overlay), leaves(full)
        for key in sorted(fixed.keys() | provided.keys()):
            if key in editable:
                if key in provided and provided[key] != editable[key]:
                    raise ValueError(f"完整工具参数 {key} 与通用参数冲突")
            elif key not in fixed or key not in provided or provided[key] != fixed[key]:
                raise ValueError(f"自定义版本不支持修改工具字段 {key}")
    return overlay


def apply_custom_parameters(result, standard, values):
    overlay = parameter_overlay(standard, values)
    # Inspect effective startup settings too, including nested Harbor overrides.
    parameter_overlay(result["config"], {k: v for k, v in values.items() if k != "adapter_input"})
    before = leaves(result["config"])
    result["config"] = merge(result["config"], overlay)
    validate_config(result["config"])
    changes = []
    for field, value in leaves(overlay).items():
        if before.get(field) != value:
            changes.append({"field": field, "before": before.get(field), "after": value})
        result["field_sources"][field] = "custom-version"
        parent = field.rsplit(".", 1)[0]
        if result["locked_fields"].get(parent) == {}:
            del result["locked_fields"][parent]
        result["locked_fields"][field] = value
    result["overrides"].extend({**change, "source": "custom-version"} for change in changes)
    return {key: before.get(key) for key in leaves(overlay)}


def custom_conditions(task):
    compiled = task.get("compilation") or {}
    source = compiled.get("custom_version")
    if not source:
        return None
    # Older snapshots can preserve a version ID without its standard values.
    standard = source.get("standard_values")
    if not isinstance(standard, dict) or not isinstance(compiled.get("config"), dict):
        return {**source, "differences_available": False, "differences": []}
    actual = leaves(compiled["config"])
    return {
        **source,
        "differences_available": True,
        "differences": [
            {"field": key, "before": value, "after": actual.get(key)}
            for key, value in standard.items()
            if actual.get(key) != value
        ],
    }
