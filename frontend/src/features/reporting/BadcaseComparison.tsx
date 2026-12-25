import { measurementLabel } from "../../shared/measurements";
import { formatAccuracy, formatScore } from "../../shared/format";
import { ReportHint } from "./ReportHint";
import { ArrowUpRight, Download } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { apiGet, apiPost, apiPostBlob } from "../../shared/api";

type Band = "high" | "low" | "non_badcase";

type Verdict = {
  is_badcase: boolean;
  band: Band;
  suspicion: number;
  method: string;
  confidence: string;
  p_hat: number | null;
  hard_signals: string[];
  soft_signals: string[];
  multiplier: number;
  why_not_badcase: string | null;
  reasons: string[];
};

type HistoryScore = {
  repeat_index?: number;
  report_id: string;
  run_id: string;
  review_status?: string | null;
  created_at: string;
  score: number;
};

type CaseRow = {
  sample_id: string;
  current: {
    score: number | null;
    state: string;
    attempt_no: number;
    error_code: string | null;
    has_evidence: boolean;
    missing?: boolean;
    evidence_status?: string;
    score_status?: string;
    trace_status?: string;
  };
  history: { n: number; k: number; mean: number | null; scores: HistoryScore[] };
  delta: number | null;
  verdict: Verdict;
};

type CaseDetail = {
  sample_id: string;
  dataset_key: string;
  current: {
    score: number | null;
    state: string;
    missing: boolean;
    evidence_status: string | null;
    available: boolean;
    prompt: string | null;
    response: string | null;
  };
  history: {
    repeat_index?: number;
    report_id: string;
    run_id: string;
    review_status?: string | null;
    created_at: string;
    score: number;
    available: boolean;
    prompt: string | null;
    response: string | null;
  }[];
};

type ReportSummary = {
  accuracy?: number | null;
  validity?: string | null;
  expected_samples?: number | null;
  successful_samples?: number | null;
  failed_samples?: number | null;
  missing_samples?: number | null;
  metric_conversion?: string | null;
  failed_samples_scored_zero?: boolean | null;
  subset_scope?: string | null;
  actual_duration_sec?: number | null;
};

type Dataset = {
  repeat_index?: number;
  repeat_count?: number;
  dataset_key: string;
  config: Record<string, unknown>;
  review?: {
    review_status: string;
    reviewed_by?: string | null;
    reviewed_at?: string | null;
    review_note?: string | null;
    source?: string;
  };
  report_summary?: ReportSummary;
  history_coverage?: number;
  history: {
    approved_reports: number;
    approved_report_ids?: string[];
    pending_reports?: number;
    pending_report_ids?: string[];
    total_reports?: number;
    report_ids: string[];
  };
  summary: { total: number; high: number; low: number; non_badcase: number; missing?: number };
  cases: CaseRow[];
};

type Comparison = {
  run_id: string;
  report_id: string;
  generated_at: string;
  report: {
    validity: string;
    evidence_status: string;
    review_status: string;
    remote_model: string | null;
    created_at: string;
  };
  algorithm: {
    name: string;
    alpha: number;
    beta: number;
    min_history: number;
    p_threshold: number;
  };
  datasets: Dataset[];
};

const BANDS: Record<Band, { label: string; tone: string }> = {
  high: { label: "可疑度较高", tone: "orange" },
  low: { label: "可疑度较低", tone: "blue" },
  non_badcase: { label: "非 badcase", tone: "neutral" },
};

const REVIEW_LABELS: Record<string, string> = {
  pending: "待审核（完整报告参与历史对比）",
  approved: "已审核有效历史",
  revoked: "已排除历史",
};
const CANONICAL_REVIEW_DATASETS: Record<string, string> = {
  GPQA: "GPQA-Diamond",
  "GPQA-Diamond": "GPQA-Diamond",
  GPQA_Diamond: "GPQA-Diamond",
  GPQA_diamond: "GPQA-Diamond",
  "gpqa-diamond": "GPQA-Diamond",
  gpqa_diamond: "GPQA-Diamond",
  gpqa: "GPQA-Diamond",
};
const normalizeReviewDataset = (value?: string | null) =>
  CANONICAL_REVIEW_DATASETS[String(value || "")] || String(value || "");

