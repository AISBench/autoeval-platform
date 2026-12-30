import { useEffect, useMemo, useState } from "react";
import type { components } from "../../shared/types/api";
import { apiGet } from "../../shared/api";
import { measurementLabel } from "../../shared/measurements";
import type { Report } from "./ReportView";
import type { DatasetChartResult } from "./ReportCharts";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import { CaseHistory } from "./CaseHistory";
import { caseCoverage, reasons, roundSplit, roundTruncated, scopeCoverage, splitReason, splits,
  type TokenCounts, type Coverage, type Round, type Split } from "./verifiedUsage";
import "./process.css";

type Scope = "selected" | "cumulative";
type Bin = { lower: number; upper: number | null; count: number };
type Metric = components["schemas"]["ProcessMetric"];
type Distribution = Metric & { bins: Bin[]; p50?: number; p90?: number; p95?: number };
type Metrics = Record<string, Metric>;
export type ProcessData = { observation_rule?: string; tokenizer_status?: components["schemas"]["ProcessMetrics"]["tokenizer_status"]; agent: boolean; metrics: Metrics } & Record<Scope, {
  metrics: Metrics; case_token_distribution: Record<string, Distribution>;
}>;
type Attempt = { attempt: number; status: string; usage: TokenCounts; timeout: boolean | null; timeout_stage?: string;
  inference: number | null; judging: number | null; rounds: Round[]; source: string;
  sources?: Record<string,string>; generated?: number | null; truncated?: number;
  rule_version?: string; tokenizer_version?: string; events_sha256?: string };
type Row = Pick<components["schemas"]["ProcessCase"], "score" | "round_coverage"> & { sample_id: string; failed: boolean | null; timeout: boolean | null; value: number | null;
  iterations: number | null; truncated: boolean | null;
  selection?: {n: number; selected: string; selector_version: string; correct: boolean; sequence_scores?: number[]} | null;
  usage: TokenCounts & { sources?: Record<string,string>; attempts: Attempt[]; source: string; detail_unavailable?: boolean } };
type Page = { items: Row[]; total: number };
const overview = ["accuracy", "case_failure_rate", "case_timeout_rate", "mean_input_tokens_per_case",
  "mean_output_tokens_per_case", "mean_total_tokens_per_case"];
const labels: Record<string, string> = {
  accuracy: "准确率", case_failure_rate: "执行失败率", case_timeout_rate: "超时率",
  mean_input_tokens_per_case: "每例平均输入 Token", mean_output_tokens_per_case: "每例平均输出 Token",
  mean_total_tokens_per_case: "每例平均总 Token", mean_score: "原生平均得分",
  attempt_error_rate: "尝试错误率", truncated_case_rate: "截断样本占比",
  mean_case_truncation_rate: "逐例截断比例均值", best_of_n_accuracy: "选优准确率",
  mean_input_tokens_per_attempt: "每次尝试输入", mean_output_tokens_per_attempt: "每次尝试输出",
  mean_think_tokens_per_attempt: "每次尝试思考", mean_think_tokens_per_attempt_estimated: "每次尝试思考（估算）",
  mean_reasoning_tokens_per_case: "每例推理", mean_first_prompt_tokens_per_case: "首轮输入",
  mean_output_tokens_per_iteration: "每轮输出", mean_reasoning_tokens_per_iteration: "每轮推理",
  mean_think_tokens_per_iteration_verified: "每轮思考（核验）", mean_other_tokens_per_iteration_estimated: "每轮其他（估算）",
  mean_content_tokens_per_iteration: "每轮正文（原生）", mean_content_tokens_per_iteration_estimated: "每轮正文（估算）",
  mean_judging_seconds: "平均判分耗时",
  mean_inference_seconds: "平均推理耗时", mean_iterations_per_case: "每例平均轮次",
  max_iterations_per_case: "最多轮次", min_iterations_per_case: "最少轮次",
};
const dims: Record<string,string> = { total: "总量", input: "输入", output: "输出", reasoning: "推理",
  think: "思考", content: "正文", other: "其他", think_estimated: "思考（估算）",
  content_estimated: "正文（估算）", other_estimated: "其他（估算）" };
const fmt = (n?: number | null, precision = 2) => n == null ? "—" : n.toLocaleString("zh-CN", { maximumFractionDigits: precision });
const seconds = (n: number) => n > 0 && n < 0.001 ? fmt(n * 1e6, 2) + " μs" :
  n > 0 && n < 1 ? fmt(n * 1000, 2) + " ms" : fmt(n, 3) + " s";
