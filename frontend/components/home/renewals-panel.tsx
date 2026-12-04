'use client';

import { useRouter } from 'next/navigation';
import { useRenewals } from '@/lib/api/hooks';
import { formatRiskScore, cn } from '@/lib/utils';
import { Panel, PanelSkeleton, PanelError, EmptyState, formatDaysRemaining, daysUrgencyClass } from './shared';

export function RenewalsPanel() {
  const router = useRouter();
  const { data, isLoading, error } = useRenewals();

  // Most contracts in this portfolio have no renewal/expiry date on file.
  // `useRenewals` fills a missing `days_remaining` from `new Date(expiry_date)`,
  // and `new Date(null)` resolves to the Unix epoch rather than "invalid" —
  // so rows with neither field set would otherwise compute as ~20,000 days
  // overdue. Require a real `expiry_date` to treat a row as a genuine renewal.
  const rows = (data ?? [])
    .filter((r) => !!r.expiry_date && typeof r.days_remaining === 'number' && !Number.isNaN(r.days_remaining))
    .sort((a, b) => a.days_remaining - b.days_remaining)
    .slice(0, 6);

  return (
    <Panel title="Upcoming renewals">
      {isLoading && <PanelSkeleton />}
      {error && <PanelError />}
      {!isLoading && !error && rows.length === 0 && (
        <EmptyState>No contracts have a renewal or expiry date on file.</EmptyState>
      )}
      {rows.length > 0 && (
        <ul className="divide-y divide-border">
          {rows.map((r) => (
            <li key={r.contract_id} className="py-2 first:pt-0 last:pb-0">
              <button
                type="button"
                onClick={() => router.push(`/contracts/${r.contract_id}`)}
                className="flex w-full items-center gap-3 text-left hover:opacity-80"
              >
                <div className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{r.title}</span>
                  <span className="block truncate text-xs text-muted-foreground">
                    {r.max_clause_severity ? `${r.max_clause_severity} severity` : 'Not yet analyzed'}
                    {formatRiskScore(r.risk_score) ? ` · risk ${formatRiskScore(r.risk_score)}` : ''}
                  </span>
                </div>
                <span className={cn('shrink-0 text-xs', daysUrgencyClass(r.days_remaining))}>
                  {formatDaysRemaining(r.days_remaining)}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}
