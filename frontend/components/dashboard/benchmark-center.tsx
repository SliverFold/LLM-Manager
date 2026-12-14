'use client';

import { CustomSelect } from '@/components/ui/custom-select';
/* eslint-disable @typescript-eslint/no-explicit-any */

// Benchmark & Auto-Tuning Center: a header button that opens a full dialog.
// Every number shown comes from a run record or the live progress file of a
// running job; anything not measured is shown as "—" (unavailable), never 0.
// Closing the dialog never cancels a job, and the dialog re-attaches to a
// running job after a page reload (/api/benchcenter/active).
import { Fragment, useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import {
  CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis, BarChart, Bar,
} from 'recharts';
import { Gauge, Loader2, Play, Square, Star, Download, Trash2, RotateCcw, Check, Save, FileJson, GitCompare } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Progress } from '@/components/ui/progress';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';

const api = (p: string) => getApiUrl(`/api/benchcenter${p}`);
async function getJ(p: string) { const r = await fetch(api(p)); return r.json(); }
async function postJ(p: string, body: unknown) {
  const r = await fetch(api(p), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  return r.json();
}

const NA = '—';
function fmt(v: any, d = 1, unit = ''): string {
  if (v === null || v === undefined || (typeof v === 'number' && !isFinite(v))) return NA;
  if (typeof v === 'boolean') return v ? 'yes' : 'no';
  if (typeof v === 'number') return `${v.toFixed(d)}${unit}`;
  return String(v);
}
// Parameter values are shown as configured: 32768 stays 32768, lists join with "+".
function fmtParam(v: any): string {
  if (Array.isArray(v)) return v.length ? v.join('+') : NA;
  if (typeof v === 'number' && Number.isInteger(v)) return String(v);
  return fmt(v);
}
const pct = (v: any) => (v === null || v === undefined ? NA : `${v > 0 ? '+' : ''}${Number(v).toFixed(1)}%`);
const mb = (v: any) => (v === null || v === undefined ? NA : `${(v / 1024).toFixed(1)} GiB`);
const ctxL = (v: any) => (v === null || v === undefined ? NA : v % 1024 === 0 ? `${v / 1024}Ki` : String(v));
const dur = (s: any) => {
  if (s === null || s === undefined) return NA;
  const m = Math.floor(s / 60);
  return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}m ${Math.floor(s % 60)}s`;
};
const when = (t: any) => (t ? new Date(t * 1000).toLocaleString() : NA);

const STATUS_COLOR: Record<string, string> = {
  validated: 'bg-emerald-600', done: 'bg-emerald-600', running: 'bg-sky-600', failed: 'bg-red-600',
  unsupported: 'bg-zinc-500', skipped: 'bg-zinc-500', unstable: 'bg-amber-600', estimated: 'bg-violet-600',
  outdated: 'bg-zinc-600', cancelled: 'bg-zinc-600', interrupted: 'bg-amber-700', rolled_back: 'bg-amber-600',
  incomplete: 'bg-amber-600', pending: 'bg-zinc-500', queued: 'bg-zinc-500',
};
function StatusBadge({ s }: { s?: string }) {
  return <Badge className={`${STATUS_COLOR[s || ''] || 'bg-zinc-500'} text-white text-[10px]`}>{s || NA}</Badge>;
}

const TABS = ['overview', 'performance', 'longctx', 'multiagent', 'quality', 'memory', 'autotune',
  'recommendations', 'comparison', 'history'] as const;
type Tab = typeof TABS[number];

const SERIES_COLORS = ['#3b82f6', '#10b981', '#f59e0b', '#ef4444', '#8b5cf6', '#06b6d4'];

// ------------------------------------------------------------------ button

// Opens the Center from elsewhere on the dashboard (the Benchmarks card),
// optionally with a target preselected: the Center reads its target from
// localStorage when it mounts.
const OPEN_EVENT = 'benchcenter:open';
export function openBenchmarkCenter(targetId?: string) {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(OPEN_EVENT, { detail: { target: targetId } }));
}

export function BenchmarkCenterButton() {
  const { t } = useLang();
  const [open, setOpen] = useState(false);
  const [running, setRunning] = useState(false);
  useEffect(() => {
    const onOpen = (e: Event) => {
      const target = (e as CustomEvent<{ target?: string }>).detail?.target;
      if (target) {
        try { localStorage.setItem('bc.target', target); } catch { /* private mode */ }
      }
      setOpen(true);
    };
    window.addEventListener(OPEN_EVENT, onOpen);
    return () => window.removeEventListener(OPEN_EVENT, onOpen);
  }, []);
  useEffect(() => {
    let stop = false;
    const tick = async () => {
      try { const d = await getJ('/active'); if (!stop) setRunning((d.runs || []).length > 0); } catch { /* backend restarting */ }
    };
    void tick();
    const id = setInterval(tick, 5000);
    return () => { stop = true; clearInterval(id); };
  }, []);
  return (
    <>
      <Button size="sm" variant="outline" className="h-6 gap-1 px-1.5 text-[10px]" onClick={() => setOpen(true)}
              title={t('bcc.title')}>
        {running ? <Loader2 className="h-3 w-3 animate-spin" /> : <Gauge className="h-3 w-3" />}
        <span className="hidden xl:inline">{t('bcc.button')}</span>
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-[min(1400px,96vw)] sm:max-w-[min(1400px,96vw)] h-[92vh] overflow-hidden flex flex-col p-4">
          <DialogHeader><DialogTitle className="flex items-center gap-2"><Gauge className="h-5 w-5" />{t('bcc.title')}</DialogTitle></DialogHeader>
          {open && <BenchmarkCenter />}
        </DialogContent>
      </Dialog>
    </>
  );
}

// ------------------------------------------------------------------ main

function BenchmarkCenter() {
  const { t } = useLang();
  const [tab, setTab] = useState<Tab>(() => {
    // Reopen the Center on the tab you last used.
    try { const v = localStorage.getItem('bc.tab'); return (TABS as readonly string[]).includes(v || '') ? (v as Tab) : 'overview'; } catch { return 'overview'; }
  });
  useEffect(() => { try { localStorage.setItem('bc.tab', tab); } catch { /* private mode */ } }, [tab]);
  const [targets, setTargets] = useState<any[]>([]);
  const [busy, setBusy] = useState<Record<string, string>>({});
  const [tid, setTid] = useState<string>(() => (typeof window !== 'undefined' && localStorage.getItem('bc.target')) || '');
  const [meta, setMeta] = useState<any>(null);
  const [active, setActive] = useState<any[]>([]);
  const [runs, setRuns] = useState<any[]>([]);
  const [runId, setRunId] = useState<string>('');
  const [run, setRun] = useState<any>(null);
  const [compareIds, setCompareIds] = useState<string[]>([]);
  const [applyFor, setApplyFor] = useState<any>(null);

  const loadTargets = useCallback(async () => {
    try {
      const d = await getJ('/targets');
      if (d.success) {
        setTargets(d.targets); setBusy(d.busy || {});
        if (!d.targets.find((x: any) => x.id === tid)) {
          // default to the first *running* target (falls back to the first at all)
          const firstLive = d.targets.find((x: any) => x.running) || d.targets[0];
          if (firstLive) setTid(firstLive.id);
        }
      }
    } catch { /* keep */ }
  }, [tid]);
  const loadRuns = useCallback(async () => {
    try { const d = await getJ('/runs'); if (d.success) setRuns(d.runs); } catch { /* keep */ }
  }, []);
  useEffect(() => { void loadTargets(); void loadRuns(); getJ('/presets').then((d) => d.success && setMeta(d)).catch(() => {}); }, [loadTargets, loadRuns]);
  useEffect(() => { if (tid) localStorage.setItem('bc.target', tid); }, [tid]);

  // live jobs: re-attach after reload; refresh history when one finishes
  useEffect(() => {
    let prev = 0;
    const tick = async () => {
      try {
        const d = await getJ('/active');
        const n = (d.runs || []).length;
        setActive(d.runs || []);
        if (n < prev) { void loadRuns(); void loadTargets(); }
        prev = n;
      } catch { /* backend restarting */ }
    };
    void tick();
    const id = setInterval(tick, 1500);
    return () => clearInterval(id);
  }, [loadRuns, loadTargets]);

  // the run shown in the result tabs: chosen one, else newest for this target
  const targetRuns = useMemo(() => runs.filter((r) => !r.legacy && r.target?.id === tid), [runs, tid]);
  useEffect(() => {
    const id = runId || targetRuns.find((r) => r.status === 'done')?.id || targetRuns[0]?.id;
    if (!id) { setRun(null); return; }
    getJ(`/runs/${id}`).then((d) => d.success && setRun(d.run)).catch(() => {});
  }, [runId, targetRuns, active.length]);

  const target = targets.find((x) => x.id === tid);
  const label = (k: Tab) => t(`bcc.tab.${k}`);
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted-foreground">{t('bcc.target')}</span>
        <CustomSelect className="min-w-48" triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
                value={tid} onChange={(v) => { setTid(v); setRunId(''); }}
                items={[
                  ...(targets.length === 0 ? [{ value: '', label: t('bcc.noTargets') }] : []),
                  ...targets.map((x) => ({ value: x.id, label: (
                    <span className="flex min-w-0 items-center gap-1.5">
                      <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${x.running ? 'bg-emerald-500' : 'bg-muted-foreground/40'}`} title={x.running ? t('sd.running') : t('sd.stopped')} />
                      <span className="truncate">{x.name} · {x.backend}</span>
                    </span>) })),
                ]} />
        {target && <Badge className={target.running ? 'bg-emerald-600 text-white' : 'bg-zinc-500 text-white'}>
          {target.running ? t('bcc.running') : t('bcc.stopped')}</Badge>}
        {busy[tid] && <Badge className="bg-sky-600 text-white">{t('bcc.busy')}</Badge>}
        {run && <span className="ml-auto text-muted-foreground">{t('bcc.showing')}: <b>{run.name}</b> · {when(run.created)}
          {runId && <button className="ml-2 underline" onClick={() => setRunId('')}>{t('bcc.latest')}</button>}</span>}
      </div>
      {active.map((p) => <LiveJob key={p.run_id} p={p} />)}
      <div className="flex flex-wrap gap-1 border-b border-border pb-1">
        {TABS.map((k) => (
          <button key={k} onClick={() => setTab(k)}
                  className={`rounded-md px-2 py-1 ${tab === k ? 'bg-primary text-primary-foreground' : 'hover:bg-muted'}`}>
            {label(k)}
          </button>
        ))}
      </div>
      <div className="min-h-0 flex-1 overflow-auto pr-1">
        {tab === 'overview' && <Overview target={target} meta={meta} run={run} active={active}
                                         onStarted={() => { setRunId(''); void loadRuns(); }} />}
        {tab === 'performance' && <Performance run={run} />}
        {tab === 'longctx' && <LongContext run={run} />}
        {tab === 'multiagent' && <MultiAgent run={run} />}
        {tab === 'quality' && <Quality run={run} />}
        {tab === 'memory' && <Memory run={run} />}
        {/* 'Classic Suites' tab (our legacy-bench-tab) removed in 0.5.489:
            the Center's built-in LegacySuites launcher (PR #17) is now the
            single entry point for GuideLLM/Brains/Tools/LiveBench/basalt. */}
        {tab === 'autotune' && <AutoTune target={target} meta={meta} run={run} active={active}
                                         onApply={(c: any) => setApplyFor({ run, config: c })}
                                         onStarted={() => { setRunId(''); void loadRuns(); }} />}
        {tab === 'recommendations' && <Recommendations run={run} meta={meta}
                                                       onApply={(r: any) => setApplyFor({ run, rec: r })} />}
        {tab === 'comparison' && <Comparison runs={runs} ids={compareIds} setIds={setCompareIds} />}
        {tab === 'history' && <History runs={runs} reload={loadRuns} open={(id: string) => { setRunId(id); setTab('overview'); }}
                                       compare={(ids: string[]) => { setCompareIds(ids); setTab('comparison'); }} />}
      </div>
      {applyFor && target && <ApplyDialog target={target} ctx={applyFor} onClose={() => { setApplyFor(null); void loadTargets(); }} />}
    </div>
  );
}

