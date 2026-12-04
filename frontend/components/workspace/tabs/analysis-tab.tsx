'use client';

import { useState } from 'react';
import { Loader2Icon, MapPinOffIcon, ArrowUpRightIcon } from 'lucide-react';
import { useFlags, useAnalysis, useRunAnalysis, useContractClauses } from '@/lib/api/hooks';
import { SeverityIndicator } from '@/components/primitives/severity-indicator';
import { ProvenanceTag } from '@/components/primitives/provenance-tag';
import { QueryBoundary } from '@/components/primitives/query-boundary';
import { Button } from '@/components/ui/button';
import { useWorkspace } from '@/components/workspace/workspace-context';
import type { FlagType, Severity, Clause } from '@/lib/api/types';
import { cn } from '@/lib/utils';
import {
  flagBody,
  flagClauseType,
  humanizeClauseType,
  humanizeRuleKey,
  SEVERITY_ORDER,
  type FlagEx,
} from '../flag-format';

const SEVERITY_GROUP_LABEL: Record<Severity, string> = {
  high: 'High severity',
  medium: 'Medium severity',
  low: 'Low severity',
};

const FLAG_TYPE_OPTIONS: { label: string; value: FlagType }[] = [
  { label: 'Missing', value: 'missing' },
  { label: 'Prohibited', value: 'prohibited' },
  { label: 'Deviation', value: 'deviation' },
  { label: 'High Risk', value: 'high_risk' },
  { label: 'Vague', value: 'vague' },
  { label: 'Inconsistent', value: 'inconsistent' },
];

const SEVERITY_OPTIONS: { label: string; value: Severity }[] = [
  { label: 'Low', value: 'low' },
  { label: 'Medium', value: 'medium' },
  { label: 'High', value: 'high' },
];

function PillButton({
  label,
  active,
  onClick,
}: {
  label: string;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        'rounded-full border px-2.5 py-0.5 text-xs font-medium transition-colors',
        active
          ? 'border-primary bg-primary text-primary-foreground'
          : 'border-border text-muted-foreground hover:border-foreground/30 hover:text-foreground'
      )}
    >
      {label}
    </button>
  );
}

const FLAG_TYPE_LABEL: Record<FlagType, string> = {
  missing: 'Missing',
  prohibited: 'Prohibited',
  non_standard: 'Non-Standard',
  high_risk: 'High Risk',
  vague: 'Vague',
  inconsistent: 'Inconsistent',
  deviation: 'Deviation',
};

interface FlagLocation {
  charStart: number;
  charEnd: number;
}

/** Resolve a flag's location in the document: its own offsets when present,
 * else its containing clause's offsets (flags without explicit char
 * ranges — most "missing"/"vague"/"non_standard" flags — still carry a
 * `clause_id` most of the time). */
function resolveLocation(flag: FlagEx, clauseMap: Map<string, Clause>): FlagLocation | null {
  if (flag.char_start != null && flag.char_end != null) {
    return { charStart: flag.char_start, charEnd: flag.char_end };
  }
  if (flag.clause_id) {
    const clause = clauseMap.get(flag.clause_id);
    if (clause) return { charStart: clause.char_start, charEnd: clause.char_end };
  }
  return null;
}

function FlagRow({
  flag,
  clauseMap,
  onCite,
  onHoverPreview,
  onHoverClear,
}: {
  flag: FlagEx;
  clauseMap: Map<string, Clause>;
  onCite: (location: FlagLocation, flag: FlagEx) => void;
  onHoverPreview: (location: FlagLocation) => void;
  onHoverClear: () => void;
}) {
  const clauseType = flagClauseType(flag);
  const ruleLabel = humanizeRuleKey(flag.rule_key);
  const body = flagBody(flag);
  const location = resolveLocation(flag, clauseMap);
  const isMissing = flag.flag_type === 'missing';

  const title = ruleLabel ?? (clauseType ? humanizeClauseType(clauseType) : FLAG_TYPE_LABEL[flag.flag_type]);

  return (
    <div
      className="rounded-md border border-border bg-card px-3 py-2 text-card-foreground"
      onMouseEnter={() => location && onHoverPreview(location)}
      onMouseLeave={onHoverClear}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <SeverityIndicator severity={flag.severity} />
          <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">
            {FLAG_TYPE_LABEL[flag.flag_type]}
          </span>
          {clauseType && (
            <span className="text-[10px] uppercase tracking-wide text-muted-foreground">
              {humanizeClauseType(clauseType)}
            </span>
          )}
          {flag.source === 'llm' && <ProvenanceTag source="llm" />}
        </div>
        {location ? (
          <button
            type="button"
            aria-label="Jump to clause"
            onClick={() => onCite(location, flag)}
            className="shrink-0 text-muted-foreground hover:text-primary"
          >
            <ArrowUpRightIcon className="size-3.5" />
          </button>
        ) : (
          isMissing && (
            <span title="This clause type is not present in the contract text">
              <MapPinOffIcon className="size-3.5 shrink-0 text-muted-foreground/50" />
            </span>
          )
        )}
      </div>

      <p className="mt-1 text-sm font-medium text-foreground">{title}</p>
      {body && <p className="mt-0.5 text-xs leading-relaxed text-muted-foreground">{body}</p>}
      {isMissing && !body && (
        <p className="mt-0.5 text-xs italic text-muted-foreground">
          No clause of this type was found in the contract.
        </p>
      )}
    </div>
  );
}

