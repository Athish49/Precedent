'use client';

import { useState } from 'react';
import { Loader2Icon } from 'lucide-react';
import { useContract, useAnalysis, useSummarize } from '@/lib/api/hooks';
import { QueryBoundary } from '@/components/primitives/query-boundary';
import { ComplianceChip } from '@/components/primitives/compliance-chip';
import { SeverityIndicator } from '@/components/primitives/severity-indicator';
import { ProvenanceTag } from '@/components/primitives/provenance-tag';
import { HoverCard } from '@/components/primitives/hover-card';
import { Button } from '@/components/ui/button';
import { useWorkspace } from '@/components/workspace/workspace-context';
import { formatRiskScore, cn } from '@/lib/utils';
import type { ContractDetail, ContractField } from '@/lib/api/types';
import { flagBody, flagClauseType, humanizeRuleKey, type FlagEx, type RiskEx } from '../flag-format';

// Dates from the backend are date-only ("YYYY-MM-DD"). `new Date(...)`
// parses that as UTC midnight, so formatting it in a local timezone behind
// UTC rendered one day early (e.g. "2026-03-03" → "Mar 2, 2026"). Forcing
// the UTC timezone on the formatter keeps the calendar date backend and UI
// agree on.
function fmt(date?: string | null): string {
  if (!date) return '—';
  return new Date(date).toLocaleDateString('en-US', {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    timeZone: 'UTC',
  });
}

const ZONE_STYLES: Record<string, string> = {
  red: 'bg-red-50 text-red-700 dark:bg-red-950/40 dark:text-red-300',
  yellow: 'bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-300',
  green: 'bg-green-50 text-green-700 dark:bg-green-950/40 dark:text-green-300',
};

const SEVERITY_RANK: Record<string, number> = { high: 0, medium: 1, low: 2 };

function fieldByKey(fields: ContractField[], key: string): ContractField | undefined {
  return fields.find((f) => f.field_key === key);
}

interface MetaFieldProps { label: string; children: React.ReactNode }
function MetaField({ label, children }: MetaFieldProps) {
  return (
    <>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="text-xs font-medium">{children}</dd>
    </>
  );
}

// Wraps a metadata value with its extraction evidence quote (`fields[]`),
// when there is one, as a hover card — reuses the existing `citation`
// variant rather than adding new UI.
function EvidenceValue({ display, field }: { display: React.ReactNode; field?: ContractField }) {
  if (!field?.quote) return <>{display}</>;
  return (
    <HoverCard
      trigger={<span className="cursor-help underline decoration-dotted decoration-muted-foreground/50">{display}</span>}
      content={{
        variant: 'citation',
        char_start: field.char_start ?? 0,
        char_end: field.char_end ?? 0,
        text: field.quote,
      }}
    />
  );
}

interface ContentProps {
  contractId: string;
  contract: ContractDetail;
  risk: RiskEx | undefined;
  flags: FlagEx[];
}

