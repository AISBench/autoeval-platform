import { useEffect, useState } from "react";
import { apiGetOptions } from "../../shared/api";
import type { Config, Param, Profile } from "../evaluation/types";

export function useProfiles(mine = false) {
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [status, setStatus] = useState<"loading" | "ready" | "error">("loading");
  useEffect(() => {
    const controller = new AbortController();
    setStatus("loading");
    apiGetOptions<Config[]>(mine ? "/test-configs?mine=true" : "/test-configs", controller.signal)
      .then(({ data: rows }) => {
        if (controller.signal.aborted) return;
        const grouped = new Map<string, Profile>();
        for (const item of rows) {
          const official = item.kind === "standard";
          const meta = {
            id: item.id,
            binding: {manifests: item.manifests, modelId: item.model_asset_id || "", modelKey: item.model_key || "", standards: item.standard_inputs || {}, profiles: item.profile_bindings || {}},
            createdBy: item.created_by_name,
            createdAt: item.created_at,
            updatedAt: item.updated_at,
          };
          const existing = grouped.get(item.config_key);
          if (existing) {
            existing.versions.push(item.version_label);
            existing.data![item.version_label] = item.items as Record<string, Param>;
            existing.provenance![item.version_label] = { url: item.source_url, revision: item.source_revision, sha256: item.source_sha256 };
            existing.versionMeta![item.version_label] = meta;
          } else grouped.set(item.config_key, {
            id: item.config_key,
            name: item.display_name,
            source: official ? "标准仓库" : "后端持久化",
            official,
            persistedVersion: item.latest_version,
            versions: [item.version_label],
            items: Object.keys(item.items),
            versionMeta: { [item.version_label]: meta },
            data: { [item.version_label]: item.items as Record<string, Param> },
            provenance: { [item.version_label]: { url: item.source_url, revision: item.source_revision, sha256: item.source_sha256 } },
          });
        }
        setProfiles([...grouped.values()]);
        setStatus("ready");
      }).catch(() => {
        if (controller.signal.aborted) return;
        setProfiles([]);
        setStatus("error");
      });
    return () => controller.abort();
  }, [mine]);
  return [profiles, setProfiles, status] as const;
}
