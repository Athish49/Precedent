'use client';

import { useState } from 'react';
import {
  ChevronRightIcon,
  ChevronDownIcon,
  PencilIcon,
  Trash2Icon,
  UserCheckIcon,
  SlidersHorizontalIcon,
  MessageSquareIcon,
  FlaskConicalIcon,
  ShieldAlertIcon,
  AlertTriangleIcon,
  ScaleIcon,
} from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { cn } from '@/lib/utils';
import type { PlaybookRule, RulePosition, Zone } from '@/lib/api/types';

// Zone color tokens, matching the green/amber/red convention already used
// for redlines and obligations elsewhere in the app (see
// components/workspace/tabs/redlines-tab.tsx and obligations-tab.tsx).
const ZONE_CLASSES: Record<string, string> = {
  green: 'border-green-200 bg-green-50 text-green-800 dark:border-green-900 dark:bg-green-950/40 dark:text-green-300',
  yellow: 'border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-300',
  red: 'border-red-200 bg-red-50 text-red-800 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300',
};
const ZONE_DOT: Record<string, string> = {
  green: 'bg-green-500',
  yellow: 'bg-amber-500',
  red: 'bg-red-500',
};

function zoneClass(zone?: string | null) {
  return ZONE_CLASSES[zone ?? ''] ?? 'border-border bg-muted/40 text-foreground';
}

function getPreferred(rule: PlaybookRule): RulePosition | undefined {
  const positions = rule.positions ?? [];
  return positions.find((p) => p.kind === 'preferred') ?? positions.find((p) => p.rung === 0);
}
function getVariants(rule: PlaybookRule): RulePosition[] {
  return (rule.positions ?? []).filter((p) => p.kind === 'acceptable_variant');
}
function getFallbacks(rule: PlaybookRule): RulePosition[] {
  return (rule.positions ?? [])
    .filter((p) => p.kind === 'fallback')
    .sort((a, b) => (a.rung ?? 0) - (b.rung ?? 0));
}

function PositionStep({
  position,
  stepLabel,
  indent = 0,
}: {
  position: RulePosition;
  stepLabel: string;
  indent?: number;
}) {
  return (
    <div className="flex gap-3" style={{ marginLeft: indent }}>
      <div className="flex shrink-0 flex-col items-center pt-0.5">
        <span className={cn('flex size-5 items-center justify-center rounded-full text-[10px] font-semibold', ZONE_DOT[position.zone as string] ?? 'bg-muted-foreground', 'text-white')}>
          {stepLabel}
        </span>
      </div>
      <div className={cn('mb-2 flex-1 rounded-md border p-2.5 text-xs', zoneClass(position.zone))}>
        <div className="mb-1 flex items-center justify-between gap-2">
          <p className="font-semibold">{position.label}</p>
          {position.approver_role_id && (
            <span className="flex items-center gap-1 text-[10px] font-medium opacity-80" title="Requires approver sign-off">
              <UserCheckIcon className="size-3" /> Needs approval
            </span>
          )}
        </div>
        {position.summary && <p className="mb-1 opacity-90">{position.summary}</p>}
        <p className="leading-relaxed opacity-80">{position.language}</p>
        {position.give_get && (
          <p className="mt-1.5 border-t border-current/20 pt-1 text-[11px] opacity-80">
            <span className="font-semibold">Give/get: </span>
            {position.give_get}
          </p>
        )}
        {position.internal_note && (
          <p className="mt-1 text-[11px] italic opacity-70">
            <span className="font-semibold not-italic">Internal note: </span>
            {position.internal_note}
          </p>
        )}
      </div>
    </div>
  );
}

function CountChip({ icon: Icon, count, label }: { icon: React.ElementType; count: number; label: string }) {
  if (count === 0) return null;
  return (
    <span className="inline-flex items-center gap-1 rounded-full border border-border bg-muted/40 px-2 py-0.5 text-[10px] text-muted-foreground" title={label}>
      <Icon className="size-3" />
      {count} {label}
    </span>
  );
}

interface RuleCardProps {
  rule: PlaybookRule;
  defaultExpanded?: boolean;
  onEdit: () => void;
  onDelete: () => void;
}

