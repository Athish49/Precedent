'use client';

import { ClockIcon, RefreshCwIcon, ShieldCheckIcon, ShieldAlertIcon, RadarIcon } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

interface AlertTypeExplainer {
  icon: React.ElementType;
  label: string;
  description: string;
  accent: string;
}

const ALERT_TYPE_EXPLAINERS: AlertTypeExplainer[] = [
  {
    icon: ClockIcon,
    label: 'Deadline',
    description: 'Fires when an extracted obligation (notice period, delivery date, milestone) is approaching its due date.',
    accent: 'text-amber-600 bg-amber-50 dark:bg-amber-950/30',
  },
  {
    icon: RefreshCwIcon,
    label: 'Renewal',
    description: 'Fires when a contract enters its auto-renewal or termination-notice window, so it doesn’t lapse silently.',
    accent: 'text-blue-600 bg-blue-50 dark:bg-blue-950/30',
  },
  {
    icon: ShieldCheckIcon,
    label: 'Compliance Pass',
    description: 'Fires when a scheduled compliance check confirms a contract still matches playbook policy.',
    accent: 'text-green-600 bg-green-50 dark:bg-green-950/30',
  },
  {
    icon: ShieldAlertIcon,
    label: 'Compliance Fail',
    description: 'Fires when a compliance check finds a clause has drifted from policy and needs review.',
    accent: 'text-destructive bg-destructive/10',
  },
];

interface ObligationsEmptyStateProps {
  hasActiveFilters: boolean;
  onClearFilters: () => void;
  onRunMonitor: () => void;
  isRunning: boolean;
}

export function ObligationsEmptyState({
  hasActiveFilters,
  onClearFilters,
  onRunMonitor,
  isRunning,
}: ObligationsEmptyStateProps) {
  if (hasActiveFilters) {
    return (
      <div className="flex flex-col items-center gap-3 py-16 text-center">
        <p className="text-sm text-muted-foreground">No alerts match current filters.</p>
        <Button size="sm" variant="outline" onClick={onClearFilters}>
          Clear filters
        </Button>
      </div>
    );
  }

  return (
    <div className="mx-auto flex max-w-2xl flex-col items-center gap-6 py-12 text-center">
      <div className="flex size-14 items-center justify-center rounded-full bg-primary/10">
        <RadarIcon className="size-7 text-primary" />
      </div>

      <div className="space-y-1.5">
        <h3 className="text-base font-semibold">No alerts right now</h3>
        <p className="mx-auto max-w-md text-sm text-muted-foreground">
          The monitor continuously scans every contract in the portfolio for obligations that
          need attention. When it finds one, it shows up here as an alert you can act on and
          acknowledge.
        </p>
      </div>

      <div className="grid w-full grid-cols-1 gap-2.5 sm:grid-cols-2">
        {ALERT_TYPE_EXPLAINERS.map(({ icon: Icon, label, description, accent }) => (
          <div
            key={label}
            className="flex items-start gap-2.5 rounded-lg border border-border bg-card p-3 text-left"
          >
            <div className={cn('flex size-7 shrink-0 items-center justify-center rounded-md', accent)}>
              <Icon className="size-3.5" />
            </div>
            <div>
              <p className="text-xs font-medium">{label}</p>
              <p className="mt-0.5 text-[11px] leading-snug text-muted-foreground">{description}</p>
            </div>
          </div>
        ))}
      </div>

      <Button onClick={onRunMonitor} disabled={isRunning} size="sm" className="mt-1">
        {isRunning ? 'Running monitor…' : 'Run Monitor now'}
      </Button>
      <p className="text-[11px] text-muted-foreground">
        Monitor checks run automatically, but you can trigger one on demand at any time.
      </p>
    </div>
  );
}
