'use client';

import { use, useMemo } from 'react';
import { useRouter } from 'next/navigation';
import { useContracts, useRedlineHistory, useRenewals, useRunReview } from '@/lib/api/hooks';
import { QueryBoundary } from '@/components/primitives/query-boundary';
import { DataTable } from '@/components/primitives/data-table';
import { StatusBadge } from '@/components/primitives/status-badge';
import { SeverityIndicator } from '@/components/primitives/severity-indicator';
import { HoverCard } from '@/components/primitives/hover-card';
import { StatTile } from '@/components/analytics/stat-tile';
import { CounterpartyStatTile } from '@/components/counterparties/stat-tile';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { worstClauseSeverity } from '@/components/counterparties/risk';
import type { ColumnDef } from '@/components/primitives/data-table';
import type { ContractRow, RedlineHistoryItem } from '@/lib/api/types';

const FETCH_LIMIT = 100;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// Sub-component: fetches + renders redline history for one contract
function ContractHistorySection({ contractId, counterpartyName }: { contractId: string; counterpartyName: string }) {
  const historyQuery = useRedlineHistory(contractId);

  if (historyQuery.isLoading) return <p className="text-xs text-muted-foreground">Loading history…</p>;
  if (!historyQuery.data?.length) return <p className="text-xs text-muted-foreground">No history.</p>;

  const grouped = new Map<string, RedlineHistoryItem[]>();
  for (const item of historyQuery.data) {
    const existing = grouped.get(item.clause_type) ?? [];
    existing.push(item);
    grouped.set(item.clause_type, existing);
  }

  return (
    <table className="w-full text-xs">
      <thead>
        <tr className="border-b border-border text-left text-muted-foreground">
          <th className="pb-1 pr-3 font-medium">Clause Type</th>
          <th className="pb-1 pr-3 font-medium">Outcomes</th>
          <th className="pb-1 pr-3 font-medium">Last Outcome</th>
          <th className="pb-1 font-medium">Stance</th>
        </tr>
      </thead>
      <tbody>
        {[...grouped.entries()].map(([clauseType, items]) => {
          const accepted = items.filter((i) => i.outcome === 'accepted').length;
          const total = items.length;
          const last = items[items.length - 1];
          const acceptanceRate = total > 0 ? accepted / total : 0;

          return (
            <HoverCard
              key={clauseType}
              trigger={
                <tr className="cursor-pointer border-b border-border/50 hover:bg-muted/30">
                  <td className="py-1.5 pr-3">{clauseType}</td>
                  <td className="py-1.5 pr-3">
                    {accepted}/{total} accepted
                  </td>
                  <td className="py-1.5 pr-3 capitalize">{last.outcome}</td>
                  <td className="py-1.5 capitalize">{last.recommended_stance}</td>
                </tr>
              }
              content={{ variant: 'counterparty', name: counterpartyName, acceptanceRate }}
            />
          );
        })}
      </tbody>
    </table>
  );
}

