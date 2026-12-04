// Shared formatting helpers for rendering `Flag`/`Risk` data across the
// Overview and Analysis tabs. The backend's `FlagDTO`
// (backend/app/schemas/analysis.py) includes `rule_key` and `zone`, and
// `RiskScoreDTO` includes `max_zone`, but the frontend `Flag`/`Risk` types
// (lib/api/types.ts, read-only for this task) don't declare them yet — see
// NEEDED CHANGES. These local intersection types let us read the fields the
// API actually sends without touching the shared type file.
import type { Flag, Risk } from '@/lib/api/types';

export type FlagEx = Flag & { rule_key?: string | null; zone?: string | null };
export type RiskEx = Risk & { max_zone?: string | null };

function titleCase(s: string): string {
  return s
    .replace(/_/g, ' ')
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

/** "amendment.written_amendment" → "Written Amendment" (drops the leading
 * clause-type segment, which is already shown separately). Falls back to
 * the whole key when there's no dot. */
export function humanizeRuleKey(ruleKey?: string | null): string | null {
  if (!ruleKey) return null;
  const parts = ruleKey.split('.');
  const specific = parts.length > 1 ? parts.slice(1).join(' ') : parts[0];
  return titleCase(specific);
}

/** "breach_notification" → "Breach Notification" */
export function humanizeClauseType(clauseType?: string | null): string {
  if (!clauseType) return 'General';
  return titleCase(clauseType);
}

/** Best available human-readable explanation for a flag, preferring the
 * LLM's own explanation/reason over a raw key/value dump. */
export function flagBody(flag: FlagEx): string | null {
  const d = flag.detail as Record<string, unknown>;
  if (typeof d.explanation === 'string') return d.explanation;
  if (typeof d.reason === 'string') return d.reason;
  if (typeof d.matched_text === 'string') {
    return `Matched prohibited language: "${d.matched_text}"`;
  }
  return null;
}

/** Clause type for a flag, from `detail.clause_type` (present on every flag
 * in practice) falling back to the rule key's first segment. */
export function flagClauseType(flag: FlagEx): string | null {
  const d = flag.detail as Record<string, unknown>;
  if (typeof d.clause_type === 'string') return d.clause_type;
  if (flag.rule_key) return flag.rule_key.split('.')[0] ?? null;
  return null;
}

export const SEVERITY_ORDER = ['high', 'medium', 'low'] as const;
