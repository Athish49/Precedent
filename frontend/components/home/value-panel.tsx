'use client';

import { useContractValue } from '@/lib/api/hooks';
import { Panel, PanelSkeleton, PanelError, EmptyState } from './shared';

export function ValuePanel() {
  const { data, isLoading, error } = useContractValue();

  const rows = data ?? [];
  const withValue = rows.filter((r) => r.total_value_amount != null);
  const pending = rows.length - withValue.length;

  // Values can be in different currencies — summing them would be
  // misleading, so each priced contract is listed individually instead of
  // rolled into a single total.
  return (
    <Panel title="Contract value">
      {isLoading && <PanelSkeleton />}
      {error && <PanelError />}
      {!isLoading && !error && rows.length === 0 && <EmptyState>No contracts yet.</EmptyState>}
      {!isLoading && !error && rows.length > 0 && withValue.length === 0 && (
        <EmptyState>
          Value extraction pending for all {rows.length} contracts — none have a total contract value on file yet.
        </EmptyState>
      )}
      {withValue.length > 0 && (
        <div className="space-y-3">
          <ul className="divide-y divide-border">
            {withValue.slice(0, 5).map((r) => (
              <li key={r.contract_id} className="flex items-center justify-between gap-2 py-2 text-xs first:pt-0">
                <span className="min-w-0 flex-1 truncate text-muted-foreground">{r.title}</span>
                <span className="shrink-0 font-medium">
                  {r.currency ?? '$'}
                  {Number(r.total_value_amount).toLocaleString()}
                </span>
              </li>
            ))}
          </ul>
          {pending > 0 && (
            <p className="text-xs text-muted-foreground">
              Value extraction still pending for {pending} other contract{pending === 1 ? '' : 's'}.
            </p>
          )}
        </div>
      )}
    </Panel>
  );
}
