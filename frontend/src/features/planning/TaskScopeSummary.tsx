import type { Target } from "../evaluation/types";
import type { CustomSource } from "./CustomVersions";
import "./TaskScopeSummary.css";

export type ScopeRow = {
  dataset: string;
  source?: CustomSource;
  scope?: string;
  count?: number;
  manifest?: string;
  manifestId?: string;
  status?: string;
};

export function TaskScopeSummary({ rows, service, serviceStatus }: {
  rows: ScopeRow[]; service?: Target; serviceStatus: string;
}) {
  const groups = new Map<string, ScopeRow[]>();
  let total = 0;
  let pending = 0;
  for (const row of rows) {
    const key = row.source?.id || "standard";
    const group = groups.get(key);
    if (group) group.push(row);
    else groups.set(key, [row]);
    if (row.count == null) pending++;
    else total += row.count;
  }
  let sampleTotal = `${total.toLocaleString("zh-CN")} 个样本`;
  if (pending > 0) {
    sampleTotal = pending === rows.length ? "样本数待确认" : `已确认 ${sampleTotal}，另有 ${pending} 个数据集待确认`;
  }
  const serviceName = service?.service_name || service?.remote_model;

  return <div className="task-scope-summary">
    <dl className="planning-checklist">
      <div><dt>模型服务</dt><dd>
        {serviceName || serviceStatus}
        {service?.remote_model && service.remote_model !== serviceName && <small>模型 {service.remote_model}</small>}
      </dd></div>
      <div><dt>测评范围</dt><dd>{rows.length} 个数据集 · {sampleTotal}</dd></div>
    </dl>
    {Array.from(groups, ([key, group]) => {
      const source = group[0].source;
      return <section key={key} className="scope-group">
        <header>
          <h3>{source ? source.name : "标准配置"}</h3>
          {source?.versionLabel && <span className="scope-version">版本 {source.versionLabel}</span>}
        </header>
        <ul>{group.map(row => <li key={row.dataset}>
          <div className="scope-dataset"><strong>{row.dataset}</strong><span>
            {row.scope === "full" ? "全量" : row.scope === "lite" ? "Lite" : row.scope}
            {row.scope && row.count != null && " · "}
            {row.count != null && `${row.count.toLocaleString("zh-CN")} 个样本`}
          </span></div>
          {row.manifestId && <small title={row.manifestId}>清单 {row.manifest || row.manifestId.slice(0, 8)}</small>}
          {row.status && <small>{row.status}</small>}
        </li>)}</ul>
      </section>;
    })}
  </div>;
}
