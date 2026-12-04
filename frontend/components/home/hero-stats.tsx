'use client';

import { useRouter } from 'next/navigation';
import { AlertTriangle, ArrowUpCircle, ShieldCheck, CalendarClock } from 'lucide-react';
import { usePortfolioRisk, useReviewRuns, useAlerts, useRenewals } from '@/lib/api/hooks';
import { cn } from '@/lib/utils';

function StatTile({
  icon: Icon,
  label,
  value,
  sublabel,
  tone = 'neutral',
  onClick,
}: {
  icon: React.ComponentType<{ className?: string }>;
  label: string;
  value: React.ReactNode;
  sublabel: string;
  tone?: 'neutral' | 'critical' | 'warning' | 'good';
  onClick?: () => void;
}) {
  const toneClasses: Record<string, string> = {
    neutral: 'text-foreground',
    critical: 'text-destructive',
    warning: 'text-amber-700 dark:text-amber-400',
    good: 'text-emerald-700 dark:text-emerald-400',
  };
  const iconToneClasses: Record<string, string> = {
    neutral: 'text-muted-foreground',
    critical: 'text-destructive',
    warning: 'text-amber-600 dark:text-amber-400',
    good: 'text-emerald-600 dark:text-emerald-400',
  };

  return (
    <button
      type="button"
      onClick={onClick}
      disabled={!onClick}
      className={cn(
        'flex flex-1 flex-col gap-1.5 rounded-xl border border-border bg-card p-5 text-left shadow-sm transition-colors',
        onClick && 'hover:border-foreground/20 hover:bg-muted/40 cursor-pointer',
      )}
    >
      <div className="flex items-center gap-2">
        <Icon className={cn('size-4', iconToneClasses[tone])} />
        <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">{label}</span>
      </div>
      <span className={cn('text-3xl font-bold tabular-nums', toneClasses[tone])}>{value}</span>
      <span className="text-xs text-muted-foreground">{sublabel}</span>
    </button>
  );
}

function StatTileSkeleton() {
  return (
    <div className="flex flex-1 flex-col gap-2 rounded-xl border border-border bg-card p-5 shadow-sm">
      <div className="h-3 w-20 animate-pulse rounded bg-muted" />
      <div className="h-8 w-12 animate-pulse rounded bg-muted" />
      <div className="h-3 w-28 animate-pulse rounded bg-muted" />
    </div>
  );
}

export function HeroStats() {
  const router = useRouter();
  const risk = usePortfolioRisk();
  const runs = useReviewRuns();
  const alerts = useAlerts({ acknowledged: false });
  const renewals = useRenewals();

  const escalatedCount = (runs.data ?? []).filter((r) => r.gate_decision === 'escalated').length;
  const totalRuns = (runs.data ?? []).length;

  const actionableAlerts = (alerts.data ?? []).filter((a) => a.alert_type !== 'compliance_pass');
  const complianceFailCount = actionableAlerts.filter((a) => a.alert_type === 'compliance_fail').length;

  // `useRenewals` back-fills a missing `days_remaining` from `expiry_date`,
  // and `new Date(null)` resolves to the Unix epoch rather than "invalid" —
  // so a row with neither field set would otherwise compute as ~20,000 days
  // overdue. Require a real `expiry_date` before counting a row as due.
  const dueRenewals = (renewals.data ?? []).filter(
    (r) =>
      !!r.expiry_date &&
      typeof r.days_remaining === 'number' &&
      !Number.isNaN(r.days_remaining) &&
      r.days_remaining <= 30,
  ).length;

  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
      {risk.isLoading ? (
        <StatTileSkeleton />
      ) : (
        <StatTile
          icon={AlertTriangle}
          label="Needs review"
          value={risk.data?.contracts_high_severity ?? 0}
          sublabel={
            risk.data
              ? `high-severity, of ${risk.data.total_contracts} analyzed`
              : 'Unable to load'
          }
          tone={(risk.data?.contracts_high_severity ?? 0) > 0 ? 'critical' : 'good'}
          onClick={() => router.push('/analytics')}
        />
      )}

      {runs.isLoading ? (
        <StatTileSkeleton />
      ) : (
        <StatTile
          icon={ArrowUpCircle}
          label="Escalated runs"
          value={escalatedCount}
          sublabel={totalRuns ? `of ${totalRuns} review runs — none auto-applied` : 'No runs yet'}
          tone={escalatedCount > 0 ? 'warning' : 'good'}
          onClick={() => router.push('/automations')}
        />
      )}

      {alerts.isLoading ? (
        <StatTileSkeleton />
      ) : (
        <StatTile
          icon={ShieldCheck}
          label="Compliance issues"
          value={complianceFailCount}
          sublabel={complianceFailCount > 0 ? 'open compliance failures' : 'No open compliance failures'}
          tone={complianceFailCount > 0 ? 'critical' : 'good'}
          onClick={() => router.push('/obligations')}
        />
      )}

      {renewals.isLoading ? (
        <StatTileSkeleton />
      ) : (
        <StatTile
          icon={CalendarClock}
          label="Renewals due"
          value={dueRenewals}
          sublabel="within 30 days, including overdue"
          tone={dueRenewals > 0 ? 'warning' : 'good'}
          onClick={() => router.push('/analytics')}
        />
      )}
    </div>
  );
}
