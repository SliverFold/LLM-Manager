'use client';

import '@/lib/token-catcher';

import { useServices, useGPU, useSystemInfo } from '@/hooks/use-dashboard-data';
import { SystemSidebar } from '@/components/dashboard/system-sidebar';
import { ServiceDetail } from '@/components/dashboard/service-detail';
import { ThroughputChart } from '@/components/dashboard/throughput-chart';
import { TotalsCard } from '@/components/dashboard/totals-card';
import { BenchmarkScoresCard } from '@/components/dashboard/benchmark-scores-card';
import { LiveBenchCard } from '@/components/dashboard/livebench-card';
import { Orderable } from '@/components/dashboard/orderable';
import { LogsViewer } from '@/components/dashboard/logs-viewer';
import { AddServiceDialog } from '@/components/dashboard/add-service-dialog';
import { LanguageToggle } from '@/components/dashboard/language-toggle';
import { ThemeToggle } from '@/components/dashboard/theme-toggle';
import { UpdaterButton } from '@/components/dashboard/updater-button';
import { UpdateAllButton } from '@/components/dashboard/update-all-button';
import { StackBackupButtons } from '@/components/dashboard/stack-backup-buttons';
import { AlertsButton } from '@/components/dashboard/alerts-button';
import { ModelsMenu } from '@/components/dashboard/models-menu';
import { ChatTab } from '@/components/dashboard/chat-tab';
import { InstallerSection } from '@/components/dashboard/installer-section';
import { Skeleton } from '@/components/ui/skeleton';
import { Button } from '@/components/ui/button';
import { Toaster } from '@/components/ui/sonner';
import { useState, useEffect, useRef } from 'react';
import { Server, MessageSquare, PowerOff, Plus } from 'lucide-react';
import { toast } from 'sonner';
import { getApiUrl } from '@/lib/api-config';
import { getSettings, saveSettings } from '@/lib/dashboard-settings';
import { useLang } from '@/lib/i18n';

