import { measurementLabel } from "../../shared/measurements";
import { useEffect, useState } from "react";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import { apiGet } from "../../shared/api";
import type { components } from "../../shared/types/api";

type Schema = components["schemas"];
export type Quality = Schema["QualityView"];
type QualityCounts = components["schemas"]["Counts"];
type Reply = Schema["ReplyItem"];
export type Basis = "latest" | "all";

export function useReviewData<T>(path: string | null, live = false) {
  const [state, setState] = useState<{ path: string; data?: T; error?: boolean }>();
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const data = await apiGet<T>(path, controller.signal);
        if (!controller.signal.aborted) setState({path, data});
      } catch {
        if (!controller.signal.aborted) setState(prev => ({path, data: prev?.path === path ? prev.data : undefined, error: true}));
      } finally {
        if (live && !controller.signal.aborted) timer = setTimeout(refresh, 3000);
      }
    };
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [path, live]);
  return state?.path === path ? state : undefined;
}

const num = (n?: number | null) => n == null ? "—" : n.toLocaleString("zh-CN", { maximumFractionDigits: 1 });
function rate(hit: number, known: number) {
  return known ? `${num(hit / known * 100)}%（${hit}/${known}）` : "未采集";
}
const sources: Record<string,string> = {live:"实时观测", last:"最后观测", archived:"已归档", mixed:"归档及最后观测"};
export function QualitySummary({value}: {value: Quality}) {
  const q = value.total;
  return <div className="quality-summary">
    <span>平均 / 最大输出 <b>{num(q.average)} / {num(q.maximum)}</b> Token（覆盖 {q.known_length}/{q.replies}）</span>
    <span>截断 <b>{rate(q.truncated, q.known_truncated)}</b></span>
    <span>空答 <b>{rate(q.empty, q.known_empty)}</b></span>
    <small>{value.sources.map(s => sources[s]).join(" · ") || "等待回复记录"} {value.observed_at && new Date(value.observed_at).toLocaleString()}</small>
  </div>;
}
type Config = Schema["DatasetConfigDetail"];
const configFields = [
  ["scope", "数据范围", "scope"],
  ["top_p", "核采样概率", "top_p"],
  ["output_limit", "输出长度上限（Token）", "output"],
  ["concurrency", "样本并发", "concurrency"],
  ["temperature", "采样温度", "temperature"],
  ["attempts", "尝试次数", "attempts"],
  ["tool", "测评工具", "tool"],
  ["revision", "工具版本", "revision"],
] as const;

export function ConfigDetails({path, dataset, scope}: {path:string; dataset?:string | null; scope?:string | null}) {
  const [open, setOpen] = useState(false);
  const result = useReviewData<Config>(open ? path : null);
  const data = result?.data;
  const range = scope === "full" ? "全量" : scope === "lite" ? "Lite" : scope;
  return <ManagementDrawer title="配置详情" open={open} onOpenChange={setOpen}>
    {data ? <div className="frozen-config-detail">
      <section className="frozen-config-card">
        <h3>{dataset || "数据集未记录"}</h3>
        <dl>{configFields.map(([key,label,code]) => {
          const value = key === "scope" ? range : data.fields[key];
          return <div key={key} className={key === "revision" ? "config-revision" : undefined}>
            <dt>{label}<small>{code}</small></dt><dd>{String(value ?? "未记录")}</dd>
          </div>;
        })}</dl>
      </section>
      {data.binding && <section className="frozen-config-card frozen-binding">
        <h3>控制台执行绑定</h3>
        <dl>{[
          ["配置名称", data.binding.config_name],
          ["配置版本", data.binding.version_label, data.binding.version_id],
          ["模型服务", data.binding.service_name, [data.binding.remote_model, data.binding.service_version].filter(Boolean).join(" · ")],
          ["标准输入", data.binding.standard_input, data.binding.standard_revision],
          ["样本清单", data.binding.manifest_name, data.binding.manifest_id],
          ["选中数量", data.binding.sample_count == null ? null : `${data.binding.sample_count} 个样本`],
        ].map(([label, value, identifier]) => <div key={label}>
          <dt>{label}</dt><dd>{value ?? "未记录"}{identifier && <small>{identifier}</small>}</dd>
        </div>)}</dl>
      </section>}
      {!!data.differences.length && <section><strong>与标准配置的差异</strong>{data.differences.map(d =>
        <p key={d.field}><code>{d.field}</code>　{JSON.stringify(d.before)} → {JSON.stringify(d.after)}</p>)}</section>}
      <details><summary>完整工具参数（脱敏）</summary><pre className="snapshot">{JSON.stringify(data.parameters,null,2)}</pre></details>
    </div> : open && <small>{result?.error ? "配置读取失败" : "读取中…"}</small>}
  </ManagementDrawer>;
}

