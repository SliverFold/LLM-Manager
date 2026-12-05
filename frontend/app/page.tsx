'use client';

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
import { InstallerSection } from '@/components/dashboard/installer-section';
import { Skeleton } from '@/components/ui/skeleton';
import { Button } from '@/components/ui/button';
import { Toaster } from '@/components/ui/sonner';
import { useState, useEffect, useRef } from 'react';
import { Server, PowerOff, Plus, Brain } from 'lucide-react';
import { toast } from 'sonner';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';

export default function DashboardPage() {
  // Dashboard refresh rate (seconds) — set by the 1/2/3 buttons in the
  // sidebar footer, next to the "Last updated" timer. Persisted so the
  // choice survives reloads. 2s is the default (see use-dashboard-data.ts).
  // Restored AFTER mount, not in the useState initializer: on the server
  // there is no localStorage, so an initializer that reads it would make
  // the first client render differ from the SSR markup (hydration
  // mismatch) and leave the active button stuck on the SSR default.
  // Left sidebar collapse — DISABLED 2026-12-05 (arrow removed from the
  // sidebar; keeping the machinery commented in case we bring it back).
  // Hydrated after mount (SSR-safe) and persisted.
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
  const CARD_LEFT_DEFAULT = ['backend', 'frontend', 'system', 'media'];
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
      .then((d) => setCardOrder({
        left: mergeOrder(d?.order?.left, CARD_LEFT_DEFAULT).filter((id) => id !== 'comfy'),
        right: mergeOrder(d?.order?.right, CARD_RIGHT_DEFAULT),
      }))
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
  const [showAddService, setShowAddService] = useState(false);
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
  useEffect(() => {
    const measure = () => {
      const left = leftColRef.current;
      const right = rightColRef.current;
      if (!left || !right) { setSvcCollapsedMinH(0); return; }
      const lr = left.getBoundingClientRect();
      const rr = right.getBoundingClientRect();
      const sideBySide = rr.left >= lr.right - 1; // two-column grid (lg+)
      const first = right.firstElementChild as HTMLElement | null;
      // Match the right card's HEADER zone, not its full height: expanding
      // that card (Totals, Throughput…) must not stretch the collapsed
      // service card into empty space. The header zone keeps the same height
      // collapsed and expanded, and header + py-2 (16px) equals the right
      // card's full collapsed height — so the two cards still align at top.
      const hdr = first ? first.querySelector('[data-slot=card-header]') as HTMLElement | null : null;
      // A collapsed card carries its collapsed box height as an INLINE
      // minHeight (the collapse wiring sets it), while an expanded card has
      // no inline minHeight and a much taller rect. Derive the header zone
      // from whichever is stable: the inline minHeight collapses to
      // (header + 16px), so subtract it; otherwise read the header rect.
      // Measuring the live rect instead let expanding the right column's
      // first card (Total Generation / Generation Throughput) inflate the
      // collapsed service card's min-height — it visibly stretched open.
      const inlineMinH = first ? parseFloat(first.style.minHeight) || 0 : 0;
      const h = sideBySide && first
        ? (inlineMinH ? Math.round(inlineMinH - 16)
          : Math.round(hdr ? hdr.getBoundingClientRect().height : first.getBoundingClientRect().height))
        : 0;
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
      {/* collapsed / onToggleCollapsed props commented out below: sidebar
          collapse disabled 2026-12-05 (state + arrow in system-sidebar.tsx). */}
      <SystemSidebar
        systemInfo={systemInfo}
        loading={systemLoading}
        gpus={gpus}
        gpusLoading={gpusLoading}
        services={services}
        pollSeconds={pollSeconds}
        onPollSecondsChange={handlePollSecondsChange}
      />

      {/* Sidebar collapse disabled 2026-12-05: the collapsed-branch classes
          (ml-0 pl-[38px] pr-6 / max-w cap) are commented alongside. */}
      <main className={`flex-1 pt-2 pb-6 overflow-y-auto transition-[margin] duration-300 ml-72 px-6 ${/* sidebarCollapsed ? 'ml-0 pl-[38px] pr-6' : */ ''}`}>
        {/* No max-w/mx-auto: content starts at the same left edge as the
            sidebar's text (both px-6), at every window width. */}
        {/* When the sidebar is collapsed, cap the content at its expanded
            width (100vw - sidebar - padding) so the cards never stretch
            across the whole screen; the freed space lands on the right. */}
        <div className="space-y-3">{/* sidebarCollapsed ? 'max-w-[calc(100vw-21rem)]' : '' */}
          <section>
            {/* One top bar: the section title + Add service on the left, and
                every page control on a single line to the right — the two
                style pickers, language, the manager updater, Hugging Face and
                Unload all. (The style/language/updater cluster used to wrap to
                a second line below Hugging Face, costing a row of height.)
                flex-wrap keeps the row usable on narrow screens, and Unload
                all stays at the far right, away from the other controls. */}
            {/* No per-row nudges: collapsed main already has pl-[38px] so the
                title and cards line up just right of the parked corner arrow. */}
            <div className="flex flex-wrap items-center gap-2 mb-2">
              <Server className="h-5 w-5 text-primary" />
              <h2 className="text-xl font-display font-bold text-foreground">{t('page.modelServices')}</h2>
              <Button
                size="sm"
                variant="outline"
                onClick={() => setShowAddService(true)}
                className="h-7 gap-1 px-2 text-[11px]"
              >
                <Plus className="h-3 w-3" />
                {t('page.addService')}
              </Button>
              <div className="ml-auto flex flex-wrap items-center gap-1.5">
                <ThemeToggle />
                <LanguageToggle />
                <UpdaterButton />
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => window.open('https://huggingface.co/models', '_blank', 'noopener')}
                  title={t('page.huggingface')}
                  className="h-7 gap-1 px-2 text-[11px]"
                >
                  <Brain className="h-3 w-3" />
                  {/* Label collapses below xl (1280px) to keep the bar on one line. */}
                  <span className="hidden xl:inline">{t('page.huggingface')}</span>
                </Button>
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
              </div>
            </div>

            {servicesLoading ? (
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
                      />
                    ) : null}
                    {/* ComfyUI/media-gen card now lives INSIDE InstallerSection's
                        orderable sequence — the service card stays pinned above. */}
                    <InstallerSection
                      activeServiceKey={effectiveKey}
                      orderLeft={cardOrder.left}
                      onMoveUpCard={(id) => moveUpCard('left', id)}
                      onViewComfyuiLogs={handleViewComfyuiLogs}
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
                        if (id === 'totals' && hasSvc) node = <TotalsCard />;
                        else if (id === 'throughput' && hasSvc) node = (
                          <ThroughputChart
                            serviceKey={effectiveKey}
                            isRunning={selectedService!.status === 'running'}
                            collapsedMinH={svcCollapsedMinH}
                          />
                        );
                        else if (id === 'benchmark' && hasSvc) node = (
                          <BenchmarkScoresCard activeServiceKey={effectiveKey} />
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
      />

      <AddServiceDialog
        open={showAddService}
        onOpenChange={setShowAddService}
        onGenerated={() => {}}
      />

      <Toaster position="top-right" />
    </div>
  );
}
