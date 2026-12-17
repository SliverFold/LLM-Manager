'use client';

// Card section (0.5.556): a NAMED, collapsible block inside a dashboard card
// body. The Network card grew into the remote-access hub — gateway installer,
// Tailscale Serve, Model access keys, LAN peer discovery — and by 0.5.555 the
// peer block had no header at all: just rows and a pairing input sitting under
// everything else, so 'where do I see other Managers?' meant scrolling to the
// bottom of a card whose middle is ~150 lines of serve and key rows.
//
// Every section of that card now uses this component: a small header row
// (icon + name + whatever status chips the section owns + chevron on the far
// edge), body rendered only while open. Same chevron grammar as the card-level
// CollapsibleCard, one size down, so a collapsed section reads as
// 'card within the card' rather than competing with the card title.
//
// Open/closed state is persisted per section (useSectionOpen) — the whole point
// of sectioning is that someone who only ever uses Model access can park the
// other two closed and have it stay parked across reloads.

import { useEffect, useState, type ReactNode } from 'react';
import { ChevronDown } from 'lucide-react';

const lsGet = (k: string, d = '') => { try { return localStorage.getItem(k) ?? d; } catch { return d; } };
const lsSet = (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } };

// Persisted section state. key must be stable and unique across the dashboard
// (namespaced 'dashboard.section.<key>').
export function useSectionOpen(key: string, defaultOpen = true) {
  const storageKey = `dashboard.section.${key}`;
  const [open, setOpen] = useState(() => lsGet(storageKey, defaultOpen ? '1' : '0') === '1');
  useEffect(() => { lsSet(storageKey, open ? '1' : '0'); }, [storageKey, open]);
  return [open, setOpen] as const;
}

export function CardSection({
  icon,
  title,
  badges,
  open,
  onToggle,
  note,
  children,
}: {
  icon?: ReactNode;
  title: ReactNode;
  // Status chips that belong to the section (running/hostname/count) — they
  // stay visible while collapsed, which is what makes collapsing useful.
  badges?: ReactNode;
  open: boolean;
  onToggle: () => void;
  // Optional hover note on the header row (same HoverNote used at card level).
  note?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="min-w-0 py-1.5 border-b border-border">
      <div
        role="button"
        tabIndex={0}
        aria-expanded={open}
        onClick={onToggle}
        onKeyDown={e => {
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onToggle(); }
        }}
        className="flex min-w-0 cursor-pointer select-none flex-wrap items-center gap-2"
      >
        <span className="inline-flex min-w-0 items-center gap-1 text-[11px] font-medium text-foreground">
          {icon}
          {title}
        </span>
        {badges ? <span className="flex min-w-0 flex-wrap items-center gap-1.5">{badges}</span> : null}
        <span className="ml-auto flex shrink-0 items-center gap-1.5">
          {note}
          <ChevronDown className={`h-3.5 w-3.5 text-muted-foreground transition-transform ${open ? '' : '-rotate-90'}`} />
        </span>
      </div>
      {open && <div className="min-w-0 space-y-2">{children}</div>}
    </div>
  );
}
