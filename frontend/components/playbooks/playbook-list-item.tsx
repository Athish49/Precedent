'use client';

import { Trash2Icon, ListIcon } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { usePlaybookRules } from '@/lib/api/hooks';
import type { Playbook } from '@/lib/api/types';
import { cn } from '@/lib/utils';

interface PlaybookListItemProps {
  playbook: Playbook;
  selected: boolean;
  onSelect: () => void;
  onDelete: () => void;
}

export function PlaybookListItem({ playbook, selected, onSelect, onDelete }: PlaybookListItemProps) {
  // Rule count isn't on the list payload (see NEEDED CHANGES) — reuse the
  // same hook/query key the detail pane uses, so this and the detail view
  // share one cache entry and both invalidate together on rule mutations.
  const rulesQuery = usePlaybookRules(playbook.id);
  const ruleCount = rulesQuery.data?.length;

  return (
    <div
      onClick={onSelect}
      className={cn(
        'group flex cursor-pointer items-start justify-between gap-2 border-b border-border/50 px-3 py-2.5 hover:bg-muted/40',
        selected && 'bg-primary/10'
      )}
    >
      <div className="min-w-0 flex-1">
        <p className="line-clamp-2 text-sm font-medium leading-snug" title={playbook.name}>
          {playbook.name}
        </p>
        <div className="mt-1 flex flex-wrap items-center gap-1.5">
          <Badge variant="secondary" className="text-[10px]">{playbook.practice_area.toUpperCase()}</Badge>
          <span className="text-[10px] text-muted-foreground" title="Priority used to break ties between overlapping playbooks">
            Priority {playbook.precedence}
          </span>
          <span className="flex items-center gap-0.5 text-[10px] text-muted-foreground">
            <ListIcon className="size-3" />
            {ruleCount === undefined ? '…' : `${ruleCount} rule${ruleCount === 1 ? '' : 's'}`}
          </span>
        </div>
      </div>
      <button
        type="button"
        onClick={(e) => { e.stopPropagation(); onDelete(); }}
        className="shrink-0 rounded p-1 text-destructive opacity-0 hover:bg-destructive/10 group-hover:opacity-100"
        aria-label="Delete playbook"
      >
        <Trash2Icon className="size-3.5" />
      </button>
    </div>
  );
}
