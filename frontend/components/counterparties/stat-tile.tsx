import { cn } from '@/lib/utils';

export interface CounterpartyStatTileProps {
  label: string;
  value: React.ReactNode;
  className?: string;
}

/**
 * Same visual contract as components/analytics/stat-tile.tsx, but accepts a
 * ReactNode value (a badge, a link) instead of only string | number — needed
 * here for the severity badge and the clickable highest-risk-contract title.
 */
export function CounterpartyStatTile({ label, value, className }: CounterpartyStatTileProps) {
  return (
    <div
      className={cn(
        'flex flex-col gap-0.5 rounded-md border border-border bg-card px-3 py-2.5 text-left',
        className,
      )}
    >
      <span className="text-[11px] text-muted-foreground">{label}</span>
      <div className="text-2xl font-semibold leading-tight">{value}</div>
    </div>
  );
}
