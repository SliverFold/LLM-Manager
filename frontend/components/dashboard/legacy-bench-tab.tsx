'use client';

/* Classic Suites tab of the Benchmark Center (moved off the service card,
   0.5.484). This is the legacy GuideLLM / lm_eval flow: it talks to
   /api/benchmarks/run|results + /api/installer/logs|cancel — a DIFFERENT
   engine from the Center's own /api/benchcenter runner, so it keeps its own
   service picker rather than riding the Center's target selector. All
   strings reuse the existing sd.bench* keys (translated in every locale),
   so moving the dialog changed no copy. Closing this tab never cancels a
   running job; the poll effect re-attaches as long as the Center is open. */

import { useCallback, useEffect, useState } from 'react';
import { toast } from 'sonner';
import { Gauge, Play, Square } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { CustomSelect } from '@/components/ui/custom-select';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { ctxGpuLine, ctxTip } from '@/components/dashboard/benchmark-scores-card';
import type { RunCtx } from '@/components/dashboard/benchmark-scores-card';

interface BenchLevel {
  concurrency: number;
  reqs: number | null;
  ok: number | null;
  err: number | null;
  incomplete?: number | null;
  rps?: number | null;
  total_tps?: number | null;
  prompt_tokens?: number | null;
  output_tokens?: number | null;
  total_tokens?: number | null;
  output_tps: number | null;
  output_tps_p50: number | null;
  ttft_ms: number | null;
  ttft_ms_p95: number | null;
  ttft_ms_min?: number | null;
  ttft_ms_max?: number | null;
  itl_ms: number | null;
  itl_ms_p50?: number | null;
  itl_ms_p95: number | null;
  duration_s?: number | null;
}

interface BenchRun {
  file: string;
  ts: string;
  suite: string | null;
  perf_preset?: string | null;
  perf_flags?: { args: string[]; env: Record<string, string> };
  // Hardware + options snapshot stamped at run start (GPU names with VRAM
  // and power caps, CPU, non-default options, tokenizer) — the context that
  // makes two runs comparable.
  run_ctx?: RunCtx | null;
  model: string | null;
  levels: BenchLevel[];
  headlines?: { output_tps: number | null; ttft_ms: number | null };
  scores?: { label: string; value: number }[];
  total_seconds?: number | null;
}

const SUITES = ['quick', 'full', 'brains', 'tools', 'livebench'] as const;
type Suite = typeof SUITES[number];

