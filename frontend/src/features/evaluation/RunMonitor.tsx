import { ChevronDown, CircleAlert } from "lucide-react";
import { measurementLabel, type Measurement } from "../../shared/measurements";
import type { components } from "../../shared/types/api";
import { CopyIdentifier } from "../../shared/ui/CopyIdentifier";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import { useEffect, useState, type ReactNode } from "react";
import { apiGet, apiGetPage } from "../../shared/api";
import { TableWrap } from "../../shared/ui/TableWrap";
import { formatDuration } from "../../shared/format";
import { datasetSampleProgress, sampleCounts } from "./logic";
import type { DatasetResult, JobEnvironment } from "./types";

type OnlineBadcase = {
  enabled?: boolean;
  hits?: number | null;
  aborted?: number | null;
  max_out_len_hits?: number | null;
  wasted_chars?: number | null;
  wasted_ms?: number | null;
  wasted_ms_samples?: number | null;
  details?: Record<string, unknown>[] | null;
  collection_error?: string;
};

type Monitor = {
  quality?: Quality[];
  datasets?: (Monitor & { dataset?: string })[];
  platform_state?: string;
  collection_status: string;
  stale: boolean;
  source?: string;
  task_name?: string;
  run_id?: string;
  attempt?: number;
  process_id?: number;
  tool_status?: string;
  stages?: Record<string, components["schemas"]["StageObservation"]>;
  finish_count?: number | null;
  total_count?: number | null;
  score_count?: number | null;
  score_sum?: number | null;
  average_score?: number | null;
  cases?: { sample_id?: string; state?: string; score?: number | null }[] | null;
  observed_at?: string;
  snapshot_kind?: string;
  progress_description?: string;
  progress_text?: string;
  time_cost?: number | string;
  tool_start_time?: number;
  diagnostics?: string[];
  log_available?: boolean;
  job_dir_available?: boolean;
  online_badcase?: OnlineBadcase | null;
  log?: { endpoint: string; sha256: string } | null;
};
type Snapshot = { id: string; kind: string; sha256: string; created_at: string; dataset?: string | null; summary?: string; summary_status?: string };
type ArchivedLog = { content: string; sha256: string; source: string };

const KIND_LABEL: Record<string, string> = {
  final: "终态已归档",
  last_observed: "仅最后观测（非终态）",
  live: "实时观测",
};
const SNAPSHOT_LABEL: Record<string, string> = {
  live: "过程快照",
  final: "终态快照",
  last_observed: "最后观测",
};
const STATUS_LABEL: Record<string, string> = {
  waiting: "等待中", running: "执行中", cancelled: "已取消", timeout: "已超时",
  finish: "已完成",
  finished: "已完成",
  completed: "已完成",
  inferencing: "推理中",
  processing: "处理中",
  pending: "等待中",
  started: "执行中",
  succeeded: "执行成功",
  failed: "执行失败",
};
const PAGE = 20;
const stamp = (value?: number | string | null) => {
  if (value === null || value === undefined || value === "") return "—";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString("zh-CN");
};

const count = (value?: number | null) => (typeof value === "number" ? value : "—");
const cell = (value: unknown) =>
  value === null || value === undefined || value === "" ? "—" : String(value);
const REASON_LABEL: Record<string, string> = {
  short_cycle: "短周期复读",
  long_segment: "长片段复读",
};

/** Missing durations read as "未采集"; partial coverage states how many hits reported it. */
function durationText(value?: number | null, samples?: number | null, hits?: number | null) {
  if (typeof value !== "number") return "未采集";
  const coverage = typeof samples === "number" && typeof hits === "number" && samples < hits
    ? `（${samples}/${hits} 个样本有耗时）` : "";
  return `${value} ms${coverage}`;
}

function OnlineBadcaseLine({ value }: { value?: OnlineBadcase | null }) {
  if (!value?.enabled) return null;
  return (
    <small className="muted" data-testid="online-badcase-line">
      在线 badcase：命中 {count(value.hits)} · 已中止 {count(value.aborted)} · 触顶{" "}
      {count(value.max_out_len_hits)} · 浪费 {count(value.wasted_chars)} 字 /{" "}
      {durationText(value.wasted_ms, value.wasted_ms_samples, value.hits)}（来自原生预测记录）
    </small>
  );
}

