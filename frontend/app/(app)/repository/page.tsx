'use client';

import { useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import {
  SearchIcon,
  SparklesIcon,
  ChevronDownIcon,
  ExternalLinkIcon,
  PlayIcon,
  GitBranchIcon,
  XIcon,
  Building2Icon,
  FileTextIcon,
  ClockIcon,
  ShieldCheckIcon,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import { DataTable, type ColumnDef, type SortDirection } from '@/components/primitives/data-table';
import { FilterRail, type FacetGroup, type FilterState } from '@/components/primitives/filter-rail';
import { QueryBoundary } from '@/components/primitives/query-boundary';
import { StatusBadge } from '@/components/primitives/status-badge';
import { SeverityIndicator } from '@/components/primitives/severity-indicator';
import {
  useContracts,
  useContractSearch,
  useSmartSearch,
  useContractVersions,
  useRunReview,
} from '@/lib/api/hooks';
import type { ContractRow, ContractFilters, ContractStatus, Version } from '@/lib/api/types';
import { cn } from '@/lib/utils';

const PAGE_SIZE = 20;

// NOTE: a "Value ($)" range facet previously lived here, but
// `/repository/contracts` does not accept value_min/value_max query params
// (see backend/app/api/routes/repository.py::list_contracts) and the
// ContractSummary response never includes `value` at all — so it could
// never have actually filtered anything. Shipping a filter that silently
// does nothing is worse than not having it; removed for the demo. See
// NEEDED CHANGES in the handoff report.
const FACETS: FacetGroup[] = [
  {
    type: 'select',
    key: 'contract_type',
    label: 'Type',
    options: [
      { label: 'NDA', value: 'nda' },
      { label: 'MSA', value: 'msa' },
      { label: 'SOW', value: 'sow' },
      { label: 'Employment', value: 'employment' },
    ],
  },
  {
    type: 'select',
    key: 'status',
    label: 'Status',
    options: [
      { label: 'Processing', value: 'processing' },
      { label: 'Analyzed', value: 'analyzed' },
      { label: 'Redlined', value: 'redlined' },
      { label: 'Executed', value: 'executed' },
    ],
  },
  { type: 'range', key: 'effective_date', label: 'Effective Date', unit: 'year', min: 2022, max: 2027 },
];

function formatDate(d?: string | null) {
  if (!d) return '—';
  const dt = new Date(d);
  if (Number.isNaN(dt.getTime())) return d.slice(0, 10);
  return dt.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
}

function formatValue(v?: number | null) {
  if (v === undefined || v === null) return null;
  return `$${v.toLocaleString()}`;
}

// The counterparty-name extraction pipeline for "own paper" SaaS MSA
// contracts has a known backend bug: it sometimes pulls a definitions-
// clause fragment (e.g. `the "Effective Date`) instead of the actual
// counterparty name. Rather than silently display garbage, detect the
// pattern and fall back to a clear "not extracted" state. This is a
// display-layer guard only — the real fix belongs in the party-extraction
// pipeline (backend/, out of scope here). See NEEDED CHANGES.
function isGarbledCounterpartyName(name: string): boolean {
  const trimmed = name.trim();
  if (!trimmed) return true;
  if (/^the\s/i.test(trimmed)) return true;
  if (/["“”]/.test(trimmed)) return true;
  return false;
}

function cleanCounterpartyName(row: ContractRow): string | null {
  const raw = row.counterparty_name ?? row.counterparty_display_name;
  if (!raw) return null;
  return isGarbledCounterpartyName(raw) ? null : raw;
}

const PAPER_ORIGIN_META: Record<string, { label: string; icon: typeof Building2Icon }> = {
  own: { label: 'Own paper', icon: FileTextIcon },
  counterparty: { label: 'Counterparty paper', icon: Building2Icon },
};

// ─── Version expander panel ───────────────────────────────────────────────────

function VersionsPanel({ contractId, onClose }: { contractId: string; onClose: () => void }) {
  const { data, isLoading, error } = useContractVersions(contractId);
  return (
    <div className="border-t border-border bg-muted/30 px-4 py-3">
      <div className="mb-2 flex items-center justify-between">
        <p className="text-xs font-semibold text-muted-foreground">Version lineage</p>
        <button type="button" onClick={onClose} className="text-muted-foreground hover:text-foreground">
          <XIcon className="size-3.5" />
        </button>
      </div>
      {isLoading && (
        <div className="space-y-1.5">
          {[1, 2, 3].map((i) => (
            <div key={i} className="h-4 w-3/4 animate-pulse rounded bg-muted" />
          ))}
        </div>
      )}
      {error && <p className="text-xs text-destructive">Failed to load versions.</p>}
      {data && data.length === 0 && (
        <p className="text-xs text-muted-foreground">No versions stored.</p>
      )}
      {data && data.length > 0 && (
        <ol className="space-y-1">
          {data.map((v: Version) => (
            <li key={v.id} className="flex items-center gap-2 text-xs">
              <GitBranchIcon className="size-3 shrink-0 text-muted-foreground" />
              <span className="font-medium">v{v.version_number}</span>
              <Badge variant="outline" className="px-1 py-0 text-[10px]">
                {v.relation}
              </Badge>
              <span className="text-muted-foreground">{formatDate(v.created_at)}</span>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

// ─── Main page ────────────────────────────────────────────────────────────────

export default function RepositoryPage() {
  const router = useRouter();

  const [filters, setFilters] = useState<FilterState>({});
  const [page, setPage] = useState(1);
  const [sortKey, setSortKey] = useState('');
  const [sortDir, setSortDir] = useState<SortDirection>('asc');
  const [searchInput, setSearchInput] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [isSmartMode, setIsSmartMode] = useState(false);
  const [expandedRowId, setExpandedRowId] = useState<string | null>(null);

  const runReview = useRunReview();

  // 300ms debounce for keyword search
  useEffect(() => {
    const t = setTimeout(() => setDebouncedSearch(searchInput), 300);
    return () => clearTimeout(t);
  }, [searchInput]);

  // Reset to page 1 when filters or search change
  const prevFiltersRef = useRef(filters);
  useEffect(() => {
    if (prevFiltersRef.current !== filters) {
      setPage(1);
      prevFiltersRef.current = filters;
    }
  }, [filters]);

  // Map FilterState → ContractFilters
  const mappedFilters: ContractFilters = (() => {
    const out: ContractFilters = { limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE };
    const ct = filters['contract_type'] as string[] | undefined;
    if (ct?.length) out.contract_type = ct[0];
    const st = filters['status'] as string[] | undefined;
    if (st?.length) out.status = st[0] as ContractStatus;
    const dateRange = filters['effective_date'] as [number, number] | undefined;
    if (dateRange) {
      out.effective_date_from = `${dateRange[0]}-01-01`;
      out.effective_date_to = `${dateRange[1]}-12-31`;
    }
    return out;
  })();

  const isKeywordSearch = !isSmartMode && debouncedSearch.length >= 2;

  // Always call all three hooks; conditionally use results
  const contractsQuery = useContracts(!isSmartMode && !isKeywordSearch ? mappedFilters : undefined);
  const searchQuery = useContractSearch(isKeywordSearch ? debouncedSearch : '');
  const smartSearch = useSmartSearch();

  // Active data source
  const activeIsLoading = isSmartMode
    ? smartSearch.isPending
    : isKeywordSearch
      ? searchQuery.isLoading
      : contractsQuery.isLoading;

  const activeError: Error | null = isSmartMode
    ? (smartSearch.error as Error | null)
    : isKeywordSearch
      ? (searchQuery.error as Error | null)
      : (contractsQuery.error as Error | null);

  const activeData = isSmartMode
    ? smartSearch.data
    : isKeywordSearch
      ? searchQuery.data
      : contractsQuery.data;

  // The backend has no sort query param, so sorting is applied client-side
  // to the current page of results only (it still beats a dead click).
  // See NEEDED CHANGES for server-side sort support.
  const sortedItems: ContractRow[] = (() => {
    const items = activeData?.items ?? [];
    if (!sortKey) return items;
    const dir = sortDir === 'asc' ? 1 : -1;
    const get = (row: ContractRow): string | number => {
      switch (sortKey) {
        case 'title':
          return row.title?.toLowerCase() ?? '';
        case 'contract_type':
          return row.contract_type?.toLowerCase() ?? '';
        case 'effective_date':
          return row.effective_date ?? '';
        default:
          return '';
      }
    };
    return [...items].sort((a, b) => {
      const av = get(a);
      const bv = get(b);
      if (av < bv) return -1 * dir;
      if (av > bv) return 1 * dir;
      return 0;
    });
  })();

  function handleSort(key: string, dir: SortDirection) {
    setSortKey(key);
    setSortDir(dir);
  }

  function handleSmartSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (searchInput.trim()) smartSearch.mutate(searchInput.trim());
  }

  function toggleExpand(rowId: string, e: React.MouseEvent) {
    e.stopPropagation();
    setExpandedRowId((prev) => (prev === rowId ? null : rowId));
  }

  const COLUMNS: ColumnDef<ContractRow>[] = [
    {
      key: 'title',
      header: 'Title',
      sortable: true,
      cell: (row) => (
        <div className="flex items-center gap-2 max-w-[320px]">
          <FileTextIcon className="size-3.5 shrink-0 text-muted-foreground" />
          <span className="truncate font-medium" title={row.title}>
            {row.title}
          </span>
        </div>
      ),
    },
    {
      key: 'contract_type',
      header: 'Type',
      sortable: true,
      width: '180px',
      cell: (row) => {
        const originMeta = PAPER_ORIGIN_META[row.paper_origin];
        const OriginIcon = originMeta?.icon;
        return (
          <div className="flex flex-col gap-1">
            {row.contract_type ? (
              <Badge variant="outline" className="w-fit capitalize">
                {row.contract_type.replace(/_/g, ' ')}
              </Badge>
            ) : (
              <span className="text-xs text-muted-foreground">—</span>
            )}
            {originMeta && OriginIcon && (
              <span className="flex items-center gap-1 text-[11px] text-muted-foreground">
                <OriginIcon className="size-3" />
                {originMeta.label}
              </span>
            )}
          </div>
        );
      },
    },
    {
      key: 'counterparty_display_name',
      header: 'Counterparty',
      cell: (row) => {
        const name = cleanCounterpartyName(row);
        const hadRawValue = !!(row.counterparty_name ?? row.counterparty_display_name);
        if (name) return <span>{name}</span>;
        if (hadRawValue) {
          // We had a value but it matched the known garbled-extraction
          // pattern — show an explicit "not extracted" state rather than
          // garbage text or a silent dash.
          return (
            <span className="text-xs italic text-muted-foreground" title="Counterparty name could not be reliably extracted from this document">
              Not extracted
            </span>
          );
        }
        return <span className="text-muted-foreground">—</span>;
      },
    },
    {
      key: 'status',
      header: 'Status',
      cell: (row) => <StatusBadge type="contract" value={row.status} />,
    },
    {
      key: 'max_clause_severity',
      header: 'Risk',
      cell: (row) => {
        if (row.max_clause_severity) {
          return <SeverityIndicator severity={row.max_clause_severity} />;
        }
        if (row.status === 'analyzed' || row.status === 'redlined') {
          return (
            <span className="flex items-center gap-1 text-xs text-muted-foreground">
              <ShieldCheckIcon className="size-3" />
              No flags
            </span>
          );
        }
        return (
          <Badge variant="ghost" className="gap-1 text-[11px] text-muted-foreground">
            <ClockIcon className="size-3" />
            Pending analysis
          </Badge>
        );
      },
    },
    {
      key: 'effective_date',
      header: 'Effective',
      sortable: true,
      cell: (row) => (
        <div className="flex flex-col text-xs">
          <span className="text-foreground">{formatDate(row.effective_date)}</span>
          {row.expiry_date && (
            <span className="text-muted-foreground">to {formatDate(row.expiry_date)}</span>
          )}
        </div>
      ),
    },
    {
      key: 'value',
      header: 'Value',
      align: 'right',
      cell: (row) => {
        const formatted = formatValue(row.value);
        if (formatted) return <span className="font-medium">{formatted}</span>;
        return <span className="text-xs text-muted-foreground">Not extracted</span>;
      },
    },
  ];

  return (
    <div className="flex h-full min-h-0 overflow-hidden">
      {/* ── FilterRail ── */}
      <div
        className={cn(
          'w-[220px] shrink-0 border-r border-border bg-background',
          isSmartMode && 'pointer-events-none opacity-40'
        )}
      >
        <div className="border-b border-border px-3 py-2.5">
          <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
            Filters
          </p>
        </div>
        <FilterRail facets={FACETS} value={filters} onChange={setFilters} />
      </div>

      {/* ── Main content ── */}
      <div className="flex min-w-0 flex-1 flex-col gap-0 overflow-hidden">
        {/* Search bar */}
        <div className="border-b border-border bg-background px-4 py-3">
          <form
            className="flex items-center gap-2"
            onSubmit={isSmartMode ? handleSmartSubmit : (e) => e.preventDefault()}
          >
            <div className="relative flex-1">
              <SearchIcon className="absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
              <Input
                className="pl-8 text-sm"
                placeholder={isSmartMode ? 'Ask anything about your contracts…' : 'Search contracts…'}
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
              />
            </div>

            {isSmartMode ? (
              <>
                <Button type="submit" size="sm" disabled={smartSearch.isPending}>
                  <SparklesIcon className="mr-1.5 size-3.5" />
                  Search
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setIsSmartMode(false);
                    setSearchInput('');
                  }}
                >
                  Cancel
                </Button>
              </>
            ) : (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setIsSmartMode(true)}
                className="gap-1.5 text-xs"
              >
                <SparklesIcon className="size-3.5" />
                Smart search
              </Button>
            )}
          </form>

          {/* Smart search inferred filter chips */}
          {isSmartMode && smartSearch.data?.filters && (
            <div className="mt-2 flex flex-wrap gap-1.5">
              <p className="text-xs text-muted-foreground">AI inferred:</p>
              {Object.entries(smartSearch.data.filters).map(([k, v]) => (
                <Badge key={k} variant="secondary" className="text-xs">
                  {k}: {String(v)}
                </Badge>
              ))}
            </div>
          )}
          {isSmartMode && smartSearch.data?.semantic_query && (
            <p className="mt-1 text-xs text-muted-foreground">
              Query: <em>{smartSearch.data.semantic_query}</em>
            </p>
          )}
        </div>

        {/* Table area */}
        <div className="flex min-h-0 flex-1 flex-col overflow-auto p-4">
          {!isSmartMode && !isKeywordSearch && activeData && (
            <div className="mb-2 flex items-center justify-between">
              <p className="text-xs text-muted-foreground">
                <span className="font-medium text-foreground">{activeData.total}</span> contracts
              </p>
            </div>
          )}
          <QueryBoundary
            isLoading={activeIsLoading}
            isEmpty={!activeIsLoading && !activeError && (activeData?.items.length ?? 0) === 0}
            error={activeError}
            emptyMessage="No contracts yet."
            emptyAction={
              <Button variant="outline" size="sm" onClick={() => router.push('/repository')}>
                Upload your first contract using the New Contract button above
              </Button>
            }
            onRetry={() => contractsQuery.refetch()}
          >
            {activeData && (
              <div className="flex flex-col gap-2">
                <DataTable<ContractRow>
                  columns={COLUMNS}
                  data={sortedItems}
                  total={activeData.total}
                  page={page}
                  pageSize={PAGE_SIZE}
                  onPageChange={setPage}
                  sortKey={sortKey || undefined}
                  sortDir={sortDir}
                  onSort={handleSort}
                  onRowClick={(row) => router.push(`/contracts/${row.id}`)}
                  getRowKey={(row) => row.id}
                  quickActions={(row) => (
                    <>
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-6 gap-1 px-2 text-xs"
                        onClick={(e) => {
                          e.stopPropagation();
                          router.push(`/contracts/${row.id}`);
                        }}
                      >
                        <ExternalLinkIcon className="size-3" />
                        Open
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-6 gap-1 px-2 text-xs"
                        disabled={runReview.isPending}
                        onClick={(e) => {
                          e.stopPropagation();
                          runReview.mutate(row.id);
                        }}
                      >
                        <PlayIcon className="size-3" />
                        Review
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-6 gap-1 px-2 text-xs"
                        onClick={(e) => toggleExpand(row.id, e)}
                      >
                        <ChevronDownIcon
                          className={cn(
                            'size-3 transition-transform',
                            expandedRowId === row.id && 'rotate-180'
                          )}
                        />
                        Versions
                      </Button>
                    </>
                  )}
                />

                {/* Version lineage expander */}
                {expandedRowId && activeData.items.some((r) => r.id === expandedRowId) && (
                  <VersionsPanel
                    contractId={expandedRowId}
                    onClose={() => setExpandedRowId(null)}
                  />
                )}
              </div>
            )}
          </QueryBoundary>
        </div>
      </div>
    </div>
  );
}
