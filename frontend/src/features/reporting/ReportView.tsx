import { measurementLabel } from "../../shared/measurements";
import type { components } from "../../shared/types/api";
import { formatAccuracy, formatScore } from "../../shared/format";
import { ReportHint } from "./ReportHint";
import { validityLabels } from "../../shared/status";
import { ArrowRight } from "lucide-react";
import { PerformanceReport, type NativePerformance } from "./PerformanceReport";
import { type Drill, ProcessPanel, ProcessSummary } from "./ProcessMetrics";
import { type DatasetChartResult, ReportCharts } from "./ReportCharts";
import { CopyIdentifier } from "../../shared/ui/CopyIdentifier";
import { CaseHistory } from "./CaseHistory";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { AnalysisPanel } from "./AnalysisPanel";
import { BadcaseComparison } from "./BadcaseComparison";
import { apiGet, apiPost } from "../../shared/api";

type Summary = {
  gate_status?: string;
  token_coverage?: {
    input_tokens_known_sum: number | null;
    output_tokens_known_sum: number | null;
    known_attempts: number;
    total_attempts: number;
  };
  performance?: NativePerformance;
  expected_samples: number;
  executed_attempts: number;
  successful_samples: number;
  failed_samples: number;
  missing_samples: number;
  accuracy: number | null;
  subset_scope: string;
  dataset_samples: number;
  metric_scope: string;
  metric_conversion?: string;
  failed_samples_scored_zero?: boolean;
  scoring_status?: string;
};

type BaselineComparison = {
  comparison_kind?: string;
  attached_after_execution?: boolean;
  status: "matched" | "missing" | "incomparable";
  baseline_key: string | null;
  baseline_version: string | null;
  baseline_value: number | null;
  baseline_unit: string | null;
  baseline_direction: string | null;
  measured_value: number | null;
  difference: number | null;
};

export type Report = {
  process_tokenizer?: import("../../shared/types/api").components["schemas"]["FrozenTokenizer"] | null;
  versions?: { id: string; version: number }[];
  custom_configurations?: components["schemas"]["ReportConfiguration"][];
  task_type?: "accuracy" | "performance" | "other";
  dataset_key?: string;
  execution_kind?: string;
  dataset_concurrency?: number | null;
  dataset_results?: DatasetChartResult[];
  id: string;
  run_id: string;
  remote_model: string;
  validity: string;
  evidence_status: string;
  created_at: string;
  updated_at: string;
  created_by: string;
  created_by_name: string;
  summary: Summary & { dataset_results?: { dataset_key: string; repeat_index?: number; repeat_count?: number; summary: Summary & { validity?: string } }[] };
  sha256: string;
  snapshot_sha256: string;
  run_mode: string;
  execution_origin: string;
  gate_status: string;
  baseline_comparison: BaselineComparison;
  analysis_status: string;
  analysis_id: string | null;
  review_status: string;
  reviewed_by: string | null;
  reviewed_at: string | null;
  review_note: string | null;
  subtask_reviews?: {
    dataset_key: string;
    repeat_index: number;
    review_status: string;
    reviewed_by?: string | null;
    reviewed_at?: string | null;
    review_note?: string | null;
  }[];
  subtask_review_targets?: {
    dataset_key: string;
    repeat_index: number;
    repeat_count?: number | null;
    review_status: string;
    reviewed_by?: string | null;
    reviewed_at?: string | null;
    review_note?: string | null;
    source?: string;
  }[];
};

type ReviewSubtask = NonNullable<Report["subtask_reviews"]>[number];
type ReviewResult = {
  review_status: string;
  subtask?: ReviewSubtask;
  subtask_reviews?: Report["subtask_reviews"];
};

const analysisLabels: Record<string, string> = {
  not_enabled: "未启用",
  not_queued: "待排队",
  queued: "排队中",
  running: "分析中",
  succeeded: "分析成功",
  failed: "分析失败",
  unresolved: "待查证",
};