const range = (b: Bin) => b.upper == null ? "≥ " + fmt(b.lower) : "[" + fmt(b.lower) + ", " + fmt(b.upper) + ")";

const outcomes = { all: "全部样本", scored: "已评分", correct: "得分为 1", zero: "得分为 0", failed: "执行失败", timeout: "超时", truncated: "截断",
  selection_verified: "选优已核验", selection_correct: "选优正确", selection_wrong: "选优错误" };
type Outcome = keyof typeof outcomes;
export type Drill = (value: Outcome, dimension?: string) => void;
const outcomeTargets: Partial<Record<string, Outcome>> = {
  accuracy: "scored", case_failure_rate: "failed", case_timeout_rate: "timeout",
  best_of_n_accuracy: "selection_verified", truncated_case_rate: "truncated",
};
const tokenTargets: Record<string, string> = {
  mean_input_tokens_per_case: "input", mean_output_tokens_per_case: "output", mean_total_tokens_per_case: "total",
};
function initialOutcome(params: URLSearchParams): Outcome {
  const key = params.get("outcome");
  return key && Object.hasOwn(outcomes, key) ? key as Outcome : "all";
}

function observationNote(key: string, metric: Metric) {
  const code = metric.missing_reason;
  if (key === "mean_content_tokens_per_iteration" && metric.observed === 0 && code === "missing_split") {
    return "缺少原生正文计数";
  }
  if (code && code !== "not_collected" && explanations[code]) return explanations[code];
  if (metric.observed === metric.expected && metric.value != null) return "";
  // Historical summaries only supplied a generic missing code.
  const fallback: Record<string, string> = {
    case_failure_rate: "缺少样本执行终态", case_timeout_rate: "缺少超时判定依据",
    attempt_error_rate: "缺少尝试执行终态", mean_score: "缺少可核验评分",
    mean_content_tokens_per_iteration: "缺少原生正文计数",
    mean_think_tokens_per_attempt: "缺少完整思考计数",
    mean_inference_seconds: "缺少模型请求计时", mean_judging_seconds: "缺少判分计时",
    mean_case_truncation_rate: "缺少完整的生成结束原因", truncated_case_rate: "缺少完整的生成结束原因",
  };
  return fallback[key] ?? (key.includes("iterations_per_case") ? "缺少完整轮次记录" :
    key.includes("tokens") ? "缺少完整用量记录" : "缺少有效观测");
}

function Cards({ keys, metrics, pending, drill }: {drill?: Drill; keys: string[]; metrics?: Metrics; pending?: string}) {
  return <div className="process-cards" data-count={keys.length}>{keys.map(key => {
    const m = metrics?.[key];
    const note = m && observationNote(key, m);
    const target = outcomeTargets[key];
    const dimension = tokenTargets[key];
    const unit = !m || m.unit === "Token" ? "" : m.unit === "%" ? "%" : " " + m.unit;
    return <div key={key} className="process-stat"><span>{labels[key]}</span>
      <strong className={(target === "failed" || target === "timeout") && m?.value ? "case-status error" : undefined}>{m?.value == null ? pending || (m?.missing_reason === "unverified" ? "未核验" : m?.missing_reason === "incomplete_selection" ? "选优证据不全" : "未采集")
        : m.unit === "s" ? seconds(m.value) : fmt(m.value, key === "mean_score" ? 4 : 2) + unit}</strong>
      {drill && target && (m?.value != null || (target === "selection_verified" && !!m?.observed)) && <button className="link" onClick={() => drill(target)}>
        查看{outcomes[target]}样本 →
      </button>}
      {drill && dimension && m?.value != null && <button className="link" onClick={() => drill("all", dimension)}>
        查看{dims[dimension]}分布 →
      </button>}
      {m && <small>{m.unit === "%" && m.value != null && m.numerator != null && key !== "mean_case_truncation_rate" && <>{key === "accuracy" || key === "best_of_n_accuracy" ? "正确" : "命中"} {m.numerator}/{m.denominator} · </>}
        覆盖 {m.observed}/{m.expected}{key.includes("per_iteration") && " 轮"}
        {note && <> · {note}</>}
        {m.source === "estimated" && m.observed > 0 && " · 分词器估算"}</small>}</div>;
  })}</div>;
}

function ScopeSelect({ scope, set }: { scope: Scope; set: (s: Scope) => void }) {
  return <select aria-label="Token 范围" value={scope} onChange={e => set(e.target.value as Scope)}>
    <option value="selected">本版选中用量</option><option value="cumulative">截至本版累计用量</option>
  </select>;
}

