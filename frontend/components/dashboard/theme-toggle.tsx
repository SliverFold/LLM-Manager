'use client';

import { useEffect, useRef, useState } from 'react';
import { Check, Loader2, Moon, Monitor, Palette, Sparkles, Sun } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';
import { announceMenuOpen, onCloseOtherMenus } from './menu-coordinator';

type ManagerMode = 'light' | 'dark' | 'system';
interface HermesSkin { name: string; description: string }
interface HermesTheme {
  success: boolean;
  skins: HermesSkin[];
  active: Record<string, string>;
}

const STORAGE_KEY = 'lm-theme';
const PALETTE_KEY = 'lm-palette';

// Manager color templates (CSS: [data-palette=...] blocks in globals.css).
// 'classic' is the default — no CSS overrides, exactly the original look.
// The dot color is a live sample of each template's accent.
const PALETTES: { id: string; name: string; dot: string }[] = [
  { id: 'classic', name: 'Classic', dot: 'oklch(0.50 0.22 260)' },
  { id: 'ocean', name: 'Ocean', dot: 'oklch(0.55 0.15 210)' },
  { id: 'ember', name: 'Ember', dot: 'oklch(0.62 0.17 45)' },
  { id: 'forest', name: 'Forest', dot: 'oklch(0.55 0.13 150)' },
  { id: 'violet', name: 'Violet', dot: 'oklch(0.58 0.19 300)' },
  { id: 'rose', name: 'Rose', dot: 'oklch(0.60 0.19 355)' },
];

function applyManagerMode(mode: ManagerMode) {
  const dark = mode === 'dark' ||
    (mode === 'system' && !window.matchMedia('(prefers-color-scheme: light)').matches);
  document.documentElement.classList.toggle('dark', dark);
  // The AppImage window's native tab bar is Qt chrome, not CSS — tell the
  // shell so it restyles to match (no-op in a plain browser).
  try {
    (window as any).pywebview?.api?.set_theme?.(dark ? 'dark' : 'light');
  } catch { /* ignore */ }
}

// pywebview injects its api asynchronously — notify now if the bridge is
// already there, and again on 'pywebviewready' if it arrives later, so the
// shell learns the theme regardless of which booted first.
if (typeof window !== 'undefined') {
  const notifyShell = () => {
    const dark = document.documentElement.classList.contains('dark');
    try {
      (window as any).pywebview?.api?.set_theme?.(dark ? 'dark' : 'light');
    } catch { /* ignore */ }
  };
  if ((window as any).pywebview?.api) notifyShell();
  else window.addEventListener('pywebviewready', notifyShell);
}

