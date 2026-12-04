import { HeroStats } from '@/components/home/hero-stats';
import { ActionQueuePanel } from '@/components/home/action-queue-panel';
import { RenewalsPanel } from '@/components/home/renewals-panel';
import { ActivityPanel } from '@/components/home/activity-panel';
import { RiskPanel } from '@/components/home/risk-panel';
import { ValuePanel } from '@/components/home/value-panel';

export default function HomePage() {
  return (
    <div className="space-y-6 p-6">
      <div>
        <h1 className="text-lg font-semibold">Home</h1>
        <p className="text-sm text-muted-foreground">Where the portfolio stands and what needs action today.</p>
      </div>

      <HeroStats />

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <ActionQueuePanel />
        <RiskPanel />
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <RenewalsPanel />
        <ActivityPanel />
        <ValuePanel />
      </div>
    </div>
  );
}
