import { useEffect, useRef, useState } from "react";
import { apiGet, apiPost } from "../../shared/api";
import { Badge } from "../../shared/ui/Badge";
import { TableWrap } from "../../shared/ui/TableWrap";
import "./RuntimeDeployments.css";

type HostAsset = {
  asset_key: string;
  asset_version: string;
  target_dir: string;
  object: string;
  size: number;
  sha256: string;
};

type DatasetAssetView = {
  dataset_key: string;
  dataset_version: string;
  is_smoke: boolean;
  manifest_sha256: string;
  architectures: string[];
  available: boolean;
  unavailable_reason: string | null;
  arch_supported: boolean;
  unsupported_reason: string | null;
  bindings: { name: string; default_path: string }[];
  file_count: number;
  case_count: number;
  sample_count?: number;
  loader: string | null;
  source: string | null;
  prepared: boolean;
  prepared_manifest_sha256: string | null;
  prepared_bindings: Record<string, string> | null;
};

type ReleaseView = {
  tool: string;
  scenario: string;
  runtime_version: string;
  os: string;
  arch: string;
  manifest_sha256: string;
  image_id: string;
  package_bytes: number | null;
  installed: boolean;
  installed_state: string | null;
  is_default: boolean;
  host_assets: HostAsset | null;
  dataset_assets: DatasetAssetView[];
  deployable: boolean;
  unsupported_reason: string | null;
};

type AssetInventoryView = {
  datasets: {
    scenario: string;
    dataset_key: string;
    dataset_version: string;
    manifest_sha256: string;
    node_path: string | null;
    state: string;
    prepared_at: string | null;
  }[];
  host_assets: {
    scenario: string;
    asset_key: string;
    asset_version: string;
    node_path: string;
    state: string;
  }[];
};

type ComponentView = {
  component_kind: "runtime" | "host_asset" | "dataset";
  component_key: string;
  dataset_version: string | null;
  manifest_sha256: string;
  object_name: string | null;
  target_dir: string | null;
  bindings: Record<string, string> | null;
  force: boolean;
  state: string;
  stage: string;
  attempt_id: string;
  transferred_bytes: number;
  error_code: string | null;
  error_message: string | null;
  receipt: {
    kind?: string;
    image_digest?: string;
    path?: string;
    dataset_version?: string;
    bindings?: Record<string, string>;
    files_verified?: number;
    cases_verified?: number;
    marker?: string;
    resumed_from?: number;
    cache_hit?: boolean;
  } | null;
};

type DeploymentView = {
  deployment_id: string;
  runtime_version: string;
  arch: string;
  manifest_sha256: string;
  download_mode: string;
  status: string;
  components: ComponentView[];
};

type Connectivity = {
  ok: boolean;
  route: string;
  object: string;
  size: number | null;
  elapsed_ms: number;
  error: string | null;
};

type ProbeResult = { row: ReleaseView; result: Connectivity };

type LogRow = {
  component_key: string;
  attempt_id: string;
  seq: number;
  content: string;
  complete: boolean;
  created_at: string | null;
};

const SCENARIOS = [
  { value: "all", label: "全部场景" },
  { value: "harbor_agent", label: "Harbor Agent（离线 agent-deps）" },
  { value: "pier_agent", label: "Pier Agent（内置 mini-swe-agent）" },
  { value: "llm_accuracy", label: "LLM 精度（GPQA / MMMU-Pro）" },
];

const SCENARIO_LABELS: Record<string, string> = {
  harbor_agent: "Harbor Agent",
  pier_agent: "Pier Agent",
  llm_accuracy: "LLM 精度",
};

// 场景到 Runtime 工具身份的映射：Pier 是独立工具，其余属于 ais_bench
const TOOL_BY_SCENARIO: Record<string, string> = {
  harbor_agent: "ais_bench",
  pier_agent: "pier",
  llm_accuracy: "ais_bench",
};

function scenarioTool(scenario: string, tool?: string | null) {
  return tool || TOOL_BY_SCENARIO[scenario] || "ais_bench";
}

const ARCHES = [
  { value: "x86_64", label: "x86_64" },
  { value: "aarch64", label: "aarch64" },
];

