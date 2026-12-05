'use client';

import { useEffect, useRef, useState } from 'react';
import { Check, ChevronDown, Search } from 'lucide-react';
import type { ServiceInfo } from '@/lib/types';
import { useLang } from '@/lib/i18n';

// The service card's own name, rendered as a searchable picker — the same
// interaction the backend installer uses for its model lists
// (installer-section.tsx ModelPicker): click the box, every configured service
// is listed, type to narrow, click one and the card is refilled with it.
// This replaces the old standalone "Service:" <select> row, which cost a row
// of height and forced you to look away from the card to change what it showed.
//
// The parent owns the selected key (page.tsx), so the picker is stateless
// about *which* service is current: the card always reflects the parent's
// choice, and the choice is sticky — nothing here snaps it back to whatever
// happens to be running.
export function ServiceNamePicker({
  services,
  activeKey,
  onSelect,
}: {
  services: Record<string, ServiceInfo>;
  activeKey: string;
  onSelect: (key: string) => void;
}) {
  const { t } = useLang();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const ref = useRef<HTMLDivElement>(null);

  // Close on outside click / Escape, exactly like the installer pickers.
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const active = services[activeKey];

  // Which backend serves a service, spelled the way the installer section
  // spells it. The service `name` from services.json is built from the model
  // filename plus the backend in parentheses ("Qwen3.8-27B-UD-IQ3_XXS.gguf
  // (llama.cpp)"), and the picker rows also printed the model separately — so
  // the filename showed up twice in one line and the backend was the only part
  // you could not read at a glance. Rows and the closed title now lead with the
  // backend label, then the file name, then the port.
  const BACKEND_LABEL: Record<string, string> = {
    vllm: 'vLLM',
    lmstudio: 'LM Studio',
    llama_cpp: 'llama.cpp',
    ollama: 'Ollama',
    radiance: 'Radiance',
    paiton: 'Paiton',
    strata: 'Strata',
  };
  const backendLabel = (s?: ServiceInfo) => {
    const l = s?.loader ?? '';
    return BACKEND_LABEL[l] ?? (l ? l.replace(/_/g, ' ') : '');
  };
  // full_name carries the on-disk file (…gguf) where model carries a repo id
  // for vLLM, so prefer model and fall back to the name.
  const fileName = (s?: ServiceInfo) => (s ? s.model || s.full_name || s.name : '');

  // Running first, then the rest in key order — so the list leads with the
  // service the card would have defaulted to on load.
  const keys = Object.keys(services).sort((a, b) => {
    const ra = services[a].status === 'running' ? 0 : 1;
    const rb = services[b].status === 'running' ? 0 : 1;
    return ra !== rb ? ra - rb : a.localeCompare(b);
  });

  const q = query.trim().toLowerCase();
  const filtered = keys.filter((k) => {
    if (!q) return true;
    const s = services[k];
    return (
      k.toLowerCase().includes(q) ||
      s.name.toLowerCase().includes(q) ||
      backendLabel(s).toLowerCase().includes(q) ||
      (s.model || '').toLowerCase().includes(q) ||
      (s.full_name || '').toLowerCase().includes(q) ||
      (s.loader || '').toLowerCase().includes(q) ||
      String(s.port).includes(q)
    );
  });

  const dot = (status: ServiceInfo['status']) =>
    status === 'running'
      ? 'bg-emerald-500'
      : status === 'error'
        ? 'bg-destructive'
        : 'bg-muted-foreground/40';

  // No i18n key exists for the "error" state anywhere in the UI, so the
  // tooltip falls back to the stopped wording for it; the red dot carries it.
  const stateWord = (s: ServiceInfo) =>
    s.status === 'running' ? t('sd.running') : t('sd.stopped');

  // Text tone carries the same information as the dot: a service with its
  // model resident reads bright, a stopped / unloaded one reads dim. That's
  // what let the Running/Stopped badge leave the card — a scan of the title
  // and of this list shows what is actually serving without reading a label.
  const tone = (status: ServiceInfo['status']) =>
    status === 'running' ? 'text-foreground' : 'text-muted-foreground/70';

  // Same look as the other header dropdowns (~26px tall, text-xs, bordered
  // bg-background box) but wide — 370px on a 429px card, leaving the far
  // right corner to the absolutely-positioned expand chevron. The file
  // name truncates; the dropdown lists every service in full.
  return (
    <div className="relative w-[370px] max-w-full min-w-0" ref={ref}>
      {/* Closed state: the card title IS the control. Click it and the list
          of all services opens under the name. */}
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        title={t('page.serviceLabel')}
        className="flex h-[26px] w-full min-w-0 items-center gap-1.5 rounded-md border border-border bg-background px-2 text-left transition-colors hover:bg-accent/60"
      >
        <span className={`h-2 w-2 shrink-0 rounded-full ${dot(active?.status ?? 'stopped')}`} />
        <span className={`shrink-0 text-xs font-bold font-display tracking-tight ${tone(active?.status ?? 'stopped')}`}>
          {backendLabel(active) || active?.name || activeKey}
        </span>
        <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-muted-foreground">
          {fileName(active)}
        </span>
        {active ? (
          <span className="shrink-0 font-mono text-[11px] text-muted-foreground/80">:{active.port}</span>
        ) : null}
        <ChevronDown
          className={`h-3 w-3 shrink-0 text-muted-foreground transition-transform ${open ? 'rotate-180' : ''}`}
        />
      </button>

      {open && (
        <div className="absolute left-0 top-full z-50 mt-1 w-[min(440px,80vw)] overflow-hidden rounded-md border border-border bg-popover text-popover-foreground shadow-lg">
          <div className="relative border-b border-border/60 p-1.5">
            <Search className="pointer-events-none absolute left-3.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
            {/* Placeholder/empty text stay in English for now, matching the
                installer pickers, which are also untranslated. */}
            <input
              autoFocus
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search services…"
              className="w-full rounded-md border border-border bg-background py-1.5 pl-7 pr-2 text-sm focus:outline-none focus:ring-1 focus:ring-primary"
            />
          </div>
          <div className="max-h-72 overflow-y-auto p-1">
            {filtered.length === 0 && (
              <div className="px-3 py-2 text-xs text-muted-foreground">No services match “{query}”</div>
            )}
            {filtered.map((k) => {
              const s = services[k];
              return (
                <button
                  key={k}
                  type="button"
                  onClick={() => {
                    onSelect(k);
                    setOpen(false);
                  }}
                  title={`${s.name} — ${stateWord(s)}`}
                  className={`flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-sm transition-colors hover:bg-accent ${
                    k === activeKey ? 'bg-accent/70' : ''
                  }`}
                >
                  <span className={`h-2 w-2 shrink-0 rounded-full ${dot(s.status)}`} />
                  <span className={`shrink-0 font-medium ${tone(s.status)}`}>{backendLabel(s) || s.name}</span>
                  <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-muted-foreground">
                    {fileName(s)}
                  </span>
                  <span className="shrink-0 font-mono text-[11px] text-muted-foreground">:{s.port}</span>
                  {k === activeKey && <Check className="h-3.5 w-3.5 shrink-0 text-primary" />}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
