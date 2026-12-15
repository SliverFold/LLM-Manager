'use client';

// One compaction control for every chat frontend the manager installs.
// Hermes + VCC live in the profile's config.yaml (edited through
// `hermes config set/unset`); Aider/Codex/OpenCode/OpenHands/OpenClaw each
// keep their own file, detected here and wired as the backend gains setters.
// Renders on the service card (under the context slider) and, compact, on
// installer cards.

import { useCallback, useEffect, useRef, useState } from 'react';
import { Button } from '@/components/ui/button';
import { HoverNote } from '@/components/dashboard/hover-note';
import { getApiUrl, readJson } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { toast } from 'sonner';
import { Check, ChevronDown, Info, Loader2 } from 'lucide-react';

interface HermesState { threshold: number; enabled: boolean; threshold_tokens: number | null; default_threshold: number; }
interface VccState { engine: string; active: boolean; idle_compaction: boolean; cold_cache_prune: boolean; budget_ratio: number; }
interface OtherState { present?: boolean; supported?: boolean; error?: string; }
interface CompactionState {
  profile: string;
  profiles: string[];
  hermes: HermesState;
  vcc: VccState;
  aider?: OtherState; codex?: OtherState; opencode?: OtherState; openhands?: OtherState; openclaw?: OtherState;
}

const EXTERNAL = ['aider', 'codex', 'opencode', 'openhands', 'openclaw'] as const;

export function CompactionControls({ serviceKey, compact, defaultTargets }: { serviceKey?: string; compact?: boolean; defaultTargets?: string[] }) {
  const { t } = useLang();
  const [state, setState] = useState<CompactionState | null>(null);
  const [targets, setTargets] = useState<string[]>(defaultTargets ?? ['hermes', 'vcc']);
  const [threshold, setThreshold] = useState<number>(0.9);
  const [off, setOff] = useState(false);
  const [busy, setBusy] = useState(false);
  const [loadErr, setLoadErr] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, [menuOpen]);

  const load = useCallback(async () => {
    try {
      const qs = serviceKey ? `?service=${encodeURIComponent(serviceKey)}` : '';
      const res = await fetch(getApiUrl(`/api/frontends/compaction${qs}`));
      const data = await readJson(res);
      if (res.ok && data) {
        const st = data as unknown as CompactionState;
        setState(st);
        setThreshold(st.hermes?.threshold ?? 0.9);
        setOff(!st.hermes?.enabled);
        setLoadErr(false);
      } else setLoadErr(true);
    } catch {
      setLoadErr(true);
    }
  }, [serviceKey]);

  useEffect(() => { load(); }, [load]);

  if (loadErr) return null;

  const toggleTarget = (slug: string) =>
    setTargets((cur) => (cur.includes(slug) ? cur.filter((x) => x !== slug) : [...cur, slug]));

  const apply = async (applyAll: boolean) => {
    if (!targets.length) return;
    setBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/frontends/compaction'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          targets,
          service: serviceKey,
          apply_all: applyAll,
          threshold: off ? null : threshold,
          enabled: !off,
          null_token_counters: true,
        }),
      });
      const data = await readJson(res);
      if (res.ok && data?.success) {
        toast.success(applyAll ? t('cmp.appliedAll') : t('cmp.applied'));
      } else {
        toast.error(t('cmp.failed'));
      }
      load();
    } catch {
      toast.error(t('cmp.failed'));
    } finally {
      setBusy(false);
    }
  };

  const chip = (slug: string, label: string, dim: boolean, supported: boolean) => (
    <button
      key={slug}
      type="button"
      onClick={() => supported && toggleTarget(slug)}
      disabled={!supported || busy}
      title={dim ? t('cmp.notInstalled') : supported ? undefined : t('cmp.soon')}
      className={`px-2 py-1 rounded-md border text-xs transition-colors ${
        targets.includes(slug)
          ? 'border-emerald-500/60 bg-emerald-500/10 text-emerald-500'
          : 'border-border text-muted-foreground'
      } ${dim || !supported ? 'opacity-45' : ''}`}
    >
      {label}
    </button>
  );

  return (
    <div className="mt-3 rounded-lg border border-border/60 bg-muted/30 p-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-medium text-muted-foreground">{t('cmp.title')}</span>
        <HoverNote
          label={<span className="text-muted-foreground"><Info className="h-3.5 w-3.5" /></span>}
          text={t('cmp.explain')}
        />
        {state && (
          <div className="flex flex-wrap items-center gap-1.5">
            {chip('hermes', 'Hermes', false, true)}
            {chip('vcc', `VCC${state.vcc.active ? '' : ' ✕'}`, !state.vcc.active, true)}
            {EXTERNAL.map((slug) => {
              const st = state[slug];
              return chip(slug, slug[0].toUpperCase() + slug.slice(1), !st?.present, !!st?.supported);
            })}
          </div>
        )}
        <div className="ml-auto flex items-center gap-1.5">
          {/* Custom listbox — a native <select> popup ignores theming under
              QtWebEngine (white box with a black inner control). */}
          <div className="relative" ref={menuRef}>
            <button type="button" disabled={busy} onClick={() => setMenuOpen((o) => !o)}
              className="flex h-7 items-center gap-1.5 rounded-md border border-border bg-muted/50 px-2 text-xs font-medium text-foreground hover:bg-muted">
              {off ? t('cmp.off') : `${Math.round(threshold * 100)}%`}
              <ChevronDown className="h-3 w-3 text-muted-foreground" />
            </button>
            {menuOpen && (
              <div className="absolute right-0 top-full z-50 mt-1 min-w-[120px] rounded-md border border-border bg-popover p-1 shadow-lg">
                {([['off', t('cmp.off')], ['0.5', '50%'], ['0.7', '70%'], ['0.75', '75%'], ['0.8', '80%'], ['0.85', '85%'], ['0.9', '90%'], ['0.95', '95%']] as const).map(([v, label]) => {
                  const cur = off ? 'off' : String(threshold);
                  return (
                    <button key={v} type="button"
                      onClick={() => {
                        if (v === 'off') setOff(true);
                        else { setOff(false); setThreshold(parseFloat(v)); }
                        setMenuOpen(false);
                      }}
                      className={`flex w-full items-center justify-between gap-2 rounded-sm px-2 py-1.5 text-left text-xs hover:bg-accent hover:text-accent-foreground ${
                        cur === v ? 'font-medium text-foreground' : 'text-muted-foreground'}`}>
                      {label}
                      {cur === v && <Check className="h-3.5 w-3.5 text-emerald-500" />}
                    </button>
                  );
                })}
              </div>
            )}
          </div>
          <Button size="sm" variant="outline" disabled={busy || !targets.length} onClick={() => apply(false)}>
            {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : t('cmp.apply')}
          </Button>
          {!compact && (
            <Button size="sm" variant="outline" disabled={busy || !targets.length} onClick={() => apply(true)}>
              {t('cmp.applyAll')}
            </Button>
          )}
        </div>
      </div>
      {state && !compact && (
        <p className="mt-1.5 text-[10px] text-muted-foreground/80">
          {t('cmp.now')}: {state.profile} → {Math.round(state.hermes.threshold * 100)}%
          {state.hermes.threshold_tokens != null && ` · token cap ${state.hermes.threshold_tokens.toLocaleString()}`}
          {state.vcc.active ? ` · VCC ${t('cmp.on')}` : ''}
        </p>
      )}
    </div>
  );
}
