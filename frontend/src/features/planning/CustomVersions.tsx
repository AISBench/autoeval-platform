import { useEffect, useState } from "react";
import { apiGetOptions, apiPost } from "../../shared/api";
import type { components } from "../../shared/types/api";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import type { Config } from "../evaluation/types";

type Resolved = components["schemas"]["ResolvedDataset"];
export type CustomSource = { id: string; name: string; versionLabel?: string; scope?: string };
export type Sources = Record<string, CustomSource>;
export function datasetSources(source: Omit<CustomSource, "scope">, datasets: string[], scopes: Record<string, string> = {}): Sources {
  return Object.fromEntries(datasets.map(dataset => [dataset, {...source, scope: scopes[dataset]}]));
}

type Resolution = { row?: Resolved; error?: string };

export function useVersionResolution(sources: Sources, target: string, revision: string | undefined, resources: string[]) {
  const [reply, setReply] = useState<{key: string; rows: Record<string, Resolution>}>();
  const versions = [...new Set(Object.values(sources).map(s => s.id))].sort();
  const key = JSON.stringify({versions, target, revision, resources});
  useEffect(() => {
    const request = JSON.parse(key) as {versions: string[]; target: string; resources: string[]};
    if (!request.target || !request.versions.length) return;
    const controller = new AbortController();
    const rows: Record<string, Resolution> = {};
    Promise.all(request.versions.map(async id => {
      try {
        const result = await apiPost<Resolved[]>("/planning/resolve-custom-config", {
          target_id: request.target, config_version_id: id, resource_ids: request.resources,
        }, undefined, controller.signal);
        for (const row of result) rows[id + "/" + row.dataset] = {row};
      } catch (error) {
        rows[id] = {error: error instanceof Error ? error.message : "执行配置解析失败"};
      }
    })).then(() => { if (!controller.signal.aborted) setReply({key, rows}); });
    return () => controller.abort();
  }, [key]);
  const result: Record<string, Resolution> = {};
  if (reply?.key === key) {
    for (const [dataset, source] of Object.entries(sources)) {
      result[dataset] = reply.rows[source.id + "/" + dataset] ?? reply.rows[source.id] ?? {error: "该版本缺少所选数据集"};
    }
  }
  return result;
}

export function CustomVersionPicker({modelId, enabled, onApply}: {
  modelId?: string; enabled: string[]; onApply: (version: Config) => void;
}) {
  const [open, setOpen] = useState(false);
  const [rows, setRows] = useState<Config[]>([]);
  const [id, setId] = useState("");
  const [message, setMessage] = useState("");
  useEffect(() => {
    if (!open || !modelId) return;
    const controller = new AbortController();
    setRows([]); setId(""); setMessage("正在读取配置版本…");
    apiGetOptions<Config[]>("/test-configs?model_asset_id=" + encodeURIComponent(modelId), controller.signal)
      .then(result => { if (!controller.signal.aborted) {
        setRows(result.data); setMessage(result.data.length ? "" : "该模型暂无已绑定版本，请在测评配置中补全。");
      }}).catch(error => { if (!controller.signal.aborted) setMessage(error.message); });
    return () => controller.abort();
  }, [open, modelId]);
  const version = rows.find(r => r.id === id && r.model_asset_id === modelId);
  const datasets = Object.keys(version?.items || {});
  const conflicts = datasets.filter(d => enabled.includes(d));
  return <ManagementDrawer title="载入自定义版本" open={open} onOpenChange={setOpen}>
    {!modelId ? <p>请先选择模型服务。</p> : <>
      <label>配置版本<select aria-label="配置版本" value={id} onChange={e => setId(e.target.value)}>
        <option value="">请选择具体版本</option>
        {rows.map(r => <option key={r.id} value={r.id}>{r.display_name} · {r.version_label} · {r.id.slice(0, 8)}</option>)}
      </select></label>
      {message && <p role="status">{message}</p>}
      <a className="link" href="#config/legacy">查看并补全未绑定模型的历史版本</a>
      {version && <p>载入 {datasets.join("、")}{conflicts.length > 0 && "。将替换已选择的 " + conflicts.join("、")}</p>}
      <button type="button" className="primary" disabled={!version} onClick={() => {
        if (version) { onApply(version); setOpen(false); }
      }}>{conflicts.length ? "确认替换并载入" : "载入版本"}</button>
    </>}
  </ManagementDrawer>;
}
