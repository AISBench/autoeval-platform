import { useEffect, useState } from "react";
import { apiGetOptions } from "../../shared/api";
import type { components } from "../../shared/types/api";
import type { VersionBinding } from "../evaluation/types";

type Model = { id: string; name: string; model_id: string };
type Input = components["schemas"]["StandardOption"];
type Rule = { tool?: { family?: string }; id: string; profile_key: string; version: string; dataset_name: string;
  full_manifest_id: string; lite_manifest_id?: string };
type Manifest = { id: string; manifest_key: string; dataset_version_id: string; sample_count: number; scope: string };

export function VersionBindings({ binding, onChange, dataset, scope, onDefaults }: {
  onDefaults: (defaults: Record<string, number>, explicit: boolean, pier?: boolean) => void;
  binding: VersionBinding; onChange: (binding: VersionBinding) => void; dataset: string; scope?: string;
}) {
  const [catalog, setCatalog] = useState<{modelId: string; inputId?: string; models: Model[]; inputs: Input[]; rules: Rule[]; manifests: Manifest[]}>();
  const [error, setError] = useState("");
  const inputId = binding.standards[dataset];
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    Promise.all([
      apiGetOptions<Model[]>("/models", controller.signal),
      apiGetOptions<Input[]>("/test-configs/standard-options" + (binding.modelId ? "?model_asset_id=" + encodeURIComponent(binding.modelId) : ""), controller.signal),
      apiGetOptions<Rule[]>("/profiles" + (inputId && binding.modelId ? "?standard_input_id=" + encodeURIComponent(inputId) + "&model_asset_id=" + encodeURIComponent(binding.modelId) : ""), controller.signal),
      apiGetOptions<Manifest[]>("/dataset-manifests", controller.signal),
    ]).then(([models, inputs, rules, manifests]) => setCatalog({
      modelId: binding.modelId, inputId, models: models.data, inputs: inputs.data, rules: rules.data, manifests: manifests.data,
    })).catch(err => { if (!controller.signal.aborted) setError(err.message); });
    return () => controller.abort();
  }, [binding.modelId, inputId]);
  const canonical = dataset === "GPQA_Diamond" ? "GPQA" : dataset;
  const inputs = catalog?.modelId === binding.modelId ? catalog.inputs : [];
  const input = inputs.find(s => s.id === inputId);
  const family = input?.subcommand === "pier_agent" ? "pier"
    : input?.subcommand === "harbor_agent" ? "harbor"
    : input?.subcommand === "llm_accuracy" ? "aisbench" : undefined;
  const rules = catalog && catalog.modelId === binding.modelId && catalog.inputId === inputId
    ? catalog.rules.filter(r => r.dataset_name === canonical && (!family || !r.tool?.family || r.tool.family === family)) : [];
  const manifestFor = (r: Rule) => catalog?.manifests.find(m => m.id === (scope === "Lite" ? r.lite_manifest_id : r.full_manifest_id));
  const defaults = input?.agent_defaults;
  const selected = rules.find(r => r.id === binding.profiles[dataset]);
  const manifest = selected && manifestFor(selected);
  return <section className="card stack"><h4>控制台执行绑定</h4>
    {error && <p role="alert">{error}</p>}
    <label>配置所属模型<select aria-label="配置所属模型" value={binding.modelId} onChange={e => onChange({modelId: e.target.value, modelKey: catalog?.models.find(m => m.id === e.target.value)?.model_id, standards: {}, profiles: {}})}>
      <option value="">请选择配置所属模型</option>
      {catalog?.models.map(m => <option key={m.id} value={m.id}>{m.name} · {m.model_id}</option>)}
    </select></label>
    {binding.modelId && dataset && <>
      <label>{dataset} 标准输入<select disabled={!inputs.length} aria-label={dataset + " 标准输入"} value={binding.standards[dataset] || ""} onChange={e => {
        const id = e.target.value;
        onChange({...binding, standards: {...binding.standards, [dataset]: id}, profiles: {...binding.profiles, [dataset]: ""}});
        const source = inputs.find(s => s.id === id);
        onDefaults(source?.agent_defaults || {}, false, source?.subcommand === "pier_agent");
      }}>
        <option value="">请选择模型对应的标准版本</option>
        {inputs.filter(s => s.benchmark === (canonical === "GPQA" ? "GPQA_Diamond" : canonical)).map(s =>
          <option key={s.id} value={s.id}>{s.source_model} / {s.benchmark}{s.subcommand === "pier_agent" ? " · Pier" : s.subcommand === "harbor_agent" ? " · Harbor" : ""} · {s.revision.slice(0, 12)}</option>)}
      </select></label>
      {family === "pier" && <small>Pier 使用标准输入的模型设置。此处可调整并发数量和数据范围。</small>}
      {defaults && Object.keys(defaults).length > 0 && <div className="inline">
        <small>Agent 固定参数 · {Object.entries(defaults).map(([k, v]) => k + " = " + v).join(" · ")}</small>
        <button className="link" type="button" onClick={() => onDefaults(defaults, true)}>应用固定参数</button>
      </div>}
      <label>{dataset} 执行规则与样本清单<select disabled={!inputId || !rules.length} aria-label={dataset + " 执行规则与样本清单"} value={binding.profiles[dataset] || ""} onChange={e => onChange({...binding, profiles: {...binding.profiles, [dataset]: e.target.value}})}>
        <option value="">请选择已登记的规则和清单</option>
        {rules.map(r => { const m = manifestFor(r); return <option key={r.id} value={r.id} disabled={!m}>
          {r.profile_key} · {r.version} / {m ? m.manifest_key + " · " + m.sample_count + " 个样本" : "无对应清单"}</option>; })}
      </select></label>
      {manifest && <small>{scope} · {manifest.manifest_key} · {manifest.sample_count} 个样本 · 数据版本 {manifest.dataset_version_id.slice(0, 8)}</small>}
    </>}
  </section>;
}
