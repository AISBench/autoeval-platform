import { LockKeyhole, Pencil, Search } from "lucide-react";
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { apiGetOptions, apiPost } from "../../shared/api";
import type { components } from "../../shared/types/api";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import type { Config, Target } from "../evaluation/types";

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

type PickerProps = {
  service?: Target;
  enabled: string[];
  onApply: (version: Config) => void;
  snapshots: (query: string) => ReactNode;
};

// 编辑时暂时收起抽屉，返回后只预选版本，等用户确认载入。
export const PickerEditContext = createContext<{
  editing: boolean;
  versionId: string;
  saved: boolean;
  clear: () => void;
} | null>(null);

function ParameterPreview({ values }: { values: Record<string, unknown> }) {
  const fields = [
    ["输出上限", values.output != null ? String(values.output) + " tokens" : null],
    ["温度", values.temperature], ["Top P", values.top_p], ["默认并发", values.concurrency],
  ];
  return <dl className="custom-preview">
    {fields.map(([key, value]) => value != null &&
      <div key={String(key)}><dt>{String(key)}</dt><dd>{String(value)}</dd></div>)}
  </dl>;
}

function CustomOptions({service, enabled, onApply, query, close}: Omit<PickerProps, "snapshots"> & {
  query: string; close: () => void;
}) {
  const modelId = service?.model_id;
  const edit = useContext(PickerEditContext);
  const [rows, setRows] = useState<Config[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [selectedId, setSelectedId] = useState(edit?.versionId || "");
  const [selectedIds, setSelectedIds] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!modelId) return;
    const controller = new AbortController();
    apiGetOptions<Config[]>("/test-configs?model_asset_id=" + encodeURIComponent(modelId), controller.signal)
      .then(result => {
        if (!controller.signal.aborted) setRows(result.data.filter(row =>
          row.kind === "custom" && row.model_asset_id === modelId));
      }).catch(err => { if (!controller.signal.aborted) setError(err.message); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [modelId]);

  const groups = new Map<string, Config[]>();
  for (const row of rows) {
    if (![row.display_name, row.version_label, ...Object.keys(row.items)].join(" ").toLowerCase().includes(query)) continue;
    const versions = groups.get(row.config_key);
    if (versions) versions.push(row);
    else groups.set(row.config_key, [row]);
  }
  const choices = Array.from(groups, ([key, versions]) => {
    versions.sort((a, b) => b.version - a.version);
    const row = versions.find(v => v.id === (selectedIds[key] ?? edit?.versionId)) || versions[0];
    const datasets = Object.keys(row.items);
    const unavailable = datasets.some(d => row.manifests?.[d]?.archived) ? "清单已归档，请另存新版本"
      : !datasets.length || datasets.some(d => !row.profile_bindings?.[d] || !row.standard_inputs?.[d] || !row.manifests?.[d])
        ? "请先补全执行绑定" : "";
    return { key, versions, row, datasets, unavailable };
  });
  const selected = choices.find(item => item.row.id === selectedId && !item.unavailable);
  const conflicts = selected?.datasets.filter(d => enabled.includes(d)) || [];
  const message = !modelId ? "请先选择模型服务。" : loading ? "正在读取配置版本…" :
    error || (!choices.length ? query ? "没有匹配的配置版本。" : "当前模型暂无已绑定的自定义配置。" : "");

  return <>
    <div className="custom-options" role="radiogroup" aria-label="自定义配置版本">
      {message && <p role={error ? "alert" : "status"}>{message}</p>}
      {edit?.saved && selectedId === edit.versionId && !query && !loading && !error && <p role="status">
        {rows.some(row => row.id === edit.versionId)
          ? "已保存新版本，请确认后载入。"
          : "新版本已保存，当前模型服务下不可用。请切换到对应的模型服务。"}
      </p>}
      {choices.map(({key, versions, row, datasets, unavailable}) => {
        const checked = selected?.row.id === row.id;
        return <section key={key} className="custom-choice" data-selected={checked}>
          <div className="custom-choice-header">
            <label>
              <input type="radio" name="custom-version" checked={checked} disabled={!!unavailable}
                onChange={() => {
                  setSelectedIds(ids => ({...ids, [key]: row.id}));
                  setSelectedId(row.id);
                }} aria-label={row.display_name} />
              <strong>{row.display_name}</strong>
            </label>
            <select value={row.id} aria-label={row.display_name + "版本"} onChange={e => {
              setSelectedIds(ids => ({...ids, [key]: e.target.value}));
              setSelectedId(e.target.value);
            }}>
              {versions.map(v => <option key={v.id} value={v.id}>{v.version_label}</option>)}
            </select>
            <a className="custom-choice-edit" href={"#config/edit/" + encodeURIComponent(row.id)}
              title={`编辑「${row.display_name}」的 ${row.version_label} 版本`}>
              <Pencil size={15} aria-hidden="true" />编辑配置
            </a>
          </div>
          {datasets.map(d => {
            const manifest = row.manifests?.[d];
            return <div key={d} className="custom-choice-data">
              <div title={manifest?.name}>
                <LockKeyhole size={15} aria-label="固定清单" />
                {d} · {manifest?.scope === "full" ? "全量" : manifest?.scope === "lite" ? "Lite" : "待补全"}
                {manifest && " · " + manifest.sample_count + " 个样本"}
                {checked && manifest && <small>{manifest.name}</small>}
              </div>
              {checked && <ParameterPreview values={row.items[d]} />}
            </div>;
          })}
          {unavailable && <small className="muted">{unavailable}</small>}
        </section>;
      })}
    </div>
    <a className="link" href="#config/legacy">查看并补全历史配置 ↗</a>
    <footer className="custom-choice-footer">
      <span role="status">{conflicts.length ? "将替换已选择的 " + conflicts.join("、") :
        selected ? "将载入 " + selected.datasets.length + " 个数据集" : "请选择一个配置版本"}</span>
      <button type="button" onClick={close}>取消</button>
      <button type="button" className="primary" disabled={!selected}
        onClick={() => { if (selected) { onApply(selected.row); close(); } }}>
        {conflicts.length ? "确认替换并载入" : "载入所选配置"}
      </button>
    </footer>
  </>;
}

export function CustomVersionPicker({service, enabled, onApply, snapshots}: PickerProps) {
  const edit = useContext(PickerEditContext);
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState("自定义配置");
  const [search, setSearch] = useState("");
  const query = search.trim().toLowerCase();
  useEffect(() => { if (edit?.saved) setSearch(""); }, [edit?.saved]);
  const changeOpen = (value: boolean) => {
    edit?.clear();
    setOpen(value);
    setTab("自定义配置");
    setSearch("");
  };
  return <ManagementDrawer title="选择配置" open={open && !edit?.editing} onOpenChange={changeOpen}>
    <section className="configuration-picker">
      <div className="picker-service"><span className="muted">当前模型服务</span> {service?.service_name || service?.remote_model || "未选择"}</div>
      <div className="tabs configuration-tabs" role="tablist" aria-label="配置来源">
        {["自定义配置", "执行快照"].map(name => <button key={name} type="button" role="tab"
          aria-selected={tab === name} className={tab === name ? "active" : ""}
          onClick={() => { setTab(name); setSearch(""); }}>{name}</button>)}
      </div>
      <div className="picker-search">
        <Search size={18} aria-hidden="true"/>
        <input type="search" aria-label="搜索配置名称或版本" placeholder="搜索配置名称或版本" value={search} onChange={e => setSearch(e.target.value)} />
      </div>
      {tab === "自定义配置" ? <CustomOptions key={service?.model_id} service={service} enabled={enabled}
        query={query} onApply={onApply} close={() => changeOpen(false)}/> : snapshots(query)}
    </section>
  </ManagementDrawer>;
}