export default function CounterpartyProfilePage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = use(params);
  const router = useRouter();
  const isRealCounterpartyId = UUID_RE.test(id);

  // When the id is a real counterparty_id, let the backend filter for us.
  // Otherwise (the "unassigned" bucket) fetch the page and filter client-side.
  const contractsQuery = useContracts(
    isRealCounterpartyId ? { counterparty_id: id, limit: FETCH_LIMIT } : { limit: FETCH_LIMIT },
  );
  const renewalsQuery = useRenewals();
  const runReview = useRunReview();

  const contracts = useMemo(() => {
    const items = contractsQuery.data?.items ?? [];
    return isRealCounterpartyId ? items : items.filter((c) => !c.counterparty_id);
  }, [contractsQuery.data, isRealCounterpartyId]);

  const counterpartyName =
    contracts[0]?.counterparty_name ?? (isRealCounterpartyId ? 'Counterparty' : 'Unassigned contracts');

  const totalValue = useMemo(
    () => contracts.reduce((sum, c) => sum + (c.value ?? 0), 0),
    [contracts],
  );
  const worstSeverity = useMemo(
    () => worstClauseSeverity(contracts.map((c) => c.max_clause_severity)),
    [contracts],
  );

  const highestRiskContract = useMemo(() => {
    const reviewed = contracts.filter((c) => typeof c.risk_score === 'number');
    if (reviewed.length === 0) return undefined;
    return reviewed.reduce((max, c) => ((c.risk_score ?? 0) > (max.risk_score ?? 0) ? c : max));
  }, [contracts]);

  const counterpartyContractIds = new Set(contracts.map((c) => c.id));
  const relevantRenewals = (renewalsQuery.data ?? []).filter((r) =>
    counterpartyContractIds.has(r.contract_id),
  );

  const contractColumns: ColumnDef<ContractRow>[] = [
    { key: 'title', header: 'Title', sortable: true, cell: (r) => r.title },
    {
      key: 'contract_type',
      header: 'Type',
      cell: (r) => r.contract_type ?? <span className="text-muted-foreground">—</span>,
    },
    {
      key: 'status',
      header: 'Status',
      cell: (r) => <StatusBadge type="contract" value={r.status} />,
    },
    {
      key: 'effective_date',
      header: 'Effective',
      cell: (r) => r.effective_date ?? <span className="text-muted-foreground">—</span>,
    },
    {
      key: 'value',
      header: 'Value',
      align: 'right',
      cell: (r) =>
        r.value != null ? (
          `$${r.value.toLocaleString()}`
        ) : (
          <span className="text-muted-foreground">—</span>
        ),
    },
    {
      key: 'max_clause_severity',
      header: 'Risk',
      cell: (r) =>
        r.max_clause_severity ? (
          <SeverityIndicator severity={r.max_clause_severity} />
        ) : (
          <span className="text-xs text-muted-foreground">—</span>
        ),
    },
  ];

  const historyContracts = contracts.slice(0, 3);

  return (
    <div className="flex h-full flex-col gap-6 overflow-y-auto p-6">
      {/* Header */}
      <div>
        <button
          type="button"
          onClick={() => router.push('/counterparties')}
          className="mb-1 text-xs text-muted-foreground hover:underline"
        >
          ← Counterparties
        </button>
        <h1 className="text-xl font-semibold">{counterpartyName}</h1>
        <p className="mt-0.5 text-sm text-muted-foreground">
          Relationship overview across {contracts.length} contract{contracts.length !== 1 ? 's' : ''}
        </p>
      </div>

      {/* Key stats */}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <StatTile label="Total contracts" value={contracts.length} />
        <CounterpartyStatTile
          label="Avg risk"
          value={
            worstSeverity ? (
              <SeverityIndicator severity={worstSeverity} />
            ) : (
              <span className="text-base font-normal text-muted-foreground">Not reviewed</span>
            )
          }
        />
        <CounterpartyStatTile
          label="Highest-risk contract"
          value={
            highestRiskContract ? (
              <button
                type="button"
                className="truncate text-left text-base font-semibold hover:underline"
                onClick={() => router.push(`/contracts/${highestRiskContract.id}`)}
              >
                {highestRiskContract.title}
              </button>
            ) : (
              <span className="text-base font-normal text-muted-foreground">Not reviewed</span>
            )
          }
        />
        <CounterpartyStatTile
          label="Total value"
          value={
            totalValue > 0 ? (
              `$${totalValue.toLocaleString()}`
            ) : (
              <span className="text-base font-normal text-muted-foreground">No values recorded</span>
            )
          }
        />
      </div>

      {/* Contracts table */}
      <section>
        <h2 className="mb-2 text-sm font-semibold">Contracts</h2>
        <QueryBoundary
          isLoading={contractsQuery.isLoading}
          error={contractsQuery.error ?? null}
          isEmpty={!contractsQuery.isLoading && contracts.length === 0}
          emptyMessage="No contracts found for this counterparty."
        >
          <DataTable
            columns={contractColumns}
            data={contracts}
            total={contracts.length}
            page={1}
            pageSize={contracts.length || 1}
            onPageChange={() => undefined}
            onRowClick={(row) => router.push(`/contracts/${row.id}`)}
            getRowKey={(row) => row.id}
            quickActions={(row) => (
              <>
                <Button size="sm" variant="ghost" onClick={(e) => { e.stopPropagation(); router.push(`/contracts/${row.id}`); }}>
                  Open
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={runReview.isPending}
                  onClick={(e) => { e.stopPropagation(); runReview.mutate(row.id); }}
                >
                  Run Review
                </Button>
              </>
            )}
          />
        </QueryBoundary>
      </section>

      {/* Negotiation history */}
      {historyContracts.length > 0 && (
        <section>
          <h2 className="mb-2 text-sm font-semibold">Negotiation History</h2>
          <div className="space-y-4">
            {historyContracts.map((c) => (
              <div key={c.id} className="rounded-md border border-border p-3">
                <p className="mb-2 text-xs font-medium text-muted-foreground">{c.title}</p>
                <ContractHistorySection contractId={c.id} counterpartyName={counterpartyName} />
              </div>
            ))}
          </div>
        </section>
      )}

      {/* Upcoming renewals */}
      {relevantRenewals.length > 0 && (
        <section>
          <h2 className="mb-2 text-sm font-semibold">Upcoming Renewals</h2>
          <div className="space-y-2">
            {relevantRenewals.map((r) => (
              <div
                key={r.contract_id}
                className="flex cursor-pointer items-center justify-between rounded-md border border-border px-3 py-2 hover:bg-muted/30"
                onClick={() => router.push(`/contracts/${r.contract_id}`)}
              >
                <span className="text-sm">{r.title}</span>
                <Badge
                  variant={
                    r.days_remaining <= 30
                      ? 'destructive'
                      : r.days_remaining <= 60
                        ? 'secondary'
                        : 'outline'
                  }
                  className="text-xs"
                >
                  {r.days_remaining}d
                </Badge>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
