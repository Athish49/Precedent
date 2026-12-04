'use client';

import { useRouter } from 'next/navigation';
import { useContracts } from '@/lib/api/hooks';
import { StatusBadge } from '@/components/primitives/status-badge';
import { Panel, PanelSkeleton, PanelError, EmptyState } from './shared';

export function ActivityPanel() {
  const router = useRouter();
  const { data, isLoading, error } = useContracts();
  const rows = (data?.items ?? []).slice(0, 6);

  return (
    <Panel title="Recent activity">
      {isLoading && <PanelSkeleton />}
      {error && <PanelError />}
      {!isLoading && !error && rows.length === 0 && <EmptyState>No contracts yet.</EmptyState>}
      {rows.length > 0 && (
        <ul className="divide-y divide-border">
          {rows.map((r) => (
            <li key={r.id} className="py-2 first:pt-0 last:pb-0">
              <button
                type="button"
                onClick={() => router.push(`/contracts/${r.id}`)}
                className="flex w-full items-center gap-3 text-left hover:opacity-80"
              >
                <div className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{r.title}</span>
                  {r.counterparty_name && (
                    <span className="block truncate text-xs text-muted-foreground">{r.counterparty_name}</span>
                  )}
                </div>
                <StatusBadge type="contract" value={r.status} className="shrink-0" />
              </button>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}
