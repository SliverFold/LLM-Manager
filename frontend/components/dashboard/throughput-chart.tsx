'use client';

import { useEffect, useRef, useState } from 'react';
import { getApiUrl } from '@/lib/api-config';
import { getSettings, saveSettings } from '@/lib/dashboard-settings';
import { Activity, Zap, Clock, Layers, List, Cpu, HardDrive, ChevronDown, ToggleLeft, ToggleRight } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { CustomSelect } from '@/components/ui/custom-select';
import type { ServiceMetrics } from '@/lib/types';
import { useLang } from '@/lib/i18n';
import { CURRENCIES, currencySymbol, parseDecimal } from '@/lib/currency';
import { useCurrency } from '@/lib/use-currency';
import { copyText } from '@/lib/clipboard';
import { pollMs } from '@/hooks/use-dashboard-data';

interface DataPoint {
  liveRate: number;
  avgRate: number;
}

interface PowerData {
  success?: boolean;
  running?: boolean;
  gpus?: number[];
  per_gpu?: { index: number; name: string; watts: number; shared?: boolean; share?: number }[];
  watts?: number;
  gpu_watts?: number;
  // CPU package watts measured via RAPL (needs one-time scripts/enable_cpu_power.sh);
  // cpu_watts is this service's estimated slice of the shared package.
  cpu_watts?: number | null;
  cpu_pkg_watts?: number | null;
  cpu_note?: string | null;
  // Set when RAPL exists but the kernel has it root-only: the script that
  // opens it (power row shows "Enable CPU power" with this command).
  cpu_setup_cmd?: string | null;
  watt_hours?: number;
  session_start_ts?: number | null;
  uptime_seconds?: number | null;
  gen_secs?: number;
}

interface CurrentMetrics {
  live?: number;
  avg?: number;
  prefill?: number;
  prefillAvg?: number;
  ttftAvg?: number;
  ttftMin?: number;
  ttftMax?: number;
  cacheHit?: number;
  cacheAvg?: number;
  cacheReported?: boolean;
  cacheAssumption?: number;
  running?: number;
  waiting?: number;
}

interface ThroughputChartProps {
  serviceKey: string;
  isRunning: boolean;
  // Collapsed height of the right column's other cards (measured in page):
  // keeps this card from sitting shorter than its neighbours when folded.
  collapsedMinH?: number;
  /** Dashboard refresh dial (seconds) — scales the metrics + power polls. */
  pollSeconds?: number;
}

const MAX_POINTS = 60; // ~2 minutes at 2s polling

// Loaders that serve the vLLM-style metrics payload (live/avg tok/s, prefill,
// TTFT, cache hits): vLLM directly, LM Studio (shaped like it), Paiton
// (OpenAI-compatible API), and Radiance (vLLM-style /metrics behind bearer
// auth) — all via _vllm_metrics_payload in app.py — plus llama.cpp, whose
// per-request timing lines the backend parses from the service log (TTFT /
// cache rows show — for it), and Strata, whose `strata monitor` snapshot the
// backend shapes into the same payload.
const VLLM_COMPATIBLE = new Set(['vllm', 'lmstudio', 'paiton', 'radiance', 'llama_cpp', 'strata']);