function baselineValue(value: number | null, unit: string | null) {
  if (value == null) return "—";
  return `${formatScore(value)}${unit === "percent" ? "%" : unit ? ` ${unit}` : ""}`;
}

function evidenceText(value: unknown) {
  if (typeof value === "string") return value;
  return JSON.stringify(value, null, 2) ?? "—";
}

export function ReportView({ id, go }: { id: string; go: (path: string) => void }) {
  const [reload, setReload] = useState(0);
  const [report, setReport] = useState<Report | null>(null);
  const [datasetKey, setDatasetKey] = useState<string | null>(null);
  const [view, setView] = useState("总览");
  const [entry, setEntry] = useState(() => new URLSearchParams());
  function openMetrics(label: string): Drill {
    return (outcome, dimension) => {
      setEntry(new URLSearchParams({ outcome, dimension: dimension ?? "total" }));
      setView("数据集结果");
      setDatasetKey(label);
      setTab("过程指标");
    };
  }
  const [tab, setTab] = useState("结果分析");
  const [message, setMessage] = useState("");
  const [evidence, setEvidence] = useState<unknown>(null);
  const [evidenceRequested, setEvidenceRequested] = useState(false);
  const [evidenceOpen, setEvidenceOpen] = useState(false);
  const [identifiersOpen, setIdentifiersOpen] = useState(false);
  const [reviewError, setReviewError] = useState("");
  const [reviewing, setReviewing] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setDatasetKey(null);
    setEntry(new URLSearchParams());
    setView("总览");
    setReport(null);
    setMessage("");
    setTab("结果分析");
    setEvidence(null);
    setEvidenceRequested(false);
    setEvidenceOpen(false);
    apiGet<Report>(`/reports/${id}`, controller.signal)
      .then(value => {
        if (controller.signal.aborted) return;
        const label = new URLSearchParams(location.hash.split("?")[1]).get("process");
        if (label && value.dataset_results?.some(d => d.process_metrics && measurementLabel(d) === label)) {
          setView("数据集结果");
          setEntry(new URLSearchParams(location.hash.split("?")[1]));
          setDatasetKey(label);
          setTab("过程指标");
        }
        setReport(value);
      })
      .catch(() => {
        if (!controller.signal.aborted) setMessage("报告不存在或无法读取。");
      });
    return () => controller.abort();
  }, [id, reload]);

  useEffect(() => {
    if (!evidenceRequested) return;
    const controller = new AbortController();
    setMessage("");
    apiGet(`/reports/${id}/evidence`, controller.signal)
      .then(setEvidence)
      .catch(() => {
        if (!controller.signal.aborted) {
          setMessage("报告证据不可用或完整性校验失败；不能据此确认报告有效。");
        }
      });
    return () => controller.abort();
  }, [id, evidenceRequested]);

  useEffect(() => {
    if (!evidenceOpen) return;
    const prior = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const close = (event: KeyboardEvent) => {
      if (event.key === "Escape") setEvidenceOpen(false);
    };
    document.addEventListener("keydown", close);
    return () => {
      document.body.style.overflow = prior;
      document.removeEventListener("keydown", close);
    };
  }, [evidenceOpen]);

  if (!report) {
    return (
      <div className="stack report-workspace">
        <div className="report-navigation-bar">
          <button className="link back" onClick={() => go("reports")}>
            返回报告列表
          </button>
        </div>
        <section className="card">
          <p role="status">{message || "报告加载中…"}</p>{message && <button onClick={() => setReload((value) => value + 1)}>重新加载报告</button>}
        </section>
      </div>
    );
  }

  if (report.task_type === "performance") return <PerformanceReport report={report} back={() => go("reports")} />;

  const applyReviewResult = (result: ReviewResult) => {
    setReport((current) => {
      if (!current) return current;
      const updated: Report = {
        ...current,
        review_status: result.review_status,
        subtask_reviews: result.subtask_reviews ?? current.subtask_reviews,
      };
      if (result.subtask) {
        const subtask = result.subtask;
        const merge = <
          T extends {
            dataset_key: string;
            repeat_index?: number;
          },
        >(
          rows: T[] | undefined,
        ): T[] | undefined => {
          if (!rows) return rows;
          const next = [...rows];
          const index = next.findIndex(
            (entry) =>
              entry.dataset_key === subtask.dataset_key &&
              (entry.repeat_index ?? 1) === (subtask.repeat_index ?? 1),
          );
          const merged = {
            ...(index >= 0 ? next[index] : {}),
            ...subtask,
          } as unknown as T;
          if (index >= 0) next[index] = merged;
          else next.push(merged);
          return next;
        };
        updated.subtask_reviews = merge(current.subtask_reviews);
        updated.subtask_review_targets = merge(current.subtask_review_targets);
      }
      return updated;
    });
  };

  const review = async (
    decision: "approve" | "revoke",
    datasetKey?: string,
    repeatIndex?: number,
  ) => {
    setReviewing(true);
    setReviewError("");
    try {
      const result = await apiPost<ReviewResult>(
        `/reports/${report.id}/review`,
        datasetKey
          ? { decision, dataset_key: datasetKey, repeat_index: repeatIndex ?? 1 }
          : { decision },
      );
      applyReviewResult(result);
    } catch (error) {
      setReviewError(error instanceof Error ? error.message : "审核状态更新失败");
    } finally {
      setReviewing(false);
    }
  };
  const indexedDatasets = report.summary.dataset_results;
  const datasets: DatasetChartResult[] = report.dataset_results ?? indexedDatasets?.map(entry => ({
    ...entry, validity: entry.summary.validity ?? "unknown", evidence_status: "unavailable",
    baseline_comparison: report.baseline_comparison,
  })) ?? [{ ...report, dataset_key: report.dataset_key || "GPQA" }];
  const repeated = datasets.some(item => (item.repeat_count ?? 1) > 1);
  const reviewTargets: {
    dataset_key: string;
    repeat_index: number;
    repeat_count?: number | null;
    review_status: string;
    reviewed_by?: string | null;
    reviewed_at?: string | null;
    review_note?: string | null;
  }[] = report.subtask_review_targets?.length
    ? report.subtask_review_targets
    : report.subtask_reviews?.length
      ? report.subtask_reviews
      : (report.summary.dataset_results ?? []).map(entry => ({
          dataset_key: entry.dataset_key,
          repeat_index: entry.repeat_index ?? 1,
          repeat_count: entry.repeat_count,
          review_status: report.review_status,
          reviewed_by: report.reviewed_by,
          reviewed_at: report.reviewed_at,
          review_note: report.review_note,
        }));
  const multiSubtask = datasets.length > 1 || reviewTargets.length > 1;
  const canApproveSubtask =
    report.evidence_status === "verified" && report.validity === "complete";
  const selected = datasets.find(dataset => measurementLabel(dataset) === datasetKey);
  const result = selected ?? report;
  const verified = report.evidence_status === "verified" && result.evidence_status === "verified";
  const summary = result.summary;
  const accuracyLabel = summary.metric_conversion === "verified_native_summary"
    ? "（AISBench 原生总分）"
    : summary.metric_conversion === "failed_as_zero_case_accuracy" || summary.failed_samples_scored_zero
      ? "（失败样本按 0 分计入）"
      : result.validity === "partial" && verified && summary.accuracy != null &&
          (summary.metric_scope === "successful_samples_only" || !summary.metric_scope)
        ? "（仅成功样本）"
        : "";
  const scopeLabel = summary.subset_scope === "full" ? "全量" : summary.subset_scope === "lite" ? "Lite" : "未知";

  const baseline = result.baseline_comparison;
  const comparability = !verified ? "原始证据不可用，无法确认可比性" : baseline.status === "matched" ? "比较条件一致" : baseline.status === "missing" ? "未配置匹配基准" : "清单、工具版本或执行参数不一致";
  const coverage =
    result.validity === "complete"
      ? "complete"
      : result.validity === "partial"
        ? "partial"
        : "error";
  const difference =
    verified && baseline.status === "matched" && baseline.difference != null
      ? `${baseline.difference > 0 ? "+" : ""}${formatScore(baseline.difference)}${baseline.baseline_unit === "percent" ? "pp" : baseline.baseline_unit ? ` ${baseline.baseline_unit}` : ""}`
      : "—";

  return (
    <div className="stack report-workspace precision-report" data-testid="real-report-detail">
      <header className="precision-header">
        <div className="precision-title">
          <h1>测评报告</h1>
          <button className="report-id" aria-label={`报告标识与校验值 · ${report.id.slice(0, 8)}`}
            onClick={() => setIdentifiersOpen(true)}>{report.id.slice(0, 8)}</button>
          {report.gate_status === "PENDING" && <span role="status" className="report-validity-badge partial">门禁待定 · 必测项判分证据不足</span>}
          <span className={`report-validity-badge ${report.validity === "complete" ? "complete" : report.validity === "partial" ? "partial" : "error"}`}>{validityLabels[report.validity] || "待确认"}</span>
          {report.execution_origin === "simulation" && <span className="badge orange">模拟报告 · 不参与榜单</span>}
        </div>
        <div className="precision-actions">
          {multiSubtask ? (
            <details className="subtask-review-menu">
              <summary>历史对比 · 按子任务审核</summary>
              <div className="subtask-review-panel">
                {reviewTargets.map((target) => {
                  const status = target.review_status || report.review_status || "pending";
                  const label = measurementLabel({
                    dataset_key: target.dataset_key,
                    repeat_index: target.repeat_index,
                    repeat_count: target.repeat_count ?? undefined,
                  });
                  return (
                    <div
                      className="subtask-review-row"
                      key={`${target.dataset_key}::${target.repeat_index}`}
                    >
                      <div>
                        <b>{label}</b>
                        <span
                          className={`badge ${
                            status === "approved"
                              ? "green"
                              : status === "revoked"
                                ? "orange"
                                : "neutral"
                          }`}
                        >
                          {status === "approved"
                            ? "已审核有效历史"
                            : status === "revoked"
                              ? "已排除历史"
                              : "待审核"}
                        </span>
                      </div>
                      <div className="inline">
                        {status === "approved" && (
                          <button
                            onClick={() =>
                              review("revoke", target.dataset_key, target.repeat_index)
                            }
                            disabled={reviewing}
                          >
                            撤销有效历史
                          </button>
                        )}
                        {status === "pending" && (
                          <>
                            <button
                              onClick={() =>
                                review("approve", target.dataset_key, target.repeat_index)
                              }
                              disabled={reviewing || !canApproveSubtask}
                            >
                              确认有效历史
                            </button>
                            <button
                              onClick={() =>
                                review("revoke", target.dataset_key, target.repeat_index)
                              }
                              disabled={reviewing}
                            >
                              排除历史对比
                            </button>
                          </>
                        )}
                        {status === "revoked" && (
                          <button
                            onClick={() =>
                              review("approve", target.dataset_key, target.repeat_index)
                            }
                            disabled={reviewing || !canApproveSubtask}
                          >
                            恢复参与历史
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
                {!canApproveSubtask && (
                  <small className="muted">
                    确认有效历史需要报告证据完整可校验；撤销/排除历史不依赖报告归档可读。
                  </small>
                )}
              </div>
            </details>
          ) : (
            <>
              <span className="muted">历史对比 · {report.review_status === "approved" ? "已审核有效历史" : report.review_status === "revoked" ? "已排除历史" : "待审核"}</span>
              <button onClick={() => review(report.review_status === "approved" ? "revoke" : "approve")} disabled={reviewing || (report.review_status !== "approved" && (report.evidence_status !== "verified" || report.validity !== "complete"))}>
                {report.review_status === "approved" ? "撤销有效历史" : "确认有效历史"}
              </button>
              {report.review_status === "pending" && (
                <button onClick={() => review("revoke")} disabled={reviewing}>
                  排除历史对比
                </button>
              )}
            </>
          )}
          <a className="primary button" href={`#run/${report.run_id}`}>查看任务</a>
        </div>
      </header>
      <ManagementDrawer title="报告标识与校验值" hideTrigger open={identifiersOpen} onOpenChange={setIdentifiersOpen}>
        <dl className="report-identifiers">{[["报告 ID", report.id], ["报告 SHA-256", report.sha256], ["快照 SHA-256", report.snapshot_sha256]].map(([label, value]) =>
          <div key={label}><dt>{label}</dt><dd><code>{value}</code> <CopyIdentifier value={value} label={`复制${label}`} /></dd></div>)}</dl>
      </ManagementDrawer>
      {reviewError && <p role="alert" className="notice">{reviewError}</p>}
      {report.evidence_status !== "verified" && <p role="alert" className="notice" data-testid="report-evidence-health">报告证据不可用，成绩暂不可核验。</p>}
      {selected && <button className="link back" onClick={() => setDatasetKey(null)}>返回数据集结果</button>}
      {!selected && <section className="card restored-detail">
        <div className="tabs report-view-tabs" role="tablist" aria-label="报告视图">
          {["总览", "数据集结果", "智能分析", "Badcase 分析"].map((name) => (
            <button
              key={name}
              role="tab"
              aria-label={name}
              aria-selected={view === name}
              className={view === name ? "active" : ""}
              onClick={() => setView(name)}
            >
              {name}
              {name === "智能分析" && (
                <span className={`badge ${report.analysis_status === "succeeded" ? "green" : ["failed", "unresolved"].includes(report.analysis_status) ? "orange" : "neutral"}`}>
                  {analysisLabels[report.analysis_status] || "待确认"}
                </span>
              )}
            </button>
          ))}
        </div>
        {view === "总览" && <>
          <div className="execution-meta report-meta">
            <span>模型 <b>{report.remote_model}</b></span>
            <span>生成时间 <b>{new Date(report.created_at).toLocaleString("zh-CN")}</b></span>
            <span>运行方式 <b>{report.dataset_concurrency == null ? "待确认" : report.dataset_concurrency > 1 ? "并行" : "串行"} · 探索</b></span>
          </div>
          {report.custom_configurations?.map(c => <details key={measurementLabel(c)} className="notice">
            <summary>{measurementLabel(c)} · 自定义配置 {c.name ?? "名称未记录"} · {c.version_label ?? "版本未记录"}{c.differences.length > 0 && " · 自定义条件"}</summary>
            <p>{[
              c.scope === "lite" ? "Lite" : c.scope === "full" ? "全量" : null,
              c.manifest_name, c.sample_count != null && c.sample_count + " 个样本",
              c.output != null && "输出上限 " + c.output + " tokens",
              c.temperature != null && "温度 " + c.temperature, c.top_p != null && "Top P " + c.top_p,
            ].filter(Boolean).join(" · ")}</p>
            <p>标准 {c.revision} · 服务版本 {c.target_version_id} · 样本清单 {c.manifest_id} · 工具 {c.tool_revision} · 实际并发 {c.concurrency}</p>
            {c.differences_available === false && <p>历史快照未记录标准参数，无法核对差异。</p>}
            {c.differences.map(change => <div key={change.field}>{change.field}：{JSON.stringify(change.before) ?? "未设置"} → {JSON.stringify(change.after)}</div>)}
          </details>)}
          <ReportCharts report={report} datasets={datasets} />
          {verified && datasets.filter(d => d.process_metrics && d.evidence_status === "verified").map(d =>
            <section className="process-block" key={measurementLabel(d)}>
              <div className="process-tools"><h3>{measurementLabel(d)} · 本版选中用量</h3>
                <button className="link" onClick={() => openMetrics(measurementLabel(d))("all")}>查看过程指标</button>
              </div>
              <ProcessSummary dataset={d} drill={openMetrics(measurementLabel(d))} />
            </section>)}

        </>}
        {view === "数据集结果" && <section className="report-datasets-tab">
          <div className="table-wrap">
            <table>
              <thead><tr><th>数据集</th><th>覆盖</th><th>准确率</th>{repeated && <><th>作业耗时</th><th>已知 Token（输入 / 输出）</th><th>证据</th></>}<th>基线 <ReportHint label="基线">按数据集和测评条件匹配基线；只有口径可比且证据可核验时才显示差值。</ReportHint></th><th>百分点差值</th><th>操作</th></tr></thead>
              <tbody>{datasets.map(dataset => {
                const hasEvidence = report.evidence_status === "verified" && dataset.evidence_status === "verified";
                const comparison = dataset.baseline_comparison;
                const tokens = hasEvidence ? dataset.summary.token_coverage : null;
                const accuracy = hasEvidence ? dataset.summary.accuracy : null;
                const failedZero = accuracy != null && dataset.summary.failed_samples_scored_zero === true ||
                  accuracy != null && dataset.summary.metric_conversion === "failed_as_zero_case_accuracy";
                const nativeTotal = accuracy != null &&
                  dataset.summary.metric_conversion === "verified_native_summary";
                return <tr key={measurementLabel(dataset)}>
                  <td>{measurementLabel(dataset)}</td>
                  <td>{dataset.summary.successful_samples ?? "—"}/{dataset.summary.expected_samples ?? "—"} · {validityLabels[dataset.validity] ?? dataset.validity}</td>
                  <td>{formatAccuracy(accuracy)}
                    {failedZero && <small className="report-accuracy-note">失败样本按 0 分计入</small>}
                    {nativeTotal && <small className="report-accuracy-note">AISBench 原生总分</small>}
                  </td>
                  {repeated && <>
                    <td>{dataset.actual_duration_sec == null ? "—" : `${dataset.actual_duration_sec.toFixed(1)} 秒`}</td>
                    <td>{tokens?.input_tokens_known_sum ?? "—"} / {tokens?.output_tokens_known_sum ?? "—"}</td>
                    <td>{hasEvidence ? "已核验" : "不可用"}</td>
                  </>}
                  <td>{baselineValue(comparison.baseline_value, comparison.baseline_unit)}</td>
                  <td>{hasEvidence && comparison.difference != null ? comparison.difference.toFixed(2) : "不可直接比较"}</td>
                  <td><button className="link" onClick={() => {
                    setEntry(new URLSearchParams());
                    setTab("结果分析");
                    setDatasetKey(measurementLabel(dataset));
                  }}>查看详情 <ArrowRight size={14} aria-hidden="true" /></button></td>
                </tr>;
              })}</tbody>
            </table>
          </div>
        </section>}
        {view === "智能分析" && <section className="report-analysis-view">
          <AnalysisPanel reportId={report.id} status={report.analysis_status} executionOrigin={report.execution_origin} onStatus={(state) => setReport((current) => current ? { ...current, analysis_status: state } : current)} />
        </section>}
        {view === "Badcase 分析" && <section className="report-badcase-view">
          <BadcaseComparison key={report.id} reportId={report.id} runId={report.run_id} go={go} embedded reportReviewStatus={report.review_status} subtaskReviews={report.subtask_reviews} onReviewed={applyReviewResult} />
        </section>}
      </section>}

      {selected && <section className="card stack report-dataset-result restored-detail">
        <div className="spread">
          <div>
            <h2>{measurementLabel(selected)}</h2>
            <p className="muted">
              范围 {scopeLabel} · 有效样本 {summary.successful_samples ?? "—"} / {summary.expected_samples ?? "—"}
              {verified && repeated && summary.token_coverage && <>
                {" · "}Token 覆盖 {summary.token_coverage.known_attempts} / {summary.token_coverage.total_attempts} 次尝试
                （输入 {summary.token_coverage.input_tokens_known_sum ?? "—"} / 输出 {summary.token_coverage.output_tokens_known_sum ?? "—"}）
              </>}
            </p>
          </div>
          <span className={`coverage ${coverage}`}>{validityLabels[selected.validity] ?? selected.validity}</span>
        </div>
        <div className="tabs">
          {["结果分析", ...(selected.process_metrics ? ["过程指标"] : []), "样本明细", "报告证据"].map((name) => (
            <button
              className={tab === name ? "active" : ""}
              key={name}
              onClick={() => setTab(name)}
            >
              {name}
            </button>
          ))}
        </div>

        {tab === "结果分析" ? (
          <>
            <ProcessSummary dataset={selected} drill={openMetrics(measurementLabel(selected))} />
            <div className="report-quality-metrics">
              <div>
                <span>准确率{accuracyLabel}</span>
                <strong>{formatAccuracy(verified ? summary.accuracy : null)}</strong>
              </div>
              <div>
                <span>成功 / 预期</span>
                <strong>
                  {summary.successful_samples ?? "—"}<small> / {summary.expected_samples ?? "—"}</small>
                </strong>
              </div>
              <div>
                <span>评分状态</span>
                <strong>{!verified ? "待核验" : summary.scoring_status === "succeeded" ? "评分完成" : summary.scoring_status === "failed" ? "评分失败" : "暂无评分"}</strong>
              </div>
            </div>

            <div data-testid="baseline-comparison">
              <h3>基准对比 <ReportHint label="基准对比">比较数据集、样本清单、工具版本和参数；差值采用基准指标的单位。</ReportHint></h3>
              {verified && baseline.status === "matched" ? <div className="table-wrap">
                <table>
                  <thead>
                    <tr><th>指标</th><th>实测值</th><th>基准值</th><th>差异</th><th>比较条件</th></tr>
                  </thead>
                  <tbody>
                    <tr>
                      <td>准确率<small>所选样本清单</small></td>
                      <td>{formatAccuracy(summary.accuracy)}</td>
                      <td>{baselineValue(baseline.baseline_value, baseline.baseline_unit)}</td>
                      <td>{difference}</td>
                      <td>{[baseline.baseline_key, baseline.baseline_version, baseline.baseline_direction].filter(Boolean).join(" · ") || "—"}</td>
                    </tr>
                  </tbody>
                </table>
              </div> : <p className="muted">{comparability}</p>}
            </div>

            <p className="muted report-local-analysis">
              <button className="link" onClick={() => { setDatasetKey(null); setView("智能分析"); }}>前往智能分析</button>
            </p>
          </>
        ) : (tab === "过程指标" || tab === "样本明细") && selected.process_metrics ? <ProcessPanel entry={entry}
          samples={tab === "样本明细"} showSamples={() => setTab(tab === "样本明细" ? "过程指标" : "样本明细")} report={report} selected={selected} select={setDatasetKey} />
          : tab === "样本明细" ? <CaseHistory initialRun={report.run_id}
          fixedDataset={report.dataset_results || indexedDatasets ? measurementLabel(selected) : undefined} datasets={datasets} /> : (
          <section>
            <p className="report-evidence-action">
              <button
                onClick={() => {
                  setEvidenceOpen(true);
                  if (!evidenceRequested) setEvidenceRequested(true);
                }}
              >
                读取并校验报告证据
              </button>
              <ReportHint label="报告证据">按需读取完整报告归档，后端校验通过后展示原始内容。</ReportHint>
            </p>
            <p role="status">{message}</p>
          </section>
        )}
      </section>}

      {evidenceOpen &&
        createPortal(
          <div className="case-drawer-backdrop" onClick={() => setEvidenceOpen(false)}>
            <section
              className="case-drawer"
              role="dialog"
              aria-modal="true"
              aria-label="报告证据详情"
              onClick={(event) => event.stopPropagation()}
            >
              <div className="spread">
                <h2>报告证据 · {report.id.slice(0, 8)}</h2>
                <button autoFocus onClick={() => setEvidenceOpen(false)}>关闭</button>
              </div>
              {evidence !== null ? (
                <pre className="snapshot" data-testid="real-report-evidence">
                  {evidenceText(evidence)}
                </pre>
              ) : (
                <p role="status">{message || "正在读取并校验报告证据…"}</p>
              )}
            </section>
          </div>,
          document.body,
        )}
    </div>
  );
}
