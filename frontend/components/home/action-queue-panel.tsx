'use client';

import { useRouter } from 'next/navigation';
import { toast } from 'sonner';
import { useAlerts, useAckAlert, useReviewRuns } from '@/lib/api/hooks';
import { StatusBadge } from '@/components/primitives/status-badge';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Panel, PanelSkeleton, PanelError, EmptyState, useContractTitleMap } from './shared';
import type { AlertType } from '@/lib/api/types';

type QueueItem =
  | { kind: 'alert'; id: string; alertType: AlertType; contractId: string; firedAt: string }
  | { kind: 'escalated'; id: string; contractId: string; approverRole?: string; startedAt: string };

const MAX_SHOWN = 6;

export function ActionQueuePanel() {
  const router = useRouter();
  // Compliance passes are informational, not actionable — excluded from the queue.
  const alertsQuery = useAlerts({ acknowledged: false });
  const runsQuery = useReviewRuns();
  const ackAlert = useAckAlert();
  const titleMap = useContractTitleMap();

  const isLoading = alertsQuery.isLoading || runsQuery.isLoading;
  const hasError = alertsQuery.error || runsQuery.error;

  const alertItems: QueueItem[] = (alertsQuery.data ?? [])
    .filter((a) => a.alert_type !== 'compliance_pass')
    .map((a) => ({ kind: 'alert', id: a.id, alertType: a.alert_type, contractId: a.contract_id, firedAt: a.fired_at }));

  const escalatedItems: QueueItem[] = (runsQuery.data ?? [])
    .filter((r) => r.gate_decision === 'escalated')
    .map((r) => ({
      kind: 'escalated',
      id: r.id,
      contractId: r.contract_id,
      approverRole: typeof r.gate_reason?.approver_role === 'string' ? (r.gate_reason.approver_role as string) : undefined,
      startedAt: r.started_at,
    }));

  // Alerts (deadlines, overdue renewals, compliance failures) surface above
  // escalations — they represent direct obligations, not just a pending
  // approval step.
  const allItems = [...alertItems, ...escalatedItems];
  const shown = allItems.slice(0, MAX_SHOWN);
  const remaining = allItems.length - shown.length;

  const contractLabel = (contractId: string) => {
    const c = titleMap.get(contractId);
    return c?.title ?? `Contract ${contractId.slice(0, 8)}`;
  };

  return (
    <Panel title="Needs your attention" className="lg:col-span-2">
      {isLoading && <PanelSkeleton rows={4} />}
      {hasError && <PanelError />}
      {!isLoading && !hasError && allItems.length === 0 && (
        <EmptyState>Nothing pending — all alerts acknowledged and no runs are awaiting approval.</EmptyState>
      )}
      {!isLoading && !hasError && allItems.length > 0 && (
        <ul className="divide-y divide-border">
          {shown.map((item) => (
            <li key={`${item.kind}-${item.id}`} className="flex items-center gap-3 py-2.5 first:pt-0 last:pb-0">
              {item.kind === 'alert' ? (
                <StatusBadge type="alert" value={item.alertType} className="shrink-0" />
              ) : (
                <Badge variant="outline" className="shrink-0">
                  Escalated
                </Badge>
              )}
              <button
                type="button"
                onClick={() =>
                  router.push(
                    item.kind === 'alert'
                      ? `/contracts/${item.contractId}`
                      : `/automations/${item.id}`,
                  )
                }
                className="min-w-0 flex-1 text-left hover:underline"
              >
                <span className="block truncate text-sm font-medium">{contractLabel(item.contractId)}</span>
                <span className="block truncate text-xs text-muted-foreground">
                  {item.kind === 'alert'
                    ? `Fired ${new Date(item.firedAt).toLocaleDateString()}`
                    : item.approverRole
                      ? `Awaiting ${item.approverRole.replace(/_/g, ' ')} approval`
                      : 'Awaiting approval'}
                </span>
              </button>
              {item.kind === 'alert' && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 shrink-0 px-2 text-xs"
                  disabled={ackAlert.isPending}
                  onClick={() => {
                    ackAlert.mutate(item.id, {
                      onSuccess: () => toast.success('Alert acknowledged'),
                      onError: () => toast.error('Could not acknowledge alert'),
                    });
                  }}
                >
                  Ack
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
      {remaining > 0 && (
        <button
          type="button"
          onClick={() => router.push('/automations')}
          className="mt-3 text-xs font-medium text-primary hover:underline"
        >
          +{remaining} more awaiting approval →
        </button>
      )}
    </Panel>
  );
}