const KIND_LABELS: Record<string, string> = {
  runtime: "Runtime 镜像",
  host_asset: "可选依赖",
  dataset: "数据集资产",
};

const DATASET_LABELS: Record<string, string> = {
  deepswe: "DeepSWE",
  automation_bench: "AutomationBench",
  gpqa: "GPQA",
  mmmu_pro: "MMMU-Pro",
};

const STATE_LABELS: Record<string, string> = {
  queued: "排队",
  checking: "检查",
  downloading: "下载",
  transferring: "传输",
  installing: "安装",
  verifying: "复验",
  skipped: "跳过",
  succeeded: "成功",
  failed: "失败",
  needs_reconcile: "待对账",
};

const STATUS_LABELS: Record<string, string> = {
  queued: "排队中",
  running: "进行中",
  succeeded: "已完成",
  partial: "部分完成",
  failed: "失败",
};

function tone(state: string) {
  if (state === "succeeded") return "green";
  if (state === "failed" || state === "needs_reconcile") return "red";
  if (state === "skipped") return "gray";
  return "purple";
}

function formatBytes(value: number | null | undefined) {
  if (!value) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = value;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index += 1;
  }
  return `${size.toFixed(index === 0 ? 0 : 2)} ${units[index]}`;
}

export function RuntimeDeployments({ nodeId, nodeLabel }: { nodeId: string; nodeLabel: string }) {
  const [scenarioFilter, setScenarioFilter] = useState("all");
  const [arch, setArch] = useState("x86_64");
  const [downloadMode, setDownloadMode] = useState<"direct" | "proxy" | "relay">("direct");
  const [releases, setReleases] = useState<ReleaseView[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [deps, setDeps] = useState<Record<string, boolean>>({});
  const [datasetPicks, setDatasetPicks] = useState<Record<string, string[]>>({});
  const [datasetForce, setDatasetForce] = useState<Record<string, boolean>>({});
  const [datasetBinds, setDatasetBinds] = useState<Record<string, string>>({});
  const [inventory, setInventory] = useState<AssetInventoryView | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [probes, setProbes] = useState<ProbeResult[]>([]);
  const [deployments, setDeployments] = useState<DeploymentView[]>([]);
  const [logs, setLogs] = useState<Record<string, LogRow[]>>({});
  const [message, setMessage] = useState("");
  const loadToken = useRef(0);
  const openLogs = useRef<Set<string>>(new Set());

  const loadReleases = (signal?: AbortSignal) => {
    const token = ++loadToken.current;
    setLoading(true);
    setError("");
    const targets = scenarioFilter === "all" ? ["harbor_agent", "llm_accuracy", "pier_agent"] : [scenarioFilter];
    let failures = 0;
    Promise.all(
      targets.map(scenario =>
        apiGet<ReleaseView[]>(`/ssh-resources/${nodeId}/runtime-releases?tool=${scenarioTool(scenario)}&scenario=${scenario}&arch=${arch}`, signal)
          .catch(err => {
            failures += 1;
            if (failures === targets.length) throw err;
            return [] as ReleaseView[];
          }),
      ),
    )
      .then(groups => {
        if (signal?.aborted || token !== loadToken.current) return;
        const rows = groups.flat();
        setReleases(rows);
        setSelected(current => current.filter(key => rows.some(row => row.manifest_sha256 === key && row.deployable)));
        // 未手工改过数据集选择的版本默认勾选全量资产，避免静默落到 smoke 夹具
        setDatasetPicks(current => {
          const next = { ...current };
          let changed = false;
          for (const row of rows) {
            if (next[row.manifest_sha256] !== undefined) continue;
            next[row.manifest_sha256] = (row.dataset_assets || [])
              .filter(asset => asset.available && asset.arch_supported && !asset.is_smoke)
              .map(asset => `${asset.dataset_key}@${asset.dataset_version}`);
            changed = true;
          }
          return changed ? next : current;
        });
      })
      .catch(err => {
        if (signal?.aborted || token !== loadToken.current) return;
        setReleases([]);
        setError(err instanceof Error ? err.message : "可部署版本加载失败。");
      })
      .finally(() => {
        if (!signal?.aborted && token === loadToken.current) setLoading(false);
      });
  };

  useEffect(() => {
    const controller = new AbortController();
    loadReleases(controller.signal);
    setProbes([]);
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [nodeId, scenarioFilter, arch]);

  const loadInventory = () => {
    apiGet<AssetInventoryView>(`/ssh-resources/${nodeId}/asset-inventory`)
      .then(setInventory)
      .catch(() => setInventory(null));
  };

  useEffect(() => {
    loadInventory();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [nodeId]);

  const activeIds = deployments.filter(item => item.status === "queued" || item.status === "running").map(item => item.deployment_id);

  const loadLogs = async (deploymentId: string, component: ComponentView, force = false) => {
    const key = `${deploymentId}:${component.component_key}:${component.attempt_id}`;
    if (!force && logs[key]) return;
    try {
      const rows = await apiGet<LogRow[]>(
        `/deployments/${deploymentId}/logs?component=${encodeURIComponent(component.component_key)}&attempt_id=${component.attempt_id}`,
      );
      setLogs(previous => ({ ...previous, [key]: rows }));
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "部署日志加载失败。");
    }
  };

  useEffect(() => {
    if (!activeIds.length) return;
    const timer = window.setTimeout(() => {
      Promise.all(
        activeIds.map(id =>
          apiGet<DeploymentView>(`/deployments/${id}`).catch(() => null),
        ),
      )
        .then(updates => {
          setDeployments(previous => previous.map(item => updates.find(next => next?.deployment_id === item.deployment_id) || item));
          // 进行中的部署同步刷新已展开组件的日志，阶段与字节随轮询更新
          updates.forEach(next => {
            if (!next) return;
            next.components.forEach(item => {
              const key = `${next.deployment_id}:${item.component_key}:${item.attempt_id}`;
              if (openLogs.current.has(key)) void loadLogs(next.deployment_id, item, true);
            });
          });
          if (updates.every(next => next && next.status !== "queued" && next.status !== "running")) loadReleases();
        })
        .catch(() => setMessage("部署状态刷新失败，稍后自动重试。"));
    }, 2500);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [deployments]);

  const selectedRows = releases.filter(row => selected.includes(row.manifest_sha256) && row.deployable);
  const allSelected = releases.length > 0 && releases.filter(row => row.deployable).every(row => selected.includes(row.manifest_sha256));

  const toggle = (key: string) => {
    setSelected(current => (current.includes(key) ? current.filter(item => item !== key) : [...current, key]));
  };

  const toggleDataset = (manifest: string, datasetChoice: string) => {
    setDatasetPicks(current => {
      const picks = current[manifest] || [];
      return { ...current, [manifest]: picks.includes(datasetChoice) ? picks.filter(item => item !== datasetChoice) : [...picks, datasetChoice] };
    });
  };

  const datasetChoiceKey = (asset: DatasetAssetView) => `${asset.dataset_key}@${asset.dataset_version}`;
  const pickKey = (manifest: string, dataset: string) => `${manifest}:${dataset}`;
  const bindKey = (manifest: string, dataset: string, binding: string) => `${manifest}:${dataset}:${binding}`;
  // 路径优先级：本次输入 > 该节点上次成功准备的路径 > 资产登记缺省值
  const bindingPath = (
    manifest: string,
    dataset: string,
    binding: { name: string; default_path: string },
    asset?: DatasetAssetView,
  ) =>
    datasetBinds[bindKey(manifest, dataset, binding.name)]
    ?? asset?.prepared_bindings?.[binding.name]
    ?? binding.default_path;

  const toggleAll = () => {
    setSelected(current => {
      const deployable = releases.filter(row => row.deployable).map(row => row.manifest_sha256);
      if (deployable.every(key => current.includes(key))) return current.filter(key => !deployable.includes(key));
      return Array.from(new Set([...current, ...deployable]));
    });
  };

  const probe = async (mode: "direct" | "proxy" | "relay") => {
    if (!selectedRows.length) return;
    setBusy(true);
    setMessage("");
    setProbes([]);
    setDownloadMode(mode);
    const results: ProbeResult[] = [];
    for (const row of selectedRows) {
      try {
        const result = await apiPost<Connectivity>(
          `/ssh-resources/${nodeId}/deployment-connectivity?tool=${scenarioTool(row.scenario, row.tool)}&scenario=${row.scenario}`,
          { manifest_sha256: row.manifest_sha256, download_mode: mode },
        );
        results.push({ row, result });
      } catch (err) {
        results.push({
          row,
          result: { ok: false, route: mode, object: "image.docker.tar.zst", size: null, elapsed_ms: 0, error: err instanceof Error ? err.message : "探测失败" },
        });
      }
      setProbes([...results]);
    }
    setBusy(false);
  };

  const deploySelected = async () => {
    if (!selectedRows.length) return;
    setBusy(true);
    setMessage("");
    const created: DeploymentView[] = [];
    const failures: string[] = [];
    for (const row of selectedRows) {
      const label = `${SCENARIO_LABELS[row.scenario] || row.scenario} ${row.runtime_version}`;
      const assets = row.dataset_assets || [];
      try {
        const payload = await apiPost<{ deployment_id: string }>(
          `/ssh-resources/${nodeId}/deployments?tool=${scenarioTool(row.scenario, row.tool)}&scenario=${row.scenario}`,
          {
            manifest_sha256: row.manifest_sha256,
            arch,
            // 可选依赖与数据集都是按需选择，未勾选时不生成组件
            host_assets: row.host_assets && deps[row.manifest_sha256] ? [row.host_assets.asset_key] : [],
            datasets: (datasetPicks[row.manifest_sha256] || []).map(choice => {
              const [dataset_key, ...versionParts] = choice.split("@");
              const dataset_version = versionParts.join("@");
              const asset = assets.find(item => item.dataset_key === dataset_key && item.dataset_version === dataset_version)
                || assets.find(item => item.dataset_key === dataset_key);
              return {
                dataset_key,
                dataset_version: asset?.dataset_version || dataset_version || undefined,
                force: Boolean(datasetForce[pickKey(row.manifest_sha256, choice)]),
                bindings: (asset?.bindings || []).map(binding => ({
                  name: binding.name,
                  path: bindingPath(row.manifest_sha256, choice, binding, asset),
                })),
              };
            }),
            download_mode: downloadMode,
          },
        );
        created.push(await apiGet<DeploymentView>(`/deployments/${payload.deployment_id}`));
      } catch (err) {
        failures.push(`${label}：${err instanceof Error ? err.message : "发起失败"}`);
      }
    }
    if (created.length) {
      setDeployments(previous => [...created, ...previous]);
      loadInventory();
    }
    if (failures.length) setMessage(`部分版本未发起：${failures.join("；")}`);
    setBusy(false);
  };

  const retryFailed = async (deployment: DeploymentView) => {
    const failed = deployment.components
      .filter(item => item.state === "failed" || item.state === "needs_reconcile")
      .map(item => item.component_key);
    if (!failed.length) return;
    setBusy(true);
    setMessage("");
    try {
      await apiPost(`/deployments/${deployment.deployment_id}/retry`, { components: failed });
      const detail = await apiGet<DeploymentView>(`/deployments/${deployment.deployment_id}`);
      setDeployments(previous => previous.map(item => (item.deployment_id === detail.deployment_id ? detail : item)));
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "重试失败。");
    } finally {
      setBusy(false);
    }
  };

  const switchDefault = async (row: ReleaseView) => {
    setBusy(true);
    setMessage("");
    try {
      await apiPost(`/ssh-resources/${nodeId}/runtime-default`, {
        tool: row.tool,
        scenario: row.scenario,
        manifest_sha256: row.manifest_sha256,
      });
      loadReleases();
      setMessage(`已将 ${SCENARIO_LABELS[row.scenario] || row.scenario} ${row.runtime_version}（${row.arch}）设为默认版本。`);
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "切换默认版本失败。");
    } finally {
      setBusy(false);
    }
  };

  return <div className="stack deploy-panel">
    <p className="muted">目标节点：{nodeLabel}。可一次勾选多个版本批量部署；每个版本由平台后台独立执行“下载 → 传输 → 导入/解包 → 复验”，组件结果与日志分开记录。</p>
    <div className="deploy-filters">
      <label>场景<select value={scenarioFilter} onChange={event => setScenarioFilter(event.target.value)}>
        {SCENARIOS.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
      </select></label>
      <label>目标架构<select value={arch} onChange={event => setArch(event.target.value)}>
        {ARCHES.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
      </select></label>
      <label>下载方式<select value={downloadMode} onChange={event => setDownloadMode(event.target.value as typeof downloadMode)}>
        <option value="direct">直连</option>
        <option value="proxy">受管代理</option>
        <option value="relay">中转</option>
      </select></label>
    </div>
    {inventory && (inventory.datasets.length > 0 || inventory.host_assets.length > 0) && <div className="deploy-inventory">
      <p className="muted">节点已准备数据集资产：{inventory.datasets.length
        ? inventory.datasets.map(row => `${DATASET_LABELS[row.dataset_key] || row.dataset_key}@${row.dataset_version}（${row.node_path || "—"}）`).join("；")
        : "无"}</p>
      <p className="muted">节点已安装可选依赖：{inventory.host_assets.length
        ? inventory.host_assets.map(row => `${row.asset_key}@${row.asset_version}（${row.node_path}）`).join("；")
        : "无"}</p>
    </div>}
    {loading ? <p role="status">正在加载可部署版本…</p> : error ? <div className="inline"><p role="alert">{error}</p><button onClick={() => loadReleases()}>重新加载</button></div> : !releases.length ? <p>该节点当前没有匹配的可部署版本。</p> : <>
      <div className="deploy-select-bar">
        <label className="inline"><input type="checkbox" checked={allSelected} onChange={toggleAll} />全选可部署版本</label>
        <span className="muted">已选 {selectedRows.length} 项</span>
        {selected.length > 0 && <button type="button" onClick={() => setSelected([])}>清空选择</button>}
      </div>
      <TableWrap><table><thead><tr><th>选择</th><th>场景</th><th>版本</th><th>架构</th><th>包大小</th><th>状态</th><th>操作</th></tr></thead><tbody>
        {releases.map(row => <tr key={row.manifest_sha256}>
          <td><input type="checkbox" aria-label={`选择 ${row.scenario} ${row.runtime_version}`} checked={selected.includes(row.manifest_sha256)} disabled={!row.deployable} onChange={() => toggle(row.manifest_sha256)} /></td>
          <td>{SCENARIO_LABELS[row.scenario] || row.scenario}</td>
          <td>{row.runtime_version}<small>{row.image_id.replace(/@sha256:([0-9a-f]{8}).*/, "@sha256:$1…")}</small>{row.host_assets && <small>可选依赖 {row.host_assets.asset_key}@{row.host_assets.asset_version}</small>}</td>
          <td>{row.arch}</td>
          <td>{formatBytes(row.package_bytes)}</td>
          <td><Badge tone={row.installed ? "green" : "gray"}>{row.installed ? "已安装" : "未安装"}</Badge>
            {row.is_default && <Badge tone="purple">默认</Badge>}
            {!row.deployable && <small className="deploy-warn">{row.unsupported_reason}</small>}
          </td>
          <td>{row.installed && !row.is_default ? <button disabled={busy} onClick={() => void switchDefault(row)}>设为默认</button> : <span className="muted">—</span>}</td>
        </tr>)}
      </tbody></table></TableWrap>
      {selectedRows.length > 0 && <section className="deploy-content">
        <h3>部署内容</h3>
        {selectedRows.map(row => {
          const datasets = row.dataset_assets || [];
          const picks = datasetPicks[row.manifest_sha256] || [];
          return <div className="deploy-content-row" key={row.manifest_sha256}>
            <div className="deploy-content-head">
              <strong>{SCENARIO_LABELS[row.scenario] || row.scenario} {row.runtime_version}</strong>
              <span className="muted">Runtime 镜像必装</span>
            </div>
            <div className="deploy-content-block">
              <span className="deploy-content-label">可选依赖</span>
              {row.host_assets
                ? <label className="inline">
                  <input type="checkbox" checked={Boolean(deps[row.manifest_sha256])} onChange={event => setDeps(previous => ({ ...previous, [row.manifest_sha256]: event.target.checked }))} />
                  安装 {row.host_assets.asset_key}@{row.host_assets.asset_version}（{formatBytes(row.host_assets.size)}，落盘 {row.host_assets.target_dir}）
                </label>
                : <span className="muted">该版本未声明可选依赖</span>}
            </div>
            <div className="deploy-content-block">
              <span className="deploy-content-label">数据集</span>
              {datasets.length
                ? <div className="deploy-chip-row">{datasets.map(asset => {
                  const enabled = asset.available && asset.arch_supported;
                  const reason = !asset.available
                    ? asset.unavailable_reason || "未登记可用来源"
                    : !asset.arch_supported
                      ? asset.unsupported_reason || "架构不兼容"
                      : asset.loader || undefined;
                  const choice = datasetChoiceKey(asset);
                  const sampleLabel = asset.case_count > 0 ? `${asset.case_count} 样本` : asset.is_smoke ? "冒烟夹具" : "0 样本";
                  return <label key={choice} className={`deploy-chip${enabled ? "" : " deploy-chip-disabled"}`} title={reason}>
                    <input type="checkbox" disabled={!enabled} checked={picks.includes(choice)} onChange={() => toggleDataset(row.manifest_sha256, choice)} />
                    {DATASET_LABELS[asset.dataset_key] || asset.dataset_key} @ {asset.dataset_version}
                    <Badge tone={asset.is_smoke ? "gray" : "purple"}>{asset.is_smoke ? "smoke" : "full"}</Badge>
                    <Badge tone="gray">{sampleLabel}</Badge>
                    {asset.prepared && <Badge tone="green">已准备</Badge>}
                  </label>;
                })}</div>
                : <span className="muted">该 Runtime 未声明可用数据集</span>}
            </div>
            {picks.length > 0 && <div className="deploy-dataset-list">
              {picks.map(choice => {
                const [datasetKey, ...versionParts] = choice.split("@");
                const version = versionParts.join("@");
                const asset = datasets.find(item => item.dataset_key === datasetKey && item.dataset_version === version)
                  || datasets.find(item => item.dataset_key === datasetKey);
                if (!asset) return null;
                return <div className="deploy-dataset-row" key={choice}>
                  <div className="deploy-content-head">
                    <strong>{DATASET_LABELS[datasetKey] || datasetKey} @ {asset.dataset_version}</strong>
                    <span className="deploy-meta">
                      清单 {asset.manifest_sha256.slice(0, 10)} · {asset.is_smoke ? "smoke 冒烟" : "full 全量"} · {asset.file_count} 个文件 · {asset.case_count} 个样本
                      {asset.prepared ? " · 节点已准备，默认零下载跳过" : ""}
                      {!asset.arch_supported && asset.unsupported_reason ? ` · ${asset.unsupported_reason}` : ""}
                    </span>
                  </div>
                  <label className="inline">
                    <input type="checkbox" checked={Boolean(datasetForce[pickKey(row.manifest_sha256, choice)])}
                      onChange={event => setDatasetForce(previous => ({ ...previous, [pickKey(row.manifest_sha256, choice)]: event.target.checked }))} />
                    强制重新复验
                  </label>
                  {asset.bindings.map(binding => <label key={binding.name} className="deploy-bind">
                    <span>{binding.name} 路径</span>
                    <input value={bindingPath(row.manifest_sha256, choice, binding, asset)}
                      onChange={event => setDatasetBinds(previous => ({ ...previous, [bindKey(row.manifest_sha256, choice, binding.name)]: event.target.value }))} />
                    {!datasetBinds[bindKey(row.manifest_sha256, choice, binding.name)]
                      && asset.prepared_bindings?.[binding.name]
                      && <small className="muted">上次成功路径</small>}
                  </label>)}
                  {asset.source && <small className="muted">来源：{asset.source}</small>}
                </div>;
              })}
            </div>}
          </div>;
        })}
      </section>}
      <div className="deploy-actions">
        <button disabled={busy || !selectedRows.length} onClick={() => void probe("direct")}>测试直连</button>
        <button disabled={busy || !selectedRows.length} onClick={() => void probe("proxy")}>测试受管代理</button>
        <button disabled={busy || !selectedRows.length} onClick={() => void probe("relay")}>测试中转</button>
        <button className="primary" disabled={busy || !selectedRows.length} onClick={() => void deploySelected()}>
          批量部署所选{selectedRows.length ? `（${selectedRows.length}）` : ""}
        </button>
      </div>
      {probes.length > 0 && <ul className="deploy-probe-list">
        {probes.map(({ row, result }) => <li key={row.manifest_sha256} className={result.ok ? "deploy-ok" : "deploy-warn"}>
          {SCENARIO_LABELS[row.scenario] || row.scenario} {row.runtime_version}（{result.route}）：{result.ok ? `可达，${formatBytes(result.size)}，${result.elapsed_ms} ms` : `不可达：${result.error || "未知错误"}`}
        </li>)}
      </ul>}
      <p className="muted">可选依赖与数据集都按需勾选：未勾选时不生成组件，已就绪项由服务端直接跳过。数据集按资产包安装并核对文件摘要、目录布局与 case 镜像身份，成功后自动登记样本范围。</p>
    </>}
    {message && <p role="alert">{message}</p>}
    {deployments.length > 0 && <section className="deploy-progress">
      <div className="spread">
        <h3>部署任务（{deployments.length}）</h3>
        <button type="button" disabled={busy} onClick={() => setDeployments(previous => previous.filter(item => item.status === "queued" || item.status === "running"))}>清除已完成</button>
      </div>
      {deployments.map(deployment => <article className="deploy-batch-item" key={deployment.deployment_id}>
        <div className="deploy-batch-head">
          <strong>{deployment.runtime_version} · {deployment.arch}</strong>
          <Badge tone={tone(deployment.status === "succeeded" ? "succeeded" : deployment.status === "failed" ? "failed" : deployment.status === "partial" ? "failed" : "queued")}>{STATUS_LABELS[deployment.status] || deployment.status}</Badge>
        </div>
        <p className="deploy-meta">清单 {deployment.manifest_sha256.slice(0, 12)} · 下载方式 {deployment.download_mode} · 部署 ID {deployment.deployment_id.slice(0, 8)}</p>
        <div className="deploy-components">
          {deployment.components.map(item => {
            const key = `${deployment.deployment_id}:${item.component_key}:${item.attempt_id}`;
            return <div className="deploy-component" key={`${item.component_kind}:${item.component_key}`}>
              <header>
                <strong>{KIND_LABELS[item.component_kind] || item.component_kind} · {item.component_key}</strong>
                <Badge tone={tone(item.state)}>{STATE_LABELS[item.state] || item.state}</Badge>
              </header>
              <p className="deploy-meta">
                阶段：{STATE_LABELS[item.stage] || item.stage} · 阶段字节：{formatBytes(item.transferred_bytes)} · 尝试：{item.attempt_id.slice(0, 8)}
                {item.target_dir && <> · 目标：{item.target_dir}</>}
              </p>
              {item.error_message && <p className="deploy-warn">{item.error_code}：{item.error_message}</p>}
              {item.state === "needs_reconcile" && <p className="deploy-warn">服务重启后状态未知：点击“重试失败组件”会先核对远端镜像/资产，再继续或跳过。</p>}
              {item.receipt && <p className="deploy-meta">
                回执：{item.receipt.image_digest
                  ? `镜像 ${item.receipt.image_digest}`
                  : item.receipt.kind === "dataset"
                    ? `${item.component_key}@${item.receipt.dataset_version || "—"} · ${item.receipt.files_verified ?? 0} 文件 / ${item.receipt.cases_verified ?? 0} case · ${item.receipt.path}`
                    : item.receipt.path}
                {typeof item.receipt.resumed_from === "number" && item.receipt.resumed_from > 0 && ` · 续传自 ${formatBytes(item.receipt.resumed_from)}`}
                {item.receipt.cache_hit ? " · 缓存命中" : ""}
              </p>}
              <details onToggle={event => {
                if (event.currentTarget.open) {
                  openLogs.current.add(key);
                  void loadLogs(deployment.deployment_id, item);
                } else {
                  openLogs.current.delete(key);
                }
              }}>
                <summary>查看日志</summary>
                <pre className="deploy-logs">{(logs[key] || []).map(row => row.content).join("\n") || "（等待日志…）"}</pre>
              </details>
            </div>;
          })}
        </div>
        {deployment.components.some(item => item.state === "failed" || item.state === "needs_reconcile") &&
          <button disabled={busy} onClick={() => void retryFailed(deployment)}>重试失败组件</button>}
      </article>)}
    </section>}
  </div>;
}