function applyPalette(palette: string) {
  document.documentElement.setAttribute('data-palette', palette);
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
export function ThemeToggle({ menuChannel }: { menuChannel?: string } = {}) {
  const { t } = useLang();
  const [managerMode, setManagerMode] = useState<ManagerMode>('system');
  const [palette, setPalette] = useState('classic');
  const [managerOpen, setManagerOpen] = useState(false);
  const [hermes, setHermes] = useState<HermesTheme | null>(null);
  const [hermesOpen, setHermesOpen] = useState(false);
  const [applying, setApplying] = useState(false);
  const [error, setError] = useState('');
  const managerRef = useRef<HTMLDivElement>(null);
  const hermesRef = useRef<HTMLDivElement>(null);

  // Manager mode + template: restore both, follow the OS preference while
  // in 'system'.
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
    let storedPalette = 'classic';
    try {
      storedPalette = localStorage.getItem(PALETTE_KEY) || 'classic';
    } catch { /* ignore */ }
    const p = PALETTES.some(x => x.id === storedPalette) ? storedPalette : 'classic';
    setPalette(p);
    applyPalette(p);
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

  // Never share the corner with another header popout.
  useEffect(() => onCloseOtherMenus('theme', () => { setManagerOpen(false); setHermesOpen(false); }, menuChannel), [menuChannel]);

  const chooseManager = (mode: ManagerMode) => {
    setManagerMode(mode);
    try { localStorage.setItem(STORAGE_KEY, mode); } catch { /* ignore */ }
    applyManagerMode(mode);
  };

  const choosePalette = (id: string) => {
    setPalette(id);
    try { localStorage.setItem(PALETTE_KEY, id); } catch { /* ignore */ }
    applyPalette(id);
  };

  const activeHermes = (() => {
    if (!hermes) return null;
    const vals = Object.values(hermes.active || {});
    if (vals.length === 0) return null;
    return vals.every(v => v === vals[0]) ? vals[0] : 'mixed';
  })();
  // Every skin some profile actually uses. With 'mixed' (profiles on
  // different skins) NO single name matched, so the menu used to show no
  // checkmark at all — this puts one next to each skin that is selected
  // somewhere, with the profile count so the mix is legible.
  const activeSkinCounts = (() => {
    const counts = new Map<string, number>();
    for (const v of Object.values(hermes?.active || {})) {
      counts.set(v, (counts.get(v) || 0) + 1);
    }
    return counts;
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
  const paletteName = PALETTES.find(p => p.id === palette)?.name;
  const managerValue = palette !== 'classic' ? `${managerLabel} · ${paletteName}` : managerLabel;
  const hermesLabel = applying ? t('theme.applying')
    : activeHermes === 'mixed' ? t('theme.mixed')
    : activeHermes ? activeHermes
    : t('theme.hermesStyle');

  const menuCls = 'absolute right-0 top-full mt-1 z-50 min-w-[150px] rounded-lg border border-border bg-popover p-1 shadow-xl';
  const itemCls = (sel: boolean) =>
    `flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-xs transition-colors ${
      sel ? 'bg-accent text-foreground' : 'text-muted-foreground hover:bg-accent/60 hover:text-foreground'}`;
  const sectionCls = 'px-2.5 pt-2 pb-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground';

  return (
    <div className="flex items-center gap-1.5">
      {/* Manager style */}
      <div ref={managerRef} className="relative">
        <button
          type="button"
          onClick={() => { if (!managerOpen) { announceMenuOpen('theme', menuChannel); if (!menuChannel) announceMenuOpen('theme', 'settings'); } setHermesOpen(false); setManagerOpen(v => !v); }}
          title={t('theme.managerStyle')}
          className="flex items-center gap-1 rounded-full border border-border bg-card px-2 py-1 text-[11px] text-muted-foreground transition-colors hover:text-foreground"
        >
          <Palette size={12} />
          <span className="hidden xl:inline whitespace-nowrap">{t('theme.managerStyle')}</span>
          <span className="max-w-[86px] truncate text-foreground">{managerValue}</span>
        </button>
        {managerOpen && (
          <div className={menuCls}>
            <div className={sectionCls}>{t('theme.mode')}</div>
            {(['light', 'dark', 'system'] as ManagerMode[]).map(m => (
              <button key={m} type="button" onClick={() => chooseManager(m)} className={itemCls(managerMode === m)}>
                {m === 'light' ? <Sun size={12} /> : m === 'dark' ? <Moon size={12} /> : <Monitor size={12} />}
                <span className="flex-1">{t(MODE_LABEL[m] as any)}</span>
                {managerMode === m && <Check size={12} className="text-[#c9a962]" />}
              </button>
            ))}
            <div className={sectionCls}>{t('theme.template')}</div>
            {PALETTES.map(p => (
              <button key={p.id} type="button" onClick={() => choosePalette(p.id)} className={itemCls(palette === p.id)}>
                <span className="h-2.5 w-2.5 rounded-full" style={{ background: p.dot }} />
                <span className="flex-1">{p.name}</span>
                {palette === p.id && <Check size={12} className="text-[#c9a962]" />}
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Hermes style */}
      <div ref={hermesRef} className="relative">
        <button
          type="button"
          onClick={() => { if (!hermesOpen) { announceMenuOpen('theme', menuChannel); if (!menuChannel) announceMenuOpen('theme', 'settings'); } setManagerOpen(false); setHermesOpen(v => !v); }}
          disabled={applying}
          title={t('theme.hermesStyle')}
          className="flex items-center gap-1 rounded-full border border-border bg-card px-2 py-1 text-[11px] text-muted-foreground transition-colors hover:text-foreground disabled:opacity-60"
        >
          {applying ? <Loader2 size={12} className="animate-spin" /> : <Sparkles size={12} />}
          <span className="hidden xl:inline whitespace-nowrap">{t('theme.hermesStyle')}</span>
          <span className="max-w-[80px] truncate text-foreground">{hermesLabel}</span>
        </button>
        {hermesOpen && (
          <div className={menuCls}>
            {hermes?.skins?.length ? hermes.skins.map(s => (
              <button
                key={s.name}
                type="button"
                onClick={() => chooseHermes(s.name)}
                className={itemCls(activeHermes === s.name || activeSkinCounts.has(s.name))}
                title={activeSkinCounts.has(s.name)
                  ? `${s.description} — active on ${activeSkinCounts.get(s.name)} profile(s)`
                  : s.description}
              >
                <span className="flex-1 truncate">{s.name}</span>
                {activeSkinCounts.has(s.name) && (
                  <span className="text-[10px] text-muted-foreground shrink-0">
                    {activeSkinCounts.get(s.name)}
                  </span>
                )}
                {activeSkinCounts.has(s.name) && <Check size={12} className="text-[#c9a962]" />}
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
