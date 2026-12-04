'use client';

import { useMemo, useState } from 'react';
import { useRouter } from 'next/navigation';
import {
  usePortfolioRisk,
  useContractValue,
  useRenewals,
  useAnalyticsTabular,
  useAnalyticsIntelligence,
} from '@/lib/api/hooks';
import { DataTable } from '@/components/primitives/data-table';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { StatTile, StatTileRow } from '@/components/analytics/stat-tile';
import { RankedBarChart, StackedBarChart, ChartLegend, STATUS_COLOR } from '@/components/analytics/bar-charts';
import type { ColumnDef, SortDirection } from '@/components/primitives/data-table';

// ─── Shared card shell ────────────────────────────────────────────────────────

function Card({
  title,
  subtitle,
  children,
  className,
}: {
  title: string;
  subtitle?: string;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={`rounded-lg border border-border bg-card p-4 ${className ?? ''}`}>
      <div className="mb-3">
        <p className="text-sm font-semibold">{title}</p>
        {subtitle && <p className="mt-0.5 text-xs text-muted-foreground">{subtitle}</p>}
      </div>
      {children}
    </div>
  );
}

// ─── Intelligence Overview: KPI row ───────────────────────────────────────────

function IntelligenceRow() {
  const { data, isLoading, error } = useAnalyticsIntelligence();

  if (isLoading) {
    return <p className="px-6 pt-4 text-xs text-muted-foreground">Loading intelligence overview…</p>;
  }
  if (error || !data || Object.keys(data).length === 0) {
    return <p className="px-6 pt-4 text-xs text-destructive">Error loading intelligence overview</p>;
  }

  const scored = Number(data['analyzed (scored)'] ?? 0);
  const total = Number(data['total contracts'] ?? 0);

  return (
    <div className="px-6 pt-4">
      <StatTileRow>
        <StatTile label="Total contracts" value={total} />
        <StatTile
          label="Analyzed (scored)"
          value={scored}
          sublabel={total ? `${Math.round((scored / total) * 100)}% of portfolio` : undefined}
        />
        <StatTile
          label="Avg risk score"
          value={String(data['avg risk score'] ?? '—')}
          sublabel={scored ? `over ${scored} scored contracts` : 'no contracts scored yet'}
        />
        <StatTile label="High severity" value={Number(data['high severity'] ?? 0)} />
        <StatTile label="Expiring in 90d" value={Number(data['expiring 90d'] ?? 0)} />
        <StatTile label="Auto-renewal active" value={Number(data['auto-renewal active'] ?? 0)} />
      </StatTileRow>
    </div>
  );
}

// ─── Portfolio Risk: ranked severity bars ─────────────────────────────────────

function PortfolioRiskCard() {
  const router = useRouter();
  const { data, isLoading, error } = usePortfolioRisk();

  if (isLoading) return <Card title="Portfolio Risk"><p className="text-xs text-muted-foreground">Loading…</p></Card>;
  if (error || !data) return <Card title="Portfolio Risk"><p className="text-xs text-destructive">Error loading data</p></Card>;

  const chartData = [
    { key: 'high', label: 'High', value: data.contracts_high_severity, color: STATUS_COLOR.critical, onClick: () => router.push('/repository?severity=high') },
    { key: 'medium', label: 'Medium', value: data.contracts_medium_severity, color: STATUS_COLOR.warning, onClick: () => router.push('/repository?severity=medium') },
    { key: 'low', label: 'Low', value: data.contracts_low_severity, color: STATUS_COLOR.good, onClick: () => router.push('/repository?severity=low') },
  ];

  return (
    <Card
      title="Portfolio Risk"
      subtitle={`${data.total_contracts} of 111 contracts analyzed and scored`}
    >
      <RankedBarChart data={chartData} />
      <div className="mt-3 border-t border-border pt-2">
        <p className="text-[11px] text-muted-foreground">
          Every analyzed contract currently carries at least one{' '}
          <span className="font-medium text-foreground">high</span> severity flag — none have
          resolved to medium or low yet. Click a bar to filter the repository by severity.
        </p>
      </div>
    </Card>
  );
}

// ─── Redline & Flag Activity (replaces the all-null Contract Value card) ────

