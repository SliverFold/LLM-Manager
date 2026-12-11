'use client';

import { useEffect, useState } from 'react';
import { Loader2, Moon, Sun } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';
import { FE_TONE_PREFIX } from '@/lib/open-webui';
import { CustomSelect } from '@/components/ui/custom-select';

type ManagerMode = 'light' | 'dark' | 'system';
interface HermesSkin { name: string; description: string }
interface HermesTheme {
  success: boolean;
  skins: HermesSkin[];
  active: Record<string, string>;
}

const STORAGE_KEY = 'lm-theme';
const PALETTE_KEY = 'lm-palette';
const FRONTEND_KEY = 'lm-appearance-frontend';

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
 * Cascading appearance picker for the Settings dialog (user redesign,
 * 2026-12-10): a "Frontend" dropdown (Manager | Hermes — the frontends on
 * this machine that support themes/colors), and once one is selected, a
 * second dropdown below lists ALL options for it:
 *  - Manager: the color templates (data-palette blocks in globals.css) plus
 *    the light/dark/system mode (persisted per browser in localStorage,
 *    applied before paint in the root layout).
 *  - Hermes: the skins on this machine. Selecting one rewrites display.skin
 *    on every profile; the gateways' skin watchers repaint the desktop app,
 *    CLI and TUI live (~1 s), no restart.
 * Add a new themeable frontend = one entry in FRONTENDS + its option list.
 * Built on the shared CustomSelect listbox (never native selects).
 */
// Frontends the Manager opens: manager + hermes have rich theme APIs;
// webui/comfyui/media frontends honor a ?theme=dark|light param (see
// lib/open-webui.ts) — the picker stores a per-frontend tone override in
// localStorage (lm-fe-tone-<id>) which themedUrl() applies on next open.
const FRONTENDS: { id: string; labelKey?: string; label?: string }[] = [
  { id: 'manager', labelKey: 'theme.managerStyle' },
  { id: 'hermes', labelKey: 'theme.hermesStyle' },
  { id: 'webui', label: 'Hermes Web UI' },
  { id: 'comfyui', label: 'ComfyUI' },
  { id: 'media', label: 'Media UIs' },
];
const TONE_FRONTENDS = new Set(['webui', 'comfyui', 'media']);