export default function DashboardPage() {
  // Dashboard refresh rate (seconds) — set by the 1/2/3 buttons in the
  // sidebar footer, next to the "Last updated" timer. Persisted so the
  // choice survives reloads. 2s is the default (see use-dashboard-data.ts).
  // Restored AFTER mount, not in the useState initializer: on the server
  // there is no localStorage, so an initializer that reads it would make
  // the first client render differ from the SSR markup (hydration
  // mismatch) and leave the active button stuck on the SSR default.
  // Left sidebar collapse — DISABLED AGAIN 2026-12-05 (user: "I'm seeing the
  // collapsible left sidebar again" — was briefly re-enabled in dd8bbe1).
  // Keep the code; comment it out until we decide.
  // const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  // useEffect(() => {
  //   try { setSidebarCollapsed(localStorage.getItem('dashboard.sidebarCollapsed') === '1'); } catch {}
  // }, []);
  // const toggleSidebar = () =>
  //   setSidebarCollapsed((v) => {
  //     try { localStorage.setItem('dashboard.sidebarCollapsed', v ? '0' : '1'); } catch {}
  //     return !v;
  //   });

  const [pollSeconds, setPollSeconds] = useState(2);
  useEffect(() => {
    try {
      const v = parseInt(localStorage.getItem('dashboard.pollSeconds') || '', 10);
      if (v === 1 || v === 3) setPollSeconds(v);
    } catch {
      // ignore
    }
  }, []);
  const handlePollSecondsChange = (n: number) => {
    setPollSeconds(n);
    try {
      localStorage.setItem('dashboard.pollSeconds', String(n));
    } catch {
      // ignore
    }
  };

  const { data: services, isLoading: servicesLoading, error: servicesError } = useServices(pollSeconds * 1000);
  const { data: gpus, isLoading: gpusLoading, error: gpusError } = useGPU(pollSeconds * 1000);
  const { data: systemInfo, isLoading: systemLoading, error: systemError } = useSystemInfo(pollSeconds * 1000);


  const { t } = useLang();

  // Main-window card order (config/card_order.json via /api/card-order).
  // The service card is intentionally absent — it never moves.
  // 'comfy' is deliberately NOT part of the reorderable set — the Media
  // Generation card is pinned to the top of the left column (the installer
  // section always renders it first, without a handle).
  const CARD_LEFT_DEFAULT = ['cloud', 'backend', 'frontend', 'system', 'media'];
  const CARD_RIGHT_DEFAULT = ['totals', 'throughput', 'benchmark', 'livebench'];
  const mergeOrder = (saved: string[] | undefined, dflt: string[]) => {
    const s = Array.isArray(saved) ? saved.filter((id) => dflt.includes(id)) : [];
    return [...s, ...dflt.filter((id) => !s.includes(id))];
  };
  const [cardOrder, setCardOrder] = useState<{ left: string[]; right: string[] }>({
    left: CARD_LEFT_DEFAULT,
    right: CARD_RIGHT_DEFAULT,
  });
  useEffect(() => {
    fetch(getApiUrl('/api/card-order'))
      .then((r) => r.json())
      .then((d) => {
        // 'cloud' joined the left column after orders were already saved:
        // mergeOrder would append it at the bottom, but it belongs right under
        // the pinned service/comfy cards. Prepend it ONLY while the saved
        // order doesn't mention it — once the user moves anything (which
        // persists the full order including 'cloud'), their position wins.
        const rawLeft = Array.isArray(d?.order?.left)
          ? (d.order.left as string[]).filter((id: string) => CARD_LEFT_DEFAULT.includes(id)) : [];
        const left = rawLeft.length && !rawLeft.includes('cloud')
          ? ['cloud', ...rawLeft]
          : mergeOrder(d?.order?.left, CARD_LEFT_DEFAULT);
        setCardOrder({
          left: left.filter((id) => id !== 'comfy'),
          right: mergeOrder(d?.order?.right, CARD_RIGHT_DEFAULT),
        });
      })
      .catch(() => {});
  }, []);
  const moveUpCard = (which: 'left' | 'right', id: string) => {
    setCardOrder((prev) => {
      const list = [...prev[which]];
      const i = list.indexOf(id);
      if (i <= 0) return prev;
      [list[i - 1], list[i]] = [list[i], list[i - 1]];
      const next = { ...prev, [which]: list };
      fetch(getApiUrl('/api/card-order'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(next),
      }).catch(() => {});
      return next;
    });
  };

  const [logsState, setLogsState] = useState<{
    logUrl: string | null;
    serviceName: string;
    isOpen: boolean;
  }>({
    logUrl: null,
    serviceName: '',
    isOpen: false,
  });

  // Which service is selected in the dropdown. Hydrated from localStorage so a
  // page refresh (or an updater reload) re-opens the SAME card the user was
  // working on — previously a reload always jumped back to the running service
  // (the top of the picker list), and a following Set/Start/Stop then acted on
  // the wrong service. Falls back to the effectiveKey auto-selection below
  // (longest-running service) on a first visit or when the stored service no
  // longer exists. The user can switch anytime via the dropdown.
  const [selectedKey, setSelectedKey] = useState<string>(() => {
    try { return localStorage.getItem('dashboard.selectedService') ?? ''; } catch { return ''; }
  });

  // Persist the card's explicit selection (per-browser view state, like the
  // dashboard.svcCollapsed.* keys). Empty/auto-selection is never stored.
  useEffect(() => {
    if (!selectedKey) return;
    try { localStorage.setItem('dashboard.selectedService', selectedKey); } catch {}
  }, [selectedKey]);

  const handleViewLogs = (serviceKey: string, serviceName: string) => {
    setLogsState({
      logUrl: `/api/service/${serviceKey}/logs?lines=200`,
      serviceName,
      isOpen: true,
    });
  };

  const handleViewComfyuiLogs = (engine = 'comfyui', slug?: string) => {
    setLogsState({
      logUrl: engine === 'comfyui'
        ? '/api/comfyui/logs?lines=200'
        : `/api/media/logs?engine=${engine}${slug ? `&slug=${slug}` : ''}&lines=300`,
      serviceName: engine === 'comfyui' ? 'ComfyUI'
        : engine === 'radiance' ? 'Radiance (media)'
        : engine === 'paiton' ? `Paiton · ${slug || ''}`
        : `${engine.charAt(0).toUpperCase() + engine.slice(1)} (media)`,
      isOpen: true,
    });
  };

  const handleCloseLogs = () => {
    setLogsState(prev => ({ ...prev, isOpen: false }));
  };

  // When a service is removed, re-select a valid service (the removed one is gone
  // from /api/services after the next 2s poll).
  const handleServiceRemoved = (removedKey: string) => {
    if (services) {
      const remaining = Object.keys(services).filter(k => k !== removedKey);
      // Same default rule as a fresh load: land on a running service (longest
      // uptime first) instead of whichever key happens to sort first.
      const running = remaining
        .filter(k => services[k].status === 'running')
        .sort((a, b) => (services[b].uptime_seconds ?? 0) - (services[a].uptime_seconds ?? 0));
      setSelectedKey(running[0] ?? remaining[0] ?? '');
    }
  };

  // "Unload all" — stop every service (big, small, dual_tp, dual_pp) at once.
  const [stopAllLoading, setStopAllLoading] = useState(false);
  // Quit policy: should the *backend's own death* (window close, AppImage
  // stop, restart) also unload models? Default off — models are user-owned
  // and expensive; the Unload-all button is the explicit lever. Durable in
  // dashboard settings (child_care_on_stop), read live by the backend.
  const [unloadOnQuit, setUnloadOnQuit] = useState(false);
  useEffect(() => {
    getSettings().then(s => {
      if (s && typeof s.child_care_on_stop === 'boolean') setUnloadOnQuit(s.child_care_on_stop);
    });
  }, []);
  const toggleUnloadOnQuit = async (v: boolean) => {
    setUnloadOnQuit(v);
    if (await saveSettings({ child_care_on_stop: v }))
      toast.success(v ? t('page.quitPolicyOn') : t('page.quitPolicyOff'));
    else {
      setUnloadOnQuit(!v);
      toast.error(t('page.quitPolicyFailed'));
    }
  };
  const [showAddService, setShowAddService] = useState(false);

  // Dashboard | Chat tabs: Chat talks to /api/chat inside the dashboard —
  // no harness, no extra window — so the AppImage is fully self-contained
  // for chatting. Choice persists (restored after mount: SSR has no
  // localStorage, reading it in the initializer desyncs hydration).
  const [tab, setTab] = useState<'dashboard' | 'chat'>('dashboard');
  useEffect(() => {
    try {
      if (localStorage.getItem('dashboard.tab') === 'chat') setTab('chat');
    } catch {}
  }, []);
  const pickTab = (x: 'dashboard' | 'chat') => {
    setTab(x);
    try { localStorage.setItem('dashboard.tab', x); } catch {}
  };
  const handleStopAll = async () => {
    if (!confirm(t('page.unloadAllConfirm'))) {
      return;
    }
    setStopAllLoading(true);
    try {
      const response = await fetch(getApiUrl('/api/stop_all'), { method: 'POST' });
      const result: any = await response.json();
      if (result.success) {
        const results: Record<string, { success: boolean; message: string }> = result.results || {};
        const stopped = Object.entries(results)
          .filter(([, r]) => r.success)
          .map(([k]) => k);
        toast.success(t('page.unloaded', { list: stopped.length ? stopped.join(', ') : t('page.nothingStopped') }));
      } else {
        toast.error(t('page.unloadAllFailed', { msg: result.message }));
      }
    } catch (error) {
      toast.error(t('page.unloadAllFailed', { msg: error instanceof Error ? error.message : t('page.unknownError') }));
    } finally {
      setStopAllLoading(false);
    }
  };

  // Only show the "Connection failed" error if ALL 3 endpoints have failed
  // (not just one). A single slow response shouldn't show a full-screen
  // error — the backend can be slow during model load/unload.
  const allFailed = servicesError && gpusError && systemError;
  if (allFailed) {
    return (
      <div className="min-h-screen flex items-center justify-center">
        <div className="text-center space-y-4">
          <h2 className="text-2xl font-bold text-destructive">{t('page.connectionFailed')}</h2>
          <p className="text-muted-foreground">
            {t('page.connectionFailedDesc')}
          </p>
          <p className="text-xs font-mono text-muted-foreground">
            {t('page.connectionFailedAddr')}
          </p>
        </div>
      </div>
    );
  }

  const serviceKeys = services ? Object.keys(services) : [];
  // Fallback: if the current selection is not a key in the services map
  // (fresh load, or the service was removed/renamed), auto-select the running
  // service — longest uptime first, so with several running the one that has
  // been up the longest wins. Falls back to the first service. Without this,
  // the whole card section (including the service selector) renders nothing.
  let effectiveKey = services && services[selectedKey] ? selectedKey : '';
  if (!effectiveKey && services) {
    const running = serviceKeys
      .filter(k => services[k].status === 'running')
      .sort((a, b) => (services[b].uptime_seconds ?? 0) - (services[a].uptime_seconds ?? 0));
    effectiveKey = running[0] ?? serviceKeys[0] ?? '';
  }
  const selectedService = services?.[effectiveKey];

  // Cross-column height matching: the service card (left column) and the
  // Total Generation card (right column) share a top edge, but the collapsed
  // service card is much shorter, so the two columns staircase out of
  // alignment. Measure the right column's first card live (ResizeObserver —
  // its height changes with archives, cloud comparison, collapse) and pass
  // it to the service card as a collapsed-state min-height, but only while
  // the grid is actually two columns (lg+).
  const leftColRef = useRef<HTMLDivElement>(null);
  const rightColRef = useRef<HTMLDivElement>(null);
  const [svcCollapsedMinH, setSvcCollapsedMinH] = useState(0);
  const svcMinHBaselineRef = useRef(0);
  useEffect(() => {
    const measure = () => {
      const left = leftColRef.current;
      const right = rightColRef.current;
      if (!left || !right) { svcMinHBaselineRef.current = 0; setSvcCollapsedMinH(0); return; }
      const lr = left.getBoundingClientRect();
      const rr = right.getBoundingClientRect();
      const sideBySide = rr.left >= lr.right - 1; // two-column grid (lg+)
      const first = right.firstElementChild as HTMLElement | null;
      // Cross-column parity uses the right column's first card's COLLAPSED
      // height. The header-zone proxy was tried and is unmeasurable in the
      // expanded state (the right cards are custom shells: no
      // data-slot=card-header, no stable inline min-height), and any live
      // re-measure while the first card is EXPANDED (Totals / Throughput)
      // inflates the collapsed service + throughput cards into empty
      // stretched boxes — the bug this replaces. So: capture the collapsed
      // height ONCE (an expanded right card is always far taller than any
      // collapsed card) and freeze it while the first card stays expanded.
      let base = 0;
      if (first) {
        const inline = parseFloat(first.style.minHeight) || 0;
        base = inline || Math.round(first.getBoundingClientRect().height);
        if (!svcMinHBaselineRef.current && base > 150) {
          // Mounted with the first card already expanded: every card carries
          // the standing collapsed-height min-h class — use it as the base.
          const m = first.className.match(/min-h-\[(\d+)px\]/);
          if (m) base = parseInt(m[1], 10);
        }
      }
      if (base > 0 && base <= 150) svcMinHBaselineRef.current = base;
      const h = sideBySide && svcMinHBaselineRef.current ? svcMinHBaselineRef.current : 0;
      setSvcCollapsedMinH((prev) => (prev === h ? prev : h));
    };
    measure();
    const ro = new ResizeObserver(measure);
    if (rightColRef.current) ro.observe(rightColRef.current);
    const first = rightColRef.current?.firstElementChild;
    if (first) ro.observe(first);
    window.addEventListener('resize', measure);
    return () => {
      ro.disconnect();
      window.removeEventListener('resize', measure);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [services, selectedService, cardOrder]);

  return (
    <div className="min-h-screen bg-background flex">
      <SystemSidebar
        // collapsed={sidebarCollapsed}
        // onToggleCollapsed={toggleSidebar}
        systemInfo={systemInfo}
        loading={systemLoading}
        gpus={gpus}
        gpusLoading={gpusLoading}
        services={services}
        pollSeconds={pollSeconds}
        onPollSecondsChange={handlePollSecondsChange}
      />

      <main className={`flex-1 pt-2 pb-6 overflow-y-auto transition-[margin] duration-300 ${/* sidebarCollapsed ? 'ml-0 pl-11 pr-6' : */ 'ml-72 px-6'}`}>
        {/* No max-w/mx-auto: content starts at the same left edge as the
            sidebar's text (both px-6), at every window width. */}
        {/* NO max-w cap when collapsed (user, 2026-12-05): capping the content
            at its expanded width left a big opening on the far right — the
            right edge is what must not move. Collapsed cards keep the same
            right edge (pr-6); only their left edge shifts. */}
        <div className="space-y-3">
          <section>
            {/* One top bar: the section title + Add service on the left, and
                every page control on a single line to the right — the two
                style pickers, language, the manager updater, Hugging Face and
                Unload all. (The style/language/updater cluster used to wrap to
                a second line below Hugging Face, costing a row of height.)
                flex-wrap keeps the row usable on narrow screens, and Unload
                all stays at the far right, away from the other controls. */}
            {/* No per-row nudges: collapsed main already has pl-11 so the
                title and cards line up clear right of the parked arrow. */}
            <div className="flex flex-wrap items-center gap-2 mb-2">
              <div className="flex items-center gap-0.5 rounded-lg border border-border bg-card p-0.5">
                <button
                  onClick={() => pickTab('dashboard')}
                  className={`h-7 px-2.5 rounded-md text-xs cursor-pointer ${tab === 'dashboard' ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:text-foreground'}`}
                >
                  {t('page.tabDashboard')}
                </button>
                <button
                  onClick={() => pickTab('chat')}
                  className={`h-7 px-2.5 rounded-md text-xs cursor-pointer ${tab === 'chat' ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:text-foreground'}`}
                >
                  {t('chat.tab')}
                </button>
              </div>
              {tab === 'chat' ? (
                <MessageSquare className="h-5 w-5 text-primary" />
              ) : (
                <Server className="h-5 w-5 text-primary" />
              )}
              <h2 className="text-xl font-display font-bold text-foreground">{tab === 'chat' ? t('chat.tabTitle') : t('page.modelServices')}</h2>
              {tab === 'dashboard' && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => setShowAddService(true)}
                  className="h-7 gap-1 px-2 text-[11px]"
                >
                  <Plus className="h-3 w-3" />
                  {t('page.addService')}
                </Button>
              )}
              <div className="ml-auto flex flex-wrap items-center gap-1.5">
                <UpdateAllButton />
                <StackBackupButtons />
                <AlertsButton />
                <ThemeToggle />
                <LanguageToggle />
                <UpdaterButton />
                <ModelsMenu />
                <Button
                  size="sm"
                  variant="destructive"
                  onClick={handleStopAll}
                  disabled={stopAllLoading}
                  title={t('page.unloadAll')}
                  className="h-7 gap-1 px-2 text-[11px]"
                >
                  <PowerOff className="h-3 w-3" />
                  <span className="hidden xl:inline">
                    {stopAllLoading ? t('page.unloading') : t('page.unloadAll')}
                  </span>
                </Button>
                <label
                  className="flex h-7 cursor-pointer select-none items-center gap-1.5 px-1 text-[11px] text-muted-foreground"
                  title={t('page.unloadOnQuitHint')}
                >
                  <input
                    type="checkbox"
                    className="h-3 w-3 cursor-pointer"
                    checked={unloadOnQuit}
                    onChange={e => toggleUnloadOnQuit(e.target.checked)}
                  />
                  <span className="hidden xl:inline">{t('page.unloadOnQuit')}</span>
                </label>
              </div>
            </div>

            {tab === 'chat' ? (
              <ChatTab services={services || null} />
            ) : servicesLoading ? (
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                <Skeleton className="h-64 rounded-xl" />
                <Skeleton className="h-64 rounded-xl" />
              </div>
            ) : (
              <>
                {/* The service switcher now lives in the card itself (its name is
                    a searchable picker — see ServiceNamePicker), so there is no
                    separate "Service:" row here any more; the card starts
                    immediately under the top bar. */}
                {/* Layout: (ServiceDetail + ComfyUI Start + installer pickers) left, (TotalsCard + ThroughputChart) right */}
                <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 items-start">
                  <div ref={leftColRef} className="flex flex-col gap-3">
                    {services && selectedService ? (
                      <ServiceDetail
                        // Remount per service so nothing from the previous
                        // card (context readouts, VRAM estimate, open dialogs)
                        // can bleed into the one you switched to.
                        key={effectiveKey}
                        serviceKey={effectiveKey}
                        service={selectedService}
                        availableGpus={gpus || []}
                        onViewLogs={handleViewLogs}
                        onRemoved={handleServiceRemoved}
                        services={services}
                        onServiceChange={setSelectedKey}
                        collapsedMinH={svcCollapsedMinH}
                        pollSeconds={pollSeconds}
                      />
                    ) : null}
                    {/* ComfyUI/media-gen card now lives INSIDE InstallerSection's
                        orderable sequence — the service card stays pinned above. */}
                    <InstallerSection
                      activeServiceKey={effectiveKey}
                      orderLeft={cardOrder.left}
                      onMoveUpCard={(id) => moveUpCard('left', id)}
                      onViewComfyuiLogs={handleViewComfyuiLogs}
                      pollSeconds={pollSeconds}
                    />
                  </div>
                  <div ref={rightColRef} className="flex flex-col gap-3">
                    {services && selectedService ? null : (
                      <div className="rounded-xl border border-dashed border-border p-10 text-center text-sm text-muted-foreground">
                        {t('page.noServices')}
                      </div>
                    )}
                    {/* Right-column cards in saved order; ↑ swaps with the card
                        above. Totals/Throughput/Benchmarks only render with a
                        service selected, so the handle only appears once a
                        visible card actually exists above. */}
                    {(() => {
                      let shown = 0;
                      return cardOrder.right.map((id) => {
                        const hasSvc = !!services && !!selectedService;
                        let node: React.ReactNode = null;
                        if (id === 'totals' && hasSvc) node = <TotalsCard pollSeconds={pollSeconds} />;
                        else if (id === 'throughput' && hasSvc) node = (
                          <ThroughputChart
                            serviceKey={effectiveKey}
                            isRunning={selectedService!.status === 'running'}
                            collapsedMinH={svcCollapsedMinH}
                            pollSeconds={pollSeconds}
                          />
                        );
                        else if (id === 'benchmark' && hasSvc) node = (
                          <BenchmarkScoresCard activeServiceKey={effectiveKey} pollSeconds={pollSeconds} />
                        );
                        else if (id === 'livebench') node = <LiveBenchCard />;
                        if (!node) return null;
                        const canUp = shown > 0;
                        shown += 1;
                        return (
                          <Orderable key={id} id={id} canMoveUp={canUp} onMoveUp={(cid) => moveUpCard('right', cid)}>
                            {node}
                          </Orderable>
                        );
                      });
                    })()}
                  </div>
                </div>
              </>
            )}
          </section>
        </div>
      </main>

      <LogsViewer
        logUrl={logsState.logUrl}
        serviceName={logsState.serviceName}
        isOpen={logsState.isOpen}
        onClose={handleCloseLogs}
        pollSeconds={pollSeconds}
      />

      <AddServiceDialog
        open={showAddService}
        onOpenChange={setShowAddService}
        onGenerated={() => {}}
      />

      <Toaster position="top-right" offset={{ top: '90px', right: '16px' }} />
    </div>
  );
}