function Overview({ data, scope, children, pending, drill }: { drill: Drill; data?: ProcessData; scope: Scope;
  children: React.ReactNode; pending?: string }) {
  return <div className="process-block"><div className="process-tools"><h2>指标概览</h2>{children}</div>
    <Cards drill={drill} keys={overview} metrics={{ ...data?.metrics, ...data?.[scope].metrics }} pending={pending} /></div>;
}

export function TaskMetrics({ report, generated, fallback, jobs, showCases }: { report: Report | null; generated: boolean;
  showCases: (label:string) => void; fallback: React.ReactNode; jobs: { dataset: string; repeat_index?: number; repeat_count?: number }[] }) {
  const [version, setVersion] = useState("");
  const [prior, setPrior] = useState<Report | null>(null);
  const [error, setError] = useState(false);
  const [label, setLabel] = useState("");
  const [scope, setScope] = useState<Scope>("selected");
  useEffect(() => {
    if (!version) return;
    const controller = new AbortController();
    apiGet<Report>("/reports/" + version, controller.signal).then(value => {
      if (!controller.signal.aborted) setPrior(value);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [version]);
  const active = version ? prior?.id === version ? prior : null : report;
  const sections = active?.dataset_results ?? [];
  const selected = sections.find(d => measurementLabel(d) === label) ?? sections[0];
  if ((generated && !report) || (report && !report.dataset_results?.some(d => d.process_metrics))) return <>{fallback}</>;
  const items = sections.length ? sections : jobs;
  const query = new URLSearchParams({ process: selected ? measurementLabel(selected) : "", scope });
  const data = selected?.evidence_status === "verified" ? selected.process_metrics : undefined;
  return <section className="run-section" aria-label="指标概览">
    <Overview data={data} scope={scope} drill={(value, dimension) => {
      if (!active) return;
      query.set("outcome", value);
      if (dimension) query.set("dimension", dimension);
      location.hash = "report/" + active.id + "?" + query;
    }} pending={data ? undefined : !generated ? "待生成" : error || active ? "证据不可用" : "核验中"}>
      {(report?.versions?.length ?? 0) > 1 && <select aria-label="报告版本" value={version || report?.id}
        onChange={e => { setError(false); setVersion(e.target.value === report?.id ? "" : e.target.value); }}>
        {report?.versions?.map(v => <option key={v.id} value={v.id}>V{v.version}</option>)}</select>}
      <select aria-label="数据集与测评序号" value={selected ? measurementLabel(selected) : label} onChange={e => setLabel(e.target.value)}>
        {items.map(item => <option key={measurementLabel(item)}>{measurementLabel(item)}</option>)}</select>
      {selected?.summary.gate_status === "PENDING" && <span role="status">本项门禁待定 · 判分证据不足</span>}
      {selected && (selected.validity !== "complete" || !!data?.metrics.case_failure_rate?.value) && <span>执行异常或归档不完整</span>}
      <ScopeSelect scope={scope} set={setScope} />
      {!generated && jobs.length > 0 && <button className="link" onClick={() => showCases(label || measurementLabel(jobs[0]))}>查看样本</button>}
      {data && active && <a className="link" href={"#report/" + active.id + "?" + query}>查看过程指标 →</a>}
    </Overview>
    {version && active && !data && <a className="link" href={"#report/" + version}>查看该版本原始执行结果</a>}
  </section>;
}

const status = (row: Row) => (row.failed == null ? "未知" : row.failed ? "失败" : "成功")
  + (row.timeout ? " · 超时" : "") + (row.truncated ? " · 截断" : "");

function coverageLabel(c: Coverage) {
  if (c.unknownAttempts) return `已记录 ${c.observed}/${c.expected} 轮`;
  return c.expected ? `${c.observed}/${c.expected} ${c.unit} · ${fmt(100 * c.observed / c.expected)}%` : "—";
}

function CoverageText({ coverage }: {coverage: Coverage}) {
  return <span className="split-coverage">
    {coverageLabel(coverage)}
    {coverage.reason && <small>{coverage.reason}</small>}
  </span>;
}

function partialValue(c: Coverage, key: Split) {
  if (!c.totals) return null;
  const source = c.estimated?.has(key) ? "估算" : "核验";
  const hint = [dims[key] + "（" + source + "）", "仅含已核验部分", coverageLabel(c), c.reason].filter(Boolean).join(" · ");
  return <span className="verified-subtotal" title={hint} aria-label={hint + " · " + fmt(c.totals[key])}>
    {fmt(c.totals[key])}*
  </span>;
}

function splitValue(usage: Row["usage"], key: Split, c: Coverage, missing = "—") {
  if (usage[key] == null) return partialValue(c, key) ?? missing;
  const estimated = (usage.sources?.[key] ?? usage.source) === "estimated";
  return fmt(usage[key]) + (estimated ? "（估算）" : "");
}

function Composition({ values, coverage }: {values: Record<string, Distribution>; coverage?: Coverage}) {
  const total = values.total;
  const rows = ["input", "output", ...splits.flatMap(key => {
    const estimated = key + "_estimated";
    if (!values[estimated]) return [key];
    return values[key] ? [key, estimated] : [estimated];
  })];
  const single = total.expected === 1 && coverage?.totals ? coverage : undefined;
  const totals = coverage?.totals;
  const max = Math.max(1, ...rows.map(k => values[k]?.value ?? 0), ...Object.values(single?.totals ?? {}));
  const partial = rows.some(k => values[k]?.observed !== total.expected);
  return <section className="process-chart" aria-label="每例 Token 构成">
    <h3>每例 Token 构成</h3>
    <div>输入与输出合计　<strong>{total.numerator == null ? "未采集" : fmt(total.numerator) + " Token"}</strong>
      <small>覆盖 {total.observed}/{total.expected} 例</small></div>
    <div className="process-composition">{rows.map(key => {
      const metric = values[key];
      const kind = key.split("_")[0];
      const split = splits.find(k => k === kind);
      const fallback = split && metric?.value == null && single ? partialValue(single, split) : null;
      const value = metric?.value ?? (split && single?.totals?.[split]);
      return <div key={key} data-kind={kind}>
        <span>{split && "其中 · "}{dims[key]}{fallback && split && single?.estimated?.has(split) && "（估算）"}</span>
        <div className="process-track">{value != null && value > 0 && <i style={{width: value/max*100 + "%"}} />}</div>
        <strong>{fallback ?? (value == null ? split && totals ? "无完整样本" : "未采集" : fmt(value))}
          {metric?.value != null && metric.observed !== metric.expected && <small>覆盖 {metric.observed}/{metric.expected}</small>}</strong>
      </div>;
    })}</div>
    <footer>{totals && coverage ? <>
      <div className="split-caption">* 已核验部分 · {coverageLabel(coverage)}</div>
      {!single && <div>全部样本已核验轮次合计　{splits.map(k => dims[k] + " " + fmt(totals[k])).join(" · ")}</div>}
      {coverage.reason && <div>{coverage.reason}</div>}
      部分用量不计入逐例分布，原生推理单独保留。
    </> : coverage?.reason ? coverage.reason : partial ? "仅统计各项有效观测，缺失用量不补零。" : "思考、正文和其他均属于输出，合计时只计一次。"}</footer>
  </section>;
}

const explanations: Record<string,string> = {
  ...reasons, missing_terminal_status: "缺少执行终态", missing_timeout_status: "缺少超时判定依据",
  missing_score: "缺少可核验评分", incomplete_iterations: "缺少完整轮次记录",
  not_collected: "缺少有效观测", unavailable: "原生证据不可用", unverified: "评分证据不足",
  not_applicable: "当前任务不适用", incomplete_selection: "缺少完整候选或原生选择记录",
  no_request_timing: "缺少模型请求计时", no_judging_timing: "缺少判分计时",
  missing_finish_reason: "缺少完整的生成结束原因",
};

function Rounds({ rounds }: {rounds: Round[]}) {
  const [filter, setFilter] = useState("all");
  if (!rounds.length) return null;
  const rows = rounds.map((r,i) => {
    const { think, content, other, complete, reason } = roundSplit(r);
    const truncated = roundTruncated(r);
    const missing = !complete || !r.finish_reason || [r.input,r.output,r.reasoning,r.inference_seconds].some(v => v == null);
    return { r, index:i+1, complete, reason, truncated, missing, think, content, other };
  });
  const count = rows.filter(row => row.complete).length;
  const matches = rows.filter(row => filter === "truncated" ? row.truncated : filter === "split" ? !row.complete : filter === "missing" ? row.missing : true);
  return <section className="process-rounds">
    <div className="process-tools">
      <h3>逐轮诊断</h3>
      <span>拆分覆盖 {count}/{rows.length} 轮 · {fmt(count * 100 / rows.length)}%</span>
      <select aria-label="筛选轮次" value={filter} onChange={e => setFilter(e.target.value)}>
        <option value="all">全部轮次</option><option value="truncated">截断轮次</option>
        <option value="split">拆分失败</option><option value="missing">缺失观测</option>
      </select>
    </div>
    <p className="muted">推理为原生计数。经核验的思考与推理重合时只计一次。{count < rows.length && "部分用量不计入逐例分布。"}</p>
    {!matches.length ? <p>没有符合条件的轮次</p> : <div className="process-round-scroll">
      <table aria-label="逐轮用量与结束原因">
        <thead><tr>{["轮次","输入","输出","推理","思考","正文","其他","结束原因","推理耗时","拆分来源或缺失原因"].map(s => <th key={s}>{s}</th>)}</tr></thead>
        <tbody>{matches.map(({r,index,complete,reason,truncated,think,content,other}) => <tr key={index}>
          <td>{index}</td>{[r.input,r.output,r.reasoning,think,content,other].map((v,j) => <td key={j}>{fmt(v)}</td>)}
          <td>{truncated && "截断 · "}{r.finish_reason ?? "—"}</td>
          <td>{r.inference_seconds == null ? "—" : seconds(r.inference_seconds)}</td>
          <td>{complete ? r.content_estimated != null ? "正文与其他为估算" : "原生采集"
            : splitReason(reason)}</td>
        </tr>)}</tbody>
      </table>
    </div>}
  </section>;
}

function CaseDetails({ row, report, selected, scope, close }: {
  row: Row; report: Report; selected: DatasetChartResult; scope: Scope; close: () => void;
}) {
  const [history, showHistory] = useState(false);
  const version = report.versions?.find(v => v.id === report.id)?.version;
  const usage = row.usage;
  const coverage = caseCoverage(usage, row.round_coverage);
  const tool = selected.context?.tool?.family;
  return <ManagementDrawer title="样本详情" hideTrigger open onDismiss={close}>
    <section className="process-case">
      <h3>{row.sample_id}</h3>
      <span>{selected.dataset_key} {version && " / 第 " + version + " 版"} / 第 {selected.repeat_index ?? 1} 次测评</span>
      <div className="process-usage"><h3>Token 用量</h3>
        输入 {fmt(usage.input)} · 输出 {fmt(usage.output)} · 总量 {fmt(usage.total)} Token
      </div>
      <h3>输出明细</h3>
      <div className="process-tools">分项覆盖 <CoverageText coverage={coverage} /></div>
      {coverage.totals && <span>* 仅含已核验部分。{coverage.estimated?.size
        ? [...coverage.estimated].map(k => dims[k]).join("、") + "含分词器估算。" : ""}部分用量不计入逐例分布。</span>}
      <dl>{splits.map(k => <div key={k}><dt>{dims[k]}</dt><dd>{splitValue(usage, k, coverage, "未采集")}</dd></div>)}
        {usage.reasoning != null && <div><dt>推理</dt><dd>{fmt(usage.reasoning)}</dd></div>}</dl>
      <h3>执行记录</h3>
      <dl>
        <div><dt>统计范围</dt><dd>{scope === "selected" ? "本版选中" : "截至本版累计"}</dd></div>
        <div><dt>执行状态</dt><dd>{status(row)}</dd></div>
        <div><dt>本版得分</dt><dd>{fmt(row.score, 4)}</dd></div>
        {tool && <div><dt>测评工具</dt><dd>{tool}</dd></div>}
        {row.iterations != null && <div><dt>迭代轮次</dt><dd>{fmt(row.iterations)}</dd></div>}
      </dl>
      <div className="process-tools">
        <button className="link" onClick={() => showHistory(!history)}>{history ? "关闭执行证据" : "查看此样本的历次执行证据"}</button>
        <button onClick={e => { e.currentTarget.closest("dialog")?.close(); close(); }}>返回样本列表</button>
      </div>
      {history && <section>
        <h3>{row.sample_id} · 任务历史（含其他版本）</h3>
        <CaseHistory initialSample={row.sample_id} initialRun={report.run_id}
          fixedDataset={measurementLabel(selected)} datasets={[selected]} />
      </section>}
      {row.usage.detail_unavailable && <p>逐轮明细超过归档大小限制</p>}
      {row.selection && <p>本版原生选优 · {row.selection.n} 个候选 · 选中 ID {row.selection.selected} · {row.selection.correct ? "正确" : "错误"}
        <br />{row.selection.selector_version}
        {row.selection.sequence_scores && <> · 排名分 {row.selection.sequence_scores.map(n => fmt(n, 5)).join(" / ")}</>}</p>}
      {row.usage.attempts.map(t => <div key={t.attempt}>
        <b>尝试 {t.attempt} · {t.status === "success" ? "成功" : t.status === "failed" ? "失败" : "未知"}{t.timeout ? t.timeout_stage === "judging" ? " · 判分超时" : t.timeout_stage === "inference" ? " · 推理超时" : " · 超时" : ""}</b>
        <p>输入 {fmt(t.usage.input)} · 输出 {fmt(t.usage.output)} · 总量 {fmt(t.usage.total)} · 推理耗时 {t.inference == null ? "—" : seconds(t.inference)} · 判分耗时 {t.judging == null ? "—" : seconds(t.judging)}</p>
        {splits.some(k => t.usage[k] != null) && <p>输出分项 · {splits.map(k =>
          dims[k] + " " + fmt(t.usage[k]) + (t.usage[k] != null && (t.sources?.[k] ?? t.source) === "estimated" ? "（估算）" : "")
        ).join(" · ")}</p>}
        {t.generated != null && <p>生成 {t.generated} 次 · 截断 {fmt(t.truncated)} 次</p>}
        {t.rule_version && <p>拆分规则 {t.rule_version}{t.tokenizer_version && <> · 分词器 <code>{t.tokenizer_version}</code></>}</p>}
        {t.events_sha256 && <p>事件 SHA-256 <code>{t.events_sha256}</code></p>}
        <Rounds rounds={t.rounds} />
      </div>)}
    </section>
  </ManagementDrawer>;
}

function boundary(n: number) {
  if (n >= 1e6 && n % 1e6 === 0) return fmt(n / 1e6) + "M";
  return n > 0 && n % 1000 === 0 ? fmt(n / 1000) + "k" : fmt(n);
}

function DistributionPanel({ initialDimension, endpoint, stats, report, selected, scope, agent, showSamples, outcome, change, samples }: { initialDimension: string; outcome: Outcome; change: Drill; samples: boolean;
  showSamples: () => void; scope: Scope; agent: boolean; endpoint: string;
  report: Report; selected: DatasetChartResult; stats: ProcessData[Scope];
}) {
  const values = stats.case_token_distribution;
  const selection = selected.process_metrics?.metrics.best_of_n_accuracy;
  const showSelection = !!selection || outcome.startsWith("selection_");
  const [sample, inspect] = useState<Row>();
  const [dimension, choose] = useState(initialDimension);
  const [bin, filter] = useState<Bin>();
  const [page, move] = useState(0);
  const [pageSize, setPageSize] = useState(20);
  const [order, sort] = useState("desc");
  const [data, load] = useState<Page>();
  const [error, fail] = useState(false);
  const rows = useMemo(() => data?.items.map(row => ({
    row, coverage: caseCoverage(row.usage, row.round_coverage),
  })), [data]);
  const single = values.total.expected === 1 ? rows?.[0]?.coverage : undefined;
  const coverage = single ?? scopeCoverage(stats.metrics);
  const dist = values[dimension];
  const max = Math.max(1, ...dist.bins.map(b => b.count));
  useEffect(() => {
    load(undefined); fail(false); inspect(undefined);
    const params = new URLSearchParams({ dimension, order, offset: String(page * pageSize), limit: String(pageSize) });
    if (outcome !== "all") params.set("outcome", outcome);
    if (bin) {
      params.set("lower", String(bin.lower));
      if (bin.upper != null) params.set("upper", String(bin.upper));
    }
    const controller = new AbortController();
    apiGet<Page>(endpoint + "&" + params, controller.signal).then(value => {
      if (!controller.signal.aborted) load(value);
    }).catch(() => { if (!controller.signal.aborted) fail(true); });
    return () => controller.abort();
  }, [endpoint, dimension, bin, page, pageSize, order, outcome]);
  const quantiles = { 均值: dist.value, P50: dist.p50, P90: dist.p90, P95: dist.p95 };
  return <section className="process-block" id="report-distribution" tabIndex={-1}>
    {!samples && <div className="process-charts">
      <section className="process-chart" aria-label="逐例 Token 分布">
        <div className="process-tools"><h3>逐例 Token 分布</h3>
          {Object.keys(dims).filter(k => values[k]?.observed || ["total", "input", "output"].includes(k)).map(k =>
            <button key={k} aria-pressed={dimension === k}
              onClick={() => {choose(k); filter(undefined); move(0);}}>{dims[k]}</button>)}</div>
        <div className="process-quantiles">{Object.entries(quantiles).map(([key, n]) =>
          <span key={key}>{key} <strong>{fmt(n)}</strong></span>)}</div>
        {dist.bins.length ? <div className="process-bins">{dist.bins.map(b => <button key={b.lower}
          aria-pressed={bin === b} disabled={!b.count} title={range(b)} onClick={() => {filter(b === bin ? undefined : b); move(0);}}>
          <strong>{b.count}</strong><i style={{ height: b.count ? Math.max(2, 112*b.count/max) : 0 }} />
          <small>{b.upper == null ? "≥ " + boundary(b.lower) : boundary(b.lower) + "–" + boundary(b.upper)}</small>
        </button>)}</div> : <p>未采集该维度的完整用量</p>}
        <footer>{dist.bins.some(b => b.lower >= 1e6) ? "1M = 1,000,000" : "1k = 1,000"} Token · 含下限，不含上限<small>覆盖 {dist.observed}/{dist.expected} 例</small></footer>
      </section>
      <Composition values={values} coverage={coverage} />
    </div>}
    <div className="process-tools" id="report-case-results" tabIndex={-1}><h3>{samples ? "本版样本" : "Case 明细"} {data && " · 共 " + data.total + " 例"}</h3>
      <select aria-label="样本结果" value={outcome} onChange={e => { change(e.target.value as Outcome); move(0); }}>
        {Object.entries(outcomes).filter(([key]) => showSelection || !key.startsWith("selection_")).map(([k,v]) => <option value={k} key={k}>{v}</option>)}
      </select>
      {bin && <button onClick={() => {filter(undefined); move(0);}}>清除区间 {range(bin)}</button>}
      <button onClick={() => {sort(order === "desc" ? "asc" : "desc"); move(0);}}>{dims[dimension]} {order === "desc" ? "↓" : "↑"}</button>
      <button className="link" onClick={showSamples}>{samples ? "返回过程指标" : "查看样本明细 →"}</button></div>
    {rows?.some(item => item.coverage.totals) && <div className="split-legend">
      * 已核验部分用量，缺失值不补零。点击「查看详情」核对来源和缺失原因。
    </div>}
    {data ? <><div className="process-table"><table><thead><tr>
      <th>样本 ID</th><th>执行状态</th><th>得分</th>{showSelection && <th>原生选优</th>}<th>输入</th><th>输出</th>
      {splits.map(k => <th key={k}>{dims[k]}</th>)}
      {values.reasoning?.observed > 0 && <th>推理</th>}
      <th>分项覆盖</th><th>总 Token</th>{agent && <th>迭代轮次</th>}<th>操作</th></tr></thead>
      <tbody>{rows?.map(({row, coverage}) => <tr key={row.sample_id}>
        <td>{row.sample_id}</td><td><span className={row.failed || row.timeout ? "case-status error" : row.failed === false ? "case-status success" : ""}>{status(row)}</span></td><td>{fmt(row.score, 4)}</td>
        {showSelection && <td>{row.selection ? (row.selection.correct ? "正确" : "错误") : "证据不全"}</td>}
        <td>{fmt(row.usage.input)}</td><td>{fmt(row.usage.output)}</td>
        {splits.map(k => <td key={k}>{splitValue(row.usage, k, coverage)}</td>)}
        {values.reasoning?.observed > 0 && <td>{fmt(row.usage.reasoning)}</td>}
        <td><CoverageText coverage={coverage} /></td>
        <td>{fmt(row.usage.total)}</td>{agent && <td>{fmt(row.iterations)}</td>}
        <td><button className="link" onClick={() => inspect(row)}>查看详情</button></td>
      </tr>)}</tbody></table></div>
      <div className="process-tools process-pages">
        <select aria-label="每页样本数" value={pageSize} onChange={e => { setPageSize(Number(e.target.value)); move(0); }}>
          {[5, 20, 50, 100].map(n => <option key={n} value={n}>每页 {n} 例</option>)}
        </select>
        第 {page+1} / {Math.max(1, Math.ceil(data.total/pageSize))} 页
        <button disabled={!page} onClick={() => move(page-1)}>上一页</button>
        <button disabled={(page+1)*pageSize >= data.total} onClick={() => move(page+1)}>下一页</button></div></>
      : <p role="status">{error ? "样本证据不可用" : "正在读取样本…"}</p>}
    {sample && <CaseDetails row={sample} report={report} selected={selected} scope={scope} close={() => inspect(undefined)} />}
  </section>;
}

export function ProcessSummary({ dataset, drill }: {dataset: DatasetChartResult; drill: Drill}) {
  const data = dataset.process_metrics;
  if (!data || dataset.evidence_status !== "verified") return null;
  const metrics = { ...data.metrics, ...data.selected.metrics };
  const keys = ["accuracy", "mean_score", "best_of_n_accuracy", "case_failure_rate", "mean_total_tokens_per_case", "mean_inference_seconds"];
  return <Cards drill={drill} keys={keys.filter(k => metrics[k])} metrics={metrics} />;
}

export function ProcessPanel({ entry, report, selected, select, showSamples, samples }: { entry: URLSearchParams; samples: boolean; showSamples: () => void; report: Report; selected: DatasetChartResult; select: (label:string) => void }) {
  const [scope,setScope] = useState<Scope>(entry.get("scope") === "cumulative" ? "cumulative" : "selected");
  const [outcome, change] = useState<Outcome>(() => initialOutcome(entry));
  const [initialDimension, setInitialDimension] = useState<string>(() => {
    const key = entry.get("dimension");
    return key === "input" || key === "output" ? key : "total";
  });
  const [reset, restart] = useState(0);
  function drill(value: Outcome, dimension?: string) {
    setInitialDimension(dimension ?? "total");
    change(value);
    restart(n => n + 1);
    requestAnimationFrame(() => document.getElementById(dimension ? "report-distribution" : "report-case-results")?.focus());
  }
  const data = selected.process_metrics;
  const version = report.versions?.find(v => v.id === report.id)?.version;
  if (!data) return <p>该版本没有过程指标</p>;
  const query = new URLSearchParams({ dataset_key: selected.dataset_key, repeat_index: String(selected.repeat_index ?? 1), scope });
  const endpoint = "/reports/" + report.id + "/process-metrics/cases?" + query;
  return <div className="stack">
    <Overview data={data} scope={scope} drill={drill}>
      <span className="muted">{version && "第 " + version + " 版 · "}第 {selected.repeat_index ?? 1} 次测评 · {selected.summary.expected_samples} 例</span>
      <select aria-label="数据集与测评序号" value={measurementLabel(selected)} onChange={e => select(e.target.value)}>
        {report.dataset_results?.filter(d => d.process_metrics).map(d => <option key={measurementLabel(d)}>{measurementLabel(d)}</option>)}</select>
      <ScopeSelect scope={scope} set={setScope} />
    </Overview>
    {selected.summary.gate_status === "PENDING" && <div role="status" className="notice">本项门禁待定 · 必测样本缺少有效判分，请核对失败记录和判分证据。</div>}
    {report.process_tokenizer && data.tokenizer_status && <div className="notice process-tokenizer">
      <strong>任务分词器 · {report.process_tokenizer.version}</strong> · 绑定修订 {report.process_tokenizer.revision} · {({
        used: "已使用匹配的分词器估算正文，原生用量优先",
        unavailable: "分词器不可用，保留原生计数",
        insufficient_evidence: "缺少匹配的完整事件，保留原生计数",
      })[data.tokenizer_status]}
      <small style={{display: "block", overflowWrap: "anywhere"}}>SHA-256 {report.process_tokenizer.sha256}</small>
    </div>}
    <DistributionPanel initialDimension={initialDimension} samples={samples} outcome={outcome} change={change} showSamples={showSamples} key={endpoint + ":" + reset} scope={scope} agent={data.agent} report={report} selected={selected} endpoint={endpoint} stats={data[scope]} />
    {samples ? <section>
      <h3>任务历次执行记录（含其他报告版本，不受上方筛选影响）</h3>
      <CaseHistory key={endpoint} initialRun={report.run_id} fixedDataset={measurementLabel(selected)} datasets={[selected]} />
    </section> : <>
    <div className="process-quality-heading"><h3>执行质量与评分</h3>
      {!data.agent && !data.metrics.best_of_n_accuracy && <span>未启用 Best-of-N · 不适用</span>}
      {data.observation_rule && <span>历史补充规则 {data.observation_rule}</span>}
    </div><Cards drill={drill} keys={Object.keys(data.metrics).filter(k => !overview.includes(k) && !k.includes("seconds") && !k.includes("iterations"))} metrics={data.metrics} />
    <div className="process-usage-heading"><h3>尝试与轮次用量</h3><span>单位为 Token</span></div>
    <Cards keys={Object.keys(labels).filter(k => k in data[scope].metrics && !overview.includes(k))} metrics={data[scope].metrics} />
    <h3>推理与判分时延</h3><Cards keys={["mean_inference_seconds","mean_judging_seconds"]} metrics={data.metrics} />
    {data.agent && <><h3>Agent 迭代</h3><Cards keys={Object.keys(data.metrics).filter(k => k.includes("iterations"))} metrics={data.metrics} /></>}
    </>}
  </div>;
}