export function ThemeToggle() {
  const { t } = useLang();
  const [frontend, setFrontend] = useState('manager');
  // Per-frontend tone overrides for the ?theme= frontends ('follow' = none).
  const [tones, setTones] = useState<Record<string, string>>({});
  const [managerMode, setManagerMode] = useState<ManagerMode>('system');
  const [palette, setPalette] = useState('classic');
  const [hermes, setHermes] = useState<HermesTheme | null>(null);
  const [applying, setApplying] = useState(false);
  const [error, setError] = useState('');

  // Manager mode + template + last-picked frontend: restore on mount.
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
    try {
      const saved = localStorage.getItem(FRONTEND_KEY);
      if (saved) setFrontend(saved);
      const t: Record<string, string> = {};
      for (const id of ['webui', 'comfyui', 'media']) {
        const v = localStorage.getItem(FE_TONE_PREFIX + id);
        t[id] = v === 'dark' || v === 'light' ? v : 'follow';
      }
      setTones(t);
    } catch { /* ignore */ }
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onSystem = () => {
      try {
        if ((localStorage.getItem(STORAGE_KEY) || 'system') === 'system') applyManagerMode('system');
      } catch { /* ignore */ }
    };
    mq.addEventListener('change', onSystem);
    return () => mq.removeEventListener('change', onSystem);
  }, []);

  // Hermes skins + active state — fetched lazily, only once its frontend
  // is selected (the old always-on mount fetch cost a request per dialog
  // open even for Manager-only users).
  useEffect(() => {
    if (frontend !== 'hermes' || hermes) return;
    fetch(getApiUrl('/api/theme/hermes'))
      .then(r => r.json())
      .then(d => { if (d?.success) setHermes(d); })
      .catch(() => {});
  }, [frontend, hermes]);

  const pickFrontend = (id: string) => {
    setFrontend(id);
    try { localStorage.setItem(FRONTEND_KEY, id); } catch { /* ignore */ }
  };

  const chooseTone = (feId: string, tone: string) => {
    setTones(prev => ({ ...prev, [feId]: tone }));
    try {
      if (tone === 'follow') localStorage.removeItem(FE_TONE_PREFIX + feId);
      else localStorage.setItem(FE_TONE_PREFIX + feId, tone);
    } catch { /* ignore */ }
  };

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
  // different skins) NO single name matched, so the old menu used to show
  // no checkmark at all — the counts make the mix legible in the trigger.
  const activeSkinCounts = (() => {
    const counts = new Map<string, number>();
    for (const v of Object.values(hermes?.active || {})) {
      counts.set(v, (counts.get(v) || 0) + 1);
    }
    return counts;
  })();

  const chooseHermes = async (name: string) => {
    if (!name || name === activeHermes) return;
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

  // Force ONE tone across every themeable frontend at once. Hermes skins
  // carry no dark/light metadata from the backend, so the two explicitly
  // light skins are the classifier; everything else is a dark skin.
  // tone=light  -> 'daylight', tone=dark -> 'default'. Only applied when
  // some profile's current skin disagrees with the requested tone.
  const LIGHT_SKINS = new Set(['daylight', 'warm-lightmode']);
  const forceAll = async (tone: 'light' | 'dark') => {
    chooseManager(tone);
    setError('');
    // Hermes: fetch skins if this session hasn't yet, then fix any mismatch.
    let h = hermes;
    if (!h) {
      try {
        const r0 = await fetch(getApiUrl('/api/theme/hermes'));
        const d0 = await r0.json();
        if (d0?.success) { h = d0; setHermes(d0); }
      } catch { /* ignore */ }
    }
    const actives = Object.values(h?.active || {});
    const needs = actives.some(v => tone === 'light' ? !LIGHT_SKINS.has(v) : LIGHT_SKINS.has(v));
    if (h && needs) {
      setApplying(true);
      try {
        const r = await fetch(getApiUrl('/api/theme/hermes'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ skin: tone === 'light' ? 'daylight' : 'default' }),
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
    }
  };

  const captionCls = 'text-[10px] font-semibold uppercase tracking-wider text-muted-foreground mb-1';

  return (
    <div className="flex w-full flex-col gap-2.5">
      <div>
        <div className={captionCls}>{t('theme.frontend')}</div>
        <CustomSelect
          items={FRONTENDS.map(f => ({ value: f.id, label: f.label ?? t(f.labelKey as any), title: f.label ?? t(f.labelKey as any) }))}
          value={frontend}
          onChange={pickFrontend}
        />
      </div>

      {TONE_FRONTENDS.has(frontend) ? (
        <div>
          <div className={captionCls}>{t('theme.tone')}</div>
          <CustomSelect
            items={[
              { value: 'follow', label: t('theme.follow') },
              { value: 'light', label: t('theme.light') },
              { value: 'dark', label: t('theme.dark') },
            ]}
            value={tones[frontend] || 'follow'}
            onChange={v => chooseTone(frontend, v)}
          />
          <div className="mt-1 text-[11px] text-muted-foreground">{t('theme.feHint')}</div>
        </div>
      ) : frontend === 'manager' ? (
        <>
          <div>
            <div className={captionCls}>{t('theme.template')}</div>
            <CustomSelect
              items={PALETTES.map(p => ({
                value: p.id,
                label: (
                  <span className="flex items-center gap-2">
                    <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: p.dot }} />
                    {p.name}
                  </span>
                ),
              }))}
              value={palette}
              onChange={choosePalette}
            />
          </div>
          <div>
            <div className={captionCls}>{t('theme.mode')}</div>
            <CustomSelect
              items={(['light', 'dark', 'system'] as ManagerMode[]).map(m => (
                { value: m, label: t(MODE_LABEL[m] as any) }
              ))}
              value={managerMode}
              onChange={v => chooseManager(v as ManagerMode)}
            />
          </div>
        </>
      ) : (
        <div>
          <div className={`${captionCls} flex items-center gap-1.5`}>
            <span>{t('theme.hermesStyle')}</span>
            {applying && <Loader2 size={11} className="animate-spin text-muted-foreground" />}
          </div>
          <CustomSelect
            items={(hermes?.skins || []).map(s => ({
              value: s.name,
              title: activeSkinCounts.has(s.name)
                ? `${s.description} — active on ${activeSkinCounts.get(s.name)} profile(s)`
                : s.description,
              label: activeSkinCounts.has(s.name)
                ? `${s.name}  ·  ${activeSkinCounts.get(s.name)}`
                : s.name,
            }))}
            // 'mixed' (profiles on different skins) has no single value:
            // show it as the placeholder instead of a fake selection.
            value={activeHermes && activeHermes !== 'mixed' ? activeHermes : ''}
            placeholder={!hermes ? t('theme.loading')
              : activeHermes === 'mixed' ? t('theme.mixed')
              : ''}
            disabled={applying || !hermes}
            onChange={chooseHermes}
          />
        </div>
      )}

      <div>
        <div className={`${captionCls} flex items-center gap-1.5`}>
          <span>{t('theme.forceAll')}</span>
          {applying && <Loader2 size={11} className="animate-spin text-muted-foreground" />}
        </div>
        <div className="grid grid-cols-2 gap-1.5">
          <button
            type="button"
            disabled={applying}
            onClick={() => forceAll('light')}
            className="flex h-7 items-center justify-center gap-1.5 rounded-md border border-border/60 bg-muted/40 text-xs text-foreground transition-colors hover:bg-muted/60 disabled:opacity-50"
          >
            <Sun size={12} /> {t('theme.light')}
          </button>
          <button
            type="button"
            disabled={applying}
            onClick={() => forceAll('dark')}
            className="flex h-7 items-center justify-center gap-1.5 rounded-md border border-border/60 bg-muted/40 text-xs text-foreground transition-colors hover:bg-muted/60 disabled:opacity-50"
          >
            <Moon size={12} /> {t('theme.dark')}
          </button>
        </div>
        {error && <div className="mt-1 text-[11px] text-[#e25563]">{error}</div>}
      </div>
    </div>
  );
}