export function LegacyBenchTab({ targets, seedKey }: { targets: any[]; seedKey?: string }) {
  const { t } = useLang();

  // The legacy runner addresses services by their services.json key, while
  // the Center's targets use 'service:<key>' ids — keep our own selection so
  // both engines stay addressable. Seeded from the Center's current target
  // when it is a service; persisted across opens.
  const svcTargets = targets.filter((x) => x.kind === 'service' && x.service_key);
  const [serviceKey, setServiceKey] = useState<string>(() => {
    try { return localStorage.getItem('bc.legacy.service') || ''; } catch { return ''; }
  });
  useEffect(() => {
    if (!serviceKey && svcTargets.length) {
      const seed = seedKey && svcTargets.find((x) => x.service_key === seedKey);
      const first = seed || svcTargets.find((x) => x.running) || svcTargets[0];
      if (first) setServiceKey(first.service_key);
    }
  }, [serviceKey, svcTargets, seedKey]);
  useEffect(() => {
    try { if (serviceKey) localStorage.setItem('bc.legacy.service', serviceKey); } catch {}
  }, [serviceKey]);
  const target = svcTargets.find((x) => x.service_key === serviceKey);
  const isRunning = !!target?.running;

  // Benchmark (GuideLLM): suite pick + live job log + saved results.
  const [benchSuite, setBenchSuite] = useState<Suite>('quick');
  const [benchStarting, setBenchStarting] = useState(false);
  const [benchStopping, setBenchStopping] = useState(false);
  const [benchJob, setBenchJob] = useState<string | null>(null);
  const [benchLog, setBenchLog] = useState('');
  const [benchStatus, setBenchStatus] = useState<'running' | 'done' | 'failed' | 'cancelled'>('running');
  const [benchRuns, setBenchRuns] = useState<BenchRun[]>([]);
  // The results list follows the selected test: clicking a suite button above
  // shows only that test's recent runs (runs predate the sidecar stamp? they
  // all carry one; a missing stamp is treated as a quick perf run).
  const shownRuns = benchRuns.filter((r) => ((r as any).suite || 'quick') === benchSuite);

  const refreshBenchRuns = useCallback(async () => {
    try {
      const res = await fetch(getApiUrl(`/api/benchmarks/results?service=${encodeURIComponent(serviceKey)}`));
      const data = await res.json();
      if (data.success) setBenchRuns(data.runs || []);
    } catch {
      // non-fatal: results panel just stays empty
    }
  }, [serviceKey]);

  useEffect(() => {
    if (serviceKey) refreshBenchRuns();
  }, [serviceKey, refreshBenchRuns]);

  // Poll the benchmark job: one endpoint gives both the tail log and status.
  useEffect(() => {
    if (!benchJob) return;
    let stop = false;
    const tick = async () => {
      try {
        const res = await fetch(getApiUrl(`/api/installer/logs?job=${benchJob}`));
        const data = await res.json();
        if (stop || !data.success) return;
        setBenchLog((data.logs || '').slice(-20000));
        if (data.status === 'done' || data.status === 'failed' || data.status === 'cancelled') {
          setBenchStatus(data.status);
          if (data.status === 'done') refreshBenchRuns();
        }
      } catch {
        // transient poll error — next tick retries
      }
    };
    tick();
    const iv = setInterval(tick, 2500);
    return () => {
      stop = true;
      clearInterval(iv);
    };
  }, [benchJob, refreshBenchRuns]);

  // true only while a job is actually in flight
  const benchBusy = !!benchJob && benchStatus === 'running';

  // Stop the in-flight benchmark: the backend kills the job's whole process
  // group (wrapper script + lm_eval/GuideLLM children), so a wedged run
  // doesn't pin the model service forever. The poll loop then flips the
  // badge to failed and the log tail shows 'cancelled by user'.
  const stopBench = useCallback(async () => {
    if (!benchJob) return;
    setBenchStopping(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/cancel'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ job: benchJob }),
      });
      const data = await res.json();
      if (!data.success) toast.error(data.message || t('sd.benchStartFailed'));
    } catch {
      // transient — the button stays, user can retry
    } finally {
      setBenchStopping(false);
    }
  }, [benchJob, t]);

  const startBench = useCallback(async () => {
    setBenchStarting(true);
    setBenchStatus('running');
    setBenchLog('');
    try {
      const res = await fetch(getApiUrl('/api/benchmarks/run'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service_key: serviceKey, suite: benchSuite }),
      });
      const data = await res.json();
      if (data.success && data.job) {
        setBenchJob(data.job);
      } else {
        toast.error(data.message || t('sd.benchStartFailed'));
      }
    } catch (e: any) {
      toast.error(t('sd.benchStartFailed', { msg: e?.message || String(e) }));
    } finally {
      setBenchStarting(false);
    }
  }, [serviceKey, benchSuite, t]);

  return (
    <div className="space-y-3 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted-foreground">{t('bcc.target')}</span>
        <CustomSelect
          className="min-w-48"
          triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
          value={serviceKey}
          onChange={(v) => { setServiceKey(v); setBenchJob(null); }}
          items={[
            ...(svcTargets.length === 0 ? [{ value: '', label: t('bcc.noTargets') }] : []),
            ...svcTargets.map((x) => ({ value: x.service_key, label: (
              <span className="flex min-w-0 items-center gap-1.5">
                <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${x.running ? 'bg-emerald-500' : 'bg-muted-foreground/40'}`} title={x.running ? t('sd.running') : t('sd.stopped')} />
                <span className="truncate">{x.name} · {x.backend}</span>
              </span>) })),
          ]}
        />
        {target && <Badge running={isRunning} />}
      </div>

      <div className="grid grid-cols-2 gap-2">
        {SUITES.map((su) => (
          <button
            key={su}
            type="button"
            onClick={() => setBenchSuite(su)}
            className={`rounded-md border p-2 text-left transition-colors ${
              benchSuite === su
                ? 'border-primary bg-primary/5'
                : 'border-border hover:bg-accent/50'
            } ${benchBusy ? 'opacity-50' : ''}`}
          >
            <div className="text-sm font-medium">
              {t(su === 'quick' ? 'sd.benchQuick' : su === 'full' ? 'sd.benchFull' : su === 'brains' ? 'sd.benchBrains' : su === 'tools' ? 'sd.benchTools' : 'sd.benchLivebench')}
            </div>
            <div className="text-xs text-muted-foreground">
              {t(su === 'quick' ? 'sd.benchQuickDesc' : su === 'full' ? 'sd.benchFullDesc' : su === 'brains' ? 'sd.benchBrainsDesc' : su === 'tools' ? 'sd.benchToolsDesc' : 'sd.benchLivebenchDesc')}
            </div>
          </button>
        ))}
      </div>

      <div className="flex gap-2">
        <Button onClick={startBench} disabled={benchBusy || benchStarting || !isRunning || !serviceKey} className="flex-1"
                title={!isRunning ? t('sd.benchNeedRunning') : undefined}>
          <Gauge className="h-3 w-3 mr-1" />
          {benchStarting ? t('sd.benchStarting') : t('sd.benchStart')}
        </Button>
        {benchBusy && (
          <Button variant="outline" onClick={stopBench} disabled={benchStopping} className="flex-1">
            <Square className="h-3 w-3 mr-1" />
            {t('sd.benchStop')}
          </Button>
        )}
      </div>

      {benchJob && (
        <div className="space-y-1">
          <div className="flex items-center gap-2 text-xs">
            <span
              className={`h-2 w-2 rounded-full ${
                benchStatus === 'running'
                  ? 'bg-amber-500 animate-pulse'
                  : benchStatus === 'done'
                    ? 'bg-emerald-500'
                    : benchStatus === 'cancelled'
                      ? 'bg-muted-foreground/50'
                      : 'bg-red-500'
              }`}
            />
            <span className="font-mono">{benchJob}</span>
            <span className="text-muted-foreground">
              {t(benchStatus === 'done' ? 'sd.benchDone' : benchStatus === 'failed' ? 'sd.benchFailed' : benchStatus === 'cancelled' ? 'sd.benchCancelled' : 'sd.benchRunning')}
            </span>
          </div>
          <pre className="max-h-56 overflow-auto rounded-md bg-muted p-2 text-[10px] font-mono whitespace-pre-wrap">
            {benchLog || '…'}
          </pre>
        </div>
      )}

      {shownRuns.length > 0 && (
        <div className="space-y-2">
          <div className="text-xs font-semibold uppercase text-muted-foreground">{t('sd.benchResults')}</div>
          {shownRuns.slice(0, 5).map((r) => {
            const wps = r.headlines?.output_tps != null ? r.headlines.output_tps / 1.3 : null;
            const intel = Array.isArray(r.scores) && r.scores.length > 0;
            return (
              <div key={r.file} className="space-y-1.5 rounded-md border p-2 text-xs">
                <div className="flex justify-between gap-2">
                  <span className="font-mono text-muted-foreground">{r.ts}</span>
                  <span className="flex items-center gap-1">
                    {r.run_ctx && (
                      <span
                        title={ctxTip(r.run_ctx)}
                        className="rounded bg-muted px-1.5 py-0.5 text-[10px]"
                      >{ctxGpuLine(r.run_ctx)}</span>
                    )}
                    {r.perf_preset && (
                      <span
                        title={r.perf_flags ? [...r.perf_flags.args, ...Object.entries(r.perf_flags.env).map(([k, v]) => `${k}=${v}`)].join('  ') : undefined}
                        className="rounded bg-muted px-1.5 py-0.5 text-[10px]"
                      >{r.perf_preset}</span>
                    )}
                    <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] uppercase">{r.suite || '—'}</span>
                  </span>
                </div>
                {intel && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    {r.scores!.map((s) => (
                      <span
                        key={s.label}
                        className={`rounded px-1.5 py-0.5 text-[11px] font-mono ${
                          s.value >= 85 ? 'bg-emerald-500/15 text-emerald-400'
                            : s.value >= 60 ? 'bg-amber-500/15 text-amber-400'
                              : 'bg-red-500/15 text-red-400'
                        }`}
                      >
                        {s.label} {s.value.toFixed(1)}
                      </span>
                    ))}
                    {r.total_seconds != null && (
                      <span className="text-[10px] text-muted-foreground">
                        {r.total_seconds < 60 ? `${r.total_seconds} s` : `${(r.total_seconds / 60).toFixed(1)} min`}
                      </span>
                    )}
                  </div>
                )}
                {wps != null ? (
                  <div className="text-[13px] leading-snug">
                    {t('sd.benchHeadline', {
                      wps: Math.round(wps),
                      x: Math.max(1, Math.round(wps / 3)),
                      ttft: r.headlines?.ttft_ms != null ? Math.round(r.headlines.ttft_ms / 10) / 100 : '—',
                    })}
                  </div>
                ) : r.levels.length > 0 ? (
                  <div className="text-[11px] text-red-400">{t('sd.benchFailedRun')}</div>
                ) : null}
                {r.levels.length > 0 && (
                  <table className="w-full text-[10px]">
                    <thead>
                      <tr className="text-muted-foreground">
                        <th className="text-left font-medium">{t('sd.benchUsers')}</th>
                        <th className="text-right font-medium">{t('sd.benchSpeed')}</th>
                        <th className="text-right font-medium">{t('sd.benchTotal')}</th>
                        <th className="text-right font-medium">{t('sd.benchFirstWord')} <span className="text-muted-foreground">(avg/p95)</span></th>
                        <th className="text-right font-medium">{t('sd.benchGap')} <span className="text-muted-foreground">(avg/p95)</span></th>
                        <th className="text-right font-medium">{t('sd.benchTokens')}</th>
                        <th className="text-right font-medium">{t('sd.benchTime')}</th>
                        <th className="text-right font-medium">{t('sd.benchOk')}</th>
                      </tr>
                    </thead>
                    <tbody className="font-mono">
                      {r.levels.map((l) => (
                        <tr key={l.concurrency}>
                          <td className="py-0.5">{l.concurrency}</td>
                          <td className="text-right">{l.output_tps != null ? l.output_tps.toFixed(1) : '—'}</td>
                          <td className="text-right">{l.total_tps != null ? l.total_tps.toFixed(1) : '—'}</td>
                          <td className="text-right">{l.ttft_ms != null
                            ? `${Math.round(l.ttft_ms)}${l.ttft_ms_p95 != null ? ` / ${Math.round(l.ttft_ms_p95)}` : ''} ms` : '—'}</td>
                          <td className="text-right">{l.itl_ms != null
                            ? `${l.itl_ms.toFixed(1)}${l.itl_ms_p95 != null ? ` / ${l.itl_ms_p95.toFixed(1)}` : ''} ms` : '—'}</td>
                          <td className="text-right">{l.output_tokens != null
                            ? Math.round(l.output_tokens).toLocaleString() : '—'}</td>
                          <td className="text-right">{l.duration_s != null
                            ? (l.duration_s < 60 ? `${Math.round(l.duration_s)} s` : `${(l.duration_s / 60).toFixed(1)} min`) : '—'}</td>
                          <td className="text-right">{l.ok != null ? `${Math.round(l.ok)}/${Math.round(l.reqs || l.ok)}` : '—'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            );
          })}
          <div className="space-y-0.5 rounded-md bg-muted/50 p-2 text-[11px] text-muted-foreground">
            <div className="font-medium">{t('sd.benchRead')}</div>
            <div>{t('sd.benchReadTps')}</div>
            <div>{t('sd.benchReadTtft')}</div>
            <div>{t('sd.benchReadItl')}</div>
            <div>{t('sd.benchReadTotal')}</div>
          </div>
        </div>
      )}
      {shownRuns.length === 0 && !benchJob && (
        <div className="text-xs text-muted-foreground">{t('sd.benchNone')}</div>
      )}
    </div>
  );
}

function Badge({ running }: { running: boolean }) {
  const { t } = useLang();
  return <span className={`rounded px-1.5 py-0.5 text-[10px] text-white ${running ? 'bg-emerald-600' : 'bg-zinc-500'}`}>
    {running ? t('bcc.running') : t('bcc.stopped')}
  </span>;
}
