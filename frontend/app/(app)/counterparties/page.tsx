'use client';

import { useMemo, useState } from 'react';
import { useRouter } from 'next/navigation';
import { useContracts } from '@/lib/api/hooks';
import { QueryBoundary } from '@/components/primitives/query-boundary';
import { DataTable } from '@/components/primitives/data-table';
import { SeverityIndicator } from '@/components/primitives/severity-indicator';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { averageRiskScore, worstClauseSeverity } from '@/components/counterparties/risk';
import type { ColumnDef, SortDirection } from '@/components/primitives/data-table';
import type { Severity } from '@/lib/api/types';

// Backend max page size for /repository/contracts. We don't have full-dataset
// aggregation on the frontend (and there's no dedicated counterparties
// aggregate endpoint yet), so this is the best coverage available client-side.
const FETCH_LIMIT = 100;

type CounterpartyEntry = {
  id: string;
  name: string;
  contractCount: number;
  avgRisk?: number;
  severity?: Severity;
  isUnassigned: boolean;
};

const PAGE_SIZE = 20;

export default function CounterpartiesPage() {
  const router = useRouter();
  const contractsQuery = useContracts({ limit: FETCH_LIMIT });
  const [page, setPage] = useState(1);
  const [sortKey, setSortKey] = useState<string>('contractCount');
  const [sortDir, setSortDir] = useState<SortDirection>('desc');

  const items = contractsQuery.data?.items ?? [];
  const totalContracts = contractsQuery.data?.total ?? items.length;

  const entries = useMemo<CounterpartyEntry[]>(() => {
    // Group by the real counterparty_id (a stable UUID) rather than the
    // display name, which can be missing or shared. Contracts without a
    // counterparty_id are bucketed separately as "Unassigned".
    const map = new Map<string, { name: string; rows: typeof items }>();
    for (const row of items) {
      const key = row.counterparty_id ?? 'unassigned';
      const name = row.counterparty_id
        ? row.counterparty_name ?? 'Unnamed counterparty'
        : 'Unassigned';
      const existing = map.get(key);
      if (existing) existing.rows.push(row);
      else map.set(key, { name, rows: [row] });
    }
    const result: CounterpartyEntry[] = [];
    for (const [id, { name, rows }] of map) {
      const avgRisk = averageRiskScore(rows.map((r) => r.risk_score));
      const severity = worstClauseSeverity(rows.map((r) => r.max_clause_severity));
      result.push({
        id,
        name,
        contractCount: rows.length,
        avgRisk,
        severity,
        isUnassigned: id === 'unassigned',
      });
    }

    result.sort((a, b) => {
      let cmp = 0;
      if (sortKey === 'name') cmp = a.name.localeCompare(b.name);
      else if (sortKey === 'contractCount') cmp = a.contractCount - b.contractCount;
      else if (sortKey === 'avgRisk') cmp = (a.avgRisk ?? -1) - (b.avgRisk ?? -1);
      return sortDir === 'asc' ? cmp : -cmp;
    });
    return result;
  }, [items, sortKey, sortDir]);

  const paginated = entries.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

  const columns: ColumnDef<CounterpartyEntry>[] = [
    {
      key: 'name',
      header: 'Counterparty',
      sortable: true,
      cell: (r) => (
        <span className={r.isUnassigned ? 'text-muted-foreground' : 'font-medium'}>
          {r.name}
        </span>
      ),
    },
    {
      key: 'contractCount',
      header: 'Contracts',
      sortable: true,
      cell: (r) => (
        <Badge variant="secondary" className="tabular-nums">
          {r.contractCount} contract{r.contractCount !== 1 ? 's' : ''}
        </Badge>
      ),
    },
    {
      key: 'avgRisk',
      header: 'Avg Risk',
      sortable: true,
      cell: (r) =>
        r.severity ? (
          <SeverityIndicator severity={r.severity} />
        ) : (
          <span className="text-xs text-muted-foreground">Not reviewed</span>
        ),
    },
  ];

  return (
    <div className="flex h-full flex-col p-6">
      <div className="mb-4 flex items-end justify-between">
        <div>
          <h1 className="text-lg font-semibold">Counterparties</h1>
          <p className="text-sm text-muted-foreground">
            {entries.length} counterpart{entries.length !== 1 ? 'ies' : 'y'} across{' '}
            {items.length} contracts
            {totalContracts > items.length && (
              <> (based on the first {items.length} of {totalContracts} contracts)</>
            )}
          </p>
        </div>
      </div>
      <QueryBoundary
        isLoading={contractsQuery.isLoading}
        error={contractsQuery.error ?? null}
        isEmpty={!contractsQuery.isLoading && entries.length === 0}
        emptyMessage="No counterparties found."
      >
        <DataTable
          columns={columns}
          data={paginated}
          total={entries.length}
          page={page}
          pageSize={PAGE_SIZE}
          onPageChange={setPage}
          sortKey={sortKey}
          sortDir={sortDir}
          onSort={(key, dir) => {
            setSortKey(key);
            setSortDir(dir);
            setPage(1);
          }}
          onRowClick={(entry) => !entry.isUnassigned && router.push(`/counterparties/${entry.id}`)}
          getRowKey={(entry) => entry.id}
          quickActions={(entry) =>
            !entry.isUnassigned && (
              <Button
                size="sm"
                variant="ghost"
                onClick={(e) => {
                  e.stopPropagation();
                  router.push(`/counterparties/${entry.id}`);
                }}
              >
                View Profile
              </Button>
            )
          }
        />
      </QueryBoundary>
    </div>
  );
}