// ------------------------------------------------------------------ live job

function LiveJob({ p }: { p: any }) {
  const { t } = useLang();
  const [log, setLog] = useState<string[]>([]);
  const [showLog, setShowLog] = useState(false);
  useEffect(() => {
    if (!showLog) return;
    const tick = () => getJ(`/log/${p.run_id}?lines=80`).then((d) => d.success && setLog(d.lines)).catch(() => {});
    tick();
    const id = setInterval(tick, 2000);
    return () => clearInterval(id);
  }, [showLog, p.run_id]);
  const cancel = async () => {
    const d = await postJ('/cancel', { run_id: p.run_id });
    if (d.success) toast.success(d.message); else toast.error(d.message);
  };
  const m = p.memory || {};
  const live = p.live || {};
  return (
    <div className="rounded-md border border-sky-600/50 bg-sky-500/5 p-2 space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <Loader2 className="h-3.5 w-3.5 animate-spin text-sky-500" />
        <b>{p.kind === 'autotune' ? t('bcc.autotuning') : t('bcc.benchmarking')} · {p.target}</b>
        {p.phase && <Badge variant="outline">phase {p.phase}</Badge>}
        <span className="text-muted-foreground">{p.stage}</span>
        <Button size="sm" variant="destructive" className="ml-auto h-6 gap-1 px-2 text-[11px]" onClick={cancel}>
          <Square className="h-3 w-3" /> {t('bcc.cancel')}
        </Button>
      </div>
      <Progress value={p.percent ?? 0} className="h-1.5" />
      <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-muted-foreground">
        <span>{t('bcc.tests')}: <b className="text-foreground">{p.done ?? 0}/{p.total || '?'}</b> ({fmt(p.percent, 0, '%')})</span>
        <span>✓ {p.counts?.passed ?? 0} · ✗ {p.counts?.failed ?? 0} · ⤼ {p.counts?.skipped ?? 0}</span>
        <span>{t('bcc.config')}: <b className="text-foreground">{p.current_config || NA}</b></span>
        <span>{t('bcc.elapsed')}: {dur(p.elapsed_s)}</span>
        <span title={t('bcc.etaHint')}>ETA: {p.eta_s != null ? dur(p.eta_s) : t('bcc.etaNoData')}</span>
        <span>prefill {fmt(live.prefill_tps, 0, ' t/s')} · decode {fmt(live.decode_tps, 1, ' t/s')} · TTFT {fmt(live.ttft_ms, 0, ' ms')}</span>
        <span>RAM free {mb(m.ram_avail_mb)}</span>
        {(m.gpus || []).map((g: any) => (
          <span key={g.index}>GPU{g.index} VRAM {mb(g.memory_used_mb)} / {mb(g.memory_total_mb)} · {fmt(g.temperature_c, 0, '°C')}</span>
        ))}
        <button className="underline" onClick={() => setShowLog((v) => !v)}>{showLog ? t('bcc.hideLog') : t('bcc.showLog')}</button>
      </div>
      {showLog && <pre className="max-h-40 overflow-auto rounded bg-muted p-1.5 text-[10px] leading-tight">{log.join('\n') || '…'}</pre>}
      <p className="text-[10px] text-muted-foreground">{t('bcc.closeHint')}</p>
    </div>
  );
}

// ------------------------------------------------------------------ overview + start

function Kpi({ k, v, hint }: { k: string; v: string; hint?: string }) {
  return (
    <div className="rounded-md border border-border p-2" title={hint}>
      <div className="text-[10px] uppercase text-muted-foreground">{k}</div>
      <div className="text-base font-semibold">{v}</div>
    </div>
  );
}

function baseCfg(run: any) {
  const c = run?.configs || [];
  return c.find((x: any) => x.id === run?.baseline_config) || c[0];
}

function Overview({ target, meta, run, active, onStarted }: any) {
  const { t } = useLang();
  const s = baseCfg(run)?.summary || {};
  const env = run?.environment || {};
  const rec = (run?.recommendations || []).find((r: any) => r.goal === 'profile') || (run?.recommendations || [])[0];
  return (
    <div className="space-y-3">
      <StartPanel target={target} meta={meta} disabled={active.length > 0} onStarted={onStarted} />
      {!run && <p className="text-muted-foreground">{t('bcc.noRuns')}</p>}
      {run && (
        <>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-6">
            <Kpi k={t('bcc.kpi.decode')} v={fmt(s.decode_tps, 1, ' t/s')} hint={s.speed_source === 'client' ? t('bcc.clientEst') : t('bcc.engineTel')} />
            <Kpi k={t('bcc.kpi.prefill')} v={fmt(s.prefill_tps, 0, ' t/s')} />
            <Kpi k="TTFT" v={fmt(s.ttft_ms, 0, ' ms')} />
            <Kpi k={t('bcc.kpi.quality')} v={fmt(s.quality_score, 0, '%')} />
            <Kpi k={t('bcc.kpi.stableCtx')} v={ctxL(s.max_stable_ctx)} />
            <Kpi k={t('bcc.kpi.concurrency')} v={fmt(s.interactive_concurrency ?? s.best_concurrency, 0)} />
            <Kpi k={t('bcc.kpi.minRam')} v={mb(s.min_ram_avail_mb)} />
            <Kpi k={t('bcc.kpi.minVram')} v={mb(s.min_vram_avail_mb)} />
            <Kpi k={t('bcc.kpi.tools')} v={fmt(s.tool_call_validity, 0, '%')} />
            <Kpi k={t('bcc.kpi.errors')} v={s.error_rate == null ? NA : `${(s.error_rate * 100).toFixed(1)}%`} />
            <Kpi k={t('bcc.kpi.energy')} v={fmt(s.energy_j_per_token, 2, ' J/tok')} />
            <Kpi k={t('bcc.kpi.status')} v={run.status} />
          </div>
          <div className="grid gap-2 lg:grid-cols-2">
            <div className="rounded-md border border-border p-2 space-y-0.5">
              <b>{t('bcc.environment')}</b>
              <div>{t('bcc.model')}: {env.model?.path || env.model?.id || NA} · {env.model?.quantization || NA}
                {env.model?.fingerprint && <span className="text-muted-foreground"> · fp {env.model.fingerprint.value} ({env.model.fingerprint.kind})</span>}</div>
              <div>{t('bcc.backend')}: {env.backend?.name || NA} {env.backend?.version || ''} {env.backend?.build ? `(${env.backend.build})` : ''}</div>
              <div>CPU: {env.cpu?.model || NA} · {env.cpu?.physical_cores ?? NA}C/{env.cpu?.logical_cores ?? NA}T · RAM {mb(env.ram?.total_mb)}</div>
              {(env.gpus || []).map((g: any) => <div key={g.index}>GPU{g.index}: {g.name} · {mb(g.memory_total_mb)} · driver {g.driver_version || NA}</div>)}
              {!(env.gpus || []).length && <div>GPU: {t('bcc.noGpu')}</div>}
              <div>OS: {env.os?.system} {env.os?.release} {env.os?.arch} · {t('bcc.workload')}: {env.workload_profile || NA}</div>
              <div className="text-muted-foreground">{t('bcc.hwfp')}: {env.hardware_fingerprint || NA}</div>
            </div>
            <div className="rounded-md border border-border p-2 space-y-1">
              <b>{t('bcc.recommended')}</b>
              {rec ? (
                <>
                  <div>{rec.name}: <b>{rec.config_label}</b> · {t('bcc.score')} {fmt(rec.score, 0)} · <StatusBadge s={rec.validation_status} /> · {t('bcc.confidence')} {rec.confidence}</div>
                  <div className="text-muted-foreground">{rec.explanation}</div>
                </>
              ) : <div className="text-muted-foreground">{t('bcc.noRec')}</div>}
              {(run.failures || []).length > 0 && (
                <div className="text-red-500">{run.failures.map((f: any, i: number) => <div key={i}>{f.class}: {f.message}</div>)}</div>
              )}
              {(run.limitations || []).map((l: string, i: number) => <div key={i} className="text-amber-600">{l}</div>)}
            </div>
          </div>
        </>
      )}
    </div>
  );
}