const HISTORY_REVIEW_LABELS: Record<string, string> = {
  pending: "待审核历史",
  approved: "已审核历史",
  revoked: "已排除历史",
};

const keyOf = (dataset: Dataset, row: CaseRow) => `${measurementLabel(dataset)}|${row.sample_id}`;
const scoreText = (value: number | null | undefined) =>
  typeof value === "number" && Number.isFinite(value) ? formatScore(value) : "—";
const numberText = (value: number | null | undefined, digits = 4) =>
  typeof value === "number" && Number.isFinite(value) ? value.toFixed(digits) : "—";
const historyTotal = (item: Dataset) =>
  item.history.total_reports ?? item.history.approved_reports;
const historyPending = (item: Dataset) => item.history.pending_reports ?? 0;
const accuracyText = (item: Dataset) => {
  const value = item.report_summary?.accuracy;
  return typeof value === "number" && Number.isFinite(value) ? formatAccuracy(value) : "—";
};
const coverageText = (item: Dataset) => {
  if (typeof item.history_coverage === "number" && Number.isFinite(item.history_coverage)) {
    return `${Math.round(item.history_coverage * 100)}%`;
  }
  const total = item.summary.total;
  const covered = item.cases.filter((row) => row.history.n > 0).length;
  return total ? `${Math.round((covered / total) * 100)}%` : "—";
};
const time = (value: string) =>
  value && !Number.isNaN(Date.parse(value)) ? new Date(value).toLocaleString("zh-CN") : "—";

