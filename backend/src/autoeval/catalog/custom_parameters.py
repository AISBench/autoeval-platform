"""Map versioned user controls into the two supported adapter contracts."""

from autoeval.catalog.standard_compilation import leaves, merge, validate_config


def parameter_overlay(standard, values):
    agent = standard["subcommand"] == "harbor_agent"
    if not 1 <= values["concurrency"] <= 256:
        raise ValueError("默认样本并发必须在 1 到 256 之间")
    sampling = {"temperature": values["temperature"], "top_p": values["top_p"]}
    params_in = standard["params"]
    capacity = (params_in.get("model_info") or {}).get("max_output_tokens")
    if isinstance(capacity, int) and values["output"] > capacity:
        raise ValueError("输出上限超过 params.model_info.max_output_tokens")
    if agent:
        sampling["max_tokens"] = values["output"]
        params = {"llm_kwargs": sampling, "n_concurrent_trials": values["concurrency"]}
        # Agent-specific model settings may independently own these values.
        paths = leaves(standard["params"].get("agent_kwargs") or {})
        for path, value in paths.items():
            field = path.split(".")[-1]
            if field in sampling and sampling[field] != value:
                raise ValueError(f"params.agent_kwargs.{path} 与通用参数 {field} 冲突")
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
    parameter_overlay(result["config"], {**values, "adapter_input": None})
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
    actual = leaves(compiled["config"])
    return {
        **source,
        "differences": [
            {"field": key, "before": value, "after": actual.get(key)}
            for key, value in source["standard_values"].items()
            if actual.get(key) != value
        ],
    }
