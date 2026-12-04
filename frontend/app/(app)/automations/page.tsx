'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { toast } from 'sonner';
import { ChevronDownIcon, ChevronUpIcon, PlugZapIcon } from 'lucide-react';
import { useReviewRuns, useRunReview, useContracts, useConfigureWebhook } from '@/lib/api/hooks';
import { DataTable } from '@/components/primitives/data-table';
import { QueryBoundary } from '@/components/primitives/query-boundary';
import { Button } from '@/components/ui/button';
import type { ColumnDef, SortDirection } from '@/components/primitives/data-table';
import type { ReviewRun } from '@/lib/api/types';
import { GateChip, StatusChip } from '@/components/automations/status-badges';
import { RunStats } from '@/components/automations/run-stats';
import { RunFilterRail, type RunFilterState } from '@/components/automations/run-filter-rail';
import { summarizeGateReason } from '@/components/automations/gate-reason';

function formatDate(iso: string) {
  return new Date(iso).toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export default function AutomationsPage() {
  const router = useRouter();
  const [filterState, setFilterState] = useState<RunFilterState>({});
  const [sortKey, setSortKey] = useState<string | undefined>();
  const [sortDir, setSortDir] = useState<SortDirection>('desc');
  const [page, setPage] = useState(1);
  const [newRunOpen, setNewRunOpen] = useState(false);
  const [selectedContractId, setSelectedContractId] = useState('');
  const [webhookOpen, setWebhookOpen] = useState(false);
  const [webhookUrl, setWebhookUrl] = useState('');

  const runsQuery = useReviewRuns();
  const contractsQuery = useContracts();
  const runReview = useRunReview();
  const configureWebhook = useConfigureWebhook();

  const PAGE_SIZE = 20;

  const allRuns = runsQuery.data ?? [];
  const filtered = allRuns.filter((run) => {
    if (filterState.gate && run.gate_decision !== filterState.gate) return false;
    if (filterState.status && run.status !== filterState.status) return false;
    return true;
  });

  const sorted = [...filtered].sort((a, b) => {
    if (!sortKey) return 0;
    const aVal = String((a as unknown as Record<string, unknown>)[sortKey] ?? '');
    const bVal = String((b as unknown as Record<string, unknown>)[sortKey] ?? '');
    return sortDir === 'asc' ? aVal.localeCompare(bVal) : bVal.localeCompare(aVal);
  });

  const total = sorted.length;
  const pageItems = sorted.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

  const columns: ColumnDef<ReviewRun>[] = [
    {
      key: 'contract_id',
      header: 'Contract',
      sortable: true,
      cell: (run) => (
        <button
          type="button"
          className="text-primary underline-offset-2 hover:underline text-xs"
          onClick={(e) => {
            e.stopPropagation();
            router.push('/contracts/' + run.contract_id);
          }}
        >
          {run.contract_id.slice(0, 8)}…
        </button>
      ),
    },
    {
      key: 'trigger',
      header: 'Trigger',
      cell: (run) => (
        <span className="text-xs capitalize">{run.trigger === 'manual' ? 'Manual' : 'Upload event'}</span>
      ),
    },
    {
      key: 'status',
      header: 'Status',
      sortable: true,
      cell: (run) => <StatusChip status={run.status} />,
    },
    {
      key: 'gate_decision',
      header: 'Gate',
      cell: (run) => <GateChip decision={run.gate_decision} />,
    },
    {
      key: 'escalation_reason',
      header: 'Why',
      cell: (run) => {
        const summary = summarizeGateReason(run.gate_reason);
        if (!summary) return <span className="text-xs text-muted-foreground">—</span>;
        return (
          <span className="text-xs text-muted-foreground" title={summary.detail}>
            {summary.title}
          </span>
        );
      },
    },
    {
      key: 'started_at',
      header: 'Started',
      sortable: true,
      cell: (run) => <span className="text-xs text-muted-foreground">{formatDate(run.started_at)}</span>,
    },
  ];

  function handleSort(key: string, dir: SortDirection) {
    setSortKey(key);
    setSortDir(dir);
    setPage(1);
  }

  function handleNewRun() {
    if (!selectedContractId) return;
    runReview.mutate(selectedContractId, {
      onSuccess: (data) => {
        setNewRunOpen(false);
        setSelectedContractId('');
        toast.success('Review run started', {
          description: data.gate_decision === 'escalated' ? 'Escalated for manual review.' : 'Auto-applied.',
        });
        router.push('/automations/' + data.run.id);
      },
      onError: (err) => {
        toast.error('Failed to start review run', { description: err instanceof Error ? err.message : undefined });
      },
    });
  }

  function handleSaveWebhook() {
    configureWebhook.mutate(
      { url: webhookUrl },
      {
        onSuccess: () => {
          toast.success('Webhook saved', { description: webhookUrl });
        },
        onError: (err) => {
          toast.error('Failed to save webhook', { description: err instanceof Error ? err.message : undefined });
        },
      }
    );
  }

  return (
    <div className="flex h-full">
      <RunFilterRail
        runs={allRuns}
        value={filterState}
        onChange={(s) => { setFilterState(s); setPage(1); }}
        className="w-56 shrink-0 border-r border-border"
      />

      <div className="flex flex-1 flex-col overflow-hidden">
        {/* Top bar */}
        <div className="flex shrink-0 items-center justify-between border-b border-border px-4 py-2">
          <div>
            <h1 className="text-sm font-semibold">Autonomous Review Runs</h1>
            <p className="text-xs text-muted-foreground">
              Precedent analyzes each contract and decides whether to auto-apply redlines or escalate to a human.
            </p>
          </div>
          <Button size="sm" onClick={() => setNewRunOpen((v) => !v)}>
            New Run
          </Button>
        </div>

        {/* Inline new run form */}
        {newRunOpen && (
          <div className="flex shrink-0 items-end gap-2 border-b border-border bg-muted/30 px-4 py-3">
            <div className="flex flex-col gap-1">
              <label className="text-xs text-muted-foreground">Select contract</label>
              <select
                className="rounded border border-border bg-background px-2 py-1.5 text-xs"
                value={selectedContractId}
                onChange={(e) => setSelectedContractId(e.target.value)}
              >
                <option value="">— choose a contract —</option>
                {(contractsQuery.data?.items ?? []).map((c) => (
                  <option key={c.id} value={c.id}>{c.title}</option>
                ))}
              </select>
            </div>
            <Button
              size="sm"
              disabled={!selectedContractId || runReview.isPending}
              onClick={handleNewRun}
            >
              {runReview.isPending ? 'Starting…' : 'Start Review'}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setNewRunOpen(false)}>Cancel</Button>
          </div>
        )}

        {/* Run table */}
        <div className="flex-1 overflow-auto p-4 space-y-4">
          <QueryBoundary
            isLoading={runsQuery.isLoading}
            error={runsQuery.error ?? null}
            isEmpty={!runsQuery.isLoading && !runsQuery.error && allRuns.length === 0}
            emptyMessage="No review runs found."
            onRetry={() => void runsQuery.refetch()}
          >
            <RunStats runs={allRuns} className="mb-4" />

            {filtered.length === 0 ? (
              <div className="flex flex-col items-center gap-1 rounded-lg border border-dashed border-border py-12 text-center">
                <p className="text-sm text-muted-foreground">No review runs match the current filters.</p>
                <button
                  type="button"
                  onClick={() => setFilterState({})}
                  className="text-xs text-primary underline-offset-2 hover:underline"
                >
                  Clear filters
                </button>
              </div>
            ) : (
              <DataTable<ReviewRun>
                columns={columns}
                data={pageItems}
                total={total}
                page={page}
                pageSize={PAGE_SIZE}
                onPageChange={setPage}
                sortKey={sortKey}
                sortDir={sortDir}
                onSort={handleSort}
                onRowClick={(run) => router.push('/automations/' + run.id)}
                getRowKey={(run) => run.id}
              />
            )}
          </QueryBoundary>
        </div>

        {/* Webhook config */}
        <div className="shrink-0 border-t border-border">
          <button
            type="button"
            onClick={() => setWebhookOpen((v) => !v)}
            className="flex w-full items-center justify-between px-4 py-2 text-xs font-semibold text-muted-foreground hover:text-foreground"
          >
            <span className="flex items-center gap-1.5">
              <PlugZapIcon className="size-3.5" />
              Webhook Configuration
            </span>
            {webhookOpen ? <ChevronUpIcon className="size-3.5" /> : <ChevronDownIcon className="size-3.5" />}
          </button>
          {webhookOpen && (
            <div className="flex flex-col gap-2 px-4 pb-3">
              <p className="text-xs text-muted-foreground">
                Precedent will POST a notification to this URL whenever a review run completes — useful for
                piping escalations into Slack, a ticketing system, or your own automation.
              </p>
              <div className="flex items-end gap-2">
                <div className="flex flex-col gap-1 flex-1">
                  <label className="text-xs text-muted-foreground">Webhook URL</label>
                  <input
                    type="url"
                    placeholder="https://…"
                    value={webhookUrl}
                    onChange={(e) => setWebhookUrl(e.target.value)}
                    className="rounded border border-border bg-background px-2 py-1.5 text-xs outline-none focus:ring-1 focus:ring-primary/50"
                  />
                </div>
                <Button
                  size="sm"
                  disabled={!webhookUrl || configureWebhook.isPending}
                  onClick={handleSaveWebhook}
                >
                  {configureWebhook.isPending ? 'Saving…' : 'Save'}
                </Button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