export function RuleCard({ rule, defaultExpanded, onEdit, onDelete }: RuleCardProps) {
  const [expanded, setExpanded] = useState(!!defaultExpanded);
  const preferred = getPreferred(rule);
  const variants = getVariants(rule);
  const fallbacks = getFallbacks(rule);
  const rungCount = fallbacks.length + (preferred ? 1 : 0);

  return (
    <div className="rounded-lg border border-border">
      <div className="flex items-start gap-2 px-3 py-2.5">
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="mt-0.5 shrink-0 rounded p-0.5 text-muted-foreground hover:bg-muted"
          aria-label={expanded ? 'Collapse rule' : 'Expand rule'}
        >
          {expanded ? <ChevronDownIcon className="size-4" /> : <ChevronRightIcon className="size-4" />}
        </button>
        <button type="button" onClick={() => setExpanded((v) => !v)} className="min-w-0 flex-1 cursor-pointer text-left">
          <div className="flex flex-wrap items-center gap-1.5">
            <p className="text-sm font-semibold">{rule.title || rule.clause_type}</p>
            {rule.title && <span className="text-xs text-muted-foreground">({rule.clause_type})</span>}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            {rule.required && <Badge variant="default">Required</Badge>}
            {rule.negotiable === false && <Badge variant="outline">Non-negotiable</Badge>}
            {rule.needs_human_judgment && (
              <Badge variant="outline" className="gap-1">
                <AlertTriangleIcon className="size-3" /> Needs judgment
              </Badge>
            )}
            <Badge variant="secondary" className="gap-1">
              <ScaleIcon className="size-3" /> Risk {rule.risk_weight.toFixed(0)}/10
            </Badge>
            {rungCount > 0 && <Badge variant="outline">{rungCount} rung ladder</Badge>}
            {!expanded && (
              <>
                <CountChip icon={SlidersHorizontalIcon} count={rule.parameters?.length ?? 0} label="params" />
                <CountChip icon={MessageSquareIcon} count={rule.objections?.length ?? 0} label="objections" />
                <CountChip icon={ShieldAlertIcon} count={rule.red_lines?.length ?? 0} label="red lines" />
                <CountChip icon={FlaskConicalIcon} count={rule.test_cases?.length ?? 0} label="tests" />
              </>
            )}
          </div>
          {!expanded && rule.position_summary && (
            <p className="mt-1 line-clamp-1 text-xs text-muted-foreground">{rule.position_summary}</p>
          )}
        </button>
        <div className="flex shrink-0 gap-1">
          <button type="button" onClick={onEdit} className="rounded p-1.5 hover:bg-muted" aria-label="Edit rule">
            <PencilIcon className="size-3.5" />
          </button>
          <button type="button" onClick={onDelete} className="rounded p-1.5 text-destructive hover:bg-destructive/10" aria-label="Delete rule">
            <Trash2Icon className="size-3.5" />
          </button>
        </div>
      </div>

      {expanded && (
        <div className="border-t border-border px-3 py-3">
          {(rule.position_summary || rule.risk_rationale) && (
            <div className="mb-3 space-y-1.5 text-xs">
              {rule.position_summary && <p>{rule.position_summary}</p>}
              {rule.risk_rationale && (
                <p className="rounded-md bg-muted/40 p-2 text-muted-foreground">
                  <span className="font-semibold text-foreground">Why it matters: </span>
                  {rule.risk_rationale}
                </p>
              )}
            </div>
          )}

          {/* Position ladder: preferred at the top, fallbacks stepping down
              in the order they're offered. This is the negotiation ladder a
              lawyer actually works from in a live deal. */}
          <div className="mb-3">
            <p className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
              Negotiating ladder
            </p>
            {preferred ? (
              <PositionStep position={preferred} stepLabel="P" />
            ) : (
              <p className="mb-2 text-xs text-muted-foreground">No preferred position recorded.</p>
            )}
            {fallbacks.map((f, i) => (
              <PositionStep key={f.id} position={f} stepLabel={String(i + 1)} indent={Math.min((i + 1) * 10, 40)} />
            ))}
            {fallbacks.length === 0 && (
              <p className="ml-8 text-xs text-muted-foreground">No fallback rungs — this is a take-it-or-leave-it position.</p>
            )}
          </div>

          {variants.length > 0 && (
            <div className="mb-3">
              <p className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
                Acceptable variants ({variants.length})
              </p>
              <div className="space-y-1.5">
                {variants.map((v) => (
                  <div key={v.id} className={cn('rounded-md border p-2 text-xs', zoneClass(v.zone))}>
                    <p className="font-medium">{v.label}</p>
                    {v.summary && <p className="opacity-80">{v.summary}</p>}
                  </div>
                ))}
              </div>
            </div>
          )}

          {rule.red_lines?.length > 0 && (
            <div className="mb-3">
              <p className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
                Red lines ({rule.red_lines.length})
              </p>
              <div className="space-y-1.5">
                {rule.red_lines.map((rl) => (
                  <div key={rl.id} className="rounded-md border border-red-200 bg-red-50 p-2 text-xs text-red-800 dark:border-red-900 dark:bg-red-950/30 dark:text-red-300">
                    <div className="flex items-center justify-between gap-2">
                      <p className="font-semibold">{rl.description}</p>
                      <Badge variant="destructive" className="shrink-0 text-[10px]">{rl.action}</Badge>
                    </div>
                    {rl.rationale && <p className="mt-0.5 opacity-80">{rl.rationale}</p>}
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 border-t border-border pt-2.5">
            <CountChip icon={SlidersHorizontalIcon} count={rule.parameters?.length ?? 0} label="params" />
            <CountChip icon={MessageSquareIcon} count={rule.objections?.length ?? 0} label="objections" />
            <CountChip icon={FlaskConicalIcon} count={rule.test_cases?.length ?? 0} label="tests" />
            {rule.source_ref && (
              <span className="text-[10px] text-muted-foreground" title={rule.source_ref}>
                Source: {rule.source_ref}
              </span>
            )}
            {rule.last_reviewed_at && (
              <span className="ml-auto text-[10px] text-muted-foreground">
                Last reviewed {rule.last_reviewed_at}
              </span>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export type { Zone };