// The older runners (GuideLLM, Brains/Tools/LiveBench, basalt-bench) started
// from here: the manager runs the same job as before, the Center tracks it as
// a run and reads its archive. A service must be running; basalt-bench needs
// the Basalt server stopped (it wants the GPU to itself).
const LEGACY_SUITE_LABELS: Record<string, string> = {
  'guidellm-quick': 'GuideLLM quick', 'guidellm-full': 'GuideLLM full', brains: 'Brains', tools: 'Tools',
  livebench: 'LiveBench', 'basalt-quick': 'basalt-bench quick', 'basalt-full': 'basalt-bench full',
};

function LegacySuites({ target, disabled, onStarted }: { target: any; disabled: boolean; onStarted: () => void }) {
  const { t } = useLang();
  const suites: string[] = target?.legacy_suites || [];
  const [suite, setSuite] = useState(() => { try { return localStorage.getItem('bc.suite') || ''; } catch { return ''; } });
  const [starting, setStarting] = useState(false);
  const cur = suites.includes(suite) ? suite : suites[0] || '';
  // Last suite picked for this target survives reloads (kept after the
  // fallback so an id that no longer exists isn't re-saved).
  useEffect(() => { if (cur) { try { localStorage.setItem('bc.suite', cur); } catch { /* private mode */ } } }, [cur]);
  if (!suites.length) return null;
  const basalt = cur.startsWith('basalt-');
  const blocked = basalt ? !!target.running : !target.running;
  const run = async () => {
    setStarting(true);
    try {
      const d = await postJ('/legacy/run', { target: target.id, suite: cur });
      if (d.success) { toast.success(t('bcc.started')); onStarted(); } else toast.error(d.message);
    } finally { setStarting(false); }
  };
  return (
    <div className="flex flex-wrap items-end gap-2 border-t border-border pt-2">
      <div className="flex flex-col gap-0.5"><span className="text-muted-foreground">{t('bcc.legacy.title')}</span>
        <CustomSelect triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
          value={cur} onChange={setSuite}
          items={suites.map((s) => ({ value: s, label: LEGACY_SUITE_LABELS[s] || s }))} /></div>
      <Button size="sm" variant="outline" className="h-7 gap-1" disabled={disabled || starting || blocked} onClick={run}>
        <Play className="h-3 w-3" /> {t('bcc.legacy.run')}
      </Button>
      <span className="text-muted-foreground">
        {blocked ? (basalt ? t('bcc.legacy.stopBasalt') : t('bcc.startServiceFirst')) : t('bcc.legacy.note')}
      </span>
    </div>
  );
}

