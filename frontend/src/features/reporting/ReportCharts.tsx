import { measurementLabel } from "../../shared/measurements";
import { formatAccuracy } from "../../shared/format";
import { BarChart3 } from "lucide-react";
import { ReportHint } from "./ReportHint";
import type { Report } from "./ReportView";

const percent = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 100;

const formatDelta = (value: number, baseline: number) => (value > baseline ? '+' : '') + (value - baseline).toFixed(2);

export type DatasetChartResult = {
  context?: { tool?: { family?: string } };
  process_metrics?: import("./ProcessMetrics").ProcessData;
  dataset_key: string;
  repeat_index?: number;
  repeat_count?: number;
  actual_duration_sec?: number | null;
  nomination_dataset?: string;
  nomination_conditions?: Record<string, unknown>;
  display_name?: string;
  summary: Report["summary"];
  validity: string;
  evidence_status: string;
  baseline_comparison: Report["baseline_comparison"];
};

export function ReportCharts({ report, datasets }: { report: Report; datasets: DatasetChartResult[] }) {
  const groups = datasets.map(dataset => {
    const baseline = dataset.baseline_comparison;
    const measured = report.evidence_status === "verified" && dataset.evidence_status === "verified" && ["complete", "partial"].includes(dataset.validity) && dataset.summary.scoring_status === "succeeded" && percent(dataset.summary.accuracy) ? dataset.summary.accuracy : null;
    const reference = measured !== null && dataset.validity === "complete" && baseline.status === "matched" && baseline.baseline_unit === "percent" && baseline.measured_value === measured && percent(baseline.baseline_value) ? baseline.baseline_value : null;
    const scope = dataset.summary.subset_scope;
    return { dataset, measured, reference, baseline, scope: scope === "full" ? "全量" : scope === "lite" ? "Lite" : scope };
  });
  const scopes = new Set(groups.map(g => g.scope));
  const hasBaseline = groups.some(g => g.reference !== null);
  const hasScores = groups.some(group => group.measured !== null);
  const scoreHelp = <ReportHint label="准确率">各数据集独立计分。经核验的 AISBench 原生汇总按原生总分展示；已观测到的失败样本按 0 分计入，缺测样本不补零，多 trial 与验证器未执行的样本不计分。</ReportHint>;
  const scopeHelp = <ReportHint label="范围">Lite 使用本次选定的样本清单，全量使用该数据集的完整清单。</ReportHint>;
  const evidenceHelp = <ReportHint label="证据">证据状态表示当前归档能否校验。报告有效性记录生成时的结果完整程度。</ReportHint>;
  const evidence = (dataset: DatasetChartResult) => report.evidence_status === "verified" && dataset.evidence_status === "verified" ? "已校验" : "不可用";
  const single = groups.length === 1 ? groups[0] : null;
  const repeatedSingle =
    groups.length > 1 &&
    new Set(groups.map(group => group.dataset.dataset_key)).size === 1 &&
    report.evidence_status === "verified" &&
    groups.every(group => group.dataset.evidence_status === "verified");
  const weightedTotal = repeatedSingle && percent(report.summary.accuracy)
    ? report.summary.accuracy
    : null;
  const failedSamplesZero = report.summary.failed_samples_scored_zero === true ||
    groups.some(group => group.dataset.summary.failed_samples_scored_zero === true ||
      group.dataset.summary.metric_conversion === "failed_as_zero_case_accuracy");
  const nativeSummary = report.summary.metric_conversion === "verified_native_summary" ||
    groups.every(group => group.dataset.summary.metric_conversion === "verified_native_summary");
  const weightedNote = nativeSummary
    ? "按各次测评预期样本数加权汇总（AISBench 原生总分）"
    : failedSamplesZero
      ? "按各次测评预期样本数加权汇总；已观测失败样本按 0 分计入"
      : "按各次测评预期样本数加权汇总";
  return <section className="report-charts dataset-axis-layout" aria-label="测评成绩">
    {single ? <section className="report-score-strip">
      <div><span>数据集</span><strong>{single.dataset.display_name || single.dataset.dataset_key}</strong></div>
      <div><span>准确率 {scoreHelp}</span><strong>{formatAccuracy(single.measured)}</strong></div>
      <div><span>成功 / 清单样本</span><strong>{single.dataset.summary.successful_samples ?? "—"} / {single.dataset.summary.expected_samples ?? "—"}</strong></div>
      <div><span>范围 {scopeHelp}</span><strong>{single.scope || "未知"}</strong></div>
      <div><span>证据 {evidenceHelp}</span><strong>{evidence(single.dataset)}</strong></div>
    </section> : groups.length > 0 && <>
      {weightedTotal !== null && <section className="report-score-strip report-weighted-total" data-testid="report-weighted-total">
        <div><span>任务加权总分</span><strong>{formatAccuracy(weightedTotal)}</strong></div>
        <div><span>计分说明</span><strong>{weightedNote}</strong></div>
        <div><span>成功 / 清单样本</span><strong>{report.summary.successful_samples ?? "—"} / {report.summary.expected_samples ?? "—"}</strong></div>
      </section>}
      <div className="table-wrap report-score-table">
        <table aria-label="各数据集成绩"><thead><tr><th>数据集</th><th>准确率 {scoreHelp}</th><th>成功 / 清单样本</th><th>范围 {scopeHelp}</th><th>证据 {evidenceHelp}</th></tr></thead>
          <tbody>{groups.map(({dataset, measured, scope}) => <tr key={measurementLabel(dataset)}>
            <td>{measurementLabel({ ...dataset, dataset: dataset.display_name })}</td><td>{formatAccuracy(measured)}</td>
            <td>{dataset.summary.successful_samples ?? "—"} / {dataset.summary.expected_samples ?? "—"}</td>
            <td>{scope || "未知"}</td><td>{evidence(dataset)}</td>
          </tr>)}</tbody>
        </table>
      </div>
    </>}
    {hasScores ? <section className="report-chart-panel">
      <header className="spread"><h3><BarChart3 size={17} />准确率对比</h3>
        <div className="chart-legend"><span><i className="chart-swatch measured" />本次测评</span>{hasBaseline && <span><i className="chart-swatch reference" />基线</span>}</div>
      </header>
      <figure className="accuracy-comparison axis-figure" aria-label="多数据集准确率与基线分组对比图">
        <div className="axis-scroll"><div className="axis-plot" style={{minWidth: groups.length * 130 + 48}}>
          <div className="axis-scale">{[100,75,50,25,0].map(n => <span key={n}>{n}%</span>)}</div>
          {groups.map(({dataset, measured, reference, scope}) => <div className="axis-group" key={measurementLabel(dataset)}>
            <div className="axis-bars">{([["本次测评",measured],["基线",reference]] as const).map(([label,n]) =>
              n === null ? (label === "本次测评" && <small key={label}>缺测</small>) :
              <div key={label} role="meter" aria-label={measurementLabel(dataset)+" "+label} aria-valuemin={0} aria-valuemax={100} aria-valuenow={n} aria-valuetext={formatAccuracy(n)}
                title={reference !== null && measured !== null ? "较基线 "+formatDelta(measured, reference)+" 个百分点" : label}
                className={"axis-bar "+(label === "基线" ? "reference" : "")} style={{height:n+"%"}}><b>{formatAccuracy(n)}</b></div>)}</div>
            <strong>{measurementLabel({ ...dataset, dataset: dataset.display_name })}</strong>{scopes.size > 1 && <small>{scope}</small>}
          </div>)}
        </div></div>
      </figure>
      <details><summary>查看基线详情</summary>{groups.map(({dataset, measured, reference, baseline}) => <p key={measurementLabel(dataset)} className="chart-baseline-version">
        <b>{measurementLabel({ ...dataset, dataset: dataset.display_name })}</b> · {reference !== null && measured !== null ? "较基线 "+formatDelta(measured, reference)+" 个百分点" : measured === null ? "暂无可核验准确率" : dataset.validity === "partial" ? "部分覆盖" : baseline.baseline_key ? "暂无可比基线" : "基线未配置"}
        {baseline.baseline_key && <> · {baseline.baseline_key} / {baseline.baseline_version || "版本未提供"}</>}
        {baseline.attached_after_execution && " · 执行后补录的标准库参考"}
      </p>)}</details>
    </section> : <p className="report-score-empty">{single && (single.dataset.display_name || single.dataset.dataset_key) + " · "}{groups.length ? "暂无可展示的准确率" : "暂无数据集结果"}</p>}
  </section>;
}
