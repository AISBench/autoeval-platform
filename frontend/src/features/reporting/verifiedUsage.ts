import type { components } from "../../shared/types/api";

export const splits = ["think", "content", "other"] as const;
export type Split = typeof splits[number];
export type TokenCounts = Partial<Record<"input" | "output" | "total" | "reasoning" | Split, number | null>>;
export type Round = TokenCounts & {
  content_estimated?: number; think_verified?: number; other_estimated?: number;
  split_reason?: string; finish_reason?: string; inference_seconds?: number;
};
type Totals = Record<Split,number>;
type Metric = components["schemas"]["ProcessMetric"];
type Attempt = { usage: TokenCounts; rounds: Round[]; source: string; sources?: Record<string,string> };
export type Coverage = {
  observed: number; expected: number; unit: "轮" | "次尝试";
  reason: string; unknownAttempts?: number; totals?: Totals; estimated?: Set<Split>;
};

export const reasons: Record<string,string> = {
  redacted: "脱敏影响分词", token_mismatch: "分词结果与原生计数不一致",
  missing_channel: "缺少可核验的回复边界", model_mismatch: "模型与分词器不匹配",
  no_tokenizer: "未绑定分词器", tokenizer_error: "分词器不可用",
  conflicting_round: "同一轮次存在冲突记录", inconsistent_total: "总量与输入输出之和不一致",
  no_attempts: "无尝试记录", missing_native_count: "缺少原生计数",
  missing_split: "缺少完整分项证据", mismatch: "分项与输出不一致",
  reasoning_at_limit: "截断时输出全为推理，分项未核验",
};

export function splitReason(code?: string) {
  return reasons[code ?? ""] ?? reasons.missing_split;
}

function count(value: number | null | undefined): value is number {
  return value != null && Number.isSafeInteger(value) && value >= 0;
}

export function roundTruncated(r: Round) {
  return ["length", "max_tokens", "max_output_tokens"].includes(r.finish_reason ?? "");
}

// Reasoning is an independent provider counter. Never substitute it for verified thinking.
export function roundSplit(r: Round) {
  const think = r.think_verified ?? r.think;
  const content = r.content_estimated ?? r.content;
  const other = r.other_estimated ?? r.other;
  const available = count(think) && count(content) && count(other);
  let reason = r.split_reason;
  if (!reason && (!available || !count(r.output))) reason = "missing_split";
  if (!reason && available && count(r.output) && think + content + other !== r.output) reason = "mismatch";
  // A length stop with only native reasoning does not prove the reply boundaries.
  if ((reason === "missing_split" || reason === "missing_channel") &&
      roundTruncated(r) && count(r.output) && r.output > 0 && r.reasoning === r.output) {
    reason = "reasoning_at_limit";
  }
  return { think, content, other, reason, complete: !reason };
}

export function caseCoverage(usage: TokenCounts & { attempts: Attempt[]; detail_unavailable?: boolean },
  archived?: components["schemas"]["RoundCoverage"] | null): Coverage {
  const attempts = usage.attempts;
  const byRound = attempts.some(a => a.rounds.length > 0);
  const unknownAttempts = byRound ? attempts.filter(a => !a.rounds.length).length : 0;
  const unit = byRound ? "轮" : "次尝试";
  const totals = { think: 0, content: 0, other: 0 };
  const estimated = new Set<Split>();
  const missing = new Map<string,number>();
  let observed = 0, expected = 0;
  for (const attempt of attempts) {
    // A scope already contains the selected or cumulative trials. Count each observation once.
    const entries: Round[] = byRound ? attempt.rounds : [attempt.usage];
    for (const entry of entries) {
      expected++;
      const parts = roundSplit(entry);
      if (parts.reason) {
        const reason = splitReason(parts.reason);
        missing.set(reason, (missing.get(reason) ?? 0) + 1);
        continue;
      }
      observed++;
      for (const key of splits) {
        totals[key] += parts[key]!;
        if (byRound ? (key === "content" && entry.content_estimated != null) ||
          (key === "other" && entry.other_estimated != null)
          : (attempt.sources?.[key] ?? attempt.source) === "estimated") estimated.add(key);
      }
    }
  }
  if (!expected) return { observed, expected, unit,
    reason: usage.detail_unavailable ? "明细超过归档限制" : "无尝试记录" };
  const complete = splits.every(k => count(usage[k]));
  if (complete && !byRound && observed === expected) {
    return { observed: attempts.length, expected: attempts.length, unit: "次尝试", reason: "" };
  }
  if (byRound && archived && (archived.observed !== observed || archived.expected !== expected)) {
    return { observed: archived.observed, expected: archived.expected, unit, reason: "轮次覆盖与归档不一致" };
  }
  const notes = [...missing].map(([reason,n]) => reason + " " + n + " " + unit);
  if (unknownAttempts) notes.push(`另有 ${unknownAttempts} 次尝试缺少轮次记录`);
  const partial = !complete && observed > 0 && (observed < expected || unknownAttempts > 0) &&
    splits.every(k => count(totals[k]));
  return { observed, expected, unit, unknownAttempts, reason: notes.join("，") || (complete ? "" : "整例分项未核验"),
    totals: partial ? totals : undefined, estimated };
}

// Read exact report-wide numerators. Never extrapolate from a page or a rounded mean.
export function scopeCoverage(metrics: Record<string,Metric>): Coverage | undefined {
  const think = metrics.mean_think_tokens_per_iteration_verified;
  const content = metrics.mean_content_tokens_per_iteration_estimated;
  const other = metrics.mean_other_tokens_per_iteration_estimated;
  if (!think || !content || !other || !think.observed || think.observed >= think.expected ||
      [content,other].some(m => m.observed !== think.observed || m.expected !== think.expected) ||
      !count(think.numerator) || !count(content.numerator) || !count(other.numerator)) return;
  return { observed: think.observed, expected: think.expected, unit: "轮", reason: "",
    totals: { think: think.numerator, content: content.numerator, other: other.numerator },
    estimated: new Set(["content", "other"]) };
}