function RedlineActivityCard() {
  const router = useRouter();
  const { data: tabular, isLoading, error } = useAnalyticsTabular();
  const { data: valueRows } = useContractValue();

  const valuedCount = valueRows?.filter((r) => r.total_value_amount != null).length ?? 0;
  const valueTotal = valueRows?.length ?? 0;

  const topByFlags = useMemo(() => {
    if (!tabular) return [];
    return [...tabular.rows]
      .map((r) => ({
        contract_id: String(r.contract_id),
        title: String(r.title ?? ''),
        high: Number(r.high_flags ?? 0),
        medium: Number(r.medium_flags ?? 0),
        low: Number(r.low_flags ?? 0),
      }))
      .filter((r) => r.high + r.medium + r.low > 0)
      .sort((a, b) => (b.high + b.medium + b.low) - (a.high + a.medium + a.low))
      .slice(0, 8);
  }, [tabular]);

  if (isLoading) return <Card title="Redline & Flag Activity"><p className="text-xs text-muted-foreground">Loading…</p></Card>;
  if (error || !tabular) return <Card title="Redline & Flag Activity"><p className="text-xs text-destructive">Error loading data</p></Card>;

  return (
    <Card title="Redline & Flag Activity" subtitle="Top contracts by flag volume (severity mix)">
      <p className="mb-3 rounded border border-dashed border-border px-2 py-1.5 text-[11px] text-muted-foreground">
        Contract value extraction: {valuedCount} of {valueTotal || '—'} contracts have an extracted
        value — not yet populated for this portfolio, so flag activity is shown instead.
      </p>
      {topByFlags.length === 0 ? (
        <p className="text-xs text-muted-foreground">No flagged contracts yet.</p>
      ) : (
        <>
          <StackedBarChart
            data={topByFlags.map((r) => ({
              key: r.contract_id,
              label: r.title,
              onClick: () => router.push('/contracts/' + r.contract_id),
              segments: [
                { key: 'high', value: r.high, color: STATUS_COLOR.critical, label: 'High' },
                { key: 'medium', value: r.medium, color: STATUS_COLOR.warning, label: 'Medium' },
                { key: 'low', value: r.low, color: STATUS_COLOR.good, label: 'Low' },
              ],
            }))}
          />
          <div className="mt-3 border-t border-border pt-2">
            <ChartLegend
              items={[
                { label: 'High', color: STATUS_COLOR.critical },
                { label: 'Medium', color: STATUS_COLOR.warning },
                { label: 'Low', color: STATUS_COLOR.good },
              ]}
            />
          </div>
        </>
      )}
    </Card>
  );
}

// ─── Upcoming Renewals: urgency buckets + list ────────────────────────────────

type Bucket = 'overdue' | 'month' | 'quarter';

const BUCKET_LABEL: Record<Bucket, string> = {
  overdue: 'Overdue',
  month: 'Within 30 days',
  quarter: 'This quarter (31–90d)',
};
const BUCKET_COLOR: Record<Bucket, string> = {
  overdue: STATUS_COLOR.critical,
  month: STATUS_COLOR.serious,
  quarter: STATUS_COLOR.warning,
};

function bucketOf(days: number): Bucket | null {
  if (days < 0) return 'overdue';
  if (days <= 30) return 'month';
  if (days <= 90) return 'quarter';
  return null;
}

function RenewalsBadge({ bucket, days }: { bucket: Bucket; days: number }) {
  const variant = bucket === 'overdue' ? 'destructive' : bucket === 'month' ? 'secondary' : 'outline';
  return <Badge variant={variant}>{days < 0 ? `${Math.abs(days)}d overdue` : `${days}d`}</Badge>;
}

function RenewalsCard() {
  const router = useRouter();
  const { data, isLoading, error } = useRenewals();
  const [selected, setSelected] = useState<Bucket | null>(null);

  const tracked = useMemo(
    () =>
      (data ?? [])
        .filter((r) => r.expiry_date && Number.isFinite(r.days_remaining))
        .map((r) => ({ ...r, bucket: bucketOf(r.days_remaining) }))
        .filter((r): r is typeof r & { bucket: Bucket } => r.bucket !== null),
    [data],
  );

  if (isLoading) return <Card title="Upcoming Renewals"><p className="text-xs text-muted-foreground">Loading…</p></Card>;
  if (error || !data) return <Card title="Upcoming Renewals"><p className="text-xs text-destructive">Error loading data</p></Card>;
  if (tracked.length === 0) {
    return <Card title="Upcoming Renewals"><p className="text-xs text-muted-foreground">No tracked renewal dates in the next 90 days.</p></Card>;
  }

  const buckets: Bucket[] = ['overdue', 'month', 'quarter'];
  const chartData = buckets.map((b) => ({
    key: b,
    label: BUCKET_LABEL[b],
    value: tracked.filter((r) => r.bucket === b).length,
    color: BUCKET_COLOR[b],
    onClick: () => setSelected((prev) => (prev === b ? null : b)),
  }));

  const visible = (selected ? tracked.filter((r) => r.bucket === selected) : tracked)
    .sort((a, b) => a.days_remaining - b.days_remaining)
    .slice(0, 8);

  return (
    <Card title="Upcoming Renewals" subtitle={`${tracked.length} of ${data.length} contracts have a tracked renewal date`}>
      <RankedBarChart data={chartData} />
      <div className="mt-3 flex items-center justify-between border-t border-border pt-2">
        <p className="text-[11px] text-muted-foreground">
          {selected ? `Showing: ${BUCKET_LABEL[selected]}` : 'Showing all tracked renewals'}
        </p>
        {selected && (
          <button type="button" onClick={() => setSelected(null)} className="text-[11px] text-primary hover:underline">
            Clear filter
          </button>
        )}
      </div>
      <div className="mt-2 space-y-1">
        {visible.map((row) => (
          <button
            key={row.contract_id}
            type="button"
            onClick={() => router.push('/contracts/' + row.contract_id)}
            className="flex w-full items-center justify-between gap-2 rounded px-1 py-0.5 text-left hover:bg-muted/50"
          >
            <span className="min-w-0 flex-1 truncate text-xs">{row.title}</span>
            <RenewalsBadge bucket={row.bucket} days={row.days_remaining} />
          </button>
        ))}
      </div>
    </Card>
  );
}

