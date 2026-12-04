import type { Severity } from '@/lib/api/types';

/**
 * Buckets a 0–1 risk_score (as returned by the API, e.g. 0.37) into the app's
 * Severity scale. NOTE: this numeric scale and the app's authoritative
 * `max_clause_severity` categorical field are computed independently and do
 * NOT line up at these thresholds for this dataset (contracts flagged
 * max_clause_severity="high" commonly carry a numeric score around 0.30-0.40,
 * i.e. well under a naive >=0.70 "high" cutoff). Prefer `worstClauseSeverity`
 * below — which reads the same categorical field Repository/Home/Analytics
 * use — over bucketing from the raw score, so this page's severity badges
 * agree with the rest of the app. Kept for call sites with only a raw score.
 */
export function riskScoreToSeverity(score: number): Severity {
  const pct = score * 100;
  if (pct >= 70) return 'high';
  if (pct >= 40) return 'medium';
  return 'low';
}

/** Filters out null/undefined risk scores, keeping real numbers only. */
export function numericRiskScores(scores: Array<number | null | undefined>): number[] {
  return scores.filter((s): s is number => typeof s === 'number');
}

export function averageRiskScore(scores: Array<number | null | undefined>): number | undefined {
  const nums = numericRiskScores(scores);
  return nums.length > 0 ? nums.reduce((a, b) => a + b, 0) / nums.length : undefined;
}

const SEVERITY_RANK: Record<Severity, number> = { high: 3, medium: 2, low: 1 };

/**
 * Worst (highest) `max_clause_severity` among a set of contracts — the same
 * categorical field Repository/Home/Analytics use for severity. Use this
 * instead of `riskScoreToSeverity` wherever possible.
 */
export function worstClauseSeverity(
  severities: Array<Severity | null | undefined>
): Severity | undefined {
  let worst: Severity | undefined;
  for (const s of severities) {
    if (!s) continue;
    if (!worst || SEVERITY_RANK[s] > SEVERITY_RANK[worst]) worst = s;
  }
  return worst;
}