function OnlineBadcasePanel({ value }: { value?: OnlineBadcase | null }) {
  if (!value?.enabled) return null;
  const details = Array.isArray(value.details) ? value.details.slice(0, 20) : [];
  return (
    <section className="card stack" aria-label="在线 badcase 检测" data-testid="online-badcase-panel">
      <h4>在线 badcase 检测</h4>
      <dl className="detail-properties">
        <div><dt>命中样本</dt><dd>{count(value.hits)}</dd></div>
        <div><dt>流式中止</dt><dd>{count(value.aborted)}</dd></div>
        <div><dt>输出触顶</dt><dd>{count(value.max_out_len_hits)}</dd></div>
        <div><dt>浪费字符</dt><dd>{count(value.wasted_chars)}</dd></div>
        <div><dt>浪费耗时</dt><dd>{durationText(value.wasted_ms, value.wasted_ms_samples, value.hits)}</dd></div>
      </dl>
      {value.collection_error && (
        <p className="notice">检测采集暂不可用；不影响测评执行与评分。</p>
      )}
      {details.length > 0 ? (
        <TableWrap>
          <table>
            <thead>
              <tr><th>样本</th><th>原因</th><th>命中位置</th><th>总字符</th><th>浪费耗时</th><th>处理</th></tr>
            </thead>
            <tbody>
              {details.map((row, index) => (
                <tr key={String(row.case_id ?? index)}>
                  <td>
                    {cell(row.case_id)}
                    {row.native_case_id !== undefined && row.native_case_id !== row.case_id &&
                      <small className="muted">（工具序号 {cell(row.native_case_id)}）</small>}
                  </td>
                  <td>{REASON_LABEL[String(row.reason)] || cell(row.reason)}</td>
                  <td>{cell(row.detected_at_chars)}</td>
                  <td>{cell(row.total_chars)}</td>
                  <td>{cell(row.wasted_ms)}</td>
                  <td>{row.aborted ? "已中止" : row.max_out_len_hit ? "输出触顶" : "仅打标"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableWrap>
      ) : (
        <p className="muted">暂无命中样本。</p>
      )}
      <p className="muted">明细来自原生预测记录，按冻结清单样本去重；仅打标不中断生成，不改变评分口径。</p>
    </section>
  );
}

type ProgressProps = {
  value: Monitor | null; saved?: ReturnType<typeof datasetSampleProgress>; error: boolean; terminal: boolean;
};

function progressView({ value, saved, error, terminal }: ProgressProps) {
  const monitorCounts = sampleCounts(value?.finish_count, value?.total_count);
  const useSaved = saved && (saved.source === "archived_case_executions" || !monitorCounts);
  const counts = useSaved ? saved : monitorCounts;
  const observation = useSaved ? saved : value;
  const known = counts !== null;
  const done = counts?.finish_count;
  const total = counts?.total_count;
  const percent = counts ? Math.round(counts.finish_count / counts.total_count * 100) : undefined;
  const stale = Boolean(observation?.stale || (!useSaved && error));
  const kind = observation?.snapshot_kind || "live";
  const waiting = terminal ? "未记录样本进度" : value?.collection_status === "waiting_tool" ? "等待作业启动" : stale ? "等待恢复采集" : "等待样本计数";
  const source = observation?.source === "archived_case_executions" ? "已归档"
    : known && (stale || kind === "last_observed" || (terminal && kind !== "final")) ? "最后观测" : "";
  const averageCandidate = observation?.average_score ?? value?.average_score ?? saved?.average_score;
  const countCandidate = observation?.score_count ?? value?.score_count ?? saved?.score_count;
  const averageScore = typeof averageCandidate === "number" ? averageCandidate : null;
  const scoreCount = typeof countCandidate === "number" ? countCandidate : null;
  return { known, done, total, percent, stale, kind, waiting, source, averageScore, scoreCount };
}

function realtimeScoreText(average: number | null, count: number | null) {
  if (average === null) return null;
  const score = average >= 0 && average <= 1 ? `${(average * 100).toFixed(1)}%` : String(average);
  return `实时得分：${score}${count !== null ? `（已判分 ${count} 个）` : ""}`;
}

function MonitorProgress({ value, saved, error, terminal }: ProgressProps) {
  const { known, done, total, percent, stale, kind, waiting, source, averageScore, scoreCount } = progressView({ value, saved, error, terminal });
  const scoreText = realtimeScoreText(averageScore, scoreCount);
  return <div className={`run-progress ${kind}${terminal ? " terminal" : ""}${stale ? " stale" : ""}`} data-testid="run-progress">
    <div className="run-progress-head"><span>样本进度{source && `（${source}）`}</span>
      <b>{known ? `${done} / ${total} · ${percent}%` : waiting}</b>
    </div>
    {(known || !terminal) && (
      <div className={`run-progress-track${known ? "" : " unknown"}`} role="progressbar"
        aria-valuenow={percent} aria-valuemin={0} aria-valuemax={100} aria-label="样本进度"
        aria-valuetext={known ? `已完成 ${done} / ${total} 个样本，${percent}%${stale ? "，数据已过期" : ""}` : waiting}>
        <i style={known ? { width: `${percent}%` } : undefined} />
      </div>
    )}
    {scoreText && <small className="run-realtime-score" data-testid="run-realtime-score">{scoreText}</small>}
    <OnlineBadcaseLine value={value?.online_badcase} />
  </div>;
}

type ProgressEvent = { type: string; created_at: string; dataset?: string | null; summary?: string; summary_status?: string };
const PHASES = ["提交与排队", "环境准备", "测评执行", "结果归档", "任务完成"];
const PHASE_INDEX: Record<string, number> = {
  accepted: 0, queued: 0, follow_up_queued: 0,
  preparing: 1, fixture_preparing: 1,
  running: 2, fixture_collecting: 2,
  aggregating: 3, fixture_local_collected: 3, fixture_remote_collected: 3,
  completed: 4,
};
function toolDuration(value: Monitor["time_cost"]) {
  if (typeof value === "number") return formatDuration(value, true);
  if (!value) return null;
  const clock = /^(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)$/.exec(value.trim());
  if (!clock) return value;
  return formatDuration(Number(clock[1]) * 3600 + Number(clock[2]) * 60 + Number(clock[3]), true);
}

function useRunMonitor(runId: string, terminal: boolean) {
  const [value, setValue] = useState<Monitor | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      if (terminal || !document.hidden) {
        try {
          const row = await apiGet<Monitor>(`/runs/${runId}/monitor`, controller.signal);
          if (!controller.signal.aborted) { setValue(row); setError(""); }
        } catch {
          if (!controller.signal.aborted) setError("监控采集暂不可用，保留最后观测值");
        } finally {
          if (!controller.signal.aborted) setLoading(false);
        }
      }
      if (!controller.signal.aborted && !terminal) timer = setTimeout(refresh, 2000);
    };
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [runId, terminal]);

  return { value, loading, error };
}

function groupAttempts(items: NonNullable<Monitor["datasets"]>, results: DatasetResult[]) {
  const groups = new Map<string, NonNullable<Monitor["datasets"]>>();
  for (const item of items) {
    const name = measurementLabel(item) || (results.length === 1 && measurementLabel(results[0])) || item.task_name || `执行记录 ${item.attempt ?? groups.size + 1}`;
    const group = groups.get(name);
    if (group) group.push(item);
    else groups.set(name, [item]);
  }
  return Array.from(groups, ([name, records]) => {
    records.sort((a, b) => (b.attempt ?? 0) - (a.attempt ?? 0));
    return { name, records, latest: records[0] };
  });
}

type Quality = components["schemas"]["ReportQuality"];
const indicators = [
  ["case_failure_rate", "执行失败"],
  ["case_timeout_rate", "超时"],
  ["attempt_error_rate", "尝试错误"],
  ["truncated_case_rate", "发生截断"],
];

function QualityCounts({ items }: { items?: Quality[] }) {
  if (!items?.length) return null;
  return <section className="stack" aria-label="报告执行质量">
    <div className="spread"><h3>报告执行质量</h3>
      <span className="muted">当前报告选中尝试 · 命中数 / 可判定数</span></div>
    <TableWrap><table><thead><tr>
      <th>测评作业</th>{indicators.map(([key, name]) => <th key={key}>{name}</th>)}
    </tr></thead><tbody>{items.map(item => {
      const name = measurementLabel(item);
      const params = new URLSearchParams({ process: name, scope: "selected" });
      return <tr key={name}><td><a className="link" href={"#report/" + item.report_id + "?" + params}>{name}</a></td>
        {indicators.map(([key]) => {
          const stat = item.counts[key];
          return <td key={key}>{stat?.observed && stat.hits != null
            ? <>{stat.hits} / {stat.observed} · {Number((100 * stat.hits / stat.observed).toFixed(2))}%</>
            : "未采集"}
            {stat && <div className="muted">覆盖 {stat.observed}/{stat.expected}{key === "attempt_error_rate" ? " 次" : " 例"}</div>}</td>;
        })}
      </tr>;
    })}</tbody></table></TableWrap>
  </section>;
}

function Truncation({ item }: {item?: Quality}) {
  const stat = item?.counts.truncated_case_rate;
  if (!stat?.observed || stat.hits == null) return null;
  return <small>本版截断 {stat.hits} / {stat.observed} 例 · 覆盖 {stat.observed}/{stat.expected}</small>;
}

function stageClock(iso: string) {
  const time = new Date(iso);
  if (!Number.isFinite(time.valueOf())) return "未知";
  const fraction = iso.match(/\.(\d{1,6})/)?.[1];
  return time.toLocaleTimeString("zh-CN", { hour12: false }) + (fraction ? "." + fraction : "");
}

function StageProgress({ value }: { value?: Pick<Monitor, "stages"> | null }) {
  return <>{["inference", "judging"].map(key => {
    const stage = value?.stages?.[key];
    if (!stage) return null;
    return <p key={key}>
        {key === "inference" ? "推理" : "判分"} · {stage.status ? STATUS_LABEL[stage.status] || stage.status : "未采集状态"}
        {stage.source === "cli-native-v1" && "（原生归档）"}
        {stage.source === "workspace-native-v1" && "（作业归档）"}
        {stage.stale && "（最后观测）"}{" · 完成 "}{stage.finish_count ?? "—"}{stage.total_count != null && " / " + stage.total_count}
        {stage.started_at && <span title={[stage.started_at, stage.finished_at].filter(Boolean).join(" – ")}>
          {" · 开始 "}{stageClock(stage.started_at)}{stage.finished_at && " · 结束 " + stageClock(stage.finished_at)}
        </span>}
        {stage.finish_count != null && <> · 失败 {stage.failed_count}（超时 {stage.timeout_count}）{stage.cancelled_count != null && <> · 取消 {stage.cancelled_count}</>}</>}
      </p>;
  })}</>;
}

export function RunProgress({ runId, terminal, stage, state, createdAt, events = [], performanceTask = false, results = [], action, caseErrors = 0 }: {
  caseErrors?: number;
  runId: string; terminal: boolean; stage: string; state: string; createdAt?: string; events?: ProgressEvent[]; results?: DatasetResult[]; performanceTask?: boolean; action?: ReactNode;
}) {
  const { value, error } = useRunMonitor(runId, terminal);
  const datasets = groupAttempts(value?.datasets ?? [], results);
  const names = [...new Set([...results.map(measurementLabel), ...datasets.map(group => group.name)])];
  // Without per-dataset observations the monitor can return a run-wide archive count.
  const archiveOnly = datasets.length === 0 && value?.source === "archived_case_executions"
    && sampleCounts(value.finish_count, value.total_count) && !results.some(row => datasetSampleProgress(row));
  const grouped = names.length > 1 && !archiveOnly;
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const tick = () => { if (!document.hidden) setNow(Date.now()); };
    tick();
    if (terminal) return;
    const timer = setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
    return () => { clearInterval(timer); document.removeEventListener("visibilitychange", tick); };
  }, [runId, terminal]);
  const start = createdAt ? Date.parse(createdAt) : NaN;
  const endEvent = terminal
    ? events.filter(event => ["completed", "failed", "cancelled"].includes(event.type)).at(-1)
    : undefined;
  const recoveredAfterEnd = state === "completed" && endEvent &&
    events.slice(events.lastIndexOf(endEvent) + 1).some(event => event.type === "results_recovered");
  const end = terminal ? endEvent ? Date.parse(endEvent.created_at) : NaN : now;
  const elapsed = Number.isFinite(start) && Number.isFinite(end) && end >= start ? formatDuration(Math.floor((end - start) / 1000)) : "暂无时间记录";
  const stopped = state === "failed" || state === "cancelled" || state === "cancelling";
  const observedPhases = events.map(event => PHASE_INDEX[event.type]).filter(index => index !== undefined);
  const current = PHASE_INDEX[state] ?? observedPhases.at(-1) ?? -1;
  return <section className={`task-progress-panel${stopped ? " interrupted" : ""}`} aria-label="任务进度与耗时" data-state={state}>
    <div className="task-progress-summary">
      <h2>执行摘要</h2>
      {!terminal && <div className="run-current-stage"><span>当前阶段</span><strong>{stage}</strong></div>}
      <div className="run-timing"><span>{terminal ? "总耗时" : "当前耗时"}</span>
        <strong data-testid="run-elapsed">{elapsed}</strong>{action}</div>
    </div>
    <ol className="task-phase-steps" aria-label="任务阶段">
      {PHASES.map((label, index) => {
        const active = index === current;
        const phase = state === "completed" || index < current ? "done" : active ? (stopped ? "interrupted" : "current") : "pending";
        const status = { done: "已完成", interrupted: "最后记录阶段", current: "进行中", pending: terminal ? "无完成记录" : "待执行" }[phase];
        return <li key={label} className={phase} aria-current={active && !terminal ? "step" : undefined}
          aria-label={`${label}，${status}`} title={status}>
          <span className="task-phase-dot" aria-hidden="true">
            {phase === "done" ? "✓" : phase === "current" ? <span className="phase-spinner" /> : phase === "interrupted" ? "!" : index + 1}
          </span>{label}{index === 2 && caseErrors > 0 && <small className="run-status warning">{caseErrors} 个 Case 异常</small>}
        </li>;
      })}
    </ol>
    {terminal && current < 0 && <span>未记录结束前的阶段</span>}
    {!performanceTask && (grouped ? <div className="dataset-monitor-list" aria-label="数据集最新执行进度">
      {names.map(name => {
        const latest = datasets.find(group => group.name === name)?.latest;
        const saved = datasetSampleProgress(results.find(row => measurementLabel(row) === name));
        return <div key={name}>
          <div><b>{name}</b>{!terminal && latest?.tool_status && <span> · {STATUS_LABEL[latest.tool_status] ?? latest.tool_status}</span>}</div>
          <StageProgress value={latest} />
          <Truncation item={value?.quality?.find(item => measurementLabel(item) === name)} />
          <MonitorProgress value={latest ?? null} saved={saved} error={Boolean(error)} terminal={terminal} />
        </div>;
      })}
    </div> : <><StageProgress value={datasets[0]?.latest ?? value} /><MonitorProgress value={datasets[0]?.latest ?? value} saved={datasetSampleProgress(results[0])}
      error={Boolean(error)} terminal={terminal} /></>)}
    {!performanceTask && !grouped && <Truncation item={value?.quality?.[0]} />}
    {recoveredAfterEnd && <p>总耗时截至原始运行结束。</p>}
    {(value?.stale || error) && <p className="notice" role="status">{error ? "读取监控接口失败，保留上次观测。" : "监控数据更新延迟，保留上次观测。"}</p>}
  </section>;
}

