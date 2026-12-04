import { BookOpenIcon, LayersIcon, ShieldAlertIcon, MessageSquareIcon } from 'lucide-react';

export function PlaybooksEmptyState() {
  return (
    <div className="flex h-full items-center justify-center p-8">
      <div className="max-w-md text-center">
        <div className="mx-auto mb-4 flex size-14 items-center justify-center rounded-full bg-primary/10 text-primary">
          <BookOpenIcon className="size-7" />
        </div>
        <h3 className="text-base font-semibold">Select a playbook to view its rules</h3>
        <p className="mt-1.5 text-sm text-muted-foreground">
          A playbook encodes how your team negotiates one kind of contract — a rule per clause type, with the
          language you ask for and how far you&apos;re willing to fall back.
        </p>
        <div className="mt-5 grid grid-cols-1 gap-2 text-left sm:grid-cols-3">
          <div className="rounded-lg border border-border p-3">
            <LayersIcon className="mb-1.5 size-4 text-muted-foreground" />
            <p className="text-xs font-semibold">Fallback ladders</p>
            <p className="text-[11px] text-muted-foreground">Preferred language, down through ranked fallbacks.</p>
          </div>
          <div className="rounded-lg border border-border p-3">
            <ShieldAlertIcon className="mb-1.5 size-4 text-muted-foreground" />
            <p className="text-xs font-semibold">Red lines</p>
            <p className="text-[11px] text-muted-foreground">Terms that block a deal or force escalation.</p>
          </div>
          <div className="rounded-lg border border-border p-3">
            <MessageSquareIcon className="mb-1.5 size-4 text-muted-foreground" />
            <p className="text-xs font-semibold">Objections</p>
            <p className="text-[11px] text-muted-foreground">Counterparty pushback and how to respond.</p>
          </div>
        </div>
      </div>
    </div>
  );
}