function OverviewContent({ contractId, contract, risk, flags }: ContentProps) {
  const { setSelected } = useWorkspace();
  const summarize = useSummarize();
  const [summary, setSummary] = useState<string | null>(null);
  const metadata = contract.metadata;
  const fields = contract.fields;

  function handleSummarize() {
    summarize.mutate(contractId, {
      onSuccess: (data) => setSummary(data.summary),
    });
  }

  const liabilityCapStr =
    metadata.liability_cap_amount != null
      ? [
          metadata.currency ?? '',
          metadata.liability_cap_amount.toLocaleString(),
          metadata.liability_cap_basis ? `(${metadata.liability_cap_basis})` : '',
        ]
          .filter(Boolean)
          .join(' ')
      : undefined;

  const paymentTermsStr =
    metadata.payment_terms_days != null ? `${metadata.payment_terms_days} days` : undefined;

  // `auto_renewal` is a Tier 1 registry field but is not one of the
  // `contract_metadata` projection columns the backend currently surfaces
  // under `metadata` (see `_METADATA_FIELDS` in
  // `backend/app/api/routes/documents.py`) — read it from `fields[]`
  // instead, same as any other in-force field value.
  const autoRenewalField = fieldByKey(fields, 'auto_renewal');
  const autoRenewalValue =
    typeof autoRenewalField?.value === 'boolean' ? autoRenewalField.value : undefined;

  // "What matters" — the handful of flags a lawyer should see before
  // anything else, ranked by severity. Drawn from the already-fetched
  // analysis result, so this costs no extra request.
  const topFlags = [...flags]
    .sort((a, b) => (SEVERITY_RANK[a.severity] ?? 99) - (SEVERITY_RANK[b.severity] ?? 99))
    .slice(0, 3);

  function handleFlagClick(flag: FlagEx) {
    setSelected({
      id: flag.id,
      charStart: flag.char_start,
      charEnd: flag.char_end,
      tabHint: 'analysis',
    });
  }

  const hasStructuredFields = fields.length > 0;

  return (
    <div className="flex flex-col gap-5 p-4">
      {/* Risk header — the most prominent element on the page */}
      {risk && (
        <section
          className={cn(
            'rounded-lg border border-border p-3',
            risk.max_clause_severity === 'high' && 'border-red-200 bg-red-50/60 dark:border-red-900/50 dark:bg-red-950/20',
            risk.max_clause_severity === 'medium' && 'border-amber-200 bg-amber-50/60 dark:border-amber-900/50 dark:bg-amber-950/20',
            risk.max_clause_severity === 'low' && 'border-border bg-muted/30'
          )}
        >
          <div className="flex items-baseline justify-between">
            <div className="flex items-baseline gap-2">
              <span className="text-2xl font-semibold tabular-nums text-foreground">
                {formatRiskScore(risk.score)}
              </span>
              <SeverityIndicator severity={risk.max_clause_severity} />
            </div>
            {risk.max_zone && (
              <span
                className={cn(
                  'rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide',
                  ZONE_STYLES[risk.max_zone] ?? 'bg-muted text-muted-foreground'
                )}
              >
                {risk.max_zone} zone
              </span>
            )}
          </div>
          <p className="mt-1 text-[11px] text-muted-foreground">
            Composite risk score, {flags.length} flag{flags.length === 1 ? '' : 's'} found across this contract
          </p>
        </section>
      )}

      {/* What matters — top flags by severity, click through to Analysis */}
      {topFlags.length > 0 && (
        <section>
          <p className="mb-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
            What matters
          </p>
          <ul className="flex flex-col gap-1.5">
            {topFlags.map((flag) => {
              const clauseType = flagClauseType(flag);
              const ruleLabel = humanizeRuleKey(flag.rule_key) ?? flagBody(flag);
              return (
                <li key={flag.id}>
                  <button
                    type="button"
                    onClick={() => handleFlagClick(flag)}
                    className="flex w-full items-start gap-2 rounded-md border border-border bg-card px-2.5 py-1.5 text-left transition-colors hover:bg-muted/40"
                  >
                    <SeverityIndicator severity={flag.severity} className="mt-0.5 shrink-0" />
                    <span className="min-w-0 flex-1 text-xs leading-snug text-foreground">
                      {ruleLabel ?? 'Flagged clause'}
                      {clauseType && (
                        <span className="ml-1.5 text-[10px] font-normal uppercase tracking-wide text-muted-foreground">
                          {clauseType}
                        </span>
                      )}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
          {flags.length > topFlags.length && (
            <button
              type="button"
              onClick={() => setSelected({ id: 'all-flags', tabHint: 'analysis' })}
              className="mt-1.5 text-[11px] font-medium text-primary hover:underline"
            >
              View all {flags.length} flags →
            </button>
          )}
        </section>
      )}

      {/* Summary */}
      <section>
        <div className="mb-1.5 flex items-center gap-2">
          <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Summary</p>
          {summary && <ProvenanceTag source="llm" />}
        </div>
        {summary ? (
          <p className="text-xs leading-relaxed text-foreground">{summary}</p>
        ) : (
          <Button
            size="sm"
            variant="outline"
            className="h-7 text-xs"
            disabled={summarize.isPending}
            onClick={handleSummarize}
          >
            {summarize.isPending && <Loader2Icon className="mr-1.5 size-3 animate-spin" />}
            Generate
          </Button>
        )}
      </section>

      {/* Parties */}
      {contract.parties.length > 0 && (
        <section>
          <p className="mb-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground">Parties</p>
          <ul className="space-y-0.5">
            {contract.parties.map((p) => (
              <li key={p.party_id} className="flex gap-1.5 text-xs">
                <span className="font-medium">{p.name}</span>
                <span className="text-muted-foreground">({p.role_label ?? p.role})</span>
              </li>
            ))}
          </ul>
        </section>
      )}

      {/* Metadata grid */}
      <section>
        <p className="mb-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground">Details</p>
        <dl className="grid grid-cols-2 gap-x-4 gap-y-2">
          <MetaField label="Effective date">
            <EvidenceValue display={fmt(metadata.effective_date)} field={fieldByKey(fields, 'effective_date')} />
          </MetaField>
          <MetaField label="Expiry date">
            <EvidenceValue display={fmt(metadata.expiry_date)} field={fieldByKey(fields, 'expiry_date')} />
            {metadata.expiry_is_derived && (
              <span className="ml-1 text-[10px] font-normal text-muted-foreground">(derived)</span>
            )}
          </MetaField>
          <MetaField label="Governing law">
            <EvidenceValue
              display={<span className="line-clamp-2">{metadata.governing_law ?? '—'}</span>}
              field={fieldByKey(fields, 'governing_law')}
            />
          </MetaField>
          <MetaField label="Auto-renewal">
            {autoRenewalValue === undefined ? '—' : (
              <EvidenceValue
                display={
                  <span className={autoRenewalValue ? 'text-amber-600' : 'text-muted-foreground'}>
                    {autoRenewalValue ? 'Yes' : 'No'}
                  </span>
                }
                field={autoRenewalField}
              />
            )}
          </MetaField>
          <MetaField label="Termination notice">
            {metadata.termination_notice_days != null ? `${metadata.termination_notice_days} days` : '—'}
          </MetaField>
        </dl>
      </section>

      {/* Governed fields */}
      <section>
        <p className="mb-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground">Governed Fields</p>
        {!hasStructuredFields ? (
          // No structured fields were extracted at all for this document —
          // a real backend extraction gap (fields[] comes back empty even
          // though the contract is `analyzed`), not something this tab
          // should dress up as two alarming "missing" chips. Say it once,
          // plainly, instead.
          <p className="rounded-md bg-muted/40 px-2.5 py-2 text-xs text-muted-foreground">
            No structured fields extracted for this document.
          </p>
        ) : (
          <div className="flex flex-col gap-2">
            {/* `state` previously claimed "deviation" against a literal
                "Policy max" placeholder any time a value existed, with no
                real policy comparison behind it. Without an actual
                compliance check to compare against, a found value is just
                a found value — only "missing" is a fact we actually know. */}
            <ComplianceChip
              label="Payment terms"
              foundValue={paymentTermsStr ?? '—'}
              policyValue="Policy max"
              state={paymentTermsStr ? 'compliant' : 'missing'}
              onFocus={() => setSelected({ id: 'payment_terms_days', tabHint: 'analysis' })}
            />
            <ComplianceChip
              label="Liability cap"
              foundValue={liabilityCapStr ?? '—'}
              policyValue="Policy max"
              state={liabilityCapStr ? 'compliant' : 'missing'}
              onFocus={() => setSelected({ id: 'liability_cap_amount', tabHint: 'analysis' })}
            />
          </div>
        )}
      </section>
    </div>
  );
}

export function OverviewTab({ contractId }: { contractId: string }) {
  const contractQuery = useContract(contractId);
  const analysisQuery = useAnalysis(contractId);

  return (
    <div className="h-full overflow-y-auto">
      <QueryBoundary
        isLoading={contractQuery.isLoading}
        error={contractQuery.error ?? null}
        isEmpty={!contractQuery.data}
        emptyMessage="Contract not found."
        onRetry={() => void contractQuery.refetch()}
      >
        {contractQuery.data && (
          <OverviewContent
            contractId={contractId}
            contract={contractQuery.data}
            risk={analysisQuery.data?.risk}
            flags={analysisQuery.data?.flags ?? []}
          />
        )}
      </QueryBoundary>
    </div>
  );
}
