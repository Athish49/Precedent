'use client';

import { useEffect, useRef } from 'react';
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs';
import { useWorkspace } from './workspace-context';
import { OverviewTab } from './tabs/overview-tab';
import { AnalysisTab } from './tabs/analysis-tab';
import { RedlinesTab } from './tabs/redlines-tab';
import { IntelligenceTab } from './tabs/intelligence-tab';
import { ObligationsTab } from './tabs/obligations-tab';
import { VersionsTab } from './tabs/versions-tab';

const TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'analysis', label: 'Analysis' },
  { id: 'redlines', label: 'Redlines' },
  { id: 'intelligence', label: 'Intelligence' },
  { id: 'obligations', label: 'Obligations' },
  { id: 'versions', label: 'Versions' },
] as const;

interface InspectorShellProps {
  contractId: string;
}

export function InspectorShell({ contractId }: InspectorShellProps) {
  const { activeTab, setActiveTab } = useWorkspace();
  const tabsScrollRef = useRef<HTMLDivElement>(null);

  // Base UI's `Tabs.List` can render horizontally scrolled (its intrinsic
  // content width exceeds the rail's), which can leave the active tab
  // (e.g. "Overview") out of view on first paint. Force it back to the
  // start so the active tab is always visible by default.
  useEffect(() => {
    tabsScrollRef.current?.scrollTo({ left: 0 });
  }, []);

  return (
    <div className="flex h-full flex-col overflow-hidden bg-background">
      <Tabs
        value={activeTab}
        onValueChange={setActiveTab}
        className="flex h-full flex-col gap-0"
      >
        <div ref={tabsScrollRef} className="shrink-0 overflow-x-auto border-b border-border">
          <TabsList
            variant="line"
            className="h-auto w-full justify-start rounded-none px-2 py-0"
          >
            {TABS.map((tab) => (
              <TabsTrigger key={tab.id} value={tab.id} className="shrink-0 py-2 text-xs">
                {tab.label}
              </TabsTrigger>
            ))}
          </TabsList>
        </div>

        {/* `keepMounted` — these panels hold local state (a generated
            summary, a Q&A thread, in-progress filters) that a lawyer would
            reasonably expect to survive a tab switch. Base UI unmounts
            inactive panels by default, which silently discarded that state. */}
        <div className="min-h-0 flex-1 overflow-hidden">
          <TabsContent value="overview" keepMounted className="h-full overflow-y-auto p-3">
            <OverviewTab contractId={contractId} />
          </TabsContent>
          <TabsContent value="analysis" keepMounted className="h-full overflow-y-auto p-3">
            <AnalysisTab contractId={contractId} />
          </TabsContent>
          <TabsContent value="redlines" keepMounted className="h-full overflow-y-auto p-3">
            <RedlinesTab contractId={contractId} />
          </TabsContent>
          <TabsContent value="intelligence" keepMounted className="h-full overflow-y-auto">
            <IntelligenceTab contractId={contractId} />
          </TabsContent>
          <TabsContent value="obligations" keepMounted className="h-full overflow-y-auto p-3">
            <ObligationsTab contractId={contractId} />
          </TabsContent>
          <TabsContent value="versions" keepMounted className="h-full overflow-y-auto p-3">
            <VersionsTab contractId={contractId} />
          </TabsContent>
        </div>
      </Tabs>
    </div>
  );
}