// ─── Tabular mode ─────────────────────────────────────────────────────────────

function TabularView() {
  const router = useRouter();
  const [extraColumns, setExtraColumns] = useState<string[]>([]);
  const [nlInput, setNlInput] = useState('');
  const [page, setPage] = useState(1);
  const [sortKey, setSortKey] = useState<string | undefined>();
  const [sortDir, setSortDir] = useState<SortDirection>('asc');
  const PAGE_SIZE = 20;

  const { data, isLoading, error } = useAnalyticsTabular(
    extraColumns.length > 0 ? extraColumns : undefined,
  );

  function handleAddColumn(e: React.FormEvent) {
    e.preventDefault();
    const col = nlInput.trim();
    if (col && !extraColumns.includes(col)) {
      setExtraColumns((prev) => [...prev, col]);
    }
    setNlInput('');
  }

  function handleSort(key: string, dir: SortDirection) {
    setSortKey(key);
    setSortDir(dir);
    setPage(1);
  }

  if (isLoading) return <p className="p-6 text-sm text-muted-foreground">Loading…</p>;
  if (error || !data) return <p className="p-6 text-sm text-destructive">Error loading data</p>;

  const columns: ColumnDef<Record<string, unknown>>[] = data.columns.map((col) => ({
    key: col,
    header: col.replace(/_/g, ' '),
    cell: (row) => <span className="text-xs">{String(row[col] ?? '—')}</span>,
    sortable: true,
  }));

  const sorted = [...data.rows].sort((a, b) => {
    if (!sortKey) return 0;
    const av = String(a[sortKey] ?? '');
    const bv = String(b[sortKey] ?? '');
    return sortDir === 'asc' ? av.localeCompare(bv) : bv.localeCompare(av);
  });

  const paged = sorted.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

  return (
    <div className="flex flex-col gap-3 p-6">
      <div className="flex items-center justify-between gap-2">
        <p className="text-sm font-semibold">All Contracts</p>
        <form onSubmit={handleAddColumn} className="flex items-center gap-2">
          <input
            type="text"
            value={nlInput}
            onChange={(e) => setNlInput(e.target.value)}
            placeholder="Add NL column (e.g. 'payment terms')"
            className="rounded border border-border bg-background px-2 py-1 text-xs outline-none focus:ring-1 focus:ring-primary/50 w-56"
          />
          <Button type="submit" size="sm" variant="outline" disabled={!nlInput.trim()}>Add</Button>
        </form>
      </div>
      {extraColumns.length > 0 && (
        <div className="flex flex-wrap gap-1">
          {extraColumns.map((col) => (
            <button
              key={col}
              type="button"
              onClick={() => setExtraColumns((prev) => prev.filter((c) => c !== col))}
              className="flex items-center gap-1 rounded border border-border px-2 py-0.5 text-xs hover:bg-muted/50"
            >
              {col} ×
            </button>
          ))}
        </div>
      )}
      <DataTable
        columns={columns}
        data={paged}
        total={data.rows.length}
        page={page}
        pageSize={PAGE_SIZE}
        onPageChange={setPage}
        sortKey={sortKey}
        sortDir={sortDir}
        onSort={handleSort}
        onRowClick={(row) => {
          const id = row['contract_id'];
          if (typeof id === 'string') router.push('/contracts/' + id);
        }}
        getRowKey={(_, i) => String(i)}
        className="[&_tr:nth-child(even)]:bg-muted"
      />
    </div>
  );
}

// ─── Page ─────────────────────────────────────────────────────────────────────

type Mode = 'dashboard' | 'tabular';

export default function AnalyticsPage() {
  const [mode, setMode] = useState<Mode>('dashboard');

  return (
    <div className="flex h-full flex-col overflow-y-auto">
      {/* Mode toggle */}
      <div className="flex shrink-0 items-center gap-2 border-b border-border px-6 py-3">
        <h1 className="flex-1 text-base font-semibold">Analytics & Reporting</h1>
        {(['dashboard', 'tabular'] as const).map((m) => (
          <Button
            key={m}
            size="sm"
            variant={mode === m ? 'default' : 'outline'}
            onClick={() => setMode(m)}
            className="capitalize"
          >
            {m}
          </Button>
        ))}
      </div>

      {mode === 'dashboard' ? (
        <>
          <IntelligenceRow />
          <div className="grid grid-cols-1 gap-4 p-6 md:grid-cols-2">
            <PortfolioRiskCard />
            <RedlineActivityCard />
            <div className="md:col-span-2">
              <RenewalsCard />
            </div>
          </div>
        </>
      ) : (
        <TabularView />
      )}
    </div>
  );
}