function StartPanel({ target, meta, disabled, onStarted }: any) {
  const { t } = useLang();
  const [preset, setPreset] = useState('quick');
  const [adv, setAdv] = useState(false);
  const [custom, setCustom] = useState<any>({ prompt_sizes: '512,2048', output_tokens: '128', reps: 3, warmup: 1,
    context_points: '', concurrency_levels: '', quality_suites: ['basic'], cache: false, stability_seconds: '' });
  const [limits, setLimits] = useState<any>({});
  const [extra, setExtra] = useState<any>({ workload_label: '', max_ctx: '', max_concurrency: '', max_ttft_ms: '' });
  const [est, setEst] = useState<any>(null);
  const [starting, setStarting] = useState(false);
  const body = useMemo(() => ({
    target: target?.id, preset,
    custom: preset === 'custom' ? { ...custom, reps: Number(custom.reps), warmup: Number(custom.warmup),
      stability_seconds: Number(custom.stability_seconds) || undefined } : undefined,
    limits: Object.fromEntries(Object.entries(limits).filter(([, v]) => v !== '')),
    workload_label: extra.workload_label || undefined, max_ctx: Number(extra.max_ctx) || undefined,
    max_concurrency: Number(extra.max_concurrency) || undefined, max_ttft_ms: Number(extra.max_ttft_ms) || undefined,
  }), [target, preset, custom, limits, extra]);
  useEffect(() => {
    if (!target) return;
    const h = setTimeout(() => postJ('/estimate', body).then((d) => setEst(d.success ? d.estimate : null)).catch(() => {}), 300);
    return () => clearTimeout(h);
  }, [body, target]);
  const start = async () => {
    setStarting(true);
    try {
      const d = await postJ('/run', body);
      if (d.success) { toast.success(t('bcc.started')); onStarted(); } else toast.error(d.message);
    } finally { setStarting(false); }
  };
  const field = (k: string, v: any, set: (v: any) => void, w = 'w-28', ph = '') => (
    <label className="flex flex-col gap-0.5"><span className="text-muted-foreground">{k}</span>
      <input className={`h-7 ${w} rounded-md border border-border bg-background px-1.5`} value={v ?? ''} placeholder={ph}
             onChange={(e) => set(e.target.value)} /></label>
  );
  return (
    <div className="rounded-md border border-border p-2 space-y-2">
      <div className="flex flex-wrap items-end gap-2">
        <div className="flex flex-col gap-0.5"><span className="text-muted-foreground">{t('bcc.preset')}</span>
          <CustomSelect triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
            value={preset} onChange={setPreset}
            items={[{ value: 'quick', label: t('bcc.preset.quick') }, { value: 'standard', label: t('bcc.preset.standard') },
                    { value: 'deep', label: t('bcc.preset.deep') }, { value: 'custom', label: t('bcc.preset.custom') }]} /></div>
        <Button size="sm" className="h-7 gap-1" disabled={disabled || starting || !target || !target.running} onClick={start}>
          <Play className="h-3 w-3" /> {t('bcc.start')}
        </Button>
        <button className="underline text-muted-foreground" onClick={() => setAdv((v) => !v)}>{adv ? t('bcc.basic') : t('bcc.advanced')}</button>
        {est && <span className="text-muted-foreground">{t('bcc.estimate')}: {est.tests} {t('bcc.tests')}, {est.requests} req,
          ~{Math.round(est.prompt_tokens / 1000)}k prompt + ~{Math.round(est.output_tokens / 1000)}k output tok,
          {' '}{est.seconds_estimate ? `~${dur(est.seconds_estimate)} (${est.seconds_source})` : t('bcc.noTimeEstimate')}</span>}
      </div>
      {target && !target.running && <p className="text-amber-600">{t('bcc.startServiceFirst')}</p>}
      {disabled && <p className="text-muted-foreground">{t('bcc.oneAtATime')}</p>}
      <LegacySuites target={target} disabled={disabled} onStarted={onStarted} />
      {(adv || preset === 'custom') && (
        <div className="flex flex-wrap gap-2">
          {preset === 'custom' && <>
            {field(t('bcc.f.prompts'), custom.prompt_sizes, (v) => setCustom({ ...custom, prompt_sizes: v }), 'w-32', '512,2048')}
            {field(t('bcc.f.outputs'), custom.output_tokens, (v) => setCustom({ ...custom, output_tokens: v }), 'w-24', '128')}
            {field(t('bcc.f.reps'), custom.reps, (v) => setCustom({ ...custom, reps: v }), 'w-16')}
            {field(t('bcc.f.warmup'), custom.warmup, (v) => setCustom({ ...custom, warmup: v }), 'w-16')}
            {field(t('bcc.f.ctx'), custom.context_points, (v) => setCustom({ ...custom, context_points: v }), 'w-44', '4Ki,16Ki,32Ki')}
            {field(t('bcc.f.conc'), custom.concurrency_levels, (v) => setCustom({ ...custom, concurrency_levels: v }), 'w-28', '1,2,4')}
            {field(t('bcc.f.stab'), custom.stability_seconds, (v) => setCustom({ ...custom, stability_seconds: v }), 'w-24', '120')}
            <label className="flex items-center gap-1"><input type="checkbox" checked={custom.cache} onChange={(e) => setCustom({ ...custom, cache: e.target.checked })} />{t('bcc.f.cache')}</label>
            <div className="flex flex-col gap-0.5"><span className="text-muted-foreground">{t('bcc.f.quality')}</span>
              <div className="flex flex-wrap items-center gap-1" style={{ maxWidth: 320 }}>
                {Object.keys(meta?.quality_suites || {}).map((q) => {
                  const on = custom.quality_suites.includes(q);
                  return <button key={q} type="button" title={meta?.quality_suites?.[q]}
                    onClick={() => setCustom({ ...custom, quality_suites: on ? custom.quality_suites.filter((x: string) => x !== q) : [...custom.quality_suites, q] })}
                    className={`h-6 rounded-md border px-1.5 text-[11px] ${on ? 'border-primary bg-primary/15 text-foreground' : 'border-border bg-background text-muted-foreground'}`}>{q}</button>;
                })}
              </div></div>
          </>}
          {field(t('bcc.f.minRam'), limits.min_ram_avail_mb, (v) => setLimits({ ...limits, min_ram_avail_mb: v }), 'w-24', String(meta?.limits?.min_ram_avail_mb ?? ''))}
          {field(t('bcc.f.minVram'), limits.min_vram_avail_mb, (v) => setLimits({ ...limits, min_vram_avail_mb: v }), 'w-24', String(meta?.limits?.min_vram_avail_mb ?? ''))}
          {field(t('bcc.f.maxTemp'), limits.max_gpu_temp_c, (v) => setLimits({ ...limits, max_gpu_temp_c: v }), 'w-20', String(meta?.limits?.max_gpu_temp_c ?? ''))}
          {field(t('bcc.f.maxSwap'), limits.max_swap_growth_mb, (v) => setLimits({ ...limits, max_swap_growth_mb: v }), 'w-24', String(meta?.limits?.max_swap_growth_mb ?? ''))}
          {field(t('bcc.f.maxReq'), limits.max_request_seconds, (v) => setLimits({ ...limits, max_request_seconds: v }), 'w-24', String(meta?.limits?.max_request_seconds ?? ''))}
          {field(t('bcc.f.maxCtx'), extra.max_ctx, (v) => setExtra({ ...extra, max_ctx: v }), 'w-24')}
          {field(t('bcc.f.maxConc'), extra.max_concurrency, (v) => setExtra({ ...extra, max_concurrency: v }), 'w-20')}
          {field(t('bcc.f.maxTtft'), extra.max_ttft_ms, (v) => setExtra({ ...extra, max_ttft_ms: v }), 'w-24')}
          {field(t('bcc.f.workload'), extra.workload_label, (v) => setExtra({ ...extra, workload_label: v }), 'w-56', t('bcc.f.workloadPh'))}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ result tabs

function Table({ cols, rows }: { cols: string[]; rows: (string | React.ReactNode)[][] }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[11px]">
        <thead className="text-muted-foreground"><tr className="text-left">{cols.map((c) => <th key={c} className="py-1 pr-3 font-normal whitespace-nowrap">{c}</th>)}</tr></thead>
        <tbody>{rows.map((r, i) => <tr key={i} className="border-t border-border/40">{r.map((v, j) => <td key={j} className="py-1 pr-3 font-mono whitespace-nowrap">{v}</td>)}</tr>)}</tbody>
      </table>
    </div>
  );
}
const st = (x: any, k = 'median', d = 1, u = '') => fmt(x?.[k], d, u);

function Empty() { const { t } = useLang(); return <p className="text-muted-foreground">{t('bcc.notMeasured')}</p>; }

function Performance({ run }: any) {
  const { t } = useLang();
  const r = baseCfg(run)?.results || {};
  const g = r.perf?.groups || [];
  const ca = r.cache;
  if (!g.length && !ca) return <Empty />;
  return (
    <div className="space-y-3">
      {g.length > 0 && <Table cols={['prompt', 'output', 'n ok', 'prefill p50', 'prefill p95', 'decode p50', 'decode p95', 'TTFT p50', 'TTFT p95',
        'TPOT', 'ITL', 'e2e p50', 'req/min', 'prompt tok', 'gen tok', 'source']}
        rows={g.map((x: any) => [x.prompt_target, x.output_target, `${x.ok}/${x.n}`, st(x.prefill_tps, 'median', 0), st(x.prefill_tps, 'p95', 0),
          st(x.decode_tps), st(x.decode_tps, 'p95'), st(x.ttft_ms, 'median', 0), st(x.ttft_ms, 'p95', 0), st(x.tpot_ms), st(x.itl_ms),
          st(x.e2e_ms, 'median', 0), fmt(x.requests_per_min, 1), st(x.prompt_tokens, 'median', 0), st(x.completion_tokens, 'median', 0),
          <Badge key="s" variant="outline" title={x.speed_source === 'client' ? t('bcc.clientEst') : t('bcc.engineTel')}>{x.speed_source || NA}</Badge>])} />}
      <p className="text-[10px] text-muted-foreground">{t('bcc.p95note')}</p>
      {ca && (
        <div className="space-y-1">
          <b>{t('bcc.cache')}</b> <span className="text-muted-foreground">hit ratio {ca.cache_hit_ratio == null ? NA : `${(ca.cache_hit_ratio * 100).toFixed(0)}%`} · TTFT gain warm vs cold {pct(ca.ttft_gain_pct)} · {ca.cache_reporting}</span>
          <Table cols={['scenario', 'ok', 'TTFT', 'prompt tok', 'cached tok', 'prefill t/s']}
            rows={(ca.scenarios || []).map((x: any) => [x.label, fmt(x.ok), fmt(x.ttft_ms, 0, ' ms'), fmt(x.prompt_tokens, 0), fmt(x.cached_tokens, 0), fmt(x.prefill_tps, 0)])} />
          {(ca.limitations || []).map((l: string) => <p key={l} className="text-[10px] text-amber-600">{l}</p>)}
        </div>
      )}
    </div>
  );
}

function Chart({ data, x, lines, xFmt }: { data: any[]; x: string; lines: { key: string; name: string; axis?: string }[]; xFmt?: (v: any) => string }) {
  if (!data.length) return null;
  return (
    <div className="h-56 w-full">
      <ResponsiveContainer>
        <LineChart data={data} margin={{ left: 0, right: 8, top: 8, bottom: 0 }}>
          <CartesianGrid strokeDasharray="3 3" strokeOpacity={0.3} />
          <XAxis dataKey={x} tickFormatter={xFmt} fontSize={10} />
          <YAxis yAxisId="l" fontSize={10} />
          <YAxis yAxisId="r" orientation="right" fontSize={10} />
          <Tooltip labelFormatter={xFmt} />
          <Legend wrapperStyle={{ fontSize: 10 }} />
          {lines.map((l, i) => <Line key={l.key} yAxisId={l.axis || 'l'} dataKey={l.key} name={l.name} stroke={SERIES_COLORS[i % 6]} dot connectNulls={false} />)}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function LongContext({ run }: any) {
  const { t } = useLang();
  const lc = baseCfg(run)?.results?.long_context;
  if (!lc) return <Empty />;
  const L = lc.limits || {};
  const pts = lc.points || [];
  const ok = pts.filter((p: any) => p.status === 'ok').map((p: any) => ({ ...p, tok: p.actual_prompt_tokens || p.tokens,
    vram: p.memory?.peak_vram_mb, ram: p.memory?.peak_ram_used_mb }));
  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
        <Kpi k={t('bcc.lc.load')} v={ctxL(L.max_load_ctx)} hint={t('bcc.lc.loadHint')} />
        <Kpi k={t('bcc.lc.generate')} v={ctxL(L.max_generate_ctx)} />
        <Kpi k={t('bcc.lc.quality')} v={ctxL(L.max_quality_ctx)} />
        <Kpi k={t('bcc.lc.stable')} v={ctxL(L.max_stable_ctx)} />
        <Kpi k={t('bcc.lc.daily')} v={ctxL(L.recommended_ctx)} hint={t('bcc.lc.dailyHint')} />
      </div>
      <Table cols={['point', 'kind', 'status', 'prompt tok (actual)', 'prefill t/s', 'decode t/s', 'TTFT', 'begin/mid/end', 'final instr.', 'truncated', 'peak VRAM', 'min RAM free', 'swap Δ', 'note']}
        rows={pts.map((p: any) => [p.label, p.kind || NA, <StatusBadge key="s" s={p.status === 'ok' ? (p.passed ? 'validated' : 'failed') : p.status} />,
          `${fmt(p.actual_prompt_tokens, 0)} (${p.tokens_source || NA})`, fmt(p.prefill_tps, 0), fmt(p.decode_tps, 1), fmt(p.ttft_ms, 0, ' ms'),
          p.check ? Object.values(p.check.retrieval).map((v: any) => (v ? '✓' : '✗')).join(' ') : NA,
          p.check ? (p.check.sentinel_ok ? '✓' : '✗') : NA, fmt(p.silent_truncation),
          mb(p.memory?.peak_vram_mb), mb(p.memory?.min_ram_avail_mb), fmt(p.memory?.swap_growth_mb, 0, ' MiB'), p.failure || p.reason || ''])} />
      <Chart data={ok} x="tok" xFmt={ctxL} lines={[{ key: 'prefill_tps', name: 'prefill t/s' }, { key: 'decode_tps', name: 'decode t/s', axis: 'r' }]} />
      <Chart data={ok} x="tok" xFmt={ctxL} lines={[{ key: 'ttft_ms', name: 'TTFT ms' }, { key: 'vram', name: 'peak VRAM MiB', axis: 'r' }, { key: 'ram', name: 'peak RAM MiB', axis: 'r' }]} />
    </div>
  );
}

function MultiAgent({ run }: any) {
  const { t } = useLang();
  const cc = baseCfg(run)?.results?.concurrency;
  if (!cc) return <Empty />;
  const rec = cc.recommendation || {};
  const lv = cc.levels || [];
  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <Kpi k={t('bcc.ma.optimal')} v={fmt(rec.optimal, 0)} hint={t('bcc.ma.optimalHint')} />
        <Kpi k={t('bcc.ma.maxStable')} v={fmt(rec.max_stable, 0)} />
        <Kpi k={t('bcc.ma.interactive')} v={fmt(rec.interactive, 0)} />
        <Kpi k={t('bcc.ma.batch')} v={fmt(rec.batch, 0)} />
      </div>
      <Table cols={['agents', 'status', 'req ok', 'aggregate t/s', 'per-agent t/s', 'vs single', 'TTFT p50', 'TTFT p95', 'e2e p95', 'fairness', 'min VRAM free', 'errors']}
        rows={lv.map((x: any) => [x.level, <StatusBadge key="s" s={x.status === 'ok' ? 'validated' : x.status} />, x.ok != null ? `${x.ok}/${x.requests}` : NA,
          fmt(x.aggregate_tps, 1), st(x.per_agent_tps), pct(x.per_agent_vs_single_pct), st(x.ttft_ms, 'median', 0), st(x.ttft_ms, 'p95', 0),
          st(x.e2e_ms, 'p95', 0), fmt(x.fairness, 2), mb(x.memory?.min_vram_avail_mb), x.reason || (x.errors || []).map((e: any) => e.class).join(', ')])} />
      <Chart data={lv.filter((x: any) => x.status === 'ok').map((x: any) => ({ ...x, pa: x.per_agent_tps?.median }))} x="level"
             lines={[{ key: 'aggregate_tps', name: 'aggregate t/s' }, { key: 'pa', name: 'per-agent t/s', axis: 'r' }]} />
    </div>
  );
}

function Quality({ run }: any) {
  const { t } = useLang();
  const q = baseCfg(run)?.results?.quality;
  if (!q) return <Empty />;
  const s = q.score || {};
  const cats = Object.entries(s.categories || {}).map(([k, v]) => ({ k, v, strict: s.strict_categories?.[k] }));
  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-6">
        <Kpi k={t('bcc.q.overall')} v={fmt(s.overall, 0, '%')} />
        <Kpi k={t('bcc.q.strict')} v={fmt(s.strict_overall, 0, '%')} />
        <Kpi k={t('bcc.q.tools')} v={fmt(s.tool_call_validity, 0, '%')} />
        <Kpi k={t('bcc.q.unit')} v={fmt(s.unit_test_pass_rate, 0, '%')} />
        <Kpi k={t('bcc.q.issues')} v={`${s.empty ?? 0} / ${s.truncated ?? 0} / ${s.repetition ?? 0}`} hint="empty / truncated / repetition loops" />
        <Kpi k={t('bcc.q.version')} v={`v${s.version}`} />
      </div>
      <div className="h-44"><ResponsiveContainer><BarChart data={cats}><CartesianGrid strokeOpacity={0.3} /><XAxis dataKey="k" fontSize={10} /><YAxis domain={[0, 100]} fontSize={10} /><Tooltip /><Legend wrapperStyle={{ fontSize: 10 }} />
        <Bar dataKey="v" name="pass %" fill={SERIES_COLORS[0]} /><Bar dataKey="strict" name="strict %" fill={SERIES_COLORS[1]} /></BarChart></ResponsiveContainer></div>
      <Table cols={['test', 'category', 'lang', 'passed', 'strict', 'detail', 'flags', 'latency']}
        rows={(q.results || []).map((r: any) => [r.id, r.category, r.lang, r.passed ? '✓' : '✗', r.strict ? '✓' : '✗', r.detail || '',
          [r.empty && 'empty', r.truncated && 'truncated', r.repetition && 'loop', r.invalid && 'error'].filter(Boolean).join(', '), fmt(r.latency_ms, 0, ' ms')])} />
      <p className="text-[10px] text-muted-foreground">{t('bcc.q.note')}</p>
    </div>
  );
}

function Memory({ run }: any) {
  const { t } = useLang();
  const samples = run?.memory_samples || [];
  const c = baseCfg(run);
  const stab = c?.results?.stability;
  const t0 = samples[0]?.t || 0;
  const data = samples.map((s: any) => ({ t: Math.round(s.t - t0), ram: s.ram_avail_mb, vram: (s.gpus || []).reduce((a: number, g: any) => a + (g.memory_used_mb || 0), 0) || null,
    temp: Math.max(...(s.gpus || []).map((g: any) => g.temperature_c || 0)) || null, power: (s.gpus || []).reduce((a: number, g: any) => a + (g.power_w || 0), 0) || null }));
  const fails = [...(run?.failures || []), ...((run?.configs || []).flatMap((x: any) => (x.failures || []).map((f: any) => ({ ...f, config: x.label }))))];
  if (!samples.length && !stab && !fails.length) return <Empty />;
  return (
    <div className="space-y-3">
      <Chart data={data} x="t" xFmt={(v) => `${v}s`} lines={[{ key: 'ram', name: 'RAM free MiB' }, { key: 'vram', name: 'VRAM used MiB', axis: 'r' }]} />
      <Chart data={data} x="t" xFmt={(v) => `${v}s`} lines={[{ key: 'temp', name: 'GPU °C' }, { key: 'power', name: 'GPU W', axis: 'r' }]} />
      {stab && (
        <div className="space-y-1">
          <b>{t('bcc.stability')}</b> <StatusBadge s={stab.stability_ok ? 'validated' : 'unstable'} />
          <span className="text-muted-foreground"> {stab.requests} req · decode drift {pct(stab.decode_drift_pct)} · engine RSS Δ {fmt(stab.engine_rss_growth_mb, 0, ' MiB')} ·
            system RAM Δ {fmt(stab.system_ram_growth_mb, 0, ' MiB')} · VRAM Δ {fmt(stab.vram_growth_mb, 0, ' MiB')} · energy {fmt(stab.energy_j, 0, ' J')}</span>
          <Chart data={stab.series.map((p: any, i: number) => ({ i, d: p.decode_tps, ttft: p.ttft_ms }))} x="i"
                 lines={[{ key: 'd', name: 'decode t/s' }, { key: 'ttft', name: 'TTFT ms', axis: 'r' }]} />
        </div>
      )}
      {fails.length > 0 && <Table cols={['class', 'stage', 'config', 'message']} rows={fails.map((f: any) => [f.class, f.stage || NA, f.config || 'run', f.message])} />}
    </div>
  );
}

// ------------------------------------------------------------------ auto-tuning

const COLS = [
  ['config', 'Configuration'], ['ctx', 'Context'], ['kv', 'KV cache'], ['workers', 'Workers'], ['spec', 'Spec. decoding'],
  ['concurrency', 'Concurrency'], ['prefill_tps', 'Prefill t/s'], ['decode_tps', 'Decode t/s'], ['ttft_ms', 'TTFT'],
  ['min_ram_avail_mb', 'RAM headroom'], ['min_vram_avail_mb', 'VRAM headroom'], ['quality_score', 'Quality'],
  ['stability', 'Stability'], ['score', 'Score'], ['status', 'Status'],
] as const;

function paramOf(p: any, keys: string[]) {
  for (const k of keys) {
    if (p?.[k] === undefined || p?.[k] === null) continue;
    const v = Array.isArray(p[k]) ? p[k].join('+') : String(p[k]);
    return v === '' ? NA : v;
  }
  return NA;
}

function Candidates({ run, onApply }: any) {
  const [sort, setSort] = useState<[string, number]>(['score', -1]);
  const [open, setOpen] = useState<string>('');
  const scores = run?.scores || {};
  const rows = (run?.configs || []).map((c: any) => {
    const s = c.summary || {};
    return { c, config: c.label, ctx: paramOf(c.params, ['max-context', 'max_model_len']), kv: paramOf(c.params, ['kv', 'kv_cache_type']),
      workers: paramOf(c.params, ['pool-workers']), spec: paramOf(c.params, ['spec', 'perf_preset']), concurrency: s.interactive_concurrency ?? s.best_concurrency,
      prefill_tps: s.prefill_tps, decode_tps: s.decode_tps, ttft_ms: s.ttft_ms, min_ram_avail_mb: s.min_ram_avail_mb, min_vram_avail_mb: s.min_vram_avail_mb,
      quality_score: s.quality_score, stability: s.stability_ok, score: scores[c.id], status: c.status };
  });
  // backend-specific columns only when some candidate has a value
  const shown = COLS.filter(([k]) => !['workers', 'spec', 'kv', 'ctx'].includes(k) || rows.some((r: any) => r[k] !== NA));
  rows.sort((a: any, b: any) => {
    const x = a[sort[0]], y = b[sort[0]];
    if (x == null || x === NA) return 1; if (y == null || y === NA) return -1;
    return (x > y ? 1 : x < y ? -1 : 0) * sort[1];
  });
  if (!rows.length) return null;
  const rejected = Object.fromEntries((run?.rejected || []).map((r: any) => [r.id, r.reasons]));
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[11px]">
        <thead className="text-muted-foreground"><tr className="text-left">
          {shown.map(([k, n]) => <th key={k} className="cursor-pointer py-1 pr-3 font-normal whitespace-nowrap" onClick={() => setSort([k, sort[0] === k ? -sort[1] : -1])}>
            {n}{sort[0] === k ? (sort[1] > 0 ? ' ▲' : ' ▼') : ''}</th>)}
          <th>Apply</th></tr></thead>
        <tbody>
          {rows.map((r: any) => (
            <Fragment key={r.c.id}>
              <tr className="border-t border-border/40 cursor-pointer" onClick={() => setOpen(open === r.c.id ? '' : r.c.id)}>
                {shown.map(([k]) => <td key={k} className="py-1 pr-3 font-mono whitespace-nowrap">
                  {k === 'status' ? <StatusBadge s={r.status} /> : k === 'stability' ? fmt(r.stability) :
                    k.endsWith('_mb') ? mb(r[k]) : typeof r[k] === 'number' ? fmt(r[k], k === 'decode_tps' ? 1 : 0) : (r[k] ?? NA)}</td>)}
                <td>{r.status === 'validated' && !rejected[r.c.id] &&
                  <Button size="sm" variant="ghost" className="h-6 px-1.5 text-[11px]" onClick={(e) => { e.stopPropagation(); onApply(r.c); }}><Check className="h-3 w-3" /></Button>}</td>
              </tr>
              {open === r.c.id && <tr><td colSpan={shown.length + 1} className="bg-muted/40 p-2">
                <div>params: <code>{JSON.stringify(r.c.params)}</code> · phase {r.c.phase || NA} · repetitions {r.c.repetitions ?? NA} · evidence {r.c.evidence || NA}</div>
                {rejected[r.c.id] && <div className="text-amber-600">not recommendable: {rejected[r.c.id].join('; ')}</div>}
                {(r.c.failures || []).map((f: any, i: number) => <div key={i} className="text-red-500">{f.class}: {f.message}</div>)}
              </td></tr>}
            </Fragment>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function AutoTune({ target, meta, run, active, onApply, onStarted }: any) {
  const { t } = useLang();
  const [caps, setCaps] = useState<any>(null);
  const [pick, setPick] = useState<Record<string, boolean>>({});
  const [vals, setVals] = useState<Record<string, string>>({});
  const [opt, setOpt] = useState<any>({ max_configs: 8, max_minutes: 60, finalists: 2, context_points: '', concurrency_levels: '1,2,4',
    stability_seconds: 60, profile: 'coding_agent', phases: ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H'] });
  const [consent, setConsent] = useState(false);
  useEffect(() => {
    if (!target) return;
    getJ(`/capabilities?target=${encodeURIComponent(target.id)}`).then((d) => {
      if (!d.success) return;
      setCaps(d);
      setPick(Object.fromEntries(d.tunable.map((k: string) => [k, true])));
      setVals(Object.fromEntries(d.params.filter((p: any) => p.tune_values).map((p: any) => [p.id, p.tune_values.map((v: any) => (Array.isArray(v) ? v.join('+') : v)).join(', ')])));
    }).catch(() => {});
  }, [target]);
  const start = async () => {
    const params = Object.keys(pick).filter((k) => pick[k]);
    const values: Record<string, any[]> = {};
    for (const k of params) {
      const p = caps.params.find((x: any) => x.id === k);
      values[k] = (vals[k] || '').split(',').map((s) => s.trim()).filter(Boolean).map((s) =>
        p.type === 'int' ? Number(s) : p.type === 'multi' ? s.split('+') : s);
    }
    const d = await postJ('/autotune', { target: target.id, allow_restart: consent, params, values, profile: opt.profile,
      max_configs: Number(opt.max_configs), max_seconds: Number(opt.max_minutes) * 60, finalists: Number(opt.finalists), phases: opt.phases,
      context_points: opt.context_points ? opt.context_points.split(',').map((s: string) => s.trim().toLowerCase().endsWith('ki') ? parseInt(s) * 1024 : Number(s)).filter(Boolean) : undefined,
      concurrency_levels: opt.concurrency_levels.split(',').map(Number).filter(Boolean), stability_seconds: Number(opt.stability_seconds) });
    if (d.success) { toast.success(t('bcc.at.started')); onStarted(); } else toast.error(d.message);
  };
  const isTune = run?.kind === 'autotune';
  return (
    <div className="space-y-3">
      {caps && (
        <div className="rounded-md border border-border p-2 space-y-2">
          <div><b>{caps.backend}</b> {caps.info?.version && <span className="text-muted-foreground">v{caps.info.version}</span>} · {t('bcc.at.capsHint')}</div>
          {!caps.params.length && <p className="text-amber-600">{t('bcc.at.passive')}</p>}
          {caps.params.length > 0 && <Table cols={['', 'parameter', 'description', 'type / values', 'current', 'verified', 'impact', 'restart', 'candidates']}
            rows={caps.params.map((p: any) => [
              <input key="c" type="checkbox" disabled={!caps.tunable.includes(p.id)} checked={!!pick[p.id]} onChange={(e) => setPick({ ...pick, [p.id]: e.target.checked })} />,
              p.name, <span key="d" className="font-sans">{p.description}</span>,
              p.type === 'int' ? `int ${p.min}..${p.max}` : (p.values || []).join(' | '),
              fmt(Array.isArray(caps.current[p.id]) ? caps.current[p.id].join('+') : caps.current[p.id]),
              <span key="v" title={p.source}>{p.verified === true ? '✓ --help' : p.verified === false ? '✗ not in build' : '? unknown'}</span>,
              p.impact, p.restart_required ? 'yes' : 'no',
              caps.tunable.includes(p.id) ? <input key="i" className="h-6 w-48 rounded border border-border bg-background px-1" value={vals[p.id] || ''}
                onChange={(e) => setVals({ ...vals, [p.id]: e.target.value })} /> : NA])} />}
          {caps.tunable.length > 0 && (
            <div className="flex flex-wrap items-end gap-2">
              {[['max_configs', t('bcc.at.maxCfg')], ['max_minutes', t('bcc.at.maxMin')], ['finalists', t('bcc.at.finalists')], ['context_points', t('bcc.f.ctx')],
                ['concurrency_levels', t('bcc.f.conc')], ['stability_seconds', t('bcc.f.stab')]].map(([k, n]) => (
                <label key={k} className="flex flex-col gap-0.5"><span className="text-muted-foreground">{n}</span>
                  <input className="h-7 w-28 rounded-md border border-border bg-background px-1.5" value={opt[k]} onChange={(e) => setOpt({ ...opt, [k]: e.target.value })} /></label>))}
              <div className="flex flex-col gap-0.5"><span className="text-muted-foreground">{t('bcc.profile')}</span>
                <CustomSelect triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
                  value={opt.profile} onChange={(v) => setOpt({ ...opt, profile: v })}
                  items={Object.entries(meta?.profiles || {}).map(([k, v]: any) => ({ value: k, label: v.label }))} /></div>
              <div className="flex flex-wrap gap-1">{Object.entries(meta?.phases || {}).map(([k, v]: any) => (
                <label key={k} className="flex items-center gap-0.5" title={v}><input type="checkbox" checked={opt.phases.includes(k)} disabled={['A', 'B', 'C'].includes(k)}
                  onChange={(e) => setOpt({ ...opt, phases: e.target.checked ? [...opt.phases, k] : opt.phases.filter((x: string) => x !== k) })} />{k}</label>))}</div>
            </div>
          )}
          {caps.tunable.length > 0 && <label className="flex items-center gap-1.5 text-amber-600"><input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} />{t('bcc.at.consent')}</label>}
          {caps.tunable.length > 0 && <Button size="sm" className="h-7 gap-1" disabled={!consent || active.length > 0} onClick={start}><Play className="h-3 w-3" />{t('bcc.at.start')}</Button>}
        </div>
      )}
      {isTune ? (<>
        <div className="text-muted-foreground">{t('bcc.at.results')}: {run.name} · <StatusBadge s={run.status} /> · {(run.configs || []).length} {t('bcc.at.cands')}</div>
        <Candidates run={run} onApply={onApply} />
        {run.status === 'interrupted' && <Button size="sm" variant="outline" className="h-7" onClick={async () => {
          const d = await postJ('/resume', { run_id: run.id }); if (d.success) toast.success(t('bcc.at.resumed')); else toast.error(d.message); }}>{t('bcc.at.resume')}</Button>}
      </>) : <p className="text-muted-foreground">{t('bcc.at.none')}</p>}
    </div>
  );
}

// ------------------------------------------------------------------ recommendations

function Recommendations({ run, meta, onApply }: any) {
  const { t } = useLang();
  const [profile, setProfile] = useState('coding_agent');
  const [weights, setWeights] = useState<Record<string, number> | null>(null);
  const [req, setReq] = useState<any>({ required_ctx: '', min_quality: '', min_ram_avail_mb: '', min_vram_avail_mb: '' });
  const [out, setOut] = useState<any>(null);
  const [adv, setAdv] = useState(false);
  useEffect(() => { setWeights(meta?.profiles?.[profile]?.weights || null); }, [profile, meta]);
  const compute = useCallback(async (save = false) => {
    if (!run) return;
    const r = Object.fromEntries(Object.entries(req).filter(([, v]) => v !== '').map(([k, v]) => [k, Number(v)]));
    const d = await postJ('/recommendations', { run_id: run.id, profile, weights, requirements: r, save });
    if (d.success) setOut(d); else toast.error(d.message);
  }, [run, profile, weights, req]);
  useEffect(() => { void compute(); }, [run?.id, profile]); // eslint-disable-line react-hooks/exhaustive-deps
  const saveProfile = async (r: any) => {
    const name = prompt(t('bcc.r.profileName'), r.name);
    if (!name) return;
    const d = await postJ('/profiles', { target: run.target.id, run_id: run.id, config_id: r.config_id, name });
    if (d.success) toast.success(t('bcc.r.profileSaved')); else toast.error(d.message);
  };
  if (!run) return <Empty />;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-end gap-2">
        <div className="flex flex-col gap-0.5"><span className="text-muted-foreground">{t('bcc.profile')}</span>
          <CustomSelect triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
            value={profile} onChange={setProfile}
            items={Object.entries(meta?.profiles || {}).map(([k, v]: any) => ({ value: k, label: v.label }))} /></div>
        <button className="underline text-muted-foreground" onClick={() => setAdv((v) => !v)}>{adv ? t('bcc.basic') : t('bcc.advanced')}</button>
        <Button size="sm" variant="outline" className="h-7" onClick={() => compute(true)}><Save className="h-3 w-3" /> {t('bcc.r.recompute')}</Button>
      </div>
      {adv && (
        <div className="flex flex-wrap gap-2">
          {Object.keys({ decode: 0, prefill: 0, ttft: 0, quality: 0, long_ctx: 0, multi: 0, headroom: 0, energy: 0 }).map((k) => (
            <label key={k} className="flex flex-col gap-0.5"><span className="text-muted-foreground">{k} %</span>
              <input className="h-7 w-16 rounded-md border border-border bg-background px-1.5" value={weights?.[k] ?? 0}
                     onChange={(e) => setWeights({ ...(weights || {}), [k]: Number(e.target.value) || 0 })} /></label>))}
          {Object.keys(req).map((k) => (
            <label key={k} className="flex flex-col gap-0.5"><span className="text-muted-foreground">{k}</span>
              <input className="h-7 w-24 rounded-md border border-border bg-background px-1.5" value={req[k]} onChange={(e) => setReq({ ...req, [k]: e.target.value })} /></label>))}
        </div>
      )}
      {out && (out.recommendations || []).length === 0 && <p className="text-muted-foreground">{t('bcc.noRec')}</p>}
      <div className="grid gap-2 lg:grid-cols-2">
        {(out?.recommendations || []).map((r: any) => (
          <div key={r.goal} className="rounded-md border border-border p-2 space-y-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <b>{r.name}</b>{r.pareto && <Badge variant="outline">Pareto</Badge>}<StatusBadge s={r.validation_status} />
              <span className="text-muted-foreground">{t('bcc.score')} {fmt(r.score, 0)} · {t('bcc.confidence')} {r.confidence} · {r.repetitions ?? NA} reps · {when(r.date)}</span>
            </div>
            <div>{r.config_label}{r.is_baseline && <span className="text-muted-foreground"> ({t('bcc.r.current')})</span>}</div>
            <div className="text-muted-foreground">{r.explanation}</div>
            <div className="flex flex-wrap gap-x-3 text-[11px]">
              <span>decode {pct(r.changes?.decode_tps)}</span><span>prefill {pct(r.changes?.prefill_tps)}</span><span>TTFT {pct(r.changes?.ttft_ms)}</span>
              <span>quality {pct(r.changes?.quality_score)}</span><span>RAM free {pct(r.changes?.min_ram_avail_mb)}</span><span>VRAM free {pct(r.changes?.min_vram_avail_mb)}</span>
              <span>stable ctx {ctxL(r.stable_ctx)}</span><span>concurrency {fmt(r.recommended_concurrency, 0)}</span>
            </div>
            {r.tradeoffs?.length > 0 && <div className="text-amber-600">{t('bcc.r.tradeoffs')}: {r.tradeoffs.join(', ')}</div>}
            {r.missing?.length > 0 && <div className="text-amber-600">{t('bcc.r.missing')}: {r.missing.join(', ')}</div>}
            <div className="text-[10px] text-muted-foreground">{t('bcc.r.tested')}: <code>{JSON.stringify(r.params)}</code> · {t('bcc.r.baseline')}: <code>{JSON.stringify(r.baseline_params)}</code>
              {' '}· hw {r.hardware_fingerprint || NA} · model {r.model_fingerprint || NA} · backend {r.backend_version || NA}</div>
            <div className="flex flex-wrap gap-1">
              {!r.is_baseline && r.validation_status !== 'failed' && <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => onApply(r)}><Check className="h-3 w-3" />{t('bcc.r.apply')}</Button>}
              <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]" onClick={() => saveProfile(r)}><Save className="h-3 w-3" />{t('bcc.r.saveProfile')}</Button>
              <a className="inline-flex h-6 items-center gap-1 rounded-md border border-border px-2 text-[11px]" href={api(`/runs/${run.id}/configs/${r.config_id}/export`)}>
                <FileJson className="h-3 w-3" />{t('bcc.r.export')}</a>
            </div>
          </div>
        ))}
      </div>
      {(out?.rejected || []).length > 0 && (
        <div><b>{t('bcc.r.rejected')}</b>
          <Table cols={['configuration', 'reasons']} rows={out.rejected.map((r: any) => [r.label, r.reasons.join('; ')])} /></div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ apply dialog

function ApplyDialog({ target, ctx, onClose }: any) {
  const { t } = useLang();
  const run = ctx.run;
  const configId = ctx.rec?.config_id || ctx.config?.id;
  const [pv, setPv] = useState<any>(null);
  const [sel, setSel] = useState<Record<string, boolean>>({});
  const [job, setJob] = useState<any>(null);
  const [hist, setHist] = useState<any[]>([]);
  const loadHist = useCallback(() => getJ(`/apply-history?target=${encodeURIComponent(target.id)}`).then((d) => d.success && setHist(d.history)).catch(() => {}), [target.id]);
  useEffect(() => {
    postJ('/preview', { target: target.id, run_id: run?.id, config_id: configId }).then((d) => {
      setPv(d);
      if (d.success) setSel(Object.fromEntries(d.rows.map((r: any) => [r.param, r.changed])));
    });
    void loadHist();
  }, [target.id, run?.id, configId, loadHist]);
  useEffect(() => {
    if (!job || job.status !== 'running') return;
    const id = setInterval(() => getJ(`/apply/${job.id}`).then((d) => { if (d.success) { setJob(d.job); if (d.job.status !== 'running') void loadHist(); } }), 1000);
    return () => clearInterval(id);
  }, [job, loadHist]);
  const go = async (mode: string) => {
    const selected = Object.keys(sel).filter((k) => sel[k]);
    if (!selected.length) { toast.error(t('bcc.ap.nothing')); return; }
    const d = await postJ('/apply', { target: target.id, run_id: run?.id, config_id: configId, mode, selected, confirmed: true });
    if (d.success) setJob({ id: d.job, status: 'running', steps: [] }); else toast.error(d.message);
  };
  const restore = async (h: any) => {
    if (!confirm(t('bcc.ap.restoreConfirm'))) return;
    const d = await postJ('/restore', { target: target.id, history_id: h.id, mode: 'save', confirmed: true });
    if (d.success) setJob({ id: d.job, status: 'running', steps: [] }); else toast.error(d.message);
  };
  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose(); }}>
      <DialogContent className="max-w-3xl sm:max-w-3xl max-h-[85vh] overflow-auto text-xs">
        <DialogHeader><DialogTitle>{t('bcc.ap.title')} · {target.name}</DialogTitle></DialogHeader>
        {!pv && <Loader2 className="h-4 w-4 animate-spin" />}
        {pv && !pv.success && <p className="text-red-500">{pv.message}</p>}
        {pv?.success && (
          <div className="space-y-2">
            <Table cols={['', 'Parameter', 'Current value', 'Recommended value', 'Restart required']}
              rows={pv.rows.map((r: any) => [<input key="c" type="checkbox" checked={!!sel[r.param]} onChange={(e) => setSel({ ...sel, [r.param]: e.target.checked })} />,
                r.name, fmtParam(r.current), <b key="n" className={r.changed ? 'text-sky-500' : ''}>{fmtParam(r.new)}</b>,
                r.restart_required ? 'yes' : 'no'])} />
            {pv.warnings.map((w: any, i: number) => <p key={i} className={w.level === 'danger' ? 'text-red-500' : w.level === 'warn' ? 'text-amber-600' : 'text-muted-foreground'}>{w.text}</p>)}
            {pv.error && <p className="text-red-500">{pv.error}</p>}
            <div className="flex flex-wrap gap-1.5">
              <Button size="sm" variant="outline" className="h-7" disabled={job?.status === 'running'} onClick={() => go('save')}>{t('bcc.ap.save')}</Button>
              <Button size="sm" className="h-7" disabled={job?.status === 'running'} onClick={() => go('restart')}>{pv.running ? t('bcc.ap.restart') : t('bcc.ap.start')}</Button>
              <Button size="sm" className="h-7" disabled={job?.status === 'running'} onClick={() => go('validate')}>{t('bcc.ap.validate')}</Button>
              <Button size="sm" variant="ghost" className="h-7" disabled={job?.status === 'running'} onClick={onClose}>{t('bcc.ap.cancel')}</Button>
            </div>
            <p className="text-[10px] text-muted-foreground">{t('bcc.ap.hint')}</p>
          </div>
        )}
        {job && (
          <div className="space-y-0.5 rounded-md border border-border p-2">
            <div className="flex items-center gap-1.5">{job.status === 'running' && <Loader2 className="h-3 w-3 animate-spin" />}<StatusBadge s={job.status} /> {job.message}</div>
            {(job.steps || []).map((s: any, i: number) => <div key={i} className={s.ok ? '' : 'text-red-500'}>{s.ok ? '✓' : '✗'} {s.step}{s.detail && typeof s.detail === 'string' ? `: ${s.detail}` : ''}</div>)}
          </div>
        )}
        {hist.length > 0 && (
          <div><b>{t('bcc.ap.history')}</b>
            <Table cols={['when', 'action', 'result', 'before', 'after', '']} rows={hist.slice(0, 10).map((h: any) => [when(h.ts), `${h.action} (${h.mode})`, h.result,
              <code key="b">{JSON.stringify(h.before)}</code>, <code key="a">{JSON.stringify(h.after)}</code>,
              <Button key="r" size="sm" variant="ghost" className="h-6 gap-1 px-1.5 text-[11px]" onClick={() => restore(h)}><RotateCcw className="h-3 w-3" />{t('bcc.ap.restore')}</Button>])} />
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

// ------------------------------------------------------------------ comparison

const CMP_KEYS = ['decode_tps', 'prefill_tps', 'ttft_ms', 'tpot_ms', 'quality_score', 'tool_call_validity', 'max_stable_ctx',
  'min_ram_avail_mb', 'min_vram_avail_mb', 'peak_vram_mb', 'best_concurrency', 'aggregate_tps_best', 'cache_ttft_gain_pct', 'error_rate', 'energy_j_per_token'];

function Comparison({ runs, ids, setIds }: any) {
  const { t } = useLang();
  const [base, setBase] = useState('');
  const [out, setOut] = useState<any>(null);
  // Legacy archives with performance numbers compare too; intel reports hold
  // quality scores on another ruler and stay out.
  const mine = runs.filter((r: any) => !r.legacy || r.legacy.source !== 'intel');
  useEffect(() => {
    if (ids.length < 1) { setOut(null); return; }
    postJ('/compare', { ids, baseline: base || ids[0] }).then((d) => setOut(d.success ? d : null)).catch(() => {});
  }, [ids, base]);
  const merge = (key: 'context' | 'concurrency', x: string, y: string) => {
    const pts: Record<string, any> = {};
    (out?.rows || []).forEach((r: any, i: number) => (r.series?.[key] || []).forEach((p: any) => {
      pts[p[x]] = { ...(pts[p[x]] || { [x]: p[x] }), [`r${i}`]: p[y] };
    }));
    return Object.values(pts).sort((a: any, b: any) => a[x] - b[x]);
  };
  return (
    <div className="space-y-3">
      <div className="max-h-40 overflow-auto rounded-md border border-border p-1">
        {mine.map((r: any) => (
          <label key={r.id} className="flex items-center gap-1.5">
            <input type="checkbox" checked={ids.includes(r.id)} onChange={(e) => setIds(e.target.checked ? [...ids, r.id] : ids.filter((x: string) => x !== r.id))} />
            <input type="radio" name="bcbase" checked={(base || ids[0]) === r.id} disabled={!ids.includes(r.id)} onChange={() => setBase(r.id)} title={t('bcc.c.baseline')} />
            {r.legacy && <Badge variant="outline">{r.legacy.source}</Badge>}
            {r.name} · {when(r.created)} · <StatusBadge s={r.status} />
          </label>))}
        {!mine.length && <p className="text-muted-foreground">{t('bcc.noRuns')}</p>}
      </div>
      {!!mine.length && ids.length < 2 && <p className="text-muted-foreground">{t('bcc.c.pick')}</p>}
      {out && (
        <>
          <div className="space-y-0.5">{out.rows.filter((r: any) => !r.is_baseline).map((r: any) => (
            <p key={r.id} className={r.comparable ? 'text-muted-foreground' : 'text-amber-600'}>{r.name}: {r.note}</p>))}</div>
          <div className="overflow-x-auto"><table className="w-full text-[11px]">
            <thead className="text-muted-foreground"><tr className="text-left"><th className="py-1 pr-3 font-normal">metric</th>
              {out.rows.map((r: any) => <th key={r.id} className="pr-3 font-normal">{r.name}{r.is_baseline ? ' (baseline)' : ''}</th>)}</tr></thead>
            <tbody>{CMP_KEYS.map((k) => (
              <tr key={k} className="border-t border-border/40"><td className="py-1 pr-3">{k}</td>
                {out.rows.map((r: any) => <td key={r.id} className="pr-3 font-mono whitespace-nowrap">{fmt(r.summary?.[k], k.includes('tps') ? 1 : 0)}
                  {!r.is_baseline && r.diff?.[k]?.pct != null && <span className={`ml-1 ${r.diff[k].pct >= 0 ? 'text-emerald-500' : 'text-red-500'}`}>({fmt(r.diff[k].abs, 1)}, {pct(r.diff[k].pct)})</span>}</td>)}
              </tr>))}
              <tr className="border-t border-border/40"><td className="py-1 pr-3">environment</td>{out.rows.map((r: any) => <td key={r.id} className="pr-3 text-[10px]">
                {(r.env.gpus || []).join(', ') || NA} · {r.env.backend?.name} {r.env.backend?.version || ''} · {r.env.model?.path || r.env.model?.id || NA} {r.env.model?.quantization || ''} · {r.env.workload || NA}
                <br /><code>{JSON.stringify(r.env.params)}</code>{r.changed_factors?.length > 0 && <div className="text-amber-600">changed: {r.changed_factors.join(', ')}</div>}</td>)}</tr>
            </tbody></table></div>
          {['context', 'concurrency'].map((key) => {
            const x = key === 'context' ? 'tokens' : 'level';
            return [['decode_tps', 'decode t/s'], ...(key === 'context' ? [['prefill_tps', 'prefill t/s'], ['ttft_ms', 'TTFT ms'], ['peak_vram_mb', 'peak VRAM MiB'], ['peak_ram_mb', 'peak RAM MiB']] : [['aggregate_tps', 'aggregate t/s'], ['per_agent_tps', 'per-agent t/s']])]
              .filter(([y]) => key === 'context' || y !== 'decode_tps').map(([y, n]) => {
                const data = merge(key as any, x, y);
                if (!data.length) return null;
                return <div key={key + y}><b>{n} vs {key}</b><Chart data={data} x={x} xFmt={key === 'context' ? ctxL : undefined}
                  lines={out.rows.map((r: any, i: number) => ({ key: `r${i}`, name: r.name }))} /></div>;
              });
          })}
        </>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ history

function History({ runs, reload, open, compare }: any) {
  const { t } = useLang();
  const [q, setQ] = useState('');
  const [status, setStatus] = useState('');
  const [fav, setFav] = useState(false);
  const [sort, setSort] = useState('created');
  const [sel, setSel] = useState<string[]>([]);
  const rows = runs.filter((r: any) => (!q || JSON.stringify([r.name, r.target, r.tags, r.preset]).toLowerCase().includes(q.toLowerCase()))
    && (!status || r.status === status) && (!fav || r.favorite))
    .sort((a: any, b: any) => {
      const x = sort === 'created' ? a.created : a.headline?.[sort], y = sort === 'created' ? b.created : b.headline?.[sort];
      if (x == null) return 1; if (y == null) return -1; return y - x;
    });
  const meta = async (id: string, body: any) => { const d = await postJ(`/runs/${id}/meta`, body); if (d.success) reload(); else toast.error(d.message); };
  const del = async () => {
    const ids = sel.filter((x) => !x.startsWith('legacy-'));  // legacy archives are never deleted here
    if (!ids.length || !confirm(t('bcc.h.deleteConfirm').replace('{n}', String(ids.length)))) return;
    const d = await postJ('/runs/delete', { ids });
    toast.success(`${d.deleted?.length || 0} deleted`); setSel([]); reload();
  };
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <input className="h-7 w-56 rounded-md border border-border bg-background px-1.5" placeholder={t('bcc.h.search')} value={q} onChange={(e) => setQ(e.target.value)} />
        <CustomSelect triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
          value={status} onChange={setStatus}
          items={[{ value: '', label: t('bcc.h.allStatus') },
                  ...['done', 'running', 'failed', 'cancelled', 'interrupted'].map((s) => ({ value: s, label: s }))]} />
        <CustomSelect triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
          value={sort} onChange={setSort}
          items={['created', 'decode_tps', 'prefill_tps', 'quality_score', 'max_stable_ctx'].map((s) => ({ value: s, label: `${t('bcc.h.sort')} ${s}` }))} />
        <label className="flex items-center gap-1"><input type="checkbox" checked={fav} onChange={(e) => setFav(e.target.checked)} />{t('bcc.h.favorites')}</label>
        <Button size="sm" variant="outline" className="h-7 gap-1" disabled={sel.length < 1} onClick={() => compare(sel)}><GitCompare className="h-3 w-3" />{t('bcc.h.compare')}</Button>
        <Button size="sm" variant="destructive" className="h-7 gap-1" disabled={!sel.length} onClick={del}><Trash2 className="h-3 w-3" />{t('bcc.h.delete')}</Button>
      </div>
      <Table cols={['', '★', 'name', 'target', 'preset', 'status', 'date', 'decode', 'prefill', 'TTFT', 'quality', 'stable ctx', 'tags', '']}
        rows={rows.map((r: any) => {
          const h = r.headline || {};
          return [
            <span key="c" className="flex items-center gap-1">
              {(!r.legacy || r.legacy.source !== 'intel') && <input type="checkbox" checked={sel.includes(r.id)} onChange={(e) => setSel(e.target.checked ? [...sel, r.id] : sel.filter((x) => x !== r.id))} />}
              {r.legacy && <Badge variant="outline">{r.legacy.source}</Badge>}
            </span>,
            r.legacy ? '' : <button key="f" onClick={() => meta(r.id, { favorite: !r.favorite })}><Star className={`h-3 w-3 ${r.favorite ? 'fill-amber-400 text-amber-400' : ''}`} /></button>,
            r.legacy ? r.name : <button key="n" className="underline" title={t('bcc.h.rename')} onDoubleClick={() => { const n = prompt(t('bcc.h.rename'), r.name); if (n) void meta(r.id, { name: n }); }} onClick={() => open(r.id)}>{r.name}</button>,
            r.target?.name || NA, r.preset || NA, <StatusBadge key="s" s={r.status} />, when(r.created),
            fmt(h.decode_tps, 1), fmt(h.prefill_tps, 0), fmt(h.ttft_ms, 0), fmt(h.quality_score, 0), ctxL(h.max_stable_ctx),
            r.legacy ? '' : <button key="t" className="underline" onClick={() => { const v = prompt(t('bcc.h.tags'), (r.tags || []).join(', ')); if (v !== null) void meta(r.id, { tags: v.split(',').map((s) => s.trim()).filter(Boolean) }); }}>{(r.tags || []).join(', ') || '+'}</button>,
            r.legacy ? '' : <span key="e" className="flex gap-1"><a href={api(`/runs/${r.id}/export`)} title="JSON"><Download className="h-3 w-3" /></a><a href={api(`/runs/${r.id}/export?fmt=csv`)} className="text-[10px]">CSV</a></span>,
          ];
        })} />
      <p className="text-[10px] text-muted-foreground">{t('bcc.h.legacyNote')}</p>
    </div>
  );
}
