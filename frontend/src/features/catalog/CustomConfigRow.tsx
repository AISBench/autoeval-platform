import type { ConfigLaunch, Profile } from "../evaluation/types";
import "./CustomConfigList.css";

export function CustomConfigRow({ profile, version, onSelect, onEdit, onLaunch }: {
  onLaunch: (config: ConfigLaunch) => void;
  profile: Profile;
  version: string;
  onSelect: (version: string) => void;
  onEdit: () => void;
}) {
  const meta = profile.versionMeta?.[version];
  const binding = meta?.binding;
  const datasets = Object.entries(profile.data?.[version] || {});
  const launch = meta?.id && binding?.modelId && datasets.length && datasets.every(([name]) =>
    binding.standards[name] && binding.profiles[name]) ? {
      versionId: meta.id, name: profile.name, versionLabel: version, modelId: binding.modelId,
      scopes: Object.fromEntries(datasets.map(([name, params]) => [name, params.scope])),
      datasets: datasets.map(([name]) => name),
    } : null;
  return <tr>
    <td className="custom-config-name">
      <strong>{profile.name}</strong>
      <details key={version}>
        <summary>版本信息</summary>
        <dl>
          <dt>配置来源</dt><dd>{profile.source}</dd>
          <dt>创建人</dt><dd>{meta?.createdBy || "—"}</dd>
          <dt>创建时间</dt><dd>{meta?.createdAt ? new Date(meta.createdAt).toLocaleString("zh-CN") : "—"}</dd>
          <dt>更新时间</dt><dd>{meta?.updatedAt ? new Date(meta.updatedAt).toLocaleString("zh-CN") : "—"}</dd>
        </dl>
      </details>
    </td>
    <td data-label="当前版本">
      <select aria-label={`${profile.name}版本`} value={version} title={version} onChange={e => onSelect(e.target.value)}>
        {profile.versions.map(label => <option key={label}>{label}</option>)}
      </select>
    </td>
    <td data-label="绑定模型">
      {binding?.modelId ? (binding.modelKey || binding.modelId) : <span className="muted">未绑定模型</span>}
    </td>
    <td data-label="数据集">
      {datasets.length ? <ul className="custom-config-datasets">
        {datasets.map(([name, params]) => <li key={name}>
          <strong>{name}</strong>
          {params.scope && <span>{params.scope}</span>}
          {!binding?.profiles[name] && <span>未绑定清单</span>}
        </li>)}
      </ul> : <span className="muted">无数据集</span>}
    </td>
    <td className="custom-config-action"><div>
      <button type="button" className="link" disabled={!launch}
        title={launch ? `在控制台使用 ${version}` : "请先补全执行绑定并保存为新版本"}
        onClick={() => launch && onLaunch(launch)}>发起测评</button>
      <button type="button" className="link" onClick={onEdit}>{launch ? "维护配置" : "补全执行绑定"}</button>
    </div></td>
  </tr>;
}
