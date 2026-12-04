'use client';

import { XIcon } from 'lucide-react';
import { cn } from '@/lib/utils';
import type { ReviewRun, GateDecision, ReviewRunStatus } from '@/lib/api/types';
import { GATE_COLORS, STATUS_COLORS, Dot } from './status-badges';

export interface RunFilterState {
  gate?: GateDecision;
  status?: ReviewRunStatus;
}

interface RunFilterRailProps {
  runs: ReviewRun[];
  value: RunFilterState;
  onChange: (next: RunFilterState) => void;
  className?: string;
}

const GATE_OPTIONS: GateDecision[] = ['auto_applied', 'escalated'];
const STATUS_OPTIONS: ReviewRunStatus[] = ['running', 'completed', 'failed'];

export function RunFilterRail({ runs, value, onChange, className }: RunFilterRailProps) {
  const gateCounts = countBy(runs, (r) => r.gate_decision);
  const statusCounts = countBy(runs, (r) => r.status);

  const hasFilters = !!value.gate || !!value.status;

  return (
    <aside className={cn('flex flex-col', className)}>
      {hasFilters && (
        <div className="flex flex-wrap items-center gap-1.5 border-b border-border px-3 py-2">
          {value.gate && (
            <ActiveChip
              label={`Gate: ${GATE_COLORS[value.gate].label}`}
              dotClassName={GATE_COLORS[value.gate].dot}
              onRemove={() => onChange({ ...value, gate: undefined })}
            />
          )}
          {value.status && (
            <ActiveChip
              label={`Status: ${STATUS_COLORS[value.status].label}`}
              dotClassName={STATUS_COLORS[value.status].dot}
              onRemove={() => onChange({ ...value, status: undefined })}
            />
          )}
          <button
            type="button"
            onClick={() => onChange({})}
            className="text-xs text-muted-foreground underline-offset-2 hover:underline"
          >
            Clear all
          </button>
        </div>
      )}

      <div className="flex flex-col divide-y divide-border overflow-y-auto">
        <div className="px-3 py-3">
          <p className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
            Gate Decision
          </p>
          <div className="space-y-1">
            {GATE_OPTIONS.map((opt) => (
              <FilterOption
                key={opt}
                active={value.gate === opt}
                dotClassName={GATE_COLORS[opt].dot}
                label={GATE_COLORS[opt].label}
                count={gateCounts[opt] ?? 0}
                onClick={() => onChange({ ...value, gate: value.gate === opt ? undefined : opt })}
              />
            ))}
          </div>
        </div>

        <div className="px-3 py-3">
          <p className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
            Status
          </p>
          <div className="space-y-1">
            {STATUS_OPTIONS.map((opt) => (
              <FilterOption
                key={opt}
                active={value.status === opt}
                dotClassName={STATUS_COLORS[opt].dot}
                label={STATUS_COLORS[opt].label}
                count={statusCounts[opt] ?? 0}
                onClick={() => onChange({ ...value, status: value.status === opt ? undefined : opt })}
              />
            ))}
          </div>
        </div>
      </div>
    </aside>
  );
}

function FilterOption({
  active,
  dotClassName,
  label,
  count,
  onClick,
}: {
  active: boolean;
  dotClassName: string;
  label: string;
  count: number;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        'flex w-full items-center justify-between rounded-sm px-2 py-1.5 text-xs transition-colors',
        active ? 'bg-primary/10 font-medium text-primary' : 'text-foreground hover:bg-muted/50'
      )}
    >
      <span className="flex items-center gap-2">
        <Dot className={dotClassName} />
        {label}
      </span>
      <span className="text-muted-foreground tabular-nums">{count}</span>
    </button>
  );
}

function ActiveChip({
  label,
  dotClassName,
  onRemove,
}: {
  label: string;
  dotClassName: string;
  onRemove: () => void;
}) {
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-muted px-2 py-0.5 text-xs font-medium">
      <Dot className={dotClassName} />
      {label}
      <button
        type="button"
        onClick={onRemove}
        aria-label={`Remove filter: ${label}`}
        className="rounded-sm opacity-60 hover:opacity-100"
      >
        <XIcon className="size-3" />
      </button>
    </span>
  );
}

function countBy<T extends string>(runs: ReviewRun[], getter: (r: ReviewRun) => T | undefined): Record<string, number> {
  const out: Record<string, number> = {};
  for (const r of runs) {
    const key = getter(r);
    if (!key) continue;
    out[key] = (out[key] ?? 0) + 1;
  }
  return out;
}
