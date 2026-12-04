'use client';

import { cn } from '@/lib/utils';
import type { ReviewRun } from '@/lib/api/types';
import { GATE_COLORS, STATUS_COLORS, Dot } from './status-badges';

interface RunStatsProps {
  runs: ReviewRun[];
  className?: string;
}

export function RunStats({ runs, className }: RunStatsProps) {
  const total = runs.length;
  const autoApplied = runs.filter((r) => r.gate_decision === 'auto_applied').length;
  const escalated = runs.filter((r) => r.gate_decision === 'escalated').length;
  const running = runs.filter((r) => r.status === 'running').length;
  const failed = runs.filter((r) => r.status === 'failed').length;

  const escalatedPct = total > 0 ? Math.round((escalated / total) * 100) : 0;
  const autoPct = total > 0 ? Math.round((autoApplied / total) * 100) : 0;

  return (
    <div className={cn('grid grid-cols-2 gap-px overflow-hidden rounded-lg border border-border bg-border sm:grid-cols-4', className)}>
      <Tile label="Runs this period" value={total} />
      <Tile
        label="Escalated for review"
        value={escalated}
        sub={total > 0 ? `${escalatedPct}% of runs` : undefined}
        dotClassName={GATE_COLORS.escalated.dot}
        emphasize={escalated > 0}
      />
      <Tile
        label="Auto-applied"
        value={autoApplied}
        sub={total > 0 ? `${autoPct}% of runs` : undefined}
        dotClassName={GATE_COLORS.auto_applied.dot}
        muted={autoApplied === 0}
      />
      <Tile
        label="Running / failed"
        value={`${running} / ${failed}`}
        dotClassName={failed > 0 ? STATUS_COLORS.failed.dot : STATUS_COLORS.running.dot}
      />
    </div>
  );
}

function Tile({
  label,
  value,
  sub,
  dotClassName,
  emphasize,
  muted,
}: {
  label: string;
  value: string | number;
  sub?: string;
  dotClassName?: string;
  emphasize?: boolean;
  muted?: boolean;
}) {
  return (
    <div className="flex flex-col gap-1 bg-background px-4 py-3">
      <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
        {dotClassName && <Dot className={dotClassName} />}
        {label}
      </span>
      <span
        className={cn(
          'text-2xl font-semibold tabular-nums',
          emphasize && 'text-amber-600 dark:text-amber-400',
          muted && 'text-muted-foreground'
        )}
      >
        {value}
      </span>
      {sub && <span className="text-xs text-muted-foreground">{sub}</span>}
    </div>
  );
}
