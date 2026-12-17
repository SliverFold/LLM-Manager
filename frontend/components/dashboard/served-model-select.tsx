'use client';

// ServedModelSelect (0.5.537): a select over the models the LiteLLM gateway
// actually serves. Gateway model ids are 'svc-<service key>' (the same naming
// the gateway config uses), and labels are the human service names from
// /api/services. Any UI that references models (pairing defaults, future key
// scoping) should share this list — one source of truth, not free-text typing.
//
// 0.5.542: custom listbox — a native <select> popup ignores theming under
// QtWebEngine (white box with a black inner control, unreadable).

import { useEffect, useRef, useState } from 'react';
import { Check, ChevronDown } from 'lucide-react';
import { useLang } from '@/lib/i18n';

export interface ModelOption {
  id: string;     // gateway model id the client will type ('svc-...')
  label: string;  // human name from the services registry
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
              <span className="min-w-0 flex-1 truncate">{o.label || o.id}</span>
              {selected === o.id && <Check className="h-3.5 w-3.5 shrink-0 text-emerald-500" />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
