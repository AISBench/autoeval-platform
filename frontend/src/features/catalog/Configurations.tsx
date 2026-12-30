import { useEffect, useState } from "react";
import { apiGetOptions, apiPost } from "../../shared/api";
import { PageNumbers } from "../../shared/ui/PageNumbers";
import { CustomConfigRow } from "./CustomConfigRow";
import { useProfiles } from "./useProfiles";
import { CustomAdapterEditor } from "./CustomAdapterEditor";
import { StandardInputs } from "./StandardInputs";
import { Note } from "../../shared/ui/Note";
import { ConfigurationDrawer } from "../../shared/ui/ConfigurationDrawer";
import type { components } from "../../shared/types/api";
import type { ConfigLaunch, Param, Profile, VersionBinding } from "../evaluation/types";
import { baseParams } from "../evaluation/logic";
import { DatasetTree } from "./datasetTree";
import { SharedModel, useBindingOptions, VersionBindings } from "./VersionBindings";
import { ParameterCards } from "./parameterCards";

function nextVersionName(target?: Profile) {
  if (!target) return "";
  const used = new Set(target.versions);
  let version = (target.persistedVersion ?? target.versions.length) + 1;
  while (used.has("v" + version)) version++;
  return "v" + version;
}

export function Configurations({ legacy = false, editVersionId, onFinishEdit, go, notify, owner, onOwnerChange, onLaunch }: {
  legacy?: boolean;
  editVersionId: string;
  onFinishEdit: (savedId?: string) => void;
  onLaunch: (config: ConfigLaunch) => void;
  go: (p: string) => void;
  notify: (s: string) => void;
  owner: string;
  onOwnerChange: (value: string) => void;
}) {
  const [profiles, setProfiles, profileStatus] = useProfiles(owner === "mine");
  const [catalogNames, setCatalogNames] = useState<string[]>([]);
  const [catalogError, setCatalogError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    apiGetOptions<{benchmark: string}[]>("/test-configs/standard-options", controller.signal).then(({data}) => setCatalogNames([...new Set(data.map(row => row.benchmark === "GPQA_Diamond" ? "GPQA" : row.benchmark))])).catch(() => { if (!controller.signal.aborted) setCatalogError("AISBench 数据集目录加载失败，请重新打开页面。"); });
    return () => controller.abort();
  }, []);
  const [kind, setKind] = useState(legacy || editVersionId ? "自定义配置" : "标准配置");
  const [unboundOnly, setUnboundOnly] = useState(legacy);
  const [officialVersion, setOfficialVersion] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(5);
  const [query, setQuery] = useState("");
  const [versions, setVersions] = useState<Record<string, string>>({});
  const [editing, setEditing] = useState<Profile | null>(null);
  const [active, setActive] = useState("GPQA");
  const [params, setParams] = useState<Record<string, Param>>({});
  const [configName, setConfigName] = useState("");
  const [versionName, setVersionName] = useState("");
  const [saveTo, setSaveTo] = useState("新建配置");
  const [binding, setBinding] = useState<VersionBinding>({modelId: "", standards: {}, profiles: {}});
  const bindings = useBindingOptions(editing && !editing.official ? editing.items : [], binding, params);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  useEffect(() => setSaveError(""), [binding, params, versionName, saveTo, editing?.items]);
  const [add, setAdd] = useState(false);
  const [picked, setPicked] = useState<string[]>([]);
  const [catalog, setCatalog] = useState("");
  const [catalogMode, setCatalogMode] = useState("全量");
  const customProfiles = profiles.filter(p => !p.official);
  const nameCounts = new Map<string, number>();
  for (const p of customProfiles) nameCounts.set(p.name, (nameCounts.get(p.name) ?? 0) + 1);
  const target = saveTo === "新建配置" ? undefined : customProfiles.find(p => p.id === saveTo);
  const suggestedVersion = nextVersionName(target);
  const versionLabel = versionName.trim() || suggestedVersion;
  const standardVersions = Array.from(new Set(
    profiles.filter((p) => p.official).flatMap((p) => p.versions),
  ));
  const currentOfficialVersion = standardVersions.includes(officialVersion)
    ? officialVersion
    : standardVersions[0] || "";
  const officialRows = profiles.filter((p) => p.official && p.versions.includes(currentOfficialVersion));
  // “只看我”由后端在分页前过滤（见 useProfiles），这里只做名称搜索。
  const customRows = customProfiles.map(p => unboundOnly ? {
    ...p, versions: p.versions.filter(v => !p.versionMeta?.[v]?.binding?.modelId),
  } : p).filter(p => p.versions.length);
  const filtered = (kind === "历史标准配置" ? officialRows : customRows)
    .filter((p) => [p.name, p.source, p.model, p.modelId].join(" ").toLowerCase().includes(query.toLowerCase()));
  const pageCount = Math.max(1, Math.ceil(filtered.length / pageSize));
  const currentPage = Math.min(page, pageCount);
  useEffect(() => setPage(1), [kind, currentOfficialVersion, query, owner]);

  function versionFor(p: Profile) {
    const stored = versions[p.id];
    if (p.official) return currentOfficialVersion;
    return stored && p.versions.includes(stored) ? stored : p.versions[0];
  }

  const open = (p: Profile, selectedVersion = versionFor(p)) => {
    const values = structuredClone(p.data?.[selectedVersion]) || Object.fromEntries(p.items.map((d, i) => [d, baseParams(i)]));
    const items = Object.keys(values);
    setEditing({ ...p, items });
    setActive(items[0] || "GPQA");
    setParams(values);
    setBinding(p.versionMeta?.[selectedVersion]?.binding || {modelId: "", standards: {}, profiles: {}});
    setVersionName("");
    setConfigName("");
    setSaveTo(!p.official && p.id !== "new" ? p.id : "新建配置");
  };

  const linkedProfile = editVersionId ? customProfiles.find(p =>
    p.versions.some(v => p.versionMeta?.[v]?.id === editVersionId)) : undefined;
  const linkedVersion = linkedProfile?.versions.find(v => linkedProfile.versionMeta?.[v]?.id === editVersionId);
  useEffect(() => {
    if (!linkedProfile || !linkedVersion || editing) return;
    setVersions({[linkedProfile.id]: linkedVersion});
    open(linkedProfile, linkedVersion);
  }, [linkedProfile, linkedVersion, editing]);

  const closeEditor = () => editVersionId ? onFinishEdit() : setEditing(null);
  if (editVersionId && !editing) {
    if (profileStatus === "loading" || linkedVersion) return <p role="status">正在打开配置版本…</p>;
    return <section className="card stack">
      <p role="alert">{profileStatus === "error" ? "配置版本读取失败，请刷新重试。" : "找不到指定的自定义配置版本，请重新选择。"}</p>
      <button className="link back" onClick={closeEditor}>返回控制台</button>
    </section>;
  }

  const configurationTabs = <div className="tabs configuration-tabs" role="tablist" aria-label="配置类型">
    {["标准配置", "自定义配置"].map((name) =>
      <button type="button" role="tab" aria-selected={name === "标准配置" ? kind !== "自定义配置" : kind === name} className={(name === "标准配置" ? kind !== "自定义配置" : kind === name) ? "active" : ""} key={name} onClick={() => setKind(name)}>{name}</button>)}
  </div>;
  if (kind === "标准配置") return <section className="card stack configuration-panel">
    {configurationTabs}
    <div className="spread"><p className="muted">标准配置只读。在详情中查看标准参数与版本来源。</p><button className="link" onClick={() => setKind("历史标准配置")}>查看历史标准配置</button></div>
    <StandardInputs />
  </section>;

  return (
    <div className="stack">
      <section className="card configuration-panel">{configurationTabs}</section>
      {kind === "历史标准配置" && <div className="spread"><h3>历史标准配置</h3><button className="link" onClick={() => setKind("标准配置")}>返回当前标准配置</button></div>}
      <Note>
        标准配置只读；自定义配置保存为新版本，历史版本保持不变。
      </Note>
      <div className="config-toolbar">
        {kind === "自定义配置" && <label>
          <input type="checkbox" checked={unboundOnly} onChange={event => {
            setUnboundOnly(event.target.checked);
            setPage(1);
          }} /> 仅看未绑定模型的历史版本
        </label>}
        <input aria-label="搜索配置" placeholder="搜索配置名称或来源" value={query} onChange={(e) => setQuery(e.target.value)} />
        <label className="select-field"><span>创建人</span>
          <select aria-label="配置创建人筛选" value={owner} onChange={(e) => onOwnerChange(e.target.value)}>
            <option value="all">所有人</option><option value="mine">只看我</option>
          </select>
        </label>
        <button className="primary" onClick={() => open({
          id: "new", name: "新配置", source: "未保存", official: false, versions: [], items: ["GPQA"],
        })}>新建配置</button>
        <button onClick={() => notify("导入格式、校验与失败恢复规则待确认，暂未开放文件导入。")}>导入配置</button>
      </div>
      <section className={kind === "自定义配置" ? "card stack custom-config-list" : "card stack"}>
        {kind === "历史标准配置" && <>
          <div className="config-list-heading">
            <label className="official-version">
              仓库版本
              <select aria-label="标准配置版本" value={currentOfficialVersion} onChange={(e) => setOfficialVersion(e.target.value)}>
                {standardVersions.map((v) => <option key={v}>{v}</option>)}
              </select>
            </label>
          </div>
          <p className="muted">当前版本 {currentOfficialVersion || "无"} · 后端返回 {officialRows.length} 个配置 · 仅供查看</p>
        </>}
        <div className="table-wrap">
          <table aria-label={kind}>
            <thead><tr>{(kind === "自定义配置"
              ? ["配置名称", "当前版本", "绑定模型", "数据集", "状态", "操作"]
              : ["配置名称", "模型标识", "配置来源", "创建人", "创建时间", "更新时间", "数据集", "操作"]
            ).map(h => <th key={h} scope="col">{h}</th>)}</tr></thead>
            <tbody>
              {filtered.slice((currentPage - 1) * pageSize, currentPage * pageSize).map((p) => {
                const selectedVersion = versionFor(p);
                if (!p.official) return <CustomConfigRow key={p.id} profile={p} version={selectedVersion}
                  onSelect={value => setVersions(current => ({ ...current, [p.id]: value }))}
                  onEdit={() => open(p)} onLaunch={onLaunch} />;
                const meta = p.versionMeta?.[selectedVersion];
                return (
                <tr key={p.id}>
                  <td>{p.name}</td>
                  <td>{meta?.binding?.modelKey || meta?.binding?.modelId || p.modelId || "未关联模型"}</td>
                  <td>{p.source}</td>
                  <td>{meta?.createdBy || "—"}</td>
                  <td>{meta?.createdAt ? new Date(meta.createdAt).toLocaleString("zh-CN") : "—"}</td>
                  <td>{meta?.updatedAt ? new Date(meta.updatedAt).toLocaleString("zh-CN") : "—"}</td>
                  <td>{Object.keys(p.data?.[selectedVersion] || {}).length} 个数据集</td>
                  <td><button className="link" onClick={() => open(p)}>查看</button></td>
                </tr>
                );
              })}
            </tbody>
          </table>
          {!filtered.length && <div className="empty">暂无匹配的配置</div>}
        </div>
        <div className="pagination" aria-label="配置列表分页">
          <span>共 {filtered.length} 条 · 每页 {pageSize} 条</span>
          <label className="pagination-page-size"><span>每页</span><select aria-label="每页条数" value={pageSize} onChange={e=>{setPageSize(Number(e.target.value));setPage(1);}}>{[5,15,30,50].map(size=><option key={size} value={size}>{size} 条</option>)}</select></label>
          <button disabled={currentPage === 1} onClick={() => setPage(currentPage - 1)}>上一页</button>
          <PageNumbers current={currentPage} total={pageCount} onChange={setPage} />
          <button disabled={currentPage === pageCount} onClick={() => setPage(currentPage + 1)}>下一页</button>
        </div>
      </section>
      {editing && (
        <ConfigurationDrawer>
          <div className="stack standard-detail custom-config-detail">
            <div className="spread">
              <h2>{editing.official ? "查看标准配置（只读）" : "维护自定义配置"}</h2>
              <button autoFocus={!!editVersionId} disabled={saving} onClick={closeEditor}>关闭</button>
            </div>
            <div className="inline">
              {editing.id !== "new" && <span>配置名称：{editing.name}</span>}
              <span>来源：{editing.source}</span>
              {editing.model && <span>模型：{editing.model} · {editing.modelId}</span>}
              <span>当前版本：{editing.official ? currentOfficialVersion : versionFor(editing) || "未保存"}</span>
            </div>
            {editing.official && <details className="notice"><summary>标准来源与只读参数</summary>{(() => { const source = editing.provenance?.[currentOfficialVersion]; return source?.url ? <><a href={source.url} target="_blank" rel="noreferrer">查看批准配置来源</a><p>来源版本：{source.revision}</p><small>SHA-256：{source.sha256}</small></> : <p>此历史配置未提供可展示的来源元数据。</p>; })()}<p>本页标准参数只读。新同步的标准仓输入需在“标准仓输入与版本”中独立评审，不会替代当前配置。</p><pre className="snapshot">{JSON.stringify(params, null, 2)}</pre></details>}
            {!editing.official && <section className="config-model-panel">
              <SharedModel binding={binding} onChange={setBinding} count={editing.items.length} disabled={saving} />
              {bindings.loading && <small role="status">正在核对所选数据集的执行绑定…</small>}
              {bindings.error && <p role="alert">{bindings.error}</p>}
              {binding.modelId && !bindings.loading && !bindings.error && bindings.missing.length > 0 &&
                <div className="inline config-missing-bindings">
                  <span>待补全执行绑定</span>
                  {bindings.missing.map(d => <button type="button" className="link" key={d}
                    onClick={() => setActive(d)}>补全 {d}</button>)}
                </div>}
            </section>}
            <div className="workflow-grid">
              <aside className="workflow-datasets">
                <DatasetTree
                  items={editing.items}
                  selected={editing.items}
                  active={active}
                  onActive={setActive}
                  onSelect={editing.official ? undefined : (items) => {
                    setEditing({ ...editing, items });
                    if (!items.includes(active)) setActive(items[0] || "");
                  }}
                />
                {!editing.official && <button onClick={() => { setPicked([]); setAdd(true); }}>添加数据集</button>}
              </aside>
              <div className="card stack custom-parameter-panel">
              {params[active]?.adapter_input ? <><h3>{active}</h3><details><summary>{binding.modelId ? "通用测评参数" : "旧版兼容参数"}</summary><ParameterCards items={editing.items} active={active} params={{ ...params, [active]: { ...params[active], adapter_input: undefined } }} onChange={(next) => setParams({ ...next, [active]: { ...next[active], adapter_input: params[active].adapter_input } })} readonly={editing.official} /></details></> : <ParameterCards items={editing.items} active={active} params={params} onChange={setParams} readonly={editing.official} />}
              {!editing.official && binding.modelId && bindings.options[active] && !bindings.loading && !bindings.error &&
                <VersionBindings dataset={active} options={bindings.options[active]} binding={binding} onChange={setBinding}
                onDefaults={(defaults, explicit, pier) => {
                  const current = params[active] || baseParams();
                  if (pier) {
                    setParams({ ...params, [active]: { concurrency: current.concurrency, scope: current.scope } });
                    return;
                  }
                  const next = current.output == null
                    ? { ...baseParams(), ...current }
                    : { ...current };
                  for (const field of ["temperature", "top_p", "output"] as const) {
                    const pristine = params[active]?.[field] == null || (editing.id === "new" && current[field] === baseParams()[field]);
                    if (defaults[field] != null && (explicit || pristine)) next[field] = defaults[field];
                  }
                  setParams({ ...params, [active]: next });
                }} />}
              {!editing.official && active && <CustomAdapterEditor modelBound={Boolean(binding.modelId)} dataset={active} value={params[active]?.adapter_input} onChange={(next) => { const updated = { ...(params[active] || baseParams()) }; if (next) updated.adapter_input = next; else delete updated.adapter_input; setParams({ ...params, [active]: updated }); }} />}</div>
            </div>
            {!editing.official && (
              <div className="config-save-panel">
                <h3>保存设置</h3>
                <p className="muted">各数据集分别绑定标准输入、执行规则和样本清单。保存后可在控制台载入此版本。</p>
                <div className="config-save-fields">
                  <label>
                    <span>保存方式</span>
                    <select value={saveTo} onChange={(e) => setSaveTo(e.target.value)}>
                      <option>新建配置</option>
                      {customProfiles.map(p => <option key={p.id} value={p.id}>
                        保存到：{p.name}{(nameCounts.get(p.name) ?? 0) > 1 ? " · " + p.versions[0] + " · " + p.id.slice(-8) : ""}
                      </option>)}
                    </select>
                  </label>
                  {saveTo === "新建配置" && <label>
                    <span>配置名称</span>
                    <input value={configName} maxLength={256} placeholder="留空时使用版本名称" onChange={e => setConfigName(e.target.value)} />
                  </label>}
                  <label>
                    <span>自定义版本名称{target ? "（可选）" : <span className="required-mark"> *</span>}</span>
                    <input placeholder={target ? "留空自动使用 " + suggestedVersion : "例如：多模态验证-第三版"} required={!target} maxLength={128} aria-describedby="config-save-help" value={versionName} onChange={(e) => setVersionName(e.target.value)} />
                  </label>
                </div>
                <p id="config-save-help" className="config-save-help">
                  {target ? <>将为「{target.name}」新增版本 <strong>{versionLabel}</strong>，保留已有历史版本。</>
                    : "新建独立配置，后续可在同一名称下维护多个版本。"}
                </p>
                <div className="config-save-actions">
                  {saveError && <span role="alert" className="config-save-error">{saveError}</span>}
                  <button disabled={saving} onClick={closeEditor}>取消</button>
                  <button
                    className="primary"
                    disabled={saving || bindings.loading || !!bindings.error || !versionLabel || !editing.items.length}
                    onClick={async () => {
                      if (saving) return;
                      const invalid = document.querySelector<HTMLInputElement>(".adapter-fields :invalid");
                      if (invalid) { invalid.reportValidity(); return; }
                      if (saveTo !== "新建配置" && !target) { setSaveError("目标配置不存在，请刷新"); return; }
                      if (target?.versions.includes(versionLabel)) {
                        setSaveError("该版本名称已存在，请换一个名称或留空自动命名");
                        return;
                      }
                      const key = target?.id || `custom-${crypto.randomUUID()}`;
                      const keyFor = (name: string) => binding.modelId && name === "GPQA_Diamond" ? "GPQA" : name;
                      const items = Object.fromEntries(editing.items.map(name => [keyFor(name), params[name] || baseParams()]));
                      if (Object.keys(items).length !== editing.items.length) { setSaveError("GPQA 与 GPQA_Diamond 对应同一数据集，请只保留一个"); return; }
                      const pins = { modelId: binding.modelId, modelKey: binding.modelKey,
                        profiles: Object.fromEntries(editing.items.map(d => [keyFor(d), binding.profiles[d]])),
                        standards: Object.fromEntries(editing.items.map(d => [keyFor(d), binding.standards[d]])),
                      };
                      if (!binding.modelId) { setSaveError("请选择配置所属模型，再保存可供控制台使用的版本"); return; }
                      if (bindings.missing.length) {
                        setActive(bindings.missing[0]);
                        setSaveError(bindings.missing.map(d => bindings.options[d].input
                          ? `${d} 需选择执行规则与样本清单`
                          : `${d} 需选择标准输入、执行规则与样本清单`).join("。"));
                        return;
                      }
                      setSaving(true);
                      try {
                        const savedVersion = await apiPost<components["schemas"]["CreatedConfig"]>("/test-configs", {
                            config_key: key,
                            display_name: target?.name || configName.trim() || versionLabel,
                            version_label: versionLabel,
                            expected_version: target?.persistedVersion || 0,
                            items,
                            model_asset_id: pins.modelId, profile_bindings: pins.profiles, standard_inputs: pins.standards,
                        });
                        const saved: Profile = {
                          ...(target ?? editing),
                          id: key,
                          name: target?.name || configName.trim() || versionLabel,
                          official: false,
                          source: "后端持久化",
                          persistedVersion: savedVersion.version,
                          versions: [versionLabel, ...(target?.versions || [])],
                          versionMeta: {
                            ...target?.versionMeta,
                            [versionLabel]: {
                              id: savedVersion.id,
                              binding: { ...pins, manifests: savedVersion.manifests },
                              createdBy: savedVersion.created_by_name,
                              createdAt: savedVersion.created_at,
                              updatedAt: savedVersion.updated_at,
                            },
                          },
                          items: Object.keys(items),
                          data: { ...target?.data, [versionLabel]: structuredClone(items) },
                        };
                        notify(`已保存到「${saved.name}」，版本 ${versionLabel}。`);
                        if (editVersionId) { onFinishEdit(savedVersion.id); return; }
                        setProfiles([saved, ...profiles.filter(p => p.id !== key)]);
                        if (query && !saved.name.toLowerCase().includes(query.toLowerCase())) setQuery("");
                        setPage(1);
                        setVersions(current => ({...current, [key]: versionLabel}));
                        setUnboundOnly(false);
                        setEditing(null);
                      } catch (error) {
                        setSaveError(error instanceof Error ? error.message : "后端不可用，配置未保存");
                      } finally { setSaving(false); }
                    }}
                  >保存配置</button>
                </div>
              </div>
            )}
          </div>
        </ConfigurationDrawer>
      )}
      {add && (
        <div className="dataset-overlay">
          <section className="dataset-dialog">
            <h3>添加数据集</h3>
            <input placeholder="搜索数据集" value={catalog} onChange={(e) => setCatalog(e.target.value)} />
            <p className="muted">{catalogError || "选择已登记的基准，再逐个绑定标准输入和执行规则。"}</p><select value={catalogMode} onChange={(e) => setCatalogMode(e.target.value)}><option>全量</option><option>Lite</option></select>
            <DatasetTree
              items={catalogError ? [] : catalogNames.filter((d) => d.toLowerCase().includes(catalog.toLowerCase()))}
              selected={picked}
              disabled={editing?.items || []}
              onSelect={setPicked}
              scope={catalogMode}
            />
            <Note>同一配置中每个数据集只需添加一次。</Note>
            <div className="inline">
              <button onClick={() => setAdd(false)}>取消</button>
              <button className="primary" disabled={!picked.length} onClick={() => {
                if (editing) {
                  setEditing({ ...editing, items: [...editing.items, ...picked] });
                  setParams({ ...params, ...Object.fromEntries(picked.map((d) => [d, { ...baseParams(), scope: catalogMode }])) });
                }
                setAdd(false);
              }}>确认添加</button>
            </div>
          </section>
        </div>
      )}
      <button className="link back" onClick={() => go("console")}>返回控制台</button>
    </div>
  );
}

