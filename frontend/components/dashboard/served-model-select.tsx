'use client';

// ServedModelSelect (0.5.537): a select over the models the LiteLLM gateway
// actually serves. Gateway model ids are 'svc-<service key>' (the same naming
// the gateway config uses), and labels are the human service names from
// /api/services. Any UI that references models (pairing defaults, future key
// scoping) should share this list — one source of truth, not free-text typing.
//
// 0.5.542: custom listbox — a native <select> popup ignores theming under
// QtWebEngine (white box with a black inner control, unreadable).
//
// 0.5.572: options carry an optional `sub` — one short metadata line
// (quant-bearing model string · served id/file · :port) rendered under the
// label in the open list. A readable name is only an improvement if the
// quant and the file stay one glance away; the closed button keeps showing
// just the label. Options come from GET /api/chat/models (ServedModelRow),
// whose row shape and sub-builder are exported here so every picker fed from
// that endpoint spells the detail the same way.

import { useEffect, useRef, useState } from 'react';
import { Check, ChevronDown } from 'lucide-react';
import { useLang } from '@/lib/i18n';

export interface ModelOption {
  id: string;     // what this picker sends (a readable route name, or the
                  // internal 'svc-...' when scoping a key — see the panel)
  label: string;  // human name (card label / endpoint name)
  sub?: string;   // one short metadata line under the label
}

// One row of GET /api/chat/models (0.5.572): a live gateway route, or a
// saved-but-stopped card, with the metadata that makes a name mean something.
export interface ServedModelRow {
  id: string;         // the readable name a client types (cloud rows: 'cloud-<ep>')
  internal?: string;  // stable 'svc-<card key>' (cloud rows: same as id)
  kind?: string;      // 'service' | 'cloud'
  label?: string;     // card / endpoint name
  model?: string;     // model string — carries the quant token
  served?: string;    // id the engine answers with (the file name on a GGUF card)
  files?: string[];
  loader?: string;
  port?: number | string | null;
  card?: string;      // services-registry key this row came from
  endpoint?: string;  // cloud endpoint id
  running?: boolean;
}

// The one-glance metadata line: quant-bearing model string, the id/file the
// engine answers with, and the port. A cloud row has no port or file — just
// the model string.
export function chatModelSub(m: ServedModelRow): string {
  return [
    m.model || '',
    m.served || (m.files || []).join(' · '),
    m.port ? `:${m.port}` : '',
  ].filter(Boolean).join(' · ');
}

export function ServedModelSelect({ options, selected, onSelect, anyLabel }: {
  options: ModelOption[];
  selected: string;
  onSelect: (id: string) => void;
  anyLabel?: string;
}) {
  const { t } = useLang();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, [open]);
  const cur = options.find(o => o.id === selected);
  const itemCls = 'flex w-full items-center justify-between gap-2 rounded-sm px-2 py-1.5 text-left text-[11px] hover:bg-accent hover:text-accent-foreground';
  return (
    <div className="relative min-w-0 max-w-[16rem] flex-1" ref={ref}>
      <button type="button" aria-label={t('ma.models')} onClick={() => setOpen(o => !o)}
              className="flex h-7 w-full items-center gap-1.5 rounded-md border border-border bg-background px-1.5 text-[11px] text-foreground hover:bg-muted">
        <span className="min-w-0 flex-1 truncate text-left">
          {cur ? (cur.label || cur.id) : (anyLabel ?? t('model.any'))}
        </span>
        <ChevronDown className="h-3 w-3 shrink-0 text-muted-foreground" />
      </button>
      {open && (
        <div className="absolute left-0 top-full z-50 mt-1 w-full min-w-[12rem] max-h-56 overflow-y-auto rounded-md border border-border bg-popover p-1 shadow-lg">
          <button type="button" className={itemCls}
                  onClick={() => { onSelect(''); setOpen(false); }}>
            <span className="min-w-0 flex-1 truncate">{anyLabel ?? t('model.any')}</span>
            {!selected && <Check className="h-3.5 w-3.5 shrink-0 text-emerald-500" />}
          </button>
          {options.map(o => (
            <button key={o.id} type="button" className={itemCls}
                    onClick={() => { onSelect(o.id); setOpen(false); }}>
              <span className="min-w-0 flex-1">
                <span className="block truncate">{o.label || o.id}</span>
                {o.sub && (
                  <span className="block truncate text-[10px] text-muted-foreground">{o.sub}</span>
                )}
              </span>
              {selected === o.id && <Check className="h-3.5 w-3.5 shrink-0 text-emerald-500" />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