export type Metric = "truncated" | "empty" | "all";
export type ReplyFilter = { metric: Metric; basis: Basis };
export const metricLabels = { all: "全部回复", empty: "空答回复", truncated: "截断回复" };
export function QualityCells({q, select}: {q?: QualityCounts; select:(m:Metric)=>void}) {
  return <>
    <td data-label="实测平均 / 最大"><button className="link" onClick={()=>select("all")}>{num(q?.average)} / {num(q?.maximum)}</button>
      <small>Token · 覆盖 {q?.known_length ?? 0}/{q?.replies ?? 0}</small></td>
    {(["truncated","empty"] as const).map(k => <td key={k} data-label={k === "empty" ? "空答" : "截断"}>
      {q && q[k === "empty" ? "known_empty" : "known_truncated"] ?
        <button className="link" onClick={()=>select(k)}>{rate(q[k],q[k === "empty" ? "known_empty" : "known_truncated"])}</button> : "未采集"}</td>)}
  </>;
}
export function CaseReplies({runId, dataset, repeatIndex, sample, attempt, round, executionId, metric, basis, live}: {
  runId: string; dataset: string; repeatIndex?: number; sample: string; attempt: number; live: boolean; round?: number; executionId?: string;
} & ReplyFilter) {
  const [offset, setOffset] = useState(0);
  const params = new URLSearchParams({
    dataset, sample_id: sample, attempt_no: String(attempt), metric, basis, offset: String(offset),
  });
  if (repeatIndex != null) params.set("repeat_index", String(repeatIndex));
  if (round != null) params.set("round_no", String(round));
  if (executionId) params.set("case_execution_id", executionId);
  const result = useReviewData<{items: Reply[];total: number}>(
    "/evaluation-tasks/" + encodeURIComponent(runId) + "/answer-quality/replies?" + params, live
  );
  const page = result?.data;
  return <section aria-label="回答明细" className="quality-replies">
    <strong>{sample} · 第 {attempt} 次尝试 · {metricLabels[metric]}</strong>
    {result?.error && <p role="alert">回复明细读取失败</p>}
    {!result && <p role="status">正在读取回复…</p>}
    {page?.total === 0 && <p>本次尝试暂无符合条件的回复记录。</p>}
    {page?.items.map(r => <details key={JSON.stringify([r.round,r.attempt,r.number])}>
      <summary>第 {r.round} 轮 · {r.number == null ? "尝试汇总" : `回复 ${r.number}`} · {r.tokens == null ? "输出 Token 未采集" : num(r.tokens) + " Token"}</summary>
      <p>结束原因 {r.reason || "未采集"}　截断 {flag(r.truncated)}　空答 {flag(r.empty)}　尝试累计 {r.attempt_tokens == null ? "未采集" : num(r.attempt_tokens) + " Token"}</p>
      <small>{({tool:"工具调用",error:"请求失败",timeout:"请求超时",answer:"模型回复",attempt:"尝试汇总"} as Record<string,string>)[r.kind]} · {sources[r.source]} · {r.observed_at ? new Date(r.observed_at).toLocaleString() : "时间未记录"}</small>
    </details>)}
    {page && page.total > 0 && <footer>共 {page.total} 条
      {page.total > 25 && <>　<button disabled={!offset} onClick={()=>setOffset(offset-25)}>上一页</button>
        <button disabled={offset+25>=page.total} onClick={()=>setOffset(offset+25)}>下一页</button></>}
    </footer>}
  </section>;
}
function flag(value: boolean | null | undefined) { return value == null ? "未判定" : value ? "是" : "否"; }

type RoundScope = Schema["RoundDatasetConfig"];
export function RoundConfig({base,number,scopes}: {base:string;number:number;scopes: Record<string,string | null>}) {
  const [open,setOpen] = useState(false);
  const data = useReviewData<RoundScope[]>(open ? base+"/rounds/"+number+"/configuration" : null);
  return <details onToggle={e=>setOpen(e.currentTarget.open)}><summary>本轮配置</summary>
    {data?.error && <p>轮次配置读取失败</p>}
    {data?.data?.map((row,i)=><section key={i}><strong>{measurementLabel(row)} · {row.name || "名称未记录"} · {row.version || "版本未记录"}</strong>
      <p>选中 {row.selected.length} 个 · {row.status} · 派发 {row.dispatched?.length ?? "待核对"}</p>
      <details><summary>样本范围</summary><p>选中　{row.selected.join("、")}</p><p>派发　{row.dispatched?.join("、") || (row.dispatched ? "无" : "待核对")}</p></details>
      <ConfigDetails dataset={row.dataset} scope={scopes[row.dataset || ""]} path={base+"/configuration?dataset="+encodeURIComponent(row.dataset || "")+"&repeat_index="+(row.repeat_index ?? 1)}/></section>)}
  </details>;
}


export function FullSnapshot({runId}: {runId:string}) {
  const [open,setOpen] = useState(false);
  const result = useReviewData<{snapshot:unknown}>(open ? "/evaluation-tasks/"+encodeURIComponent(runId) : null);
  return <ManagementDrawer title="查看完整快照与校验值" open={open} onOpenChange={setOpen}>
    {result?.data ? <pre className="snapshot">{JSON.stringify(result.data.snapshot,null,2)}</pre>
      : <p>{result?.error ? "快照读取失败" : "读取中…"}</p>}
  </ManagementDrawer>;
}
