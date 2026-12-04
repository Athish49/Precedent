'use client';

import { useState } from 'react';
import { cn } from '@/lib/utils';

/**
 * Status palette (dataviz skill) - reserved for state, never reused for generic series.
 * Same four hex steps pass contrast on both light and dark chart surfaces, so no
 * dark-mode override is needed here.
 */
export const STATUS_COLOR = {
  good: '#0ca30c',
  warning: '#fab219',
  serious: '#ec835a',
  critical: '#d03b3b',
} as const;

export type StatusKey = keyof typeof STATUS_COLOR;

function formatCompact(n: number): string {
  if (n >= 1000) return (n / 1000).toFixed(n % 1000 === 0 ? 0 : 1) + 'K';
  return String(n);
}

// ─── Ranked horizontal bars ────────────────────────────────────────────────
// Part-to-whole / magnitude comparison on one baseline (dataviz: choosing-a-form).

export interface RankedBarDatum {
  key: string;
  label: string;
  value: number;
  color: string;
  onClick?: () => void;
}

export function RankedBarChart({ data, unit }: { data: RankedBarDatum[]; unit?: string }) {
  const max = Math.max(...data.map((d) => d.value), 1);
  const [hover, setHover] = useState<string | null>(null);

  return (
    <div className="flex flex-col gap-2.5">
      {data.map((d) => {
        const pct = Math.max((d.value / max) * 100, d.value > 0 ? 3 : 0);
        const Comp = d.onClick ? 'button' : 'div';
        return (
          <Comp
            key={d.key}
            type={d.onClick ? 'button' : undefined}
            onClick={d.onClick}
            onMouseEnter={() => setHover(d.key)}
            onMouseLeave={() => setHover(null)}
            className={cn(
              'group flex w-full items-center gap-3 rounded text-left',
              d.onClick && 'cursor-pointer',
            )}
          >
            <span className="w-28 shrink-0 truncate text-xs text-muted-foreground" title={d.label}>
              {d.label}
            </span>
            <span className="relative flex-1 rounded bg-muted" style={{ height: 14 }}>
              <span
                className="absolute inset-y-0 left-0 rounded-sm transition-all"
                style={{
                  width: `${pct}%`,
                  backgroundColor: d.color,
                  opacity: hover === null || hover === d.key ? 1 : 0.55,
                }}
              />
            </span>
            <span className="w-10 shrink-0 text-right text-xs font-medium tabular-nums">
              {formatCompact(d.value)}
              {unit ?? ''}
            </span>
          </Comp>
        );
      })}
    </div>
  );
}

// ─── Stacked horizontal bars (ranked) ──────────────────────────────────────
// Compares parts across several "wholes" - e.g. flag severity mix per contract.

export interface StackedSegment {
  key: string;
  value: number;
  color: string;
  label: string;
}

export interface StackedBarDatum {
  key: string;
  label: string;
  segments: StackedSegment[];
  onClick?: () => void;
}

export function StackedBarChart({ data }: { data: StackedBarDatum[] }) {
  const totals = data.map((d) => d.segments.reduce((s, seg) => s + seg.value, 0));
  const max = Math.max(...totals, 1);
  const [tooltip, setTooltip] = useState<{ x: number; y: number; text: string } | null>(null);

  return (
    <div className="flex flex-col gap-2.5">
      {data.map((d, i) => {
        const total = totals[i];
        const Comp = d.onClick ? 'button' : 'div';
        return (
          <Comp
            key={d.key}
            type={d.onClick ? 'button' : undefined}
            onClick={d.onClick}
            className={cn('flex w-full items-center gap-3 text-left', d.onClick && 'cursor-pointer')}
          >
            <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground" title={d.label}>
              {d.label}
            </span>
            <span className="relative flex w-40 shrink-0 gap-[2px]" style={{ height: 14 }}>
              {d.segments.map((seg) =>
                seg.value > 0 ? (
                  <span
                    key={seg.key}
                    className="rounded-sm"
                    style={{
                      width: `${Math.max((seg.value / max) * 100, 1.5)}%`,
                      backgroundColor: seg.color,
                    }}
                    onMouseEnter={(e) => {
                      const r = e.currentTarget.getBoundingClientRect();
                      setTooltip({ x: r.left, y: r.top, text: `${seg.label}: ${seg.value}` });
                    }}
                    onMouseLeave={() => setTooltip(null)}
                  />
                ) : null,
              )}
            </span>
            <span className="w-6 shrink-0 text-right text-xs font-medium tabular-nums">{total}</span>
          </Comp>
        );
      })}
      {tooltip && (
        <div
          className="pointer-events-none fixed z-50 -translate-y-full rounded border border-border bg-popover px-2 py-1 text-[11px] text-popover-foreground shadow-md"
          style={{ left: tooltip.x, top: tooltip.y - 4 }}
        >
          {tooltip.text}
        </div>
      )}
    </div>
  );
}

export function ChartLegend({ items }: { items: { label: string; color: string }[] }) {
  return (
    <div className="flex flex-wrap gap-3">
      {items.map((it) => (
        <span key={it.label} className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
          <span className="inline-block size-2 rounded-full" style={{ backgroundColor: it.color }} />
          {it.label}
        </span>
      ))}
    </div>
  );
}