export function ThroughputChart({ serviceKey, isRunning, collapsedMinH = 0, pollSeconds }: ThroughputChartProps) {
  const { t } = useLang();
  const { currency, setCurrency } = useCurrency();
  const refreshMs = pollMs(pollSeconds);
  const [history, setHistory] = useState<DataPoint[]>([]);
  const [current, setCurrent] = useState<CurrentMetrics>({});
  const [metrics, setMetrics] = useState<ServiceMetrics | null>(null);
  // Service-config view (loader + persisted shim flag) — present even when
  // the service is stopped and /metrics returns nothing.
  const [svcFlag, setSvcFlag] = useState<{ loader?: string; shim?: boolean } | null>(null);

  useEffect(() => {
    let live = true;
    fetch(getApiUrl('/api/services'))
      .then((r) => r.json())
      .then((all) => {
        if (!live) return;
        const s = all?.[serviceKey];
        if (s) setSvcFlag({ loader: s.loader ?? undefined, shim: !!s.metrics_shim });
      })
      .catch(() => {});
    return () => { live = false; };
  }, [serviceKey]);

  // Metrics-shim toggle (silent backends only). stopPropagation: the header
  // row itself expands/collapses the card.
  const shimLoader = metrics?.loader ?? svcFlag?.loader;
  const shimOn = metrics?.shim_on ?? svcFlag?.shim ?? false;
  const shimToggle = shimLoader === 'lmstudio' || shimLoader === 'ollama';
  async function toggleShim() {
    const on = !shimOn;
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/shim`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ on }),
      });
      const data = await res.json();
      if (data.success) {
        setSvcFlag((f) => ({ ...(f ?? {}), shim: on }));
        if (metrics) setMetrics({ ...metrics, shim_on: on });
      }
    } catch {
      /* dashboard offline — leave state as-is */
    }
  }
  const [power, setPower] = useState<PowerData | null>(null);
  const [cpuSetupOpen, setCpuSetupOpen] = useState(false);
  const [cpuCmdCopied, setCpuCmdCopied] = useState(false);
  const [costPerKwh, setCostPerKwh] = useState<string>(() =>
    typeof window !== 'undefined' ? (localStorage.getItem('dashboard.costPerKwh') ?? '') : ''
  );
  // Collapse: the header row (title + live tok/s readout + chevron) stays;
  // chart, metric legend and power rows hide. Persisted per dashboard.
  const [expanded, setExpanded] = useState<boolean>(() => {
    try { return (localStorage.getItem('dashboard.throughputOpen') ?? '1') === '1'; } catch { return true; }
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.throughputOpen', expanded ? '1' : '0'); } catch {}
  }, [expanded]);

  const containerRef = useRef<HTMLDivElement>(null);
  const [chartSize, setChartSize] = useState({ w: 560, h: 120 });

  // Measure the actual container size so the chart scales with zoom/resize
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width } = entry.contentRect;
        if (width > 0) {
          // Fixed aspect ratio, now 4.7:1 — the plot is 75% of its original
          // height (width/3.5 -> width/4.67, floor 120 -> 90). Width stays
          // full-bleed so the card doesn't grow dead space on the sides.
          setChartSize({ w: width, h: Math.max(90, width / 4.7) });
        }
      }
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // Period-average cache hit for THIS service (ledger folded since the
  // totals reset) — arrives on the metrics payload as cache_hit_avg_pct.
  useEffect(() => {
    if (!isRunning) {
      setHistory([]);
      setCurrent({});
      setMetrics(null);
      return;
    }
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl(`/api/service/${serviceKey}/metrics`));
        const data: ServiceMetrics = await res.json();
        if (!cancelled && data.success) {
          setMetrics(data);
          if (VLLM_COMPATIBLE.has(data.loader)) {
            const live = data.live_tokens_per_sec ?? 0;
            const avg = data.avg_tokens_per_sec ?? 0;
            const prefill = data.live_prefill ?? 0;
            setCurrent({
              live,
              avg,
              prefill,
              prefillAvg: data.prefill_avg ?? undefined,
              ttftAvg: data.ttft_avg_s ?? undefined,
              ttftMin: data.ttft_min_s ?? undefined,
              ttftMax: data.ttft_max_s ?? undefined,
              cacheHit: data.cache_hit_pct ?? undefined,
              cacheAvg: data.cache_hit_avg_pct ?? undefined,
              cacheReported: data.cache_reported ?? undefined,
              cacheAssumption: data.cache_assumption_pct ?? undefined,
              running: data.requests_running,
              waiting: data.requests_waiting,
            });
            setHistory((prev) => {
              const point: DataPoint = { liveRate: live, avgRate: avg };
              return [...prev, point].slice(-MAX_POINTS);
            });
          }
        }
      } catch {
        // ignore transient poll failures
      }
    };
    poll();
    const id = setInterval(poll, refreshMs);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [isRunning, serviceKey, refreshMs]);

  // Reset the chart when the service key changes
  useEffect(() => {
    setHistory([]);
    setMetrics(null);
    setPower(null);
  }, [serviceKey]);

  // Power / energy polling (independent of the throughput poll — the wattage
  // and session cost keep showing even when the service is stopped)
  useEffect(() => {
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl(`/api/service/${serviceKey}/power`));
        const data: PowerData = await res.json();
        if (!cancelled && data.success) setPower(data);
      } catch {
        // ignore transient poll failures
      }
    };
    poll();
    const id = setInterval(poll, refreshMs);
    // Background tabs throttle setInterval to ~1/min, so a dashboard sitting
    // in another tab shows stale (usually idle-low) wattage until you look at
    // it. Poll again the moment the tab becomes visible so the numbers are
    // fresh without needing a page refresh.
    const onVis = () => {
      if (document.visibilityState === 'visible') poll();
    };
    document.addEventListener('visibilitychange', onVis);
    return () => {
      cancelled = true;
      clearInterval(id);
      document.removeEventListener('visibilitychange', onVis);
    };
  }, [serviceKey, refreshMs]);

  // The $/kWh rate's durable home is the backend (dashboard settings);
  // localStorage can be wiped between launches by some browsers.
  useEffect(() => {
    getSettings().then(s => {
      if (s && typeof s.cost_per_kwh === 'number') {
        setCostPerKwh(String(s.cost_per_kwh));
        try { localStorage.setItem('dashboard.costPerKwh', String(s.cost_per_kwh)); } catch {}
      }
    });
  }, []);

  const rate = parseDecimal(costPerKwh);
  const sessionCost = power && power.watt_hours != null && !isNaN(rate) && rate > 0
    ? (power.watt_hours / 1000) * rate
    : null;

  const fmtDuration = (secs: number) => {
    const h = Math.floor(secs / 3600);
    const m = Math.floor((secs % 3600) / 60);
    const s = Math.floor(secs % 60);
    return h > 0 ? `${h}h ${m}m` : m > 0 ? `${m}m ${s}s` : `${s}s`;
  };
  // Session generation time (work-gated, from the power ledger): s with one
  // decimal below 1m, m below 1h, h beyond.
  const fmtGen = (secs: number) => {
    if (secs < 60) return `${secs.toFixed(1)}s`;
    const h = secs / 3600;
    if (h < 1) return `${(secs / 60).toFixed(1)}m`;
    return `${h.toFixed(1)}h`;
  };

  const { w: width, h: height } = chartSize;
  const pad = { top: 16, right: 16, bottom: 28, left: 48 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;

  // Scale to the GENERATION rates only (not prefill, which is 100x larger)
  const genValues = history.flatMap((p) => [p.liveRate, p.avgRate]);
  const maxY = Math.max(20, ...genValues) * 1.2;

  const x = (i: number) => pad.left + (i / Math.max(1, MAX_POINTS - 1)) * plotW;
  const y = (v: number) => pad.top + plotH - (v / maxY) * plotH;

  const toPath = (key: keyof DataPoint) =>
    history.map((p, i) => `${i === 0 ? 'M' : 'L'} ${x(i).toFixed(1)} ${y(p[key]).toFixed(1)}`).join(' ');

  const fmt = (n: number) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : `${n.toFixed(0)}`);

  // Non-vLLM-compatible loaders: show loaded models + VRAM instead of a throughput chart
  const isVllm = !metrics || VLLM_COMPATIBLE.has(metrics.loader);

  return (
    <div
      className="bg-card border border-border/50 rounded-xl pl-1 pr-4 py-2 flex flex-col"
      style={!expanded && collapsedMinH ? { minHeight: collapsedMinH } : undefined}
    >
      {/* Header row is top-anchored in BOTH states, so expanding only grows
          the card downward — the title and tok/s readout never move. */}
      <div className="flex flex-col">
      <div
        className={`flex min-h-[33px] cursor-pointer select-none items-center gap-2 ${expanded ? 'mb-2' : ''}`}
        onClick={() => setExpanded((v) => !v)}
      >
        <Activity className="h-4 w-4 text-primary" />
        <h3 className="text-sm font-semibold text-foreground">{t('tc.title')}</h3>
        <span className="ml-auto text-xs font-mono text-muted-foreground">
          {isRunning && isVllm && current.live !== undefined
            ? `${current.live.toFixed(0)} tok/s`
            : isRunning && metrics?.loaded_models?.length
              ? t('tc.modelsLoaded', { n: metrics.loaded_models.length })
              : '—'}
        </span>
        {shimToggle && (
          <button
            type="button"
            aria-label={t('tc.shimTip')}
            title={t('tc.shimTip') + (metrics?.shim_hint ? ` (${metrics.shim_hint})` : '')}
            onClick={(e) => { e.stopPropagation(); void toggleShim(); }}
            className={`shrink-0 p-1 transition-colors ${shimOn ? 'text-emerald-500' : 'text-muted-foreground hover:text-foreground'}`}
          >
            {shimOn ? <ToggleRight className="h-5 w-5" /> : <ToggleLeft className="h-5 w-5" />}
          </button>
        )}
        <span
          title={expanded ? t('ui.collapseCard') : t('ui.expandCard')}
          className="shrink-0 p-1 text-muted-foreground"
        >
          <ChevronDown className={`h-4 w-4 transition-transform ${expanded ? 'rotate-180' : ''}`} />
        </span>
      </div>

      {/* Collapsed readout: the numbers you actually watch stay visible with
          the card closed — prefill, prefill average, average generation speed
          and the session power draw. */}
      {!expanded && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[10px] text-muted-foreground">
          {isVllm ? (
            <>
              <span>{t('tc.prefill')} <span className="font-mono text-foreground">{current.prefill !== undefined ? `${current.prefill.toFixed(0)} tok/s` : '—'}</span></span>
              <span>{t('tc.avgPrefill')} <span className="font-mono text-foreground">{current.prefillAvg !== undefined ? `${current.prefillAvg.toFixed(0)} tok/s` : '—'}</span></span>
              <span>{t('tc.avgGen')} <span className="font-mono text-foreground">{current.avg !== undefined ? `${current.avg.toFixed(1)} tok/s` : '—'}</span></span>
            </>
          ) : null}
          <span>{t('tc.sessionEnergy')} <span className="font-mono text-foreground">{(power?.watt_hours ?? 0).toFixed(2)} Wh</span></span>
          <span>{t('tc.uptime')} <span className="font-mono text-foreground">{power?.uptime_seconds != null && power.running ? fmtDuration(power.uptime_seconds) : '—'}</span></span>
        </div>
      )}

      </div>

      {expanded && (
      <>
      {!isRunning ? (
        <div className="flex-1 flex items-center justify-center text-sm text-muted-foreground min-h-[120px]">
          {t('tc.stoppedMsg')}
        </div>
      ) : isVllm ? (
        <>
          <div className="flex items-center gap-4 mb-2 text-xs">
            <span className="flex items-center gap-1">
              <span className="h-2 w-2 rounded-full bg-blue-500" /> {t('tc.live')}
            </span>
            <span className="flex items-center gap-1">
              <span className="h-2 w-2 rounded-full bg-emerald-500" /> {t('tc.avg')}
            </span>
          </div>

          <div ref={containerRef} className="w-full">
            {history.length < 2 ? (
              <Skeleton className="h-[120px] w-full" />
            ) : (
              <svg
                viewBox={`0 0 ${width} ${height}`}
                width={width}
                height={height}
                className="w-full h-auto"
                preserveAspectRatio="xMidYMid meet"
              >
                {/* grid lines */}
                {[0, 0.25, 0.5, 0.75, 1].map((f) => (
                  <line
                    key={f}
                    x1={pad.left}
                    y1={y(maxY * f)}
                    x2={width - pad.right}
                    y2={y(maxY * f)}
                    stroke="currentColor"
                    className="text-muted-foreground/20"
                    strokeWidth={1}
                  />
                ))}
                {/* y-axis labels */}
                {[0, 0.5, 1].map((f) => (
                  <text
                    key={f}
                    x={pad.left - 8}
                    y={y(maxY * f) + 4}
                    textAnchor="end"
                    className="fill-muted-foreground text-[10px] font-mono"
                  >
                    {fmt(maxY * f)}
                  </text>
                ))}
                {/* lines */}
                <path d={toPath('liveRate')} fill="none" stroke="#3b82f6" strokeWidth={2} />
                <path d={toPath('avgRate')} fill="none" stroke="#10b981" strokeWidth={2} />
              </svg>
            )}
          </div>

          {/* Prefill + averages + extra metrics — shown below the chart because
              prefill runs ~100x faster than generation (different scale) */}
          <div className="mt-2 pt-2 border-t border-border/40 text-xs space-y-1.5">
            <div className="flex items-center gap-2">
              <Zap className="h-3.5 w-3.5 text-amber-500" />
              <span className="text-muted-foreground">{t('tc.prefill')}</span>
              <span className="font-mono text-foreground">
                {current.prefill !== undefined ? `${current.prefill.toFixed(0)} tok/s` : '—'}
              </span>
              <span className="text-muted-foreground">{t('tc.prefillAvg')}</span>
              <span className="font-mono text-foreground">
                {current.prefillAvg !== undefined ? `${current.prefillAvg.toFixed(0)} tok/s` : '—'}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <Activity className="h-3.5 w-3.5 text-emerald-500" />
              <span className="text-muted-foreground">{t('tc.avgGen')}</span>
              <span className="font-mono text-foreground">
                {current.avg !== undefined ? `${current.avg.toFixed(1)} tok/s` : '—'}
              </span>
              <span className="text-muted-foreground text-[10px]">{t('tc.avgGenNote')}</span>
            </div>
            <div className="flex items-center gap-2">
              <Clock className="h-3.5 w-3.5 text-sky-500" />
              <span className="text-muted-foreground">{t('tc.ttft')}</span>
              <span className="font-mono text-foreground">
                {current.ttftAvg !== undefined ? `${current.ttftAvg.toFixed(2)}s` : '—'}
              </span>
              <span className="text-muted-foreground">
                {current.ttftMin !== undefined && current.ttftMax !== undefined
                  ? `(${current.ttftMin.toFixed(2)}s–${current.ttftMax.toFixed(2)}s)`
                  : ''}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <Layers className="h-3.5 w-3.5 text-violet-500" />
              <span className="text-muted-foreground">{t('tc.cacheHit')}</span>
              <span className="font-mono text-foreground">
                {current.cacheHit !== undefined
                  ? `${current.cacheHit.toFixed(1)}%`
                  : current.cacheReported === false
                    ? <>{t('tc.cacheNotReported')}{current.cacheAssumption ? <span className="text-muted-foreground"> (assuming {current.cacheAssumption}%)</span> : null}</>
                    : '—'}
              </span>
              {current.cacheAvg !== undefined && current.cacheAvg !== null ? (
                <span className="text-muted-foreground" title={t('tc.cacheAvgHint')}>
                  ({t('tc.cacheAvg')} {current.cacheAvg.toFixed(1)}%)
                </span>
              ) : null}
            </div>
            <div className="flex items-center gap-2">
              <List className="h-3.5 w-3.5 text-rose-500" />
              <span className="text-muted-foreground">{t('tc.requests')}</span>
              <span className="font-mono text-foreground">
                {current.running !== undefined
                  ? t('tc.runningWaiting', { r: current.running, w: current.waiting ?? 0 })
                  : '—'}
              </span>
            </div>
          </div>
        </>
      ) : (
        // Non-vLLM backend: show what's loaded (models + VRAM) instead of a chart
        <div className="flex-1 flex flex-col min-h-[120px]">
          {metrics?.detail && (
            <div className="text-xs text-muted-foreground mb-2">{metrics.detail}</div>
          )}
          {metrics?.loaded_models && metrics.loaded_models.length > 0 ? (
            <div className="space-y-2">
              {metrics.loaded_models.map((m, i) => (
                <div key={i} className="flex items-center justify-between gap-2 text-xs border border-border/40 rounded-md p-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <Cpu className="h-3.5 w-3.5 text-primary shrink-0" />
                    <span className="font-mono text-foreground truncate" title={m.name}>{m.name}</span>
                  </div>
                  <div className="flex items-center gap-3 font-mono text-muted-foreground shrink-0">
                    {m.size_gb !== undefined && <span>{m.size_gb.toFixed(1)} GB</span>}
                    {m.vram_gb !== undefined && (
                      <span className="flex items-center gap-1">
                        <HardDrive className="h-3 w-3" />
                        {m.vram_gb.toFixed(1)} GB VRAM
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="flex-1 flex items-center justify-center text-sm text-muted-foreground">
              {metrics?.loaded_models?.length === 0
                ? t('tc.noModels')
                : t('tc.loading')}
            </div>
          )}
          {metrics?.version && (
            <div className="mt-2 pt-2 border-t border-border/40 text-[10px] font-mono text-muted-foreground">
              {metrics.loader} {metrics.version}
            </div>
          )}
        </div>
      )}

      {/* Power & cost — always shown (last session's numbers persist when stopped) */}
      <div className="mt-2 pt-2 border-t border-border/40 text-xs">
        <div className="flex items-center gap-2">
          <Zap className="h-3.5 w-3.5 text-yellow-500 shrink-0" />
          <span className="text-muted-foreground">{t('tc.power')}</span>
          {power && power.per_gpu && power.per_gpu.length > 0 ? (
            <span className="font-mono text-foreground">
              {power.per_gpu.map((g, i) => (
                <span key={g.index}>
                  {i > 0 && <span className="text-muted-foreground"> + </span>}
                  GPU{g.index} {g.watts.toFixed(0)}W
                  {g.shared && <span className="text-muted-foreground"> (1/{g.share})</span>}
                </span>
              ))}
              {power.cpu_watts != null && (
                <span title={power.cpu_pkg_watts != null ? `This service's slice of the CPU's draw. The whole package is using ${power.cpu_pkg_watts.toFixed(0)} W right now; the service's own CPU work (preprocessing, token plumbing) is only part of it — the GPU does most of the inference.` : undefined}>
                  <span className="text-muted-foreground"> + </span>
                  CPU {power.cpu_watts.toFixed(0)}W
                  {power.cpu_pkg_watts != null ? (
                    <span className="text-muted-foreground/70"> of {power.cpu_pkg_watts.toFixed(0)}W</span>
                  ) : null}
                </span>
              )}
              <span className="text-muted-foreground"> = </span>
              <span className="font-semibold">{(power.watts ?? 0).toFixed(0)} W</span>
            </span>
          ) : (
            <span className="font-mono text-muted-foreground">{t('tc.noGpuConfigured')}</span>
          )}
          {power?.cpu_note === 'unreadable' && (
            <button
              onClick={() => setCpuSetupOpen((v) => !v)}
              className="ml-auto rounded-md border border-input bg-background px-2 py-0.5 text-[11px] text-muted-foreground hover:text-foreground"
            >
              {t('tc.cpuPowerBtn')}
            </button>
          )}
        </div>
        <div className="flex items-center gap-2 mt-1.5">
          <span className="text-muted-foreground">{t('tc.sessionEnergy')}</span>
          <span className="font-mono text-foreground">{(power?.watt_hours ?? 0).toFixed(2)} Wh</span>
          <span className="text-muted-foreground">·</span>
          <span className="font-mono text-muted-foreground">
            {power?.uptime_seconds != null && power.running ? fmtDuration(power.uptime_seconds) : '—'}
          </span>
          <span className="text-muted-foreground">·</span>
          <span className="text-muted-foreground">{t('tc.genTime')}</span>
          <span className="font-mono text-foreground">
            {power?.running ? fmtGen(power?.gen_secs ?? 0) : '—'}
          </span>
          <span className="ml-auto flex items-center gap-1.5">
            <span className="text-muted-foreground">{t('tc.costPerKwh')}</span>
            <input
              type="text"
              inputMode="decimal"
              value={costPerKwh}
              onChange={(e) => {
                setCostPerKwh(e.target.value);
                try { localStorage.setItem('dashboard.costPerKwh', e.target.value); } catch {}
                // Also persist server-side so the rate survives browsers
                // that wipe localStorage. Text input on purpose: a number
                // input would reject comma decimals (fr/de/es/pt/ru) —
                // parseDecimal normalizes "0,12" -> 0.12 before saving.
                const v = e.target.value;
                const n = parseDecimal(v);
                if (v !== '' && !isNaN(n)) {
                  saveSettings({ cost_per_kwh: n });
                }
              }}
              placeholder="0.00"
              className="w-16 rounded-md border border-input bg-background px-1.5 py-0.5 text-xs font-mono text-foreground"
            />
          </span>
        </div>
        <div className="flex items-center gap-2 mt-1.5">
          <span className="text-muted-foreground">{t('tc.sessionCost')}</span>
          <span className="font-mono text-foreground">
            {sessionCost !== null ? `${currencySymbol(currency)}${sessionCost.toFixed(sessionCost < 1 ? 4 : 2)}` : '—'}
          </span>
          <span className="text-muted-foreground text-[10px]">{t('tc.powerNote')}</span>
          <span className="ml-auto flex items-center gap-1.5">
            <span className="text-muted-foreground">{t('tc.currency')}</span>
            <CustomSelect
              value={currency}
              onChange={(v) => setCurrency(v)}
              triggerClassName="border border-input bg-background px-1.5 py-0.5 text-xs font-mono"
              items={CURRENCIES.map((c) => ({ value: c.code, label: <>{c.symbol} {c.code}</> }))}
            />
          </span>
        </div>
        {cpuSetupOpen && power?.cpu_note === 'unreadable' && power.cpu_setup_cmd && (
          <div className="mt-1.5 rounded-md border border-border/60 bg-muted/30 px-2 py-1.5 text-[11px]">
            <p className="text-muted-foreground">{t('tc.cpuPowerHint')}</p>
            <div className="mt-1 flex items-center gap-2">
              <code className="font-mono text-foreground break-all">sudo {power.cpu_setup_cmd}</code>
              <button
                onClick={() => {
                  void copyText(`sudo ${power.cpu_setup_cmd}`).then(ok => {
                    if (ok) {
                      setCpuCmdCopied(true);
                      setTimeout(() => setCpuCmdCopied(false), 2000);
                    }
                  });
                }}
                className="text-muted-foreground hover:text-foreground whitespace-nowrap"
              >
                {cpuCmdCopied ? t('tc.cpuPowerCopied') : t('tc.cpuPowerCopy')}
              </button>
            </div>
          </div>
        )}
      </div>
      </>
      )}
    </div>
  );
}
