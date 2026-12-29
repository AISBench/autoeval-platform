import { useState, type ReactNode } from "react";
import { AlertTriangle, CheckCircle2, CircleHelp, MinusCircle } from "lucide-react";
import type { components } from "../../shared/types/api";
import { useJobRead } from "./useJobRead";
import "./RouteLogs.css";

type Schema = components["schemas"];
type Check = Schema["RouteCheck"];
type Event = Schema["RouteEvent"];
const labels: Record<string, string> = {
  model: "调用模型", service: "服务 ID", dataset: "数据集", max_tokens: "输出长度",
  concurrency: "并发数量", temperature: "temperature", top_p: "top_p",
  source: "配置来源", version: "配置版本", rule: "执行规则", snapshot: "编译摘要",
  manifest: "样本清单", compilation: "编译 ID", tool_revision: "工具版本",
  adaptor_revision: "适配器版本", resource: "执行资源", mode: "请求路径",
  dataset_abbr: "工具数据集", observed: "参数采集", result: "派发结果",
  fields: "差异字段", first_sample: "首次差异样本序号", stage: "阶段",
  repeat_index: "测评序号", repeat_count: "测评次数", round: "执行轮次",
};
const stages: Record<string, string> = {
  matched: "配置匹配", frozen: "配置冻结", routed: "路由确定", dispatching: "开始派发", dispatched: "作业派发",
  mismatch: "发现参数差异", error: "路由异常", observation_failed: "采集或归档失败",
};
const actions: Record<string, string> = {
  validation: "请核对冻结配置、资源版本和预算授权。", environment: "请检查所选节点的执行模板和容器状态。",
  route: "请核对服务绑定和网关授权。", dispatch: "请先核对远端作业状态，避免重复派发。",
  archive: "请检查归档存储和校验结果。", observer: "请检查推理进程扩展与工具版本是否兼容。",
};
const descriptions: Record<string, string> = {
  custom: "自定义配置", standard: "标准配置", direct: "直连", gateway: "网关",
  reconciled: "远端已确认", accepted: "已受理", unresolved: "待确认", blocked: "已阻塞", true: "已启用", false: "未启用",
  resource_changed: "资源变更", frozen_inputs_missing: "快照缺失或变化",
  frozen_identity_drift: "执行环境变化", target_or_budget_changed: "服务或预算发生变化",
};
const outcomes = {
  matched: ["一致", "success", CheckCircle2], mismatch: ["不一致", "error", AlertTriangle],
  pending: ["待核验", "warning", CircleHelp], not_applicable: ["不适用", "neutral", MinusCircle],
} as const;
const sources = {
  live: "AISBench 推理进程 · 实时", archive: "AISBench 推理进程 · 归档已核验",
  missing: "尚无可关联的推理证据", unverified: "归档不可读或完整性校验失败",
};

function Status({ value }: { value: Check["status"] }) {
  const [name, tone, Icon] = outcomes[value];
  return <span className={"run-status " + tone}><Icon size={14} aria-hidden />{name}</span>;
}

function PlatformLog({ url, interval, revision }: { url: string; interval: number; revision: number }) {
  const read = useJobRead<Event[]>(url, interval, revision);
  const rows = read?.data;
  return <>
    {read?.error && <p role="status">{read.error}</p>}
    {!read && <p role="status">正在读取平台日志…</p>}
    {rows?.length === 0 && <p className="muted">此作业暂无平台路由记录。</p>}
    <ol className="route-events">{rows?.map(event => <li key={event.seq}>
      <time dateTime={event.created_at}>{new Date(event.created_at).toLocaleString()}</time>
      <div><strong>{stages[event.kind] || event.kind}</strong>
        {event.details.stage && <p>{actions[String(event.details.stage)]}</p>}
        <dl>{Object.entries(event.details).map(([key, value]) => {
          const translated = ["mode", "source", "result", "observed"].includes(key) && descriptions[String(value)];
          return value == null || !labels[key] || key === "stage" ? null :
            <div key={key}><dt>{labels[key]}</dt><dd>{translated || String(value)}</dd></div>;
        })}</dl>
      </div>
    </li>)}</ol>
  </>;
}

function Comparison({ check, summary }: { check: Check; summary: boolean }) {
  if (check.status === "not_applicable") return <p>此作业暂不支持 AISBench 精度路由校验。</p>;
  return <div className="route-check">
    <div className="route-overview">
      <Status value={check.status} />
      <span>{sources[check.source]} {check.sha256 && <code title={check.sha256}>{check.sha256.slice(0, 12)}</code>}</span>
      <span>已观测 {check.observed_samples} / {check.expected_samples} 个样本</span>
      {!!check.requests && <span>请求 {check.requests} 次 · 发送中 {check.sending ?? 0} 次 · 发送异常 {check.send_errors} 次</span>}
      {!!check.workers?.length && <span>各进程并发 {check.workers.join(" + ")}</span>}
    </div>
    {check.observation_failed && <p role="status">参数采集不完整，缺失证据的字段待核验。</p>}
    {!!check.affected_samples && <p role="alert">发现差异，影响 {check.affected_samples} 个样本
      {check.first_difference && "，首次出现于 " + new Date(check.first_difference).toLocaleString()}
      {check.first_sample && "，样本序号 " + check.first_sample}。保留原生评分，未触发重试。</p>}
    {summary ? <dl>{check.fields.map(row => <div key={row.field}>
      <dt>{labels[row.field]}</dt><dd>{row.actual ?? "未采集"}</dd>
    </div>)}</dl> : <div className="route-table"><table aria-label="路由参数比对">
      <thead><tr><th>校验项</th><th>平台下发</th><th>AISBench 实际</th><th>结果</th></tr></thead>
      <tbody>{check.fields.map(row => <tr key={row.field}>
        <th scope="row">{labels[row.field]}</th><td>{row.expected ?? "未记录"}</td>
        <td>{row.actual ?? "未采集"}</td><td><Status value={row.status} /></td>
      </tr>)}</tbody>
    </table></div>}
  </div>;
}

type Props = { base: string; job: Schema["JobAttempt"]; active: boolean; revision: number; children: ReactNode };

export function RouteLogs({ base, job, active, revision, children }: Props) {
  const [view, setView] = useState(1);
  const interval = active ? 3000 : 0;
  const read = useJobRead<Check>(base + "/jobs/" + job.id + "/route-check", interval, revision);
  const check = read?.data;
  const supported = ["GPQA", "MMMU-Pro"].includes(job.dataset);
  return <section className="stack route-logs">
    <div className="tabs" role="group" aria-label="日志类型">
      {["平台执行日志", supported ? "AISBench 执行日志" : "工具执行日志", "路由匹配校验"].map((name, i) =>
        <button key={i} type="button" aria-pressed={view === i} className={view === i ? "active" : ""}
          onClick={() => setView(i)}>{name}</button>)}
    </div>
    <div className="route-heading"><strong>{job.dataset} · 第 {job.round} 轮 · 测评序号 {job.repeat_index ?? 1}/{job.repeat_count ?? 1}</strong>
      <code>{job.id}</code></div>
    {view === 0 ? <PlatformLog url={base + "/route-events?job_id=" + job.id} interval={interval} revision={revision} /> : <>
      {read?.error && <p role="status">{read.error}</p>}
      {check?.status && <Comparison check={check} summary={view === 1} />}
      {view === 2 && !read && <p role="status">正在核对路由…</p>}
      {view === 1 && children}
    </>}
  </section>;
}