export function BadcaseComparison({
  runId,
  reportId,
  go,
  embedded = false,
  reportReviewStatus,
  subtaskReviews,
}: {
  runId: string;
  reportId?: string;
  go: (path: string) => void;
  embedded?: boolean;
  reportReviewStatus?: string;
  subtaskReviews?: {
    dataset_key: string;
    repeat_index: number;
    review_status: string;
    reviewed_by?: string | null;
    reviewed_at?: string | null;
    review_note?: string | null;
  }[];
}) {
  const [data, setData] = useState<Comparison | null>(null);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState("");
  const [dataset, setDataset] = useState("");
  const [band, setBand] = useState("");
  const [scoreFilter, setScoreFilter] = useState("");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState("");
  const [detail, setDetail] = useState<CaseDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailMessage, setDetailMessage] = useState("");
  const [exporting, setExporting] = useState("");
  const [reviewing, setReviewing] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setData(null);
    setMessage("");
    setDataset("");
    setBand("");
    setScoreFilter("");
    setQuery("");
    setSelected(new Set());
    setExpanded("");
    const version = reportId ? `?report_id=${encodeURIComponent(reportId)}` : "";
    apiGet<Comparison>(`/runs/${runId}/badcase-comparison${version}`, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setData(value);
      })
      .catch((error) => {
        if (!controller.signal.aborted) {
          setMessage(error instanceof Error ? error.message : "Badcase 对比读取失败");
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [runId, reportId]);

  useEffect(() => {
    if (!expanded) {
      setDetail(null);
      setDetailMessage("");
      return;
    }    const split = expanded.indexOf("|");
    const current = data?.datasets.find(item => measurementLabel(item) === expanded.slice(0, split));
    if (!current || !data) return;
    const datasetKey = current.dataset_key;
    const index = current.repeat_index ? `&repeat_index=${current.repeat_index}` : "";
    const sampleId = expanded.slice(split + 1);
    const controller = new AbortController();
    setDetail(null);
    setDetailMessage("");
    setDetailLoading(true);
    apiGet<CaseDetail>(
      `/runs/${runId}/badcase-case?sample_id=${encodeURIComponent(sampleId)}&dataset_key=${encodeURIComponent(datasetKey)}${index}&report_id=${encodeURIComponent(data.report_id)}`,
      controller.signal,
    )
      .then(setDetail)
      .catch((error) => {
        if (!controller.signal.aborted) {
          setDetailMessage(error instanceof Error ? error.message : "推理内容读取失败");
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setDetailLoading(false);
      });
    return () => controller.abort();
  }, [data, expanded, runId]);

  useEffect(() => {
    if (!reportReviewStatus && !subtaskReviews) return;
    setData((current) => {
      if (!current) return current;
      const savedByKey = new Map(
        (subtaskReviews ?? []).map((entry) => [
          `${normalizeReviewDataset(entry.dataset_key)}::${entry.repeat_index ?? 1}`,
          entry,
        ]),
      );
      const nextDatasets = current.datasets.map((entry) => {
        const saved = savedByKey.get(
          `${normalizeReviewDataset(entry.dataset_key)}::${entry.repeat_index ?? 1}`,
        );
        if (!saved) return entry;
        return {
          ...entry,
          review: {
            review_status: saved.review_status,
            reviewed_by: saved.reviewed_by,
            reviewed_at: saved.reviewed_at,
            review_note: saved.review_note,
            source: "subtask",
          },
        };
      });
      return {
        ...current,
        report: {
          ...current.report,
          review_status: reportReviewStatus ?? current.report.review_status,
        },
        datasets: nextDatasets,
      };
    });
  }, [reportReviewStatus, subtaskReviews]);

  const activeDatasets = useMemo(
    () => (data ? data.datasets.filter((item) => !dataset || measurementLabel(item) === dataset) : []),
    [data, dataset],
  );
  const rows = useMemo(
    () =>
      activeDatasets.flatMap((item) =>
        item.cases.map((row) => ({ dataset: item, row })),
      ),
    [activeDatasets],
  );
  const filtered = useMemo(
    () =>
      rows.filter(({ row }) => {
        if (band && row.verdict.band !== band) return false;
        if (scoreFilter === "zero" && row.current.score !== 0) return false;
        const term = query.trim().toLowerCase();
        return !term || row.sample_id.toLowerCase().includes(term);
      }),
    [rows, band, scoreFilter, query],
  );
  const selectedRows = rows.filter(({ dataset: item, row }) => selected.has(keyOf(item, row)));
  const summary = useMemo(() => {
    const reportIds = new Set<string>();
    const approvedIds = new Set<string>();
    for (const item of activeDatasets) {
      for (const id of item.history.report_ids ?? []) reportIds.add(id);
      for (const id of item.history.approved_report_ids ?? []) approvedIds.add(id);
    }
    return activeDatasets.reduce(
      (total, item) => ({
        total: total.total + item.summary.total,
        high: total.high + item.summary.high,
        low: total.low + item.summary.low,
        non_badcase: total.non_badcase + item.summary.non_badcase,
        missing: total.missing + (item.summary.missing ?? 0),
        reports: Math.max(total.reports, reportIds.size, historyTotal(item)),
        approved: Math.max(
          total.approved,
          approvedIds.size,
          item.history.approved_report_ids ? 0 : item.history.approved_reports,
        ),
      }),
      {
        total: 0,
        high: 0,
        low: 0,
        non_badcase: 0,
        missing: 0,
        reports: 0,
        approved: 0,
      },
    );
  }, [activeDatasets]);
  const allSelected =
    filtered.length > 0 &&
    filtered.every(({ dataset: item, row }) => selected.has(keyOf(item, row)));
  const selectedDataset = new Set(selectedRows.map((item) => measurementLabel(item.dataset)));
  const reviewStatus = data?.report.review_status ?? "pending";

  const toggle = (item: Dataset, row: CaseRow) => {
    const key = keyOf(item, row);
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const toggleAll = () => {
    setSelected((current) => {
      const next = new Set(current);
      if (allSelected) {
        filtered.forEach(({ dataset: item, row }) => next.delete(keyOf(item, row)));
      } else {
        filtered.forEach(({ dataset: item, row }) => next.add(keyOf(item, row)));
      }
      return next;
    });
  };

  const download = async (
    scope: "high" | "suspicious" | "selected" | "all",
    overrides?: { sampleIds?: string[]; datasetKey?: string },
  ) => {
    if (!data) return;
    const sampleIds = overrides?.sampleIds ?? selectedRows.map((item) => item.row.sample_id);
    if (scope === "selected" && !sampleIds.length) {
      setMessage("请先选择需要导出的 case。");
      return;
    }
    const label = overrides?.datasetKey ?? (scope === "selected" ? [...selectedDataset][0] : dataset);
    if (!overrides && scope === "selected" && selectedDataset.size > 1) {
      setMessage("请按数据集和测评序号分别导出选中的样本。");
      return;
    }
    const current = data.datasets.find(item => measurementLabel(item) === label);
    setExporting(scope + (overrides?.sampleIds ? ":" + sampleIds[0] : ""));
    setMessage("");
    try {
      const result = await apiPostBlob(`/runs/${data.run_id}/badcase-export`, {
        report_id: data.report_id,
        dataset_key: current?.dataset_key ?? null,
        repeat_index: current?.repeat_index,
        scope,
        sample_ids: scope === "selected" ? sampleIds : [],
        include_traces: true,
      });
      const url = URL.createObjectURL(result.blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = result.filename;
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setMessage(`已生成 ${result.filename}`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "分析包导出失败");
    } finally {
      setExporting("");
    }
  };

  const review = async (decision: "approve" | "revoke", item?: Dataset) => {
    if (!data) return;
    setReviewing(true);
    setMessage("");
    try {
      const result = await apiPost<{
        review_status: string;
        subtask?: {
          dataset_key: string;
          repeat_index: number;
          review_status: string;
          reviewed_by?: string | null;
          reviewed_at?: string | null;
          review_note?: string | null;
        };
      }>(`/reports/${data.report_id}/review`, {
        decision,
        ...(item
          ? {
              dataset_key: item.dataset_key,
              repeat_index: item.repeat_index ?? 1,
            }
          : {}),
      });
      const targetStatus = result.subtask?.review_status ?? result.review_status;
      const lowered = normalizeReviewDataset(result.subtask?.dataset_key);
      setData((current) => {
        if (!current) return current;
        const targetLabel = item ? measurementLabel(item) : "";
        return {
          ...current,
          report: { ...current.report, review_status: result.review_status },
          datasets: current.datasets.map((entry) => {
            const entryDataset = normalizeReviewDataset(entry.dataset_key);
            const entryRepeat = entry.repeat_index ?? 1;
            const matched = item
              ? measurementLabel(entry) === targetLabel
              : result.subtask
                ? entryDataset === lowered &&
                  entryRepeat === (result.subtask.repeat_index ?? 1)
                : current.datasets.length === 1;
            if (!matched) return entry;
            return {
              ...entry,
              review: {
                review_status: targetStatus,
                reviewed_by: result.subtask?.reviewed_by,
                reviewed_at: result.subtask?.reviewed_at,
                review_note: result.subtask?.review_note,
                source: result.subtask ? "subtask" : entry.review?.source,
              },
            };
          }),
        };
      });
      const subject = item ? `「${measurementLabel(item)}」` : "该报告";
      setMessage(
        targetStatus === "approved"
          ? `已确认${subject}为有效历史。`
          : targetStatus === "revoked"
            ? `已排除${subject}的历史对比。`
            : "审核状态已更新。",
      );
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "审核状态更新失败");
    } finally {
      setReviewing(false);
    }
  };

  if (loading) {
    return (
      <section className="card">
        <p role="status">正在汇总同配置历史与 case 证据…</p>
      </section>
    );
  }

  if (!data) {
    return (
      <section className="card badcase-empty">
        <h2>Badcase 对比不可用</h2>
        <p role="alert">{message || "报告不存在、尚未生成或原始证据未通过校验。"}</p>
        <button onClick={() => go("reports")}>返回报告管理</button>
      </section>
    );
  }

  const configBlock = (
    <>
      <div className="badcase-meta">
        <span>
          报告状态 <b>{data.report.validity}</b>
        </span>
        <span>
          证据 <b>{data.report.evidence_status}</b>
        </span>
        <span>
          当前报告历史状态{" "}
          <b>
            {data.datasets.length > 1
              ? "按子任务审核"
              : REVIEW_LABELS[reviewStatus] || reviewStatus}
          </b>
        </span>
        <span>
          算法 <b>Beta-Binomial T1</b>
        </span>
      </div>
      {data.datasets.map((item) => (
        <div className="badcase-config" key={measurementLabel(item)}>
          <b>{measurementLabel(item)}</b>
          <span>
            子任务历史状态{" "}
            {REVIEW_LABELS[item.review?.review_status || "pending"] ||
              item.review?.review_status ||
              "pending"}
          </span>
          <span>
            历史报告 {historyTotal(item)} 份
            {historyTotal(item) > 0 &&
              `（已审核 ${item.history.approved_reports} · 待审核 ${historyPending(item)}）`}
          </span>
          <span>历史覆盖 {coverageText(item)}</span>
          {item.report_summary && (
            <span>
              当前准确率 {accuracyText(item)} · {item.report_summary.validity || "—"}
            </span>
          )}
          <span>清单 {String(item.config.manifest_sha256 || "—").slice(0, 12)}</span>
          <span>工具 {String(item.config.tool_revision || "—").slice(0, 12)}</span>
          <span>
            output {String(item.config.output ?? "—")} · 并发{" "}
            {String(item.config.concurrency ?? "—")} · scope{" "}
            {String(item.config.scope ?? "—")}
          </span>
        </div>
      ))}
      {!data.datasets.length && <p className="muted">该报告没有可比较的数据集。</p>}
    </>
  );

  return (
    <div className="stack badcase-page" data-testid="badcase-comparison">
      {embedded ? (
        <details className="badcase-embedded-head"><summary>比较配置</summary>{configBlock}</details>
      ) : (
        <section className="card">
          <div className="spread">
            <div>
              <h2>Badcase 对比</h2>
              <p className="muted">
                任务 {data.run_id.slice(0, 8)} · 报告 {data.report_id.slice(0, 8)} ·{" "}
                {data.report.remote_model || "未知模型"} · {time(data.report.created_at)}
              </p>
            </div>
            <div className="inline">
              <button onClick={() => go(`report/${data.report_id}`)}>
                查看报告 <ArrowUpRight size={15} />
              </button>
              <a className="button" href={`#run/${data.run_id}`}>
                查看任务
              </a>
              {data.datasets.length > 1 ? (
                <span className="muted">历史对比按子任务审核</span>
              ) : (
                <>
                  <button
                    onClick={() => review(reviewStatus === "approved" ? "revoke" : "approve")}
                    disabled={
                      reviewing ||
                      data.report.validity !== "complete" ||
                      data.report.evidence_status !== "verified"
                    }
                  >
                    {reviewStatus === "approved" ? "撤销有效历史" : "确认有效历史"}
                  </button>
                  {reviewStatus === "pending" && (
                    <button
                      onClick={() => review("revoke")}
                      disabled={
                        reviewing ||
                        data.report.validity !== "complete" ||
                        data.report.evidence_status !== "verified"
                      }
                    >
                      排除历史对比
                    </button>
                  )}
                </>
              )}
            </div>
          </div>
          {configBlock}
        </section>
      )}

      <section className="badcase-summary" aria-label="可疑度汇总">
        <div>
          <span>Case 总数</span>
          <strong>{summary.total}</strong>
        </div>
        <div>
          <span>可疑度较高</span>
          <strong>{summary.high}</strong>
        </div>
        <div>
          <span>可疑度较低</span>
          <strong>{summary.low}</strong>
        </div>
        <div>
          <span>非 badcase</span>
          <strong>{summary.non_badcase - summary.missing}</strong>
        </div>
        <div>
          <span>缺测</span>
          <strong>{summary.missing}</strong>
        </div>
        <div>
          <span>
            有效历史报告{" "}
            <ReportHint label="有效历史">
              比较模型服务、数据集、清单、工具版本和执行参数均匹配的完整真实历史结果；已审核历史优先，未撤销的待审核历史同样参与对比，已撤销报告不参与。每份报告只计一次，报告中的多次测评分别计入样本历史。
            </ReportHint>
          </span>
          <strong>{summary.reports}</strong>
          {summary.reports > 0 && (
            <small>
              已审核 {summary.approved} · 待审核 {Math.max(0, summary.reports - summary.approved)}
            </small>
          )}
        </div>
      </section>

      {data.datasets.length > 1 && (
        <section className="card badcase-subtasks" data-testid="badcase-subtasks">
          <div className="spread">
            <div>
              <h3>子任务对比</h3>
              <p className="muted">
                单任务包含 {data.datasets.length} 个子任务，点击卡片可筛选下方 case 明细。
              </p>
            </div>
            {dataset && (
              <button className="link" onClick={() => setDataset("")}>
                查看全部子任务
              </button>
            )}
          </div>
          <div className="badcase-subtask-grid">
            {data.datasets.map((item) => {
              const label = measurementLabel(item);
              const active = dataset === label;
              const total = Math.max(1, item.summary.total);
              const bands = [
                { key: "high", label: "高可疑", value: item.summary.high },
                { key: "low", label: "低可疑", value: item.summary.low },
                {
                  key: "normal",
                  label: "非 badcase",
                  value: Math.max(0, item.summary.non_badcase - (item.summary.missing ?? 0)),
                },
                { key: "missing", label: "缺测", value: item.summary.missing ?? 0 },
              ];
              const itemReviewStatus = item.review?.review_status || "pending";
              const canApprove =
                !reviewing &&
                data.report.validity === "complete" &&
                data.report.evidence_status === "verified";
              return (
                <div
                  key={label}
                  className="badcase-subtask-card"
                >
                  <button
                    type="button"
                    className={`badcase-subtask ${active ? "active" : ""}`}
                    aria-pressed={active}
                    onClick={() => setDataset(active ? "" : label)}
                    data-testid={`badcase-subtask-${label}`}
                  >
                    <div className="badcase-subtask-head">
                      <b>{label}</b>
                      <span className="badge neutral">
                        {item.report_summary?.validity || "—"}
                      </span>
                    </div>
                    <div className="badcase-subtask-stats">
                      <span>
                        准确率 <b>{accuracyText(item)}</b>
                      </span>
                      <span>
                        样本 <b>{item.summary.total}</b>
                      </span>
                      <span>
                        历史 <b>{historyTotal(item)}</b>
                        {historyPending(item) > 0 && (
                          <small>待审核 {historyPending(item)}</small>
                        )}
                      </span>
                      <span>
                        历史覆盖 <b>{coverageText(item)}</b>
                      </span>
                    </div>
                    <div
                      className="badcase-bandbar"
                      role="img"
                      aria-label={`${label} 可疑度分布`}
                    >
                      {bands.map((band) =>
                        band.value > 0 ? (
                          <i
                            key={band.key}
                            className={band.key}
                            style={{ width: `${(band.value / total) * 100}%` }}
                          />
                        ) : null,
                      )}
                    </div>
                    <div className="badcase-bandlegend">
                      {bands.map((band) => (
                        <span key={band.key}>
                          <i className={`dot ${band.key}`} />
                          {band.label} {band.value}
                        </span>
                      ))}
                    </div>
                  </button>
                  <div className="badcase-subtask-actions">
                    <span
                      className={`badge ${
                        itemReviewStatus === "approved"
                          ? "green"
                          : itemReviewStatus === "revoked"
                            ? "orange"
                            : "neutral"
                      }`}
                    >
                      {REVIEW_LABELS[itemReviewStatus] || itemReviewStatus}
                    </span>
                    <div className="inline">
                      <button
                        type="button"
                        disabled={
                          itemReviewStatus === "approved" ? reviewing : !canApprove
                        }
                        onClick={() =>
                          review(itemReviewStatus === "approved" ? "revoke" : "approve", item)
                        }
                      >
                        {itemReviewStatus === "approved"
                          ? "撤销有效历史"
                          : itemReviewStatus === "revoked"
                            ? "恢复参与历史"
                            : "确认有效历史"}
                      </button>
                      {itemReviewStatus === "pending" && (
                        <button
                          type="button"
                          disabled={reviewing}
                          onClick={() => review("revoke", item)}
                        >
                          排除历史对比
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        </section>
      )}

      <section className="card">
        <div className="badcase-toolbar">
          <label className="select-field">
            <span>子任务</span>
            <select value={dataset} onChange={(event) => setDataset(event.target.value)}>
              <option value="">全部子任务</option>
              {data.datasets.map((item) => (
                <option key={measurementLabel(item)}>{measurementLabel(item)}</option>
              ))}
            </select>
          </label>
          <label className="select-field">
            <span>可疑度</span>
            <select value={band} onChange={(event) => setBand(event.target.value)}>
              <option value="">全部</option>
              <option value="high">可疑度较高</option>
              <option value="low">可疑度较低</option>
              <option value="non_badcase">非 badcase</option>
            </select>
          </label>
          <label className="select-field">
            <span>得分</span>
            <select value={scoreFilter} onChange={(event) => setScoreFilter(event.target.value)}>
              <option value="">全部得分</option>
              <option value="zero">得分为 0</option>
            </select>
          </label>
          <input
            aria-label="搜索样本"
            placeholder="搜索 sample id"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          <span className="muted">共 {filtered.length} 条</span>
          <div className="inline badcase-export-actions">
            <button onClick={() => download("high")} disabled={!summary.high || !!exporting}>
              <Download size={15} /> 导出高可疑 ({summary.high})
            </button>
            <button
              onClick={() => download("suspicious")}
              disabled={summary.high + summary.low === 0 || !!exporting}
            >
              <Download size={15} /> 导出全部可疑 ({summary.high + summary.low})
            </button>
            <button
              onClick={() => download("selected")}
              disabled={!selectedRows.length || !!exporting}
            >
              <Download size={15} /> 导出选中 ({selectedRows.length})
            </button>
            <button onClick={() => download("all")} disabled={!summary.total || !!exporting}>
              <Download size={15} /> 导出全部 Case ({summary.total})
            </button>
          </div>
        </div>
        {message && <p role="status">{message}</p>}
        {summary.reports === 0 && (
          <p className="muted">暂无可比历史</p>
        )}
        <div className="table-wrap">
          <table className="badcase-table">
            <thead>
              <tr>
                <th>
                  <input
                    type="checkbox"
                    aria-label="选择当前筛选的全部 case"
                    checked={allSelected}
                    onChange={toggleAll}
                  />
                </th>
                <th>数据集</th>
                <th>Case / 样本</th>
                <th>当前得分</th>
                <th>当前状态</th>
                <th>历史平均</th>
                <th>历史测评次数</th>
                <th>得分差</th>
                <th>可疑度 <ReportHint label="可疑度">结合当前得分、同配置历史和异常信号判断。缺少可比历史时，失败样本仅标为低可疑，供复盘。</ReportHint></th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map(({ dataset: item, row }) => {
                const tone = BANDS[row.verdict.band];
                const expandedRow = expanded === keyOf(item, row);
                return [
                  <tr key={keyOf(item, row)}>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`选择 ${row.sample_id}`}
                        checked={selected.has(keyOf(item, row))}
                        onChange={() => toggle(item, row)}
                      />
                    </td>
                    <td>{measurementLabel(item)}</td>
                    <td>
                      <button className="link" onClick={() => setExpanded(expandedRow ? "" : keyOf(item, row))}>
                        {row.sample_id}
                      </button>
                      <small>
                        {row.current.missing ? "清单内缺测" : `第 ${row.current.attempt_no} 次`}
                      </small>
                    </td>
                    <td>{scoreText(row.current.score)}</td>
                    <td>
                      {row.current.missing ? (
                        <span className="badge neutral">缺测</span>
                      ) : (
                        <div className="badcase-statuses">
                          <span className={`case-status ${row.current.state === "succeeded" ? "passed" : "error"}`}>
                            {row.current.state}
                          </span>
                          {row.current.score_status === "missing" && (
                            <span className="badge orange">评分失败</span>
                          )}
                          {row.current.evidence_status === "unavailable" && (
                            <span className="badge orange">证据不可用</span>
                          )}
                        </div>
                      )}
                      {row.current.error_code && <small>{row.current.error_code}</small>}
                    </td>
                    <td>{scoreText(row.history.mean)}</td>
                    <td>{row.history.n}</td>
                    <td>{row.delta === null ? "—" : `${row.delta > 0 ? "+" : ""}${formatScore(row.delta)}`}</td>
                    <td>
                      <span className={`badge ${tone.tone}`}>{tone.label}</span>
                      <small>{row.verdict.suspicion.toFixed(4)}</small>
                    </td>
                    <td>
                      <button
                        className="link"
                        onClick={() =>
                          download("selected", {
                            sampleIds: [row.sample_id],
                            datasetKey: measurementLabel(item),
                          })
                        }
                        disabled={!!exporting}
                        title="导出该 case 的独立分析包"
                      >
                        导出
                      </button>
                    </td>
                  </tr>,
                  expandedRow ? (
                    <tr className="badcase-row-detail" key={`${keyOf(item, row)}-detail`}>
                      <td colSpan={10}>
                        <div className="badcase-verdict">
                          <span>p_hat <b>{numberText(row.verdict.p_hat)}</b></span>
                          <span>方法 <b>{row.verdict.method}</b></span>
                          <span>置信 <b>{row.verdict.confidence}</b></span>
                          <span>硬信号 <b>{row.verdict.hard_signals.join(", ") || "—"}</b></span>
                          <span>软信号 <b>{row.verdict.soft_signals.join(", ") || "—"}</b></span>
                        </div>
                        <p className="muted">{row.verdict.reasons.join("；")}</p>
                        {row.verdict.why_not_badcase && <p className="muted">{row.verdict.why_not_badcase}</p>}
                        {detailLoading && <p role="status">正在读取当前与历史推理内容…</p>}
                        {detailMessage && <p role="alert">{detailMessage}</p>}
                        {detail && (
                          <div className="badcase-answer-diff">
                            <div>
                              <h4>当前回答（本次）</h4>
                              <p className="muted">
                                得分 {scoreText(detail.current.score)} ·{" "}
                                {detail.current.missing ? "缺测" : detail.current.state} · 证据{" "}
                                {detail.current.evidence_status || "—"}
                              </p>
                              <pre>{detail.current.response || "推理内容未归档"}</pre>
                            </div>
                            <div>
                              <h4>历史正确回答</h4>
                              {detail.history
                                .filter((item) => item.score >= 1)
                                .map((item) => (
                                  <div key={`${item.report_id}-${item.repeat_index ?? 1}`}>
                                    <p className="muted">
                                      得分 {scoreText(item.score)} · 报告 {item.report_id.slice(0, 8)}{item.repeat_index && ` · 第 ${item.repeat_index} 次`} ·{" "}
                                      {HISTORY_REVIEW_LABELS[item.review_status || ""] || "历史结果"} ·{" "}
                                      {time(item.created_at)}
                                    </p>
                                    <pre>{item.response || "推理内容未归档"}</pre>
                                  </div>
                                ))}
                              {!detail.history.some((item) => item.score >= 1) && (
                                <p className="muted">暂无历史正确回答。</p>
                              )}
                            </div>
                          </div>
                        )}
                        {!detail && !detailLoading && row.history.n === 0 && (
                          <div className="notice">
                            <a className="primary button" href="#console">前往新建测评</a>
                          </div>
                        )}
                        <div className="table-wrap">
                          <table>
                            <thead>
                              <tr><th>历史报告</th><th>任务</th><th>审核状态</th><th>得分</th><th>时间</th></tr>
                            </thead>
                            <tbody>
                              {row.history.scores.map((score) => (
                                <tr key={`${score.report_id}-${score.repeat_index ?? 1}`}>
                                  <td>
                                    <button className="link" onClick={() => go(`report/${score.report_id}`)}>
                                      {score.report_id.slice(0, 8)}{score.repeat_index && ` · 第 ${score.repeat_index} 次`}
                                    </button>
                                  </td>
                                  <td>{score.run_id.slice(0, 8)}</td>
                                  <td>
                                    <span className={`badge ${score.review_status === "approved" ? "green" : "neutral"}`}>
                                      {HISTORY_REVIEW_LABELS[score.review_status || ""] || "历史结果"}
                                    </span>
                                  </td>
                                  <td>{scoreText(score.score)}</td>
                                  <td>{time(score.created_at)}</td>
                                </tr>
                              ))}
                              {!row.history.scores.length && (
                                <tr><td colSpan={5} className="muted">暂无可比历史</td></tr>
                              )}
                            </tbody>
                          </table>
                        </div>
                      </td>
                    </tr>
                  ) : null,
                ];
              })}
            </tbody>
          </table>
          {!filtered.length && <div className="empty">没有符合筛选条件的 case。</div>}
        </div>
      </section>
    </div>
  );
}
