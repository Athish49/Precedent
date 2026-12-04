'use client';

import { use, useState } from 'react';
import { useRouter } from 'next/navigation';
import { ChevronDownIcon, ChevronUpIcon, ShieldAlertIcon, ClockIcon, UserIcon } from 'lucide-react';
import { useReviewRun } from '@/lib/api/hooks';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { StatusChip, GateChip } from '@/components/automations/status-badges';
import { summarizeGateReason } from '@/components/automations/gate-reason';

function formatDate(iso: string) {
  return new Date(iso).toLocaleDateString(undefined, {
    year: 'numeric', month: 'short', day: 'numeric',
    hour: '2-digit', minute: '2-digit',
  });
}

export default function RunDetailPage({ params }: { params: Promise<{ runId: string }> }) {
  const { runId } = use(params);
  const router = useRouter();
  const { data: run, isLoading, error } = useReviewRun(runId);
  const [rawOpen, setRawOpen] = useState(false);

  if (isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <p className="text-sm text-muted-foreground">Loading run…</p>
      </div>
    );
  }

  if (error || !run) {
    return (
      <div className="flex h-full items-center justify-center">
        <p className="text-sm text-destructive">Failed to load run.</p>
      </div>
    );
  }

  const summary = summarizeGateReason(run.gate_reason);

  return (
    <div className="mx-auto max-w-2xl space-y-6 p-6">
      {/* Header */}
      <div className="space-y-1">
        <div className="flex items-center gap-2 flex-wrap">
          <h1 className="text-base font-semibold">Run {runId.slice(0, 8)}…</h1>
          <StatusChip status={run.status} />
          <Badge variant="outline" className="capitalize">{run.trigger === 'manual' ? 'Manual' : 'Upload event'}</Badge>
        </div>
        <div className="flex items-center gap-4 text-xs text-muted-foreground">
          <span>Contract:
            <button
              type="button"
              onClick={() => router.push('/contracts/' + run.contract_id)}
              className="ml-1 text-primary underline-offset-2 hover:underline"
            >
              {run.contract_id.slice(0, 8)}…
            </button>
          </span>
          <span>Started: {formatDate(run.started_at)}</span>
          {run.completed_at && <span>Completed: {formatDate(run.completed_at)}</span>}
        </div>
      </div>

      {/* Running spinner */}
      {run.status === 'running' && (
        <div className="flex items-center gap-3 rounded-md bg-muted/50 px-4 py-3">
          <div className="size-4 animate-spin rounded-full border-2 border-primary border-t-transparent" />
          <span className="text-sm">Analysis in progress…</span>
        </div>
      )}

      {/* Failed banner */}
      {run.status === 'failed' && (
        <div className="rounded-md bg-destructive/10 border border-destructive/20 px-4 py-3 text-sm text-destructive">
          ✗ Run failed
        </div>
      )}

      {/* Gate decision banner */}
      {run.gate_decision && (
        <div className="flex items-center gap-2">
          <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Gate decision</span>
          <GateChip decision={run.gate_decision} />
        </div>
      )}

      {/* Root-cause panel */}
      {run.gate_decision === 'escalated' && summary && (
        <div className="rounded-lg border border-amber-200 bg-amber-50 p-4 space-y-3 dark:border-amber-500/30 dark:bg-amber-500/10">
          <div className="flex items-start gap-2.5">
            <ShieldAlertIcon className="size-5 shrink-0 text-amber-600 dark:text-amber-400" />
            <div className="space-y-1">
              <p className="text-sm font-semibold text-amber-900 dark:text-amber-300">Why this was escalated</p>
              <p className="text-sm font-medium text-amber-900 dark:text-amber-200">{summary.title}</p>
              <p className="text-sm text-amber-800 dark:text-amber-300/90">{summary.detail}</p>
            </div>
          </div>

          <div className="flex flex-wrap gap-1.5 pl-[30px]">
            {summary.zone && (
              <Badge variant="outline" className="border-amber-300 bg-amber-100/60 text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-300">
                Risk zone: {summary.zone.toUpperCase()}
              </Badge>
            )}
            {summary.redLineKey && (
              <Badge variant="outline" className="border-amber-300 bg-amber-100/60 text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-300">
                Red line: {summary.redLineKey.replace(/-/g, ' ')}
              </Badge>
            )}
            {summary.qualityFailure && (
              <Badge variant="outline" className="border-amber-300 bg-amber-100/60 text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-300">
                Quality check failed
              </Badge>
            )}
          </div>

          <div className="flex flex-wrap gap-4 pl-[30px] text-xs text-amber-800 dark:text-amber-300/90">
            {summary.approverRole && (
              <span className="flex items-center gap-1">
                <UserIcon className="size-3.5" />
                Approver: <span className="font-medium capitalize">{summary.approverRole.replace(/_/g, ' ')}</span>
              </span>
            )}
            {summary.slaHours !== undefined && (
              <span className="flex items-center gap-1">
                <ClockIcon className="size-3.5" />
                SLA: <span className="font-medium">{summary.slaHours}h</span>
              </span>
            )}
          </div>

          {summary.requiredInfo.length > 0 && (
            <div className="pl-[30px] space-y-1.5">
              <p className="text-xs font-semibold uppercase tracking-wider text-amber-800 dark:text-amber-300/90">
                Information needed before approval
              </p>
              <ul className="space-y-1">
                {summary.requiredInfo.map((item, i) => (
                  <li key={i} className="flex gap-2 text-sm text-amber-900 dark:text-amber-200">
                    <span className="text-amber-500">•</span>
                    <span>{item}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      {run.gate_decision === 'auto_applied' && (
        <div className="rounded-md bg-emerald-50 border border-emerald-200 px-4 py-3 text-sm text-emerald-800 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-300">
          All gate checks passed — redlines were applied automatically without human review.
        </div>
      )}

      {/* Raw gate data (debug / transparency) */}
      {run.gate_reason && Object.keys(run.gate_reason).length > 0 && (
        <div className="rounded-lg border border-border">
          <button
            type="button"
            onClick={() => setRawOpen((v) => !v)}
            className="flex w-full items-center justify-between px-4 py-2.5 text-xs font-semibold text-muted-foreground hover:text-foreground"
          >
            Raw gate data
            {rawOpen ? <ChevronUpIcon className="size-3.5" /> : <ChevronDownIcon className="size-3.5" />}
          </button>
          {rawOpen && (
            <pre className="overflow-x-auto border-t border-border px-4 py-3 text-xs text-muted-foreground">
              {JSON.stringify(run.gate_reason, null, 2)}
            </pre>
          )}
        </div>
      )}

      {/* Workspace links */}
      <div className="flex gap-2">
        <Button
          variant="outline"
          size="sm"
          onClick={() => router.push('/contracts/' + run.contract_id + '?tab=analysis')}
        >
          View Flags →
        </Button>
        <Button
          variant="outline"
          size="sm"
          onClick={() => router.push('/contracts/' + run.contract_id + '?tab=redlines')}
        >
          View Redlines →
        </Button>
      </div>
    </div>
  );
}
