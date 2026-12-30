import { useEffect, useState } from "react";
import { apiGetOptions } from "../../shared/api";
import type { components } from "../../shared/types/api";
import type { Param, VersionBinding } from "../evaluation/types";

type Model = { id: string; name: string; model_id: string };
type Input = components["schemas"]["StandardOption"];
type Rule = { tool?: { family?: string }; id: string; profile_key: string; version: string; dataset_name: string;
  full_manifest_id: string; lite_manifest_id?: string };
type Manifest = { id: string; manifest_key: string; dataset_version_id: string; sample_count: number; scope: string };

export function SharedModel({ binding, onChange, count, disabled }: {
  binding: VersionBinding; onChange: (binding: VersionBinding) => void; count: number; disabled: boolean;
}) {
  const [models, setModels] = useState<Model[]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    apiGetOptions<Model[]>("/models", controller.signal)
      .then(({data}) => { if (!controller.signal.aborted) setModels(data); })
      .catch(err => { if (!controller.signal.aborted) setError(err.message); });
    return () => controller.abort();
  }, []);
  return <div className="config-shared-model">
    <label>
      <span>配置所属模型</span>
      <select aria-label="配置所属模型" aria-describedby="shared-model-hint" value={binding.modelId}
        disabled={disabled || !models.length} onChange={e => {
          const model = models.find(m => m.id === e.target.value);
          onChange({...binding, modelId: model?.id || "", modelKey: model?.model_id});
        }}>
        <option value="">请选择配置所属模型</option>
        {models.map(m => <option key={m.id} value={m.id}>{m.name} · {m.model_id}</option>)}
      </select>
    </label>
    <small id="shared-model-hint" className="muted">所选 {count} 个数据集共用此模型。切换模型时保留兼容的执行绑定。</small>
    {error && <p role="alert">{error}</p>}
  </div>;
}

type Catalog = { inputs: Input[]; manifests: Manifest[]; rules: Record<string, Rule[]> };

// 按所选数据集校验整版绑定。切换模型时保留原始选择，只有当前模型可用的选项能显示和提交。
export function useBindingOptions(datasets: string[], binding: VersionBinding, params: Record<string, Param>) {
  const modelId = datasets.length ? binding.modelId : "";
  const inputIds = [...new Set(datasets.map(d => binding.standards[d]).filter(Boolean))].sort().join(",");
  const key = modelId + "/" + inputIds;
  const [result, setResult] = useState<{key: string; catalog?: Catalog; error?: string}>();
  useEffect(() => {
    if (!modelId) { setResult(undefined); return; }
    const controller = new AbortController();
    const signal = controller.signal;
    const filter = "model_asset_id=" + encodeURIComponent(modelId);
    Promise.all([
      apiGetOptions<Input[]>("/test-configs/standard-options?" + filter, signal),
      apiGetOptions<Manifest[]>("/dataset-manifests", signal),
    ]).then(async ([inputs, manifests]) => {
      const validIds = inputIds.split(",").filter(id => inputs.data.some(input => input.id === id));
      const rules = await Promise.all(validIds.map(async id => {
        const path = "/profiles?standard_input_id=" + encodeURIComponent(id) + "&" + filter;
        return [id, (await apiGetOptions<Rule[]>(path, signal)).data] as const;
      }));
      if (!signal.aborted) setResult({key, catalog: {
        inputs: inputs.data, manifests: manifests.data, rules: Object.fromEntries(rules),
      }});
    }).catch(err => { if (!signal.aborted) setResult({key, error: err.message}); });
    return () => controller.abort();
  }, [modelId, inputIds, key]);
  const current = result?.key === key ? result : undefined;
  const options = Object.fromEntries(datasets.map(dataset => [
    dataset, datasetOptions(current?.catalog, binding, dataset, params[dataset]?.scope),
  ]));
  const missing = datasets.filter(d => !options[d].manifest);
  return {options, missing, loading: !!modelId && !current, error: current?.error};
}

