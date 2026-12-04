'use client';

import { useRouter } from 'next/navigation';
import { usePortfolioRisk } from '@/lib/api/hooks';
import { SeverityIndicator } from '@/components/primitives/severity-indicator';
import { Button } from '@/components/ui/button';
import { formatRiskScore } from '@/lib/utils';
import type { Severity } from '@/lib/api/types';
import { Panel, PanelSkeleton, PanelError } from './shared';

export function RiskPanel() {
  const router = useRouter();
  const { data, isLoading, error } = usePortfolioRisk();

  const breakdown = data
    ? ([
        { severity: 'high' as Severity, count: data.contracts_high_severity },
        { severity: 'medium' as Severity, count: data.contracts_medium_severity },
        { severity: 'low' as Severity, count: data.contracts_low_severity },
      ] as { severity: Severity; count: number }[])
    : [];

  return (
    <Panel title="Portfolio risk">
      {isLoading && <PanelSkeleton />}
      {error && <PanelError />}
      {data && (
        <div className="space-y-4">
          <div className="flex items-end gap-1.5">
            <span className="text-4xl font-bold tabular-nums">{data.total_contracts}</span>
            <span className="mb-1 text-sm text-muted-foreground">contracts analyzed</span>
          </div>
          <div className="space-y-1.5">
            {breakdown.map((d) => (
              <div key={d.severity} className="flex items-center gap-2 text-xs">
                <SeverityIndicator severity={d.severity} />
                <span className={d.count === 0 ? 'text-muted-foreground' : 'font-medium'}>
                  {d.count} contract{d.count === 1 ? '' : 's'}
                </span>
              </div>
            ))}
          </div>
          {formatRiskScore(data.avg_risk_score) && (
            <p className="text-xs text-muted-foreground">
              Average risk score across analyzed contracts: {formatRiskScore(data.avg_risk_score)}
            </p>
          )}
          <Button variant="outline" size="sm" className="w-full" onClick={() => router.push('/analytics')}>
            View full analytics →
          </Button>
        </div>
      )}
    </Panel>
  );
}