const environmentLabels: Record<string, string> = {
  waiting_capacity: "等待容量", creating: "正在创建", submitting: "已分配",
  cleanup_pending: "待清理", cleaned: "已回收", not_created: "未创建",
};

const observationSources: Record<string, string> = {
  executor_lifecycle: "执行器状态",
  harbor_result_files: "Harbor 结果文件",
  pier_result_files: "Pier 结果文件",
  archived_case_executions: "已归档样本",
};

function ToolObservation({ value }: { value: Monitor }) {
  const fields = [
    ["任务名", value.task_name], ["运行 ID", value.run_id], ["执行尝试", value.attempt],
    ["工具状态", STATUS_LABEL[value.tool_status ?? ""] || value.tool_status],
    ["工具进程", value.process_id], ["工具开始时间", value.tool_start_time != null ? stamp(value.tool_start_time) : null],
    ["工具耗时", toolDuration(value.time_cost)], ["采集时间", value.observed_at && stamp(value.observed_at)],
    ["数据来源", value.source && (observationSources[value.source] || value.source)],
    ["日志", value.log_available == null ? null : value.log_available ? "已归档" : "未归档"],
    ["作业目录", value.job_dir_available == null ? null : value.job_dir_available ? "可用" : "不可用"],
  ];
  return <>
    <dl className="detail-properties monitor-properties">{fields.map(([label, field]) =>
      field != null && field !== "" && <div key={label}><dt>{label}</dt><dd>{field}</dd></div>)}</dl>
    {!!value.diagnostics?.length && <p>诊断：{value.diagnostics.join("、")}</p>}
  </>;
}