function datasetOptions(catalog: Catalog | undefined, binding: VersionBinding, dataset: string, scope?: string) {
  const canonical = dataset === "GPQA_Diamond" ? "GPQA" : dataset;
  const benchmark = canonical === "GPQA" ? "GPQA_Diamond" : canonical;
  const inputs = catalog?.inputs.filter(s => s.benchmark === benchmark) || [];
  const input = inputs.find(s => s.id === binding.standards[dataset]);
  const family = input?.subcommand === "pier_agent" ? "pier"
    : input?.subcommand === "harbor_agent" ? "harbor"
    : input?.subcommand === "llm_accuracy" ? "aisbench" : undefined;
  const rules = (input && catalog?.rules[input.id] || []).filter(r =>
    r.dataset_name === canonical && (!family || !r.tool?.family || r.tool.family === family));
  const manifestFor = (r: Rule) => catalog?.manifests.find(m => m.id === (scope === "Lite" ? r.lite_manifest_id : r.full_manifest_id));
  const selected = rules.find(r => r.id === binding.profiles[dataset]);
  const manifest = selected && manifestFor(selected);
  return {inputs, input, family, rules, manifestFor, manifest, scope};
}

export function VersionBindings({ binding, onChange, dataset, options, onDefaults }: {
  onDefaults: (defaults: Record<string, number>, explicit: boolean, pier?: boolean) => void;
  binding: VersionBinding; onChange: (binding: VersionBinding) => void; dataset: string;
  options: ReturnType<typeof datasetOptions>;
}) {
  const {inputs, input, family, rules, manifestFor, manifest, scope} = options;
  const defaults = input?.agent_defaults;
  return <section className="stack dataset-execution-binding"><h4>{dataset} 执行绑定</h4>
      <label>{dataset} 标准输入<select disabled={!inputs.length} aria-label={dataset + " 标准输入"} value={input?.id || ""} onChange={e => {
        const id = e.target.value;
        onChange({...binding, standards: {...binding.standards, [dataset]: id}, profiles: {...binding.profiles, [dataset]: ""}});
        const source = inputs.find(s => s.id === id);
        onDefaults(source?.agent_defaults || {}, false, source?.subcommand === "pier_agent");
      }}>
        <option value="">{inputs.length ? "请选择模型对应的标准版本" : "该模型暂无此数据集的标准输入"}</option>
        {inputs.map(s =>
          <option key={s.id} value={s.id}>{s.source_model} / {s.benchmark}{s.subcommand === "pier_agent" ? " · Pier" : s.subcommand === "harbor_agent" ? " · Harbor" : ""} · {s.revision.slice(0, 12)}</option>)}
      </select></label>
      {family === "pier" && <small>Pier 使用标准输入的模型设置。此处可调整并发数量和数据范围。</small>}
      {defaults && Object.keys(defaults).length > 0 && <div className="inline">
        <small>Agent 固定参数 · {Object.entries(defaults).map(([k, v]) => k + " = " + v).join(" · ")}</small>
        <button className="link" type="button" onClick={() => onDefaults(defaults, true)}>应用固定参数</button>
      </div>}
      <label>{dataset} 执行规则与样本清单<select disabled={!input || !rules.length} aria-label={dataset + " 执行规则与样本清单"} value={manifest ? binding.profiles[dataset] : ""} onChange={e => onChange({...binding, profiles: {...binding.profiles, [dataset]: e.target.value}})}>
        <option value="">请选择已登记的规则和清单</option>
        {rules.map(r => { const m = manifestFor(r); return <option key={r.id} value={r.id} disabled={!m}>
          {r.profile_key} · {r.version} / {m ? m.manifest_key + " · " + m.sample_count + " 个样本" : "无对应清单"}</option>; })}
      </select></label>
      {manifest && <small>{scope} · {manifest.manifest_key} · {manifest.sample_count} 个样本 · 数据版本 {manifest.dataset_version_id.slice(0, 8)}</small>}
  </section>;
}
