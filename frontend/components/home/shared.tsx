import { useMemo } from 'react';
import { useContracts } from '@/lib/api/hooks';
import { cn } from '@/lib/utils';

/**
 * Review runs and alerts only carry a `contract_id`, not a title — the
 * action queue needs real contract names instead of raw hashes. React Query
 * dedupes this against any other `useContracts({ limit: 200 })` call, so
 * calling it from multiple panels costs one request, not several.
 */
export function useContractTitleMap() {
  // The backend caps `limit` at 100 (a request above that is rejected
  // outright, which would otherwise silently empty this map for every
  // contract) — fine for a lookup table since the portfolios this page
  // targets are in the low hundreds; contracts outside the first 100 fall
  // back to a short id in the UI.
  const { data } = useContracts({ limit: 100 });
  return useMemo(() => {
    const map = new Map<string, { title: string; counterparty_name?: string | null }>();
    for (const c of data?.items ?? []) {
      map.set(c.id, { title: c.title, counterparty_name: c.counterparty_name });
    }
    return map;
  }, [data]);
}

/**
 * Shared chrome for every home-dashboard panel: border, radius, padding,
 * and a soft shadow so panels read as distinct surfaces rather than a flat
 * list of text blocks.
 */
export function Panel({
  title,
  action,
  children,
  className,
}: {
  title: string;
  action?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn('rounded-xl border border-border bg-card p-5 shadow-sm', className)}>
      <div className="mb-4 flex items-center justify-between gap-2">
        <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{title}</p>
        {action}
      </div>
      {children}
    </div>
  );
}

export function PanelSkeleton({ rows = 3 }: { rows?: number }) {
  const widths = [85, 60, 72, 45, 90].slice(0, rows);
  return (
    <div className="space-y-2.5">
      {widths.map((w, i) => (
        <div key={i} className="h-3.5 animate-pulse rounded bg-muted" style={{ width: `${w}%` }} />
      ))}
    </div>
  );
}

export function PanelError() {
  return <p className="text-xs text-destructive">Unable to load this data right now.</p>;
}

export function EmptyState({ children }: { children: React.ReactNode }) {
  return <p className="text-xs text-muted-foreground">{children}</p>;
}

/** "3d ago" / "in 3d" / "today" framing for a signed day-count. */
export function formatDaysRemaining(days: number): string {
  if (days === 0) return 'today';
  if (days < 0) return `${Math.abs(days)}d ago`;
  return `in ${days}d`;
}

export function daysUrgencyClass(days: number): string {
  if (days < 0) return 'text-destructive font-semibold';
  if (days <= 30) return 'text-amber-700 dark:text-amber-400 font-medium';
  return 'text-muted-foreground';
}
