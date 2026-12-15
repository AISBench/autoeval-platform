import { measurementLabel } from "../../shared/measurements";
import { ConfigDetails, QualityCells, QualitySummary, useReviewData } from "./AnswerQuality";
import type { Basis, Metric, Quality } from "./AnswerQuality";
import type { components } from "../../shared/types/api";
import "./RunConfigurationReview.css";

type Review = components["schemas"]["FrozenConfigurationReview"];

export function RunConfigurationReview({ review, runId, live, basis, onBasis, onReplies }: {
  review: Review; runId: string; live: boolean; basis: Basis;
  onBasis: (basis: Basis) => void; onReplies: (dataset: string, metric: Metric) => void;
}) {
  const base = "/evaluation-tasks/" + encodeURIComponent(runId);
  const quality = useReviewData<Quality>(review.datasets.length ? base + "/answer-quality?basis=" + basis : null, live);
  const { service_name: service, remote_model: model, target_version_id: binding } = review;
  return <section className="run-section frozen-review" aria-label="提交时的测评配置">
    <h3>提交时的测评配置</h3>
    <dl className="frozen-service">
      <div><dt>模型服务</dt><dd>{service || "名称未记录"}</dd></div>
      {model && <div><dt>调用模型</dt><dd>{model}</dd></div>}
      {binding && <div><dt>服务版本标识</dt><dd><code>{binding}</code></dd></div>}
    </dl>
    {review.datasets.length > 0 && <><header className="spread"><h4>回答质量</h4>
      <label>统计口径　<select value={basis} onChange={e=>onBasis(e.target.value as Basis)}>
        <option value="latest">最后一次尝试</option><option value="all">全部尝试</option></select></label></header>
      {quality?.data?.total && <QualitySummary value={quality.data}/>}
      {quality?.error && <small role="status">回答质量暂时无法读取</small>}</>}
    {review.datasets.length > 0 && <table aria-label="各数据集的配置与样本范围">
      <thead><tr>{["数据集", "配置 / 版本", "样本范围", "输出上限", "实测平均 / 最大", "截断率", "空答率"].map(label =>
        <th key={label} scope="col">{label}</th>)}</tr></thead>
      <tbody>{review.datasets.map((row, index) => <tr key={measurementLabel(row) || index}>
        <td data-label="数据集"><strong>{measurementLabel(row) || "未记录"}</strong></td>
        <td data-label="配置 / 版本"><b>{row.config_name || "名称未记录"}</b>
          <small>{row.version_label || "版本名称未记录"}</small>
          {row.version_id && <small>标识 <code>{row.version_id}</code></small>}
          <ConfigDetails dataset={row.dataset} scope={row.scope} path={base+"/configuration?dataset="+encodeURIComponent(row.dataset || "")+"&repeat_index="+(row.repeat_index ?? 1)}/>
        </td>
        <td data-label="样本范围">
          <strong>{({full: "全量", lite: "Lite"} as Record<string, string>)[row.scope || ""] || row.scope || "范围未记录"}</strong>
          {" · "}{row.sample_count == null ? "样本数未记录" : `选中 ${row.sample_count.toLocaleString("zh-CN")} 个样本`}
          {(row.manifest_name || row.manifest_id) && <small title={row.manifest_id || undefined}>
            清单 {row.manifest_name || row.manifest_id}
          </small>}
        </td>
        <td data-label="输出上限">{row.output_limit == null ? "未记录" : row.output_limit + " Token"}</td>
        <QualityCells q={quality?.data?.datasets?.[(row.repeat_index ?? 1) > 1 ? row.dataset + "#" + row.repeat_index : row.dataset || ""]} select={metric=>onReplies(measurementLabel(row), metric)}/>
      </tr>)}</tbody>
    </table>}
  </section>;
}