function MonitorJob({ name, result, attempts, group, terminal, error }: {
  name: string; result?: DatasetResult; attempts: JobEnvironment[];
  group?: ReturnType<typeof groupAttempts>[number]; terminal: boolean; error: boolean;
}) {
  const latest = group?.latest;
  const env = attempts.at(-1)?.environment;
  const status = latest?.tool_status;
  const tone = !status ? "neutral" : ["finish", "finished", "completed", "succeeded"].includes(status) ? "success"
    : status === "failed" ? "error" : "info";
  const errors = result?.outcome?.case_error_count;
  const saved = datasetSampleProgress(result);
  const progress = progressView({ value: latest ?? null, saved, terminal, error });
  const tool = env?.tool === "aisbench" ? "AISBench" : env?.tool === "harbor" ? "Harbor" : env?.tool;
  return <details className="monitor-job" aria-label={name}>
    <summary className="monitor-job-grid">
      <strong>{name}</strong>
      <span data-label="工具状态">
        <span className={`run-status ${tone}`}>{status ? STATUS_LABEL[status] || status : "未采集"}</span>
        {(latest?.stale || progress.stale) && <small>观测已过期</small>}
      </span>
      <span className="monitor-job-count" data-label="样本进度">
        {progress.known ? <>
          <span>{progress.done} / {progress.total} <small>{progress.source || "观测"}</small></span>
          <span className="run-progress-track"><i style={{ width: `${progress.percent}%` }} /></span>
          {realtimeScoreText(progress.averageScore, progress.scoreCount) &&
            <small data-testid="monitor-job-score">{realtimeScoreText(progress.averageScore, progress.scoreCount)}</small>}
        </> : <small>{progress.waiting}</small>}
      </span>
      <span data-label="Case 异常">{errors ? <span className="run-status warning">
        <CircleAlert size={14} aria-hidden="true" />{errors} 个
      </span> : <span className="muted">{count(errors)}</span>}</span>
      <span data-label="工具版本">{tool || "—"}{env?.revision &&
        <code title={env.revision}>{env.revision.slice(0, 10)}</code>}</span>
      <span data-label="执行资源">{env ? environmentLabels[env.state] || env.state : "—"}
        {env?.host && <small>{env.host}</small>}</span>
      <span data-label="采集时间">{stamp(latest?.observed_at)}</span>
      <span className="monitor-job-toggle"><span>详情</span><ChevronDown size={16} aria-hidden="true" /></span>
    </summary>
    <div className="monitor-job-body">
      <StageProgress value={latest} />
      {!attempts.length && !group && <p className="muted">暂无该作业的执行环境和工具观测记录。</p>}
      {attempts.map(({ round, job_id, environment: env }) => <div key={job_id}>
        {attempts.length > 1 && <p>第 {round} 轮 · 作业 {job_id}</p>}
        <dl className="detail-properties monitor-properties">
          <div className="monitor-version"><dt>工具版本</dt><dd>{env.tool} · <code>{env.revision}</code></dd></div>
          <div><dt>SSH 主机</dt><dd>{env.host || env.resource_id}</dd></div>
          {env.container_id && <div><dt>容器</dt><dd>{env.container_id}</dd></div>}
          <div><dt>资源状态</dt><dd>{environmentLabels[env.state] || env.state}</dd></div>
          <div className="monitor-output-path"><dt>测评机原始输出目录</dt><dd>
            {env.host_output_path ? <><code>{env.host_output_path}</code>
              <CopyIdentifier value={env.host_output_path} label="复制路径" /></> : "未记录"}
          </dd></div>
        </dl>
      </div>)}
      {group?.records.map((record, index) => <div key={record.attempt ?? index}>
        <ToolObservation value={record} />
        {record.finish_count != null && <p>观测样本 {record.finish_count} / {record.total_count ?? "—"}{record.stale && "（已过期）"}</p>}
      </div>)}
      {saved && saved.source !== "archived_case_executions" && <p>最后观测样本 {saved.finish_count} / {saved.total_count}{saved.stale && "（已过期）"}</p>}
      <OnlineBadcasePanel value={latest?.online_badcase} />
    </div>
  </details>;
}

