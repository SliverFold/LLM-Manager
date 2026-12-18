'use client';

import { useState, useEffect, useRef } from 'react';
import type { PointerEvent as ReactPointerEvent } from 'react';
import { toast } from 'sonner';
import type { SystemInfo, GPUInfo } from '@/lib/types';
import { getApiUrl, readJson } from '@/lib/api-config';
import { openExternal, openWebUI, isInApp } from '@/lib/open-webui';
import { engineLabel } from '@/lib/engine-label';
import { chatModelSub, type ServedModelRow } from '@/components/dashboard/served-model-select';
import { LanguageToggle } from './language-toggle';
import { SystemStats } from './system-stats';
import { GPUSidebar } from './gpu-sidebar';
import { Separator } from '@/components/ui/separator';
import { Activity, Server, ExternalLink, MessageSquare, Lightbulb, ArrowUp, ChevronLeft } from 'lucide-react';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { useLang } from '@/lib/i18n';
import { GettingStartedContent } from './getting-started-card';
import { pollMs } from '@/hooks/use-dashboard-data';

interface SystemSidebarProps {
  // Left-sidebar collapse: the whole aside slides off-screen; the toggle
  // arrow rides the sidebar's right border. State lives in page (main
  // shifts its left margin to absorb the freed width).
  collapsed?: boolean;
  // 0.5.550 mobile drawer: on narrow viewports the sidebar rides off-canvas
  // (main is full-width); a grab-tab on its right edge opens it by tap or
  // press-and-drag, a scrim tap closes it. State + persistence live in page.
  drawer?: boolean;
  drawerOpen?: boolean;
  onDrawerOpenChange?: (v: boolean) => void;
  onToggleCollapsed?: () => void;
  systemInfo: SystemInfo | undefined;
  loading: boolean;
  gpus: GPUInfo[] | undefined;
  gpusLoading: boolean;
  services?: Record<string, { name: string; port: number; status: string; model?: string; loader?: string }>;
  pollSeconds?: number;
  onPollSecondsChange?: (n: number) => void;
}

// Loader key → display name lives in lib/engine-label.ts: the sidebar rows,
// the service picker and the AppImage tab titles all spell engines the same.

