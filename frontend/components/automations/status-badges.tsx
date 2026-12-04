'use client';

import { cn } from '@/lib/utils';
import type { GateDecision, ReviewRunStatus } from '@/lib/api/types';

// ─── Shared color tokens (CI-run-list style) ──────────────────────────────────
// Kept in one place so the table badges, filter chips, and stat tiles on the
// Automations page all agree on what "escalated" / "completed" etc. look like.

export const GATE_COLORS: Record<GateDecision, { dot: string; chip: string; label: string }> = {
  auto_applied: {
    dot: 'bg-emerald-500',
    chip: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-500/10 dark:text-emerald-400 dark:border-emerald-500/30',
    label: 'Auto-applied',
  },
  escalated: {
    dot: 'bg-amber-500',
    chip: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-500/10 dark:text-amber-400 dark:border-amber-500/30',
    label: 'Escalated',
  },
};

export const STATUS_COLORS: Record<ReviewRunStatus, { dot: string; chip: string; label: string }> = {
  running: {
    dot: 'bg-sky-500 animate-pulse',
    chip: 'bg-sky-50 text-sky-700 border-sky-200 dark:bg-sky-500/10 dark:text-sky-400 dark:border-sky-500/30',
    label: 'Running',
  },
  completed: {
    dot: 'bg-slate-500',
    chip: 'bg-slate-50 text-slate-700 border-slate-200 dark:bg-slate-500/10 dark:text-slate-300 dark:border-slate-500/30',
    label: 'Completed',
  },
  failed: {
    dot: 'bg-red-500',
    chip: 'bg-red-50 text-red-700 border-red-200 dark:bg-red-500/10 dark:text-red-400 dark:border-red-500/30',
    label: 'Failed',
  },
};

export function Dot({ className }: { className?: string }) {
  return <span className={cn('inline-block size-1.5 shrink-0 rounded-full', className)} />;
}

export function GateChip({ decision }: { decision?: GateDecision }) {
  if (!decision) return <span className="text-xs text-muted-foreground">—</span>;
  const c = GATE_COLORS[decision];
  return (
    <span
      className={cn(
        'inline-flex w-fit items-center gap-1.5 rounded-full border px-2 py-0.5 text-xs font-medium',
        c.chip
      )}
    >
      <Dot className={c.dot} />
      {c.label}
    </span>
  );
}

export function StatusChip({ status }: { status: ReviewRunStatus }) {
  const c = STATUS_COLORS[status];
  return (
    <span
      className={cn(
        'inline-flex w-fit items-center gap-1.5 rounded-full border px-2 py-0.5 text-xs font-medium',
        c.chip
      )}
    >
      <Dot className={c.dot} />
      {c.label}
    </span>
  );
}