function SeverityGroup({
  severity,
  flags,
  clauseMap,
  onCite,
  onHoverPreview,
  onHoverClear,
}: {
  severity: Severity;
  flags: FlagEx[];
  clauseMap: Map<string, Clause>;
  onCite: (location: FlagLocation, flag: FlagEx) => void;
  onHoverPreview: (location: FlagLocation) => void;
  onHoverClear: () => void;
}) {
  if (flags.length === 0) return null;
  return (
    <div className="space-y-1.5">
      <p className="px-3 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
        {SEVERITY_GROUP_LABEL[severity]} <span className="font-normal">({flags.length})</span>
      </p>
      <div className="space-y-1.5 px-2">
        {flags.map((flag) => (
          <FlagRow
            key={flag.id}
            flag={flag}
            clauseMap={clauseMap}
            onCite={onCite}
            onHoverPreview={onHoverPreview}
            onHoverClear={onHoverClear}
          />
        ))}
      </div>
    </div>
  );
}

export function AnalysisTab({ contractId }: { contractId: string }) {
  const { setSelected, setHovered } = useWorkspace();
  const [activeFlagType, setActiveFlagType] = useState<FlagType | undefined>();
  const [activeSeverity, setActiveSeverity] = useState<Severity | undefined>();

  const flagsQuery = useFlags(contractId, {
    flag_type: activeFlagType,
    severity: activeSeverity,
  });
  const analysisQuery = useAnalysis(contractId);
  const clausesQuery = useContractClauses(contractId);
  const runAnalysis = useRunAnalysis();

  const clauseMap = new Map((clausesQuery.data ?? []).map((c) => [c.id, c]));

  function handleFlagCite(location: FlagLocation, flag: FlagEx) {
    setSelected({ id: flag.id, charStart: location.charStart, charEnd: location.charEnd, tabHint: 'analysis' });
  }

  function handleFlagHover(location: FlagLocation) {
    setHovered({ charStart: location.charStart, charEnd: location.charEnd });
  }

  const flags = (flagsQuery.data ?? []) as FlagEx[];
  const flagsBySeverity = SEVERITY_ORDER.map((sev) => ({
    severity: sev,
    flags: flags.filter((f) => f.severity === sev),
  }));

  const hasAnalysis = !!analysisQuery.data;
  const isFiltered = !!(activeFlagType || activeSeverity);
  const isEmpty = !flagsQuery.isLoading && !flagsQuery.error && flags.length === 0;

  return (
    <div className="flex h-full flex-col gap-0">
      {/* Controls */}
      <div className="shrink-0 space-y-2 border-b border-border px-3 py-2">
        <div className="flex items-center justify-between gap-2">
          <p className="text-xs font-semibold text-muted-foreground">Flag type</p>
          <Button
            size="sm"
            variant="ghost"
            className="h-6 px-2 text-xs"
            disabled={runAnalysis.isPending}
            onClick={() => runAnalysis.mutate(contractId)}
          >
            {runAnalysis.isPending ? (
              <>
                <Loader2Icon className="mr-1 size-3 animate-spin" />
                Analyzing…
              </>
            ) : (
              'Run Analysis'
            )}
          </Button>
        </div>
        <div className="flex flex-wrap gap-1.5">
          <PillButton
            label="All"
            active={!activeFlagType}
            onClick={() => setActiveFlagType(undefined)}
          />
          {FLAG_TYPE_OPTIONS.map((opt) => (
            <PillButton
              key={opt.value}
              label={opt.label}
              active={activeFlagType === opt.value}
              onClick={() =>
                setActiveFlagType((prev) => (prev === opt.value ? undefined : opt.value))
              }
            />
          ))}
        </div>
        <div className="flex flex-wrap gap-1.5">
          <PillButton
            label="All"
            active={!activeSeverity}
            onClick={() => setActiveSeverity(undefined)}
          />
          {SEVERITY_OPTIONS.map((opt) => (
            <PillButton
              key={opt.value}
              label={opt.label}
              active={activeSeverity === opt.value}
              onClick={() =>
                setActiveSeverity((prev) => (prev === opt.value ? undefined : opt.value))
              }
            />
          ))}
        </div>
      </div>

      {/* Flag list */}
      <div className="min-h-0 flex-1 overflow-y-auto py-2">
        <QueryBoundary
          isLoading={flagsQuery.isLoading}
          error={flagsQuery.error ?? null}
          isEmpty={isEmpty}
          emptyMessage={
            !hasAnalysis
              ? 'Analysis not run. Click Run Analysis to start.'
              : isFiltered
                ? 'No flags match current filters.'
                : 'No flags found.'
          }
          onRetry={() => void flagsQuery.refetch()}
        >
          <div className="space-y-4">
            {flagsBySeverity.map(({ severity, flags: group }) => (
              <SeverityGroup
                key={severity}
                severity={severity}
                flags={group}
                clauseMap={clauseMap}
                onCite={handleFlagCite}
                onHoverPreview={handleFlagHover}
                onHoverClear={() => setHovered(null)}
              />
            ))}
          </div>
        </QueryBoundary>
      </div>
    </div>
  );
}