export function SystemSidebar({ collapsed = false, onToggleCollapsed, drawer = false, drawerOpen = false, onDrawerOpenChange, systemInfo, loading, gpus, gpusLoading, services, pollSeconds, onPollSecondsChange }: SystemSidebarProps) {
  const { t } = useLang();

  // ---- mobile drawer (0.5.550) -------------------------------------------
  // The sidebar is 288px (w-72). Off-canvas when closed; the grab-tab is a
  // child of the aside (rides along with the transform). Pointer events so
  // touch and mouse-drag behave identically.
  const DRAWER_W = 288;
  const [dragTx, setDragTx] = useState<number | null>(null); // px opened, live
  const dragRef = useRef<{ x0: number; t0: number; base: number; moved: boolean } | null>(null);
  const setDrawer = (v: boolean) => onDrawerOpenChange?.(v);

  const onTabPointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    try { e.currentTarget.setPointerCapture(e.pointerId); } catch { /* ignore */ }
    dragRef.current = { x0: e.clientX, t0: Date.now(), base: drawerOpen ? DRAWER_W : 0, moved: false };
    setDragTx(drawerOpen ? DRAWER_W : 0);
  };
  const onTabPointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const d = dragRef.current;
    if (!d) return;
    const dx = e.clientX - d.x0;
    if (Math.abs(dx) > 4) d.moved = true;
    setDragTx(Math.max(0, Math.min(DRAWER_W, d.base + dx)));
  };
  const onTabPointerUp = (e: ReactPointerEvent<HTMLDivElement>) => {
    const d = dragRef.current;
    dragRef.current = null;
    if (!d) return;
    const dx = e.clientX - d.x0;
    const amt = Math.max(0, Math.min(DRAWER_W, d.base + dx));
    const vel = dx / Math.max(1, Date.now() - d.t0); // px/ms
    // short press = plain tap toggle; drag = snap by position or flick
    const next = d.moved ? (amt > DRAWER_W * 0.5 || vel > 0.4) : !drawerOpen;
    setDragTx(null);
    setDrawer(next);
  };
  // Escape closes the open drawer (phones never send it; keyboards do)
  useEffect(() => {
    if (!drawer || !drawerOpen) return;
    const k = (e: KeyboardEvent) => { if (e.key === 'Escape') setDrawer(false); };
    window.addEventListener('keydown', k);
    return () => window.removeEventListener('keydown', k);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [drawer, drawerOpen]);
  const drawerShift = (dragTx ?? (drawerOpen ? DRAWER_W : 0)) - DRAWER_W;

  // Getting started: full-area pop-out (Dialog), not locked to the sidebar.
  const [gsOpen, setGsOpen] = useState(false);

  // Chat-list order is the user's. The source of truth is the BACKEND
  // (config/chat_order.json) so it survives reboots/ephemeral browser profiles
  // and matches across machines; localStorage is only a same-browser cache
  // for the first paint. Saved keys first (minus any deleted services), then
  // any new services appended.
  const [chatOrder, setChatOrder] = useState<string[]>(() => {
    try { return JSON.parse(localStorage.getItem('lm_chat_order') || '[]'); } catch { return []; }
  });
  useEffect(() => {
    fetch(getApiUrl('/api/chat-order'))
      .then((r) => r.json())
      .then((d) => {
        if (Array.isArray(d?.order)) {
          setChatOrder(d.order);
          try { localStorage.setItem('lm_chat_order', JSON.stringify(d.order)); } catch {}
        }
      })
      .catch(() => {});
  }, []);

  // Media engines (ComfyUI / Radiance / Paiton containers) — drives the
  // green launcher rows below the chat list. Polled separately from services.
  const [mediaStatus, setMediaStatus] = useState<any>(null);
  useEffect(() => {
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl('/api/media/status'));
        const data = await res.json();
        if (!cancelled) setMediaStatus(data);
      } catch {}
    };
    poll();
    const id = setInterval(poll, pollMs(pollSeconds, 2.5));
    return () => { cancelled = true; clearInterval(id); };
  }, [pollSeconds]);

  // 0.5.572: what the gateway is publishing right now — readable model names
  // with the quant, the served id/file and the port one glance away, plus
  // saved-but-stopped cards. This feeds the DISPLAY of the MODEL CHATS rows
  // only; targeting is untouched — a row still opens that card's Hermes chat
  // by SERVICE KEY (openModelChat below), and the row set still comes from
  // the services registry + the saved chat order, so media launchers and
  // user ordering keep working. If the endpoint fails the map stays empty
  // and rows fall back to the old engine-label + model-string display —
  // never an empty chat list.
  const [chatModels, setChatModels] = useState<Record<string, ServedModelRow>>({});
  useEffect(() => {
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl('/api/chat/models'));
        const d = await readJson<{ success?: boolean; models?: ServedModelRow[]; stopped?: ServedModelRow[] }>(res);
        if (cancelled || !d.success) return;
        const byCard: Record<string, ServedModelRow> = {};
        for (const m of [...(d.models || []), ...(d.stopped || [])]) {
          if (m.card) byCard[m.card] = m;
        }
        setChatModels(byCard);
      } catch { /* rows keep the display they already show */ }
    };
    poll();
    const id = setInterval(poll, pollMs(pollSeconds, 5));
    return () => { cancelled = true; clearInterval(id); };
  }, [pollSeconds]);
  const mediaRows: { key: string; label: string; url: string; port: number | null; running: boolean; ui: boolean; llm?: boolean; gateway?: boolean; experimental?: boolean }[] = (() => {
    if (!mediaStatus) return [];
    const rows: { key: string; label: string; url: string; port: number | null; running: boolean; ui: boolean; llm?: boolean; gateway?: boolean; experimental?: boolean }[] = [];
    const c = mediaStatus.comfyui;
    if (c) rows.push({ key: 'comfyui', label: 'ComfyUI', url: c.url, port: c.port, running: !!c.running, ui: true });
    const r = mediaStatus.radiance;
    // Gate on installed: the container-based uninstall removes the image, and
    // a lingering sidebar row for an uninstalled engine is what the user sees
    // as "still there". Running counts (a stale container still needs a Stop).
    if (r && (r.installed || r.running)) rows.push({ key: 'radiance', label: r.model ? `Radiance · ${r.model}` : 'Radiance', url: r.url, port: r.port, running: !!r.running, ui: true, experimental: r.experimental !== false });
    if (mediaStatus.paiton_installed) {
      const prun: any[] = (mediaStatus.paiton || []).filter((p: any) => p.running);
      for (const p of prun) rows.push({ key: `paiton-${p.slug}`, label: 'Paiton', url: `http://127.0.0.1:${p.port}/`, port: p.port, running: true, ui: true, experimental: p.experimental !== false });
      if (!prun.length && mediaStatus.paiton?.[0]) {
        const p = mediaStatus.paiton[0];
        rows.push({ key: `paiton-${p.slug}`, label: 'Paiton', url: '', port: p.port, running: false, ui: true, experimental: p.experimental !== false });
      }
    }
    // Media backends (InvokeAI/WanGP/LocalAI/ACE-Step/MusicGPT/...): one
    // row per INSTALLED backend — the button exists as soon as the
    // installer card has installed it, and points at its UI port. Apps
    // with no web UI at all (Fugue's AppImage, DiffRhythm's scripts) get
    // no row: there is nothing to launch from the sidebar.
    for (const b of mediaStatus.backends || []) {
      if (!b.installed || !b.ui) continue;
      // LLM-serving backends (SGLang, KoboldCpp, llamafile, ...) get the
      // green chat treatment; media engines stay amber. Running rows open
      // the local UI port (spec url is the project website, not the UI).
      rows.push({ key: `backend-${b.slug}`, label: b.name, port: b.port, running: !!b.running, ui: !!b.ui, llm: !!b.llm,
                  gateway: b.slug === 'litellm',
                  experimental: !!b.experimental,
                  url: b.ui && b.port ? `http://127.0.0.1:${b.port}/` : '' });
    }
    return rows;
  })();
  // One ORDERED list across both kinds of row: service chat buttons AND
  // media launchers, so a media row can be moved up among the services.
  type ChatItem = { kind: 'svc'; key: string } | { kind: 'media'; key: string; row: (typeof mediaRows)[number] };
  const chatItems: ChatItem[] = (() => {
    const svcKeys = Object.keys(services || {});
    const universe = [...svcKeys, ...mediaRows.map((r) => r.key)];
    const known = chatOrder.filter((k) => universe.includes(k));
    const ordered = [...known, ...universe.filter((k) => !known.includes(k))];
    return ordered.map((k): ChatItem => {
      if (svcKeys.includes(k)) return { kind: 'svc', key: k };
      return { kind: 'media', key: k, row: mediaRows.find((r) => r.key === k)! };
    });
  })();
  const moveChatUp = (key: string) => {
    const cur = chatItems.map((i) => i.key);
    const i = cur.indexOf(key);
    if (i <= 0) return;
    [cur[i - 1], cur[i]] = [cur[i], cur[i - 1]];
    setChatOrder(cur);
    try { localStorage.setItem('lm_chat_order', JSON.stringify(cur)); } catch {}
    // Persist to the backend (survives reboots, same order everywhere).
    fetch(getApiUrl('/api/chat-order'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ order: cur }),
    }).then((r) => r.json()).then((d) => {
      if (d?.success && Array.isArray(d.order)) setChatOrder(d.order);
      else if (!d?.success) toast.error(d?.message || t('sidebar.chatOrderSaveFailed'));
    }).catch(() => toast.error(t('sidebar.chatOrderSaveFailed')));
  };

  // Open a model's chat in a Hermes Webapp tab (one-use launch ticket).
  // The backend resolves the service key to the right Hermes profile
  // (big -> default, lmstudio -> llama.cpp-on-9070, strata_* -> a per-service
  // profile bound to that service's model/port/key — created on first use).
  const openModelChat = async (key: string) => {
    // In the AppImage window there is no popup blocker to outrun: skip the
    // placeholder tab and let the GUI bridge open an in-app window instead.
    const inApp = isInApp();
    const win = inApp ? null : window.open('about:blank', '_blank');
    const fail = (msg: string) => {
      if (inApp) {
        toast.error(t('sidebar.chatOpenFailed', { msg }));
        return;
      }
      if (win) {
        win.document.title = 'Chat failed';
        // Build DOM nodes with textContent — never innerHTML with a
        // server-provided message (an error string is not HTML-safe).
        const box = win.document.createElement('div');
        box.setAttribute('style', 'font-family:sans-serif;padding:2rem;max-width:40rem');
        const h = win.document.createElement('h2');
        h.textContent = 'Could not open chat';
        const p = win.document.createElement('p');
        p.textContent = msg;
        box.append(h, p);
        win.document.body.replaceChildren(box);
        win.focus();
      } else {
        alert('Could not open chat: ' + msg);
      }
    };
    try {
      const url = `/api/hermes/webapp-link?service=${encodeURIComponent(key)}`;
      const res = await fetch(getApiUrl(url));
      const data = await res.json();
      if (data.success && data.url) {
        // Tab title = the engine name, same label the row shows (Strata,
        // LM Studio, llama.cpp...) — never the generic 'Chat'.
        const tabTitle = engineLabel(services?.[key]) || 'Chat';
        if (inApp) openWebUI(data.url, tabTitle, 'webui');
        else if (win) win.location.href = data.url;
        else window.open(data.url, '_blank');
      } else {
        fail(data.message || 'unknown error');
      }
    } catch (e: any) {
      fail(e?.message || String(e));
    }
  };

  // Manager version for the footer (from the repo's VERSION file — the
  // updater bumps it on each applied update: 0.5.0 -> 0.5.1 -> ...).
  // The second line of the file is the date the version first landed.
  const [version, setVersion] = useState('0.5.0');
  const [versionDate, setVersionDate] = useState('');
  const initialVersion = useRef<string | null>(null);
  useEffect(() => {
    let timer: ReturnType<typeof setInterval> | null = null;
    const check = (first: boolean) => {
      fetch(getApiUrl('/api/manager/version'))
        .then((r) => r.json())
        .then((d) => {
          if (!d || !d.version) return;
          if (d.date) setVersionDate(d.date);
          if (first) {
            initialVersion.current = d.version;
            setVersion(d.version);
            timer = setInterval(() => check(false), 10000);
          } else if (d.version !== initialVersion.current) {
            // A newer manager (backend + frontend bundle) was deployed while
            // this tab was open. The old build's JS chunks are gone from
            // disk, so any client-side navigation 404s on them and the page
            // degrades to the white-screen-with-bare-text state. A full
            // reload picks up the fresh bundle before that can happen.
            if (timer) clearInterval(timer);
            toast(t('sidebar.newVersion'), { duration: 3500 });
            setTimeout(() => window.location.reload(), 3500);
          }
        })
        .catch(() => {});
    };
    check(true);
    return () => { if (timer) clearInterval(timer); };
  }, []);

  // Live "last updated" time for the footer: the systemInfo object is replaced
  // on every successful poll (2s), so tracking it reflects when data actually
  // arrived (the old static "0.5s" label was wrong — the real interval is 2s).
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);
  useEffect(() => {
    if (systemInfo) setLastUpdated(new Date());
  }, [systemInfo]);

  return (
    <>
    {/* Off-canvas scrim: dim + tap-to-close behind the open drawer (mobile). */}
    {drawer && drawerOpen && (
      <div
        onClick={() => setDrawer(false)}
        aria-hidden
        className="fixed inset-0 z-20 bg-black/40 transition-opacity duration-300"
      />
    )}
    {/* Stay mounted while collapsed (just slid off-screen) so the chat list's
        scroll position is untouched when the sidebar comes back. */}
    <aside
      className={`w-72 fixed left-0 top-0 bottom-0 bg-sidebar border-r border-sidebar-border px-6 pt-4 pb-6 flex flex-col ${drawer ? 'z-30' : 'z-30'} ${dragTx === null ? 'transition-transform' : ''} duration-300 ${drawer ? '' : collapsed ? '-translate-x-[288px]' : 'translate-x-0'}`}
      style={drawer ? { transform: `translateX(${drawerShift}px)` } : undefined}
    >
      <div className="mb-4">
        {/* Logo + title and the Getting Started / Language button column are
            side by side, both vertically centered against each other
            (user, 2026-12-10). */}
        <div className="flex items-center gap-3">
          {/* The manager-log button that used to ride under this icon moved
              into the header's Settings dialog (2026-12-10 declutter). */}
          <div
            role="link"
            tabIndex={0}
            onClick={() => openExternal('https://github.com/SliverFold/LLM-Manager')}
            onKeyDown={e => { if (e.key === 'Enter') openExternal('https://github.com/SliverFold/LLM-Manager'); }}
            title="LLM Manager on GitHub"
            aria-label="Open the LLM Manager GitHub page"
            className="contents cursor-pointer"
          >
          <div className="relative flex h-10 w-10 items-center justify-center rounded-xl bg-primary/10">
            <Server className="h-6 w-6 text-primary" />
            <span className="absolute right-0 top-0 flex h-3 w-3">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-secondary opacity-75" />
              <span className="relative inline-flex rounded-full h-3 w-3 bg-secondary" />
            </span>
          </div>
          <div>
            <h1 className="font-display font-bold text-lg leading-tight tracking-tight">
              LLM
              <span className="block text-muted-foreground text-xs font-normal">{t('app.titleBottom')}</span>
            </h1>
          </div>
          </div>
          <div className="ml-auto flex flex-col items-end gap-1">
            <button
              type="button"
              onClick={() => setGsOpen(true)}
              className="flex h-7 items-center gap-1.5 rounded-md border border-border/60 bg-card/50 px-2 text-[10px] font-semibold text-muted-foreground transition-colors hover:border-border hover:text-foreground"
            >
              <Lightbulb className="h-3 w-3" />
              Getting Started
            </button>
            {/* Language pill — directly under Getting Started (user, 2026-12-10).
                Default menu channel: opening it still closes the header popouts
                and the Settings dialog, and vice versa. */}
            <LanguageToggle />
          </div>
        </div>
      </div>
      {/* Getting started — full-area pop-out over the whole dashboard */}
      <Dialog open={gsOpen} onOpenChange={setGsOpen}>
        <DialogContent className="max-h-[85vh] overflow-y-auto overscroll-contain sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Lightbulb className="h-4 w-4 text-primary" />
              Getting started
            </DialogTitle>
          </DialogHeader>
          <GettingStartedContent />
        </DialogContent>
      </Dialog>

      <Separator className="bg-sidebar-border mb-4" />

      {/* Per-model chat buttons — each opens a minimal web chat for that model in a new tab */}
      {services && Object.keys(services).length > 0 && (
        <div className="mb-4">
          <div className="flex items-center gap-2 mb-2">
            <MessageSquare className="h-3.5 w-3.5 text-primary" />
            <h2 className="text-xs font-semibold tracking-wide text-sidebar-foreground/80 uppercase">
              {t('sidebar.modelChats')}
            </h2>
          </div>
          {/* Internal scroll cap, sized to the VIEWPORT (not a fixed 12rem):
              the chat list takes every pixel left over beside the header,
              GPU and System Monitor cards, so those are never pushed off
              screen, and tall lists scroll inside the list itself. */}
          {/* overscroll-contain: when the list hits its end, the wheel must NOT
              chain out to the main page (right side jumping while scrolling here). */}
          <div className="space-y-1.5 max-h-[calc(100dvh-34rem)] min-h-[10rem] overflow-y-auto overscroll-contain pr-1">
            {chatItems.map((item, idx) => item.kind === 'svc' ? (() => {
              const key = item.key;
              const svc = services[key];
              // 0.5.572: the gateway row for this card (when /api/chat/models
              // knows it) supplies the readable name and the quant · served
              // id/file · port line. A saved-but-stopped card keeps its row —
              // a missing model would read as a bug — but its chat action is
              // disabled and says why. Without the endpoint, rows show the
              // engine label + model string exactly as before.
              const cm = chatModels[key];
              const stopped = svc.status !== 'running';
              const subLine = [
                cm ? chatModelSub(cm) : (svc.model || ''),
                stopped ? t('model.stopped') : '',
              ].filter(Boolean).join(' · ');
              return (
              <button
                key={key}
                onClick={() => { if (!stopped) openModelChat(key); }}
                className={`w-full flex items-center justify-between gap-2 rounded-lg border bg-sidebar-accent/50 px-2 py-1.5 text-xs font-medium text-sidebar-foreground hover:bg-sidebar-accent transition-colors ${
                  svc.status === 'running' ? 'border-emerald-500/60 ring-1 ring-emerald-500/25' : 'border-sidebar-border cursor-not-allowed'
                }`}
                title={stopped
                  ? t('sidebar.chatStoppedHint', { card: cm?.label || svc.name })
                  : (svc.model ? `${svc.model} — open a chat in a new tab` : `Open a chat with ${svc.name} in a new tab`)}
              >
                {idx > 0 ? (
                  <span
                    role="button"
                    aria-label={t('sidebar.chatUp')}
                    title={t('sidebar.chatUp')}
                    onClick={(e) => { e.stopPropagation(); moveChatUp(key); }}
                    className="shrink-0 rounded p-0.5 text-muted-foreground/70 hover:text-foreground hover:bg-accent/70"
                  >
                    <ArrowUp className="h-3 w-3" />
                  </span>
                ) : (
                  <span className="shrink-0 w-[18px]" aria-hidden />
                )}
                <span className="flex-1 min-w-0">
                  <span className="block truncate">{cm?.label || engineLabel(svc) || svc.name}</span>
                  {subLine && (
                    <span className="block truncate text-[10px] text-muted-foreground font-mono">
                      {subLine}
                    </span>
                  )}
                </span>
                <span className="flex items-center gap-1.5 font-mono shrink-0">
                  <span className={`h-1.5 w-1.5 rounded-full ${svc.status === 'running' ? 'bg-emerald-500' : 'bg-muted-foreground/40'}`} />
                  <span className="text-muted-foreground">:{svc.port}</span>
                  <ExternalLink className="h-3 w-3 opacity-60" />
                </span>
              </button>
              );
            })() : (() => {
              const r = item.row;
              return (
              /* Media engine launchers — ComfyUI / Radiance / Paiton plus
                 the installed web backends (InvokeAI, WanGP, LocalAI,
                 ACE-Step, MusicGPT...). Amber, never green: the green
                 border means "LLM chat", these create media, and every
                 row carries a Media tag. The LiteLLM gateway gets its own
                 violet "Gateway" treatment — it is neither an engine nor
                 a media maker, it fronts them all. Running rows open the
                 UI port. */
              <button
                key={r.key}
                onClick={() => { if (r.running && r.url) openWebUI(r.url, r.label || 'UI', 'media'); }}
                className={`w-full flex items-center justify-between gap-2 rounded-lg border px-2 py-1.5 text-xs font-medium transition-colors ${
                  r.running
                    ? (r.gateway
                        ? 'border-violet-500/60 ring-1 ring-violet-500/25 bg-sidebar-accent/50 text-sidebar-foreground hover:bg-sidebar-accent'
                        : r.llm
                        ? 'border-emerald-500/60 ring-1 ring-emerald-500/25 bg-sidebar-accent/50 text-sidebar-foreground hover:bg-sidebar-accent'
                        : 'border-amber-500/60 ring-1 ring-amber-500/25 bg-sidebar-accent/50 text-sidebar-foreground hover:bg-sidebar-accent')
                    : 'border-sidebar-border bg-sidebar-accent/30 text-muted-foreground'
                }`}
                title={r.running
                  ? (r.url ? `${r.label} — open in a new tab` : `${r.label} — desktop app, no web UI`)
                  : t('sidebar.mediaStoppedHint', { card: r.label })}
              >
                {idx > 0 ? (
                  <span
                    role="button"
                    aria-label={t('sidebar.chatUp')}
                    title={t('sidebar.chatUp')}
                    onClick={(e) => { e.stopPropagation(); moveChatUp(r.key); }}
                    className="shrink-0 rounded p-0.5 text-muted-foreground/70 hover:text-foreground hover:bg-accent/70"
                  >
                    <ArrowUp className="h-3 w-3" />
                  </span>
                ) : (
                  <span className="shrink-0 w-[18px]" aria-hidden />
                )}
                <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium shrink-0 ${
                  r.gateway ? 'bg-violet-500/15 text-violet-600 dark:text-violet-400'
                  : r.llm ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                        : 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
                }`}>
                  {t(r.experimental ? 'cu.experimentalBadge'
                         : r.gateway ? 'sidebar.gatewayTag'
                         : r.llm ? 'sidebar.llmTag' : 'sidebar.mediaTag')}
                </span>
                <span className="flex-1 min-w-0 truncate text-left">{r.label}</span>
                <span className="flex items-center gap-1.5 font-mono shrink-0">
                  <span className={`h-1.5 w-1.5 rounded-full ${r.running ? (r.gateway ? 'bg-violet-500' : r.llm ? 'bg-emerald-500' : 'bg-amber-500') : 'bg-muted-foreground/40'}`} />
                  <span className="text-muted-foreground">{r.port != null ? `:${r.port}` : '—'}</span>
                  {r.ui && r.running && <ExternalLink className="h-3 w-3 opacity-60" />}
                </span>
              </button>
              );
            })())}
          </div>
        </div>
      )}

      {/* System monitor: the group gap and the header margin were cut so the
          device rows start higher and sit closer together — each row is
          already as short as its data allows (see gpu-sidebar / system-stats). */}
      <div className="space-y-3 flex-1 overflow-y-auto overscroll-contain pr-2">
        {/* sticky: the 'System Monitor' title stays pinned while the GPU /
            RAM / storage cards scroll under it (mb→pb so the bg covers the band). */}
        <div className="sticky top-0 z-10 bg-sidebar flex items-center gap-2 pb-1.5">
          <Activity className="h-4 w-4 text-primary" />
          <h2 className="text-sm font-semibold tracking-wide text-sidebar-foreground/80 uppercase">
            {t('sidebar.systemMonitor')}
          </h2>
        </div>
        <GPUSidebar gpus={gpus} loading={gpusLoading} />
        <SystemStats info={systemInfo} loading={loading} />
      </div>

      {/* The Restart Manager button moved into the header's Settings dialog
          (2026-12-10 declutter); the footer block sits at the bottom. */}

      <div className="pt-1.5 text-xs text-muted-foreground font-mono border-t border-sidebar-border">
        <p className="flex items-center gap-1.5">
          <span>{t('sidebar.lastUpdated')}</span>
          {onPollSecondsChange && (
            <span className="flex items-center gap-1 ml-1">
              {[1, 2, 3].map(n => (
                <button
                  key={n}
                  onClick={() => onPollSecondsChange(n)}
                  title={t('sidebar.refreshEvery', { n })}
                  className={`h-5 w-5 rounded-full text-[10px] font-semibold leading-none transition-colors ${
                    pollSeconds === n
                      ? 'bg-primary text-primary-foreground'
                      : 'border border-sidebar-border text-sidebar-foreground hover:bg-sidebar-accent'
                  }`}
                >
                  {n}
                </button>
              ))}
            </span>
          )}
          <span className="ml-auto text-foreground">{lastUpdated ? lastUpdated.toLocaleTimeString([], { hour12: false }) : '—'}</span>
        </p>
        <p className="flex justify-between mt-1">
          <span>{t('sidebar.version')}</span>
          <span className="text-foreground">
            {version}{versionDate ? ` (${versionDate})` : ''}
          </span>
        </p>
      </div>

      {/* Mobile drawer grab-tab (0.5.550): child of the aside so it rides the
          transform; tap toggles, press-and-drag slides the drawer with the
          finger (snap opens past half or on a rightward flick). */}
      {drawer && (
        <div
          role="button"
          tabIndex={0}
          aria-label={t('ui.expandSidebar')}
          title={t('ui.expandSidebar')}
          onPointerDown={onTabPointerDown}
          onPointerMove={onTabPointerMove}
          onPointerUp={onTabPointerUp}
          onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') setDrawer(!drawerOpen); }}
          className="absolute -right-6 top-1/2 -translate-y-1/2 z-40 flex h-16 w-6 cursor-grab touch-none items-center justify-center rounded-r-xl border border-l-0 border-sidebar-border bg-card text-muted-foreground shadow-md hover:text-foreground active:cursor-grabbing"
        >
          <ChevronLeft className={`h-4 w-4 transition-transform duration-300 ${drawerOpen ? 'rotate-180' : ''}`} />
        </div>
      )}

    </aside>

    {/* Collapse arrow — DISABLED (see page.tsx note); kept for a possible
        return. {/* kept commented:
    <button
      type="button"
      onClick={onToggleCollapsed}
      title={collapsed ? t('ui.expandSidebar') : t('ui.collapseSidebar')}
      aria-label={collapsed ? t('ui.expandSidebar') : t('ui.collapseSidebar')}
      className={`fixed top-[22px] z-40 flex h-7 w-7 items-center justify-center rounded-full border border-border/60 bg-card text-muted-foreground shadow-md transition-[left] duration-300 hover:text-foreground hover:border-border ${collapsed ? 'left-[0px]' : 'left-[304px]'}`}
    >
      <ChevronLeft className={`h-4 w-4 transition-transform duration-300 ${collapsed ? 'rotate-180' : ''}`} />
    </button>
    */}
    </>
  );
}