export function MonitorSnapshots({ runId, terminal, results = [], jobs = [] }: { runId: string; terminal: boolean; results?: DatasetResult[]; jobs?: JobEnvironment[] }) {
  const { value, loading, error } = useRunMonitor(runId, terminal);
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [snapshotOffset, setSnapshotOffset] = useState(0);
  const [snapshotMessage, setSnapshotMessage] = useState("");
  const [selected, setSelected] = useState("");
  const [evidence, setEvidence] = useState<unknown>(null);

  const [evidenceError, setEvidenceError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    setSnapshots([]); setNext(null); setSelected("");
    setSnapshotMessage("正在读取监控快照…");
    apiGetPage<Snapshot[]>(`/runs/${runId}/monitor/snapshots?limit=${PAGE}&offset=${snapshotOffset}&include_summary=true`, controller.signal)
      .then(page => {
        if (controller.signal.aborted) return;
        setSnapshots(page.data); setNext(page.next_offset);
        setSnapshotMessage(page.data.length ? "" : "本次运行暂无监控快照。");
      }).catch(() => { if (!controller.signal.aborted) setSnapshotMessage("监控快照目录暂不可用。"); });
    return () => controller.abort();
  }, [runId, snapshotOffset]);

  useEffect(() => {
    setEvidence(null); setEvidenceError("");
    if (!selected) return;
    const controller = new AbortController();
    apiGet(`/runs/${runId}/monitor/snapshots/${selected}`, controller.signal)
      .then(data => { if (!controller.signal.aborted) setEvidence(data); })
      .catch(() => { if (!controller.signal.aborted) setEvidenceError("证据尚未归档或校验未通过"); });
    return () => controller.abort();
  }, [runId, selected]);

  const collected = value && (value.collection_status !== "not_collected" || value.log);
  const datasets = groupAttempts(value?.datasets ?? [], results);
  const names = [...new Set([...results.map(measurementLabel), ...jobs.map(measurementLabel), ...datasets.map(group => group.name)])];
  const multi = names.length > 1 && datasets.length > 0;
  const finalCount = datasets.filter(({ latest }) => latest.snapshot_kind === "final").length;
  const allFinal = multi && finalCount === names.length;
  const kind = multi ? allFinal ? "final" : "live" : value?.snapshot_kind || "live";
  const headerKind = multi
    ? allFinal ? "全部作业终态已归档" : `${finalCount} / ${names.length} 个作业已归档终态快照`
    : KIND_LABEL[kind] || kind;
  const kindTone = value?.stale || error ? "orange" : kind === "final" ? "green" : kind === "live" ? "blue" : "orange";
  const evidenceRow = typeof evidence === "object" && evidence !== null ? (evidence as Record<string, unknown>) : null;
  const selectedSnapshot = snapshots.find((row) => row.id === selected);
  const projection = evidenceRow && typeof evidenceRow.projection === "object" ? evidenceRow.projection : evidence;
  const detail = projection as Partial<Monitor> | null;
  const raw = evidenceRow?.raw;

  return <section className="stack" aria-label="监控快照">
    <div className="spread"><div className="inline"><h3>工具运行详情</h3>
      {names.length > 0 && <span className="muted">{names.length} 个作业</span>}
    </div>{value && <ManagementDrawer title="查看原始数据">
      <pre className="snapshot" data-testid="monitor-raw">{JSON.stringify(value, null, 2)}</pre>
    </ManagementDrawer>}</div>
    {error || value?.stale ? <p className="notice" role="status">{error || "监控数据更新延迟，保留上次观测。"}</p>
      : !collected && <p role="status">{loading ? "正在读取工具监控…" : "本次运行未采集工具监控。"}</p>}
    {collected && !datasets.length && <ToolObservation value={value} />}
    {collected && !datasets.length && <OnlineBadcasePanel value={value?.online_badcase} />}
    {names.length > 0 && <div className="monitor-jobs">
      <div className="monitor-job-grid monitor-job-header" aria-hidden="true">
        <span>测评作业</span><span>工具状态</span><span>样本进度</span><span>Case 异常</span>
        <span>工具版本</span><span>执行资源</span><span>采集时间</span>
      </div>
      {names.map(name => {
        const result = results.find(row => measurementLabel(row) === name);
        const attempts = jobs.filter(job => measurementLabel(job) === name).sort((a, b) => a.round - b.round);
        if (!attempts.length && result?.execution_environment) {
          attempts.push({ repeat_index: result.repeat_index ?? 1, repeat_count: result.repeat_count ?? 1, round: 1,
            job_id: result.id, dataset: result.dataset, environment: { host: null, ...result.execution_environment } });
        }
        return <MonitorJob key={name} name={name} result={result} attempts={attempts}
          group={datasets.find(item => item.name === name)} terminal={terminal} error={Boolean(error)} />;
      })}
    </div>}
    <QualityCounts items={value?.quality} />
    <h3>监控快照</h3>
    {collected && <div className="inline"><span>采集状态</span><span className={`badge ${kindTone}`}>{headerKind}</span></div>}
    {evidenceError && <p role="status">{evidenceError}</p>}
    {snapshotMessage && <p role="status" className="muted">{snapshotMessage}</p>}
    {snapshots.length > 0 && (
      <ol className="monitor-list" data-testid="monitor-snapshots">
        {snapshots.map((row) => (
          <li key={row.id}>
            <button
              type="button"
              className={`link ${selected === row.id ? "active" : ""}`}
              aria-pressed={selected === row.id}
              onClick={() => setSelected(row.id)}
            >
              <span className={`badge ${row.kind === "final" ? "green" : row.kind === "live" ? "blue" : "orange"}`}>{SNAPSHOT_LABEL[row.kind] ?? row.kind}</span>
              <span>{stamp(row.created_at)}</span>
              <span className="monitor-snapshot-dataset">数据集 · {measurementLabel(row) || "未记录"}</span>
              <span className="monitor-snapshot-summary">
                {row.summary || (row.summary_status === "unavailable" ? "摘要暂不可用" : "未记录进展")}
              </span>
              <span className="mono">{row.sha256.slice(0, 12)}</span>
            </button>
          </li>
        ))}
      </ol>
    )}
    {snapshots.length > 0 && (
      <div className="pagination">
        <button disabled={snapshotOffset === 0} onClick={() => setSnapshotOffset(Math.max(0, snapshotOffset - PAGE))}>上一页</button>
        <span>第 {snapshotOffset / PAGE + 1} 页</span>
        <button disabled={next === null} onClick={() => next !== null && setSnapshotOffset(next)}>下一页</button>
      </div>
    )}
    {evidence !== null && (
      <div className="monitor-evidence">
        <h4>快照内容 · 已通过完整性校验</h4>
        <StageProgress value={detail} />
        <p>{detail?.progress_description?.trim() || detail?.progress_text?.trim() || "未记录进展"}</p>
        <dl className="detail-properties">
          <div><dt>数据集</dt><dd>{(selectedSnapshot && measurementLabel(selectedSnapshot)) || "未记录"}</dd></div>
          <div><dt>采集时间</dt><dd>{stamp(detail?.observed_at)}</dd></div>
          {selectedSnapshot && <div><dt>校验指纹</dt><dd className="mono">{selectedSnapshot.sha256.slice(0, 12)}</dd></div>}
          {detail?.log_available !== undefined && (
            <div><dt>日志</dt><dd>{detail.log_available ? "已归档" : "未归档"}</dd></div>
          )}
          {detail?.job_dir_available !== undefined && (
            <div><dt>作业目录</dt><dd>{detail.job_dir_available ? "可用" : "不可用"}</dd></div>
          )}
        </dl>
        {!!detail?.diagnostics?.length && <p>诊断：{detail.diagnostics.join("、")}</p>}
        <details>
          <summary>投影字段</summary>
          <pre className="snapshot" data-testid="monitor-evidence">{JSON.stringify(projection, null, 2)}</pre>
        </details>
        {raw !== undefined && (
          <details>
            <summary>原始字段（脱敏）</summary>
            <pre className="snapshot">{JSON.stringify(raw, null, 2)}</pre>
          </details>
        )}
      </div>
    )}
  </section>;
}

