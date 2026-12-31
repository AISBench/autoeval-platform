import { FileJson, RefreshCw, Upload } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { apiGet, apiPut, apiUploadBinary } from "../../shared/api";
import type { components } from "../../shared/types/api";
import "./tokenizers.css";

type Catalog = components["schemas"]["TokenizerCatalog"];
type Props = { modelId: string; name: string; modelVersionId?: string };

export function TokenizerManager({ modelId, name, modelVersionId }: Props) {
  const [catalog, setCatalog] = useState<Catalog>();
  const [target, setTarget] = useState(modelVersionId ?? "");
  const [version, setVersion] = useState("");
  const [file, setFile] = useState<File>();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const picker = useRef<HTMLInputElement>(null);
  const path = `/models/${modelId}`;
  const binding = catalog?.bindings.find(item => item.model_version_id === target);
  const active = catalog?.versions.find(item => item.id === binding?.tokenizer_id);

  useEffect(() => {
    const abort = new AbortController();
    setCatalog(undefined);
    setMessage("");
    setError("");
    apiGet<Catalog>(path + "/tokenizers", abort.signal).then(data => {
      if (abort.signal.aborted) return;
      setCatalog(data);
      setTarget(current => data.bindings.some(v => v.model_version_id === current)
        ? current : modelVersionId ?? data.bindings[0]?.model_version_id ?? "");
    }).catch(reason => { if (!abort.signal.aborted) setError(reason.message); });
    return () => abort.abort();
  }, [path, refresh, modelVersionId]);

  async function change(action: () => Promise<Catalog>, notice: string) {
    setBusy(true);
    setMessage("");
    setError("");
    try {
      setCatalog(await action());
      setMessage(notice);
      return true;
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function upload() {
    if (!file || !version.trim()) return;
    if (!file.size || file.size > 20 * 1024 * 1024) {
      setError("请上传非空、大小不超过 20 MiB 的 tokenizer.json");
      return;
    }
    const saved = await change(() => apiUploadBinary<Catalog>(
      path + "/tokenizers?version=" + encodeURIComponent(version.trim()), file
    ), "已上传 " + version.trim() + "。请在版本列表中选择绑定。");
    if (saved) {
      setFile(undefined);
      setVersion("");
      if (picker.current) picker.current.value = "";
    }
  }

  function bind(id: string | null) {
    if (!binding) return;
    const payload: components["schemas"]["BindTokenizer"] = {
      tokenizer_id: id, expected_revision: binding.revision,
    };
    void change(() => apiPut<Catalog>(path + "/versions/" + target + "/tokenizer", payload),
      id ? "已更新绑定，新任务将自动匹配。" : "已解除绑定，已提交任务不受影响。");
  }

  return <section className="tokenizer-manager stack" aria-label="分词器版本管理">
    <div className="spread"><h3>{name}</h3><button type="button" className="link" disabled={busy}
      onClick={() => setRefresh(v => v + 1)}><RefreshCw size={15} /> 刷新</button></div>
    {error && <p className="notice" role="alert">{error}</p>}
    {message && <p className="notice" role="status">{message}</p>}
    {!catalog && !error && <p role="status">正在加载分词器…</p>}
    {catalog && <>
      <div className="tok-current stack">
        <div className="spread">
          <label>模型版本
            <select value={target} aria-label="分词器对应模型版本" disabled={busy || !!modelVersionId}
              onChange={e => { setTarget(e.target.value); setMessage(""); setError(""); }}>
              {catalog.bindings.map(v => <option key={v.model_version_id} value={v.model_version_id}>{v.model_version}</option>)}
            </select>
          </label>
          <div><small>当前分词器</small><strong>{active?.version ?? "未绑定"}</strong></div>
          {active && <button type="button" disabled={busy} onClick={() => bind(null)}>解除绑定</button>}
        </div>
        <p>同一模型版本的服务共用绑定。新精度任务自动锁定版本，续跑和重试沿用原版本。</p>
      </div>
      <div className="tok-upload stack">
        <h3>上传新版本</h3>
        <label>分词器版本号<input value={version} disabled={busy} maxLength={80}
          placeholder="例如 v1.0 或 2026-10-17" onChange={e => setVersion(e.target.value)} /></label>
        <label>分词器文件<input ref={picker} type="file" accept=".json,application/json" disabled={busy}
          onChange={e => setFile(e.target.files?.[0])} /></label>
        <div className="spread">
          <span className="muted">仅需 tokenizer.json，最大 20 MiB。请关闭截断和填充。</span>
          <button type="button" className="primary" disabled={busy || !file || !version.trim()} onClick={() => void upload()}>
            <Upload size={16} /> 上传版本
          </button>
        </div>
      </div>
      <div className="stack"><h3>可用版本 · {catalog.versions.length}</h3>
        {!catalog.versions.length && <p className="muted">尚未上传分词器。原生 Token 用量仍可采集。</p>}
        {catalog.versions.map(item => <article key={item.id} className="tok-version">
          <div className="spread">
            <strong><FileJson size={17} /> {item.version}</strong>
            {active?.id === item.id ? <span className="badge">已绑定</span> :
              <button type="button" disabled={busy || !binding} aria-label={"绑定 " + item.version}
                onClick={() => bind(item.id)}>{active ? "切换到此版本" : "绑定"}</button>}
          </div>
          <small>{new Date(item.created_at).toLocaleString()} · {item.size.toLocaleString()} 字节</small>
          <code>SHA-256 {item.sha256}</code>
        </article>)}
      </div>
    </>}
  </section>;
}
