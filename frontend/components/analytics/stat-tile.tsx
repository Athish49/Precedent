'use client';

import { cn } from '@/lib/utils';

export interface StatTileProps {
  label: string;
  value: string | number;
  sublabel?: string;
  onClick?: () => void;
  className?: string;
}

/** Figure contract (dataviz skill): label (sentence case, no colon) + value (semibold, proportional figures). */
export function StatTile({ label, value, sublabel, onClick, className }: StatTileProps) {
  const Comp = onClick ? 'button' : 'div';
  return (
    <Comp
      type={onClick ? 'button' : undefined}
      onClick={onClick}
      className={cn(
        'flex flex-col gap-0.5 rounded-md border border-border bg-card px-3 py-2.5 text-left',
        onClick && 'transition-colors hover:bg-muted/50',
        className,
      )}
    >
      <span className="text-[11px] text-muted-foreground">{label}</span>
      <span className="text-2xl font-semibold leading-tight">{value}</span>
      {sublabel && <span className="text-[11px] text-muted-foreground">{sublabel}</span>}
    </Comp>
  );
}

export function StatTileRow({ children }: { children: React.ReactNode }) {
  return (
    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
      {children}
    </div>
  );
}