export function RunLog({ runId, datasets }: { runId: string; datasets: Measurement[] }) {
  const multi = datasets.length > 1;
  const [logDataset, setLogDataset] = useState("");
  const selected = datasets.find(row => measurementLabel(row) === logDataset);
  const key = selected?.dataset;
  const index = selected?.repeat_index;
  const [log, setLog] = useState<ArchivedLog | null>(null);
  const [logMessage, setLogMessage] = useState("");

  useEffect(() => {
    setLog(null);
    if (multi && !key) { setLogMessage("请选择日志数据集"); return; }
    const controller = new AbortController();
    setLogMessage("正在读取归档日志…");
    const query = new URLSearchParams();
    if (key) query.set("dataset_key", key);
    if (index && index > 1) query.set("repeat_index", String(index));
    apiGet<ArchivedLog>(`/runs/${runId}/monitor/log${query.size ? "?" + query : ""}`, controller.signal)
      .then(row => { if (!controller.signal.aborted) { setLog(row); setLogMessage(""); } })
      .catch(() => { if (!controller.signal.aborted) setLogMessage("本次运行未归档执行日志，或日志校验未通过。"); });
    return () => controller.abort();
  }, [runId, key, index, multi]);

  return <section className="stack run-section run-archive-log" aria-label="执行日志">
    <h3>归档日志</h3>
    {multi && <label>日志数据集 <select aria-label="日志数据集" value={logDataset} onChange={e => setLogDataset(e.target.value)}><option value="">请选择数据集</option>{datasets.map(measurementLabel).map(d => <option key={d} value={d}>{d}</option>)}</select></label>}
    {logMessage && <p role="status" className="muted">{logMessage}</p>}
    {log && (
      <>
        <p className="muted">来源：归档作业日志 · SHA-256 {log.sha256.slice(0, 12)} · 读取时已核验完整性。</p>
        <pre className="snapshot monitor-log" data-testid="monitor-log" tabIndex={0} aria-label="归档日志正文">{log.content}</pre>
      </>
    )}
  </section>;
}
