'use client';

import { useEffect, useRef, useState } from 'react';
import { Check, Loader2, Moon, Monitor, Palette, Sparkles, Sun } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';

type ManagerMode = 'light' | 'dark' | 'system';
interface HermesSkin { name: string; description: string }
interface HermesTheme {
  success: boolean;
  skins: HermesSkin[];
  active: Record<string, string>;
}

const STORAGE_KEY = 'lm-theme';

function applyManagerMode(mode: ManagerMode) {
  const dark = mode === 'dark' ||
    (mode === 'system' && !window.matchMedia('(prefers-color-scheme: light)').matches);
  document.documentElement.classList.toggle('dark', dark);
}

const MODE_LABEL: Record<ManagerMode, string> = {
  light: 'theme.light',
  dark: 'theme.dark',
  system: 'theme.system',
};

/**
 * Two independent style pickers in the header:
 *  - Manager: light / dark / system for this dashboard (per browser, no
 *    backend — persisted in localStorage and applied before paint in the
 *    root layout).
 *  - Hermes: the active skin for the Hermes surfaces on this machine.
 *    Setting it rewrites display.skin on every profile; the gateways' skin
 *    watchers repaint the desktop app, CLI and TUI live (~1 s), no restart.
 */
export function ThemeToggle() {
  const { t } = useLang();
  const [managerMode, setManagerMode] = useState<ManagerMode>('system');
  const [managerOpen, setManagerOpen] = useState(false);
  const [hermes, setHermes] = useState<HermesTheme | null>(null);
  const [hermesOpen, setHermesOpen] = useState(false);
  const [applying, setApplying] = useState(false);
  const [error, setError] = useState('');
  const managerRef = useRef<HTMLDivElement>(null);
  const hermesRef = useRef<HTMLDivElement>(null);

  // Manager mode: restore + follow the OS preference while in 'system'.
  useEffect(() => {
    let stored: string;
    try {
      stored = localStorage.getItem(STORAGE_KEY) || 'system';
    } catch {
      stored = 'system';
    }
    const mode: ManagerMode = stored === 'light' || stored === 'dark' ? stored : 'system';
    setManagerMode(mode);
    applyManagerMode(mode);
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onSystem = () => {
      try {
        if ((localStorage.getItem(STORAGE_KEY) || 'system') === 'system') applyManagerMode('system');
      } catch { /* ignore */ }
    };
    mq.addEventListener('change', onSystem);
    return () => mq.removeEventListener('change', onSystem);
  }, []);

  // Hermes skins + active state.
  useEffect(() => {
    fetch(getApiUrl('/api/theme/hermes'))
      .then(r => r.json())
      .then(d => { if (d?.success) setHermes(d); })
      .catch(() => {});
  }, []);

  // Close menus on outside click.
  useEffect(() => {
    const onDown = (e: MouseEvent) => {
      if (managerRef.current && !managerRef.current.contains(e.target as Node)) setManagerOpen(false);
      if (hermesRef.current && !hermesRef.current.contains(e.target as Node)) setHermesOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, []);

  const chooseManager = (mode: ManagerMode) => {
    setManagerMode(mode);
    setManagerOpen(false);
    try { localStorage.setItem(STORAGE_KEY, mode); } catch { /* ignore */ }
    applyManagerMode(mode);
  };

  const activeHermes = (() => {
    if (!hermes) return null;
    const vals = Object.values(hermes.active || {});
    if (vals.length === 0) return null;
    return vals.every(v => v === vals[0]) ? vals[0] : 'mixed';
  })();

  const chooseHermes = async (name: string) => {
    setHermesOpen(false);
    setApplying(true);
    setError('');
    try {
      const r = await fetch(getApiUrl('/api/theme/hermes'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ skin: name }),
      });
      const d = await r.json();
      if (!d?.success) throw new Error(d?.error || 'theme request failed');
      const r2 = await fetch(getApiUrl('/api/theme/hermes'));
      const d2 = await r2.json();
      if (d2?.success) setHermes(d2);
    } catch (e: any) {
      setError(e?.message || String(e));
    } finally {
      setApplying(false);
    }
  };

  const managerLabel = t(MODE_LABEL[managerMode] as any);
  const hermesLabel = applying ? t('theme.applying')
    : activeHermes === 'mixed' ? t('theme.mixed')
    : activeHermes ? activeHermes
    : t('theme.hermesStyle');

  const menuCls = 'absolute right-0 top-full mt-1 z-50 min-w-[150px] rounded-lg border border-border bg-popover p-1 shadow-xl';
  const itemCls = (sel: boolean) =>
    `flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-xs transition-colors ${
      sel ? 'bg-accent text-foreground' : 'text-muted-foreground hover:bg-accent/60 hover:text-foreground'}`;

  return (
    <div className="flex items-center gap-2">
      {/* Manager style */}
      <div ref={managerRef} className="relative">
        <button
          type="button"
          onClick={() => setManagerOpen(v => !v)}
          title={t('theme.managerStyle')}
          className="flex items-center gap-1.5 rounded-full border border-border bg-card px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground"
        >
          <Palette size={13} />
          <span className="whitespace-nowrap">{t('theme.managerStyle')}</span>
          <span className="max-w-[90px] truncate text-foreground">{managerLabel}</span>
        </button>
        {managerOpen && (
          <div className={menuCls}>
            {(['light', 'dark', 'system'] as ManagerMode[]).map(m => (
              <button key={m} type="button" onClick={() => chooseManager(m)} className={itemCls(managerMode === m)}>
                {m === 'light' ? <Sun size={12} /> : m === 'dark' ? <Moon size={12} /> : <Monitor size={12} />}
                <span className="flex-1">{t(MODE_LABEL[m] as any)}</span>
                {managerMode === m && <Check size={12} className="text-[#c9a962]" />}
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Hermes style */}
      <div ref={hermesRef} className="relative">
        <button
          type="button"
          onClick={() => setHermesOpen(v => !v)}
          disabled={applying}
          title={t('theme.hermesStyle')}
          className="flex items-center gap-1.5 rounded-full border border-border bg-card px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground disabled:opacity-60"
        >
          {applying ? <Loader2 size={13} className="animate-spin" /> : <Sparkles size={13} />}
          <span className="whitespace-nowrap">{t('theme.hermesStyle')}</span>
          <span className="max-w-[110px] truncate text-foreground">{hermesLabel}</span>
        </button>
        {hermesOpen && (
          <div className={menuCls}>
            {hermes?.skins?.length ? hermes.skins.map(s => (
              <button
                key={s.name}
                type="button"
                onClick={() => chooseHermes(s.name)}
                className={itemCls(activeHermes === s.name)}
                title={s.description}
              >
                <span className="flex-1 truncate">{s.name}</span>
                {activeHermes === s.name && <Check size={12} className="text-[#c9a962]" />}
              </button>
            )) : (
              <div className="px-2.5 py-1.5 text-xs text-[#a1a1aa]">{t('theme.loading')}</div>
            )}
            {error && <div className="px-2.5 py-1.5 text-[11px] text-[#e25563]">{error}</div>}
          </div>
        )}
      </div>
    </div>
  );
}
