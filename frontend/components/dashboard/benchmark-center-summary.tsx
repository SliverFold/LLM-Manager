'use client';

// Top strip of the Benchmarks card: the newest speed numbers per service from
// /api/benchcenter/summary (Center runs and the legacy GuideLLM / basalt-bench
// archives), the runs going on now, and the way into the Benchmark Center.
// Quality scores (Brains / Tools / LiveBench) stay in the chart below.
import { useEffect, useRef, useState } from 'react';
import { ChevronDown, ChevronRight, Gauge } from 'lucide-react';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { pollMs } from '@/hooks/use-dashboard-data';
import { openBenchmarkCenter } from './benchmark-center';

interface Target { id?: string | null; name?: string | null; backend?: string | null; model?: string | null }
interface Row {
  id: string; name?: string; status?: string; created?: number; finished?: number | null;
  target?: Target;
  headline?: Record<string, number | null>;
  legacy?: { source?: string; sources?: Record<string, string> } | null;
}
interface Service { key: string; target?: Target; latest: Row; by_source: Record<string, Row> }
interface Running {
  run_id: string; kind?: string; stage?: string; phase?: string | null;
  percent?: number | null; eta_s?: number | null; target?: Target;
}
interface Summary { success?: boolean; services?: Service[]; running?: Running[] }

const SHOW = 6;

function ago(sec?: number | null): string {
  if (!sec) return '';
  const d = Math.max(0, Date.now() / 1000 - sec);
  if (d < 3600) return `${Math.max(1, Math.round(d / 60))}m`;
  if (d < 86400) return `${Math.round(d / 3600)}h`;
  return `${Math.round(d / 86400)}d`;
}

const num = (v: number | null | undefined, digits = 1) =>
  typeof v === 'number' ? v.toFixed(digits) : '—';

// Center targets are 'service:<key>' or 'media:basalt:<slug>'; legacy
// basalt-bench rows only know the model ('media:basalt'), so they open the
// Center without a preselected target.
const openable = (id?: string | null) => !!id && (id.startsWith('service:') || id.startsWith('media:basalt:'));

export function BenchmarkCenterSummary({ activeServiceKey, pollSeconds }: { activeServiceKey?: string; pollSeconds?: number }) {
  const { t } = useLang();
  const [data, setData] = useState<Summary | null>(null);
  const [all, setAll] = useState(false);
  // Whole strip collapsible (the card below is the main event); persisted so
  // the choice survives reloads. Default open.
  const [open, setOpen] = useState(() => {
    try { return localStorage.getItem('dashboard.benchSummaryOpen') !== '0'; } catch { return true; }
  });
  const toggleOpen = () => {
    const next = !open;
    try { localStorage.setItem('dashboard.benchSummaryOpen', next ? '1' : '0'); } catch { /* private mode */ }
    setOpen(next);
  };
  const jsonRef = useRef('');
  const busy = (data?.running ?? []).length > 0;

  useEffect(() => {
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl('/api/benchcenter/summary'));
        const d: Summary = await res.json();
        const s = JSON.stringify(d);
        if (!cancelled && d.success && s !== jsonRef.current) {
          jsonRef.current = s;
          setData(d);
        }
      } catch {
        // backend restarting; the next poll recovers
      }
    };
    poll();
    // A run in progress moves every few seconds; finished results rarely change.
    const iv = setInterval(poll, busy ? 5000 : pollMs(pollSeconds, 15));
    return () => { cancelled = true; clearInterval(iv); };
  }, [pollSeconds, busy]);

  const services = data?.services ?? [];
  const running = data?.running ?? [];
  const runningIds = new Set(running.map((r) => r.target?.id).filter(Boolean) as string[]);
  const orphanRuns = running.filter((r) => !services.some((s) => s.target?.id && s.target.id === r.target?.id));
  const activeId = activeServiceKey ? `service:${activeServiceKey}` : '';
  const shown = all ? services : services.slice(0, SHOW);

  const source = (r: Row) => r.legacy?.source ?? 'benchcenter';
  const estimated = (r: Row) => (r.legacy?.sources?.prefill_tps ?? '').startsWith('estimated');

  return (
    <div className="mb-2 rounded border border-border/60 p-1.5">
      <div className="flex items-center gap-2 text-[11px]">
        <button type="button" onClick={toggleOpen}
                className="inline-flex items-center gap-1 font-medium hover:text-foreground/80">
          {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
          {t('bc.sum.title')}
        </button>
        {!open && running.length > 0 ? (
          <span className="flex items-center gap-1 text-[10px] text-emerald-500">
            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-500" />
            {running.length} {t('bc.sum.running')}
          </span>
        ) : null}
        <button type="button" onClick={() => openBenchmarkCenter()}
                className="ml-auto inline-flex items-center gap-1 rounded border border-border px-1.5 py-0.5 text-[10px] hover:bg-muted/50">
          <Gauge className="h-3 w-3" />{t('bc.sum.open')}
        </button>
      </div>

      {open ? (
      <>
      {orphanRuns.map((r) => (
        <button key={r.run_id} type="button" onClick={() => openBenchmarkCenter(openable(r.target?.id) ? r.target?.id ?? undefined : undefined)}
                className="mt-1 flex w-full items-center gap-1.5 rounded px-1 py-0.5 text-left font-mono text-[10px] hover:bg-muted/40">
          <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-emerald-500" />
          <span className="truncate">{r.target?.name ?? r.run_id}</span>
          <span className="truncate text-muted-foreground">{r.stage}</span>
          <span className="ml-auto shrink-0">{typeof r.percent === 'number' ? `${Math.round(r.percent)}%` : ''}</span>
        </button>
      ))}

      {services.length === 0 && running.length === 0 ? (
        <div className="py-1 text-[10px] text-muted-foreground">{t('bc.sum.none')}</div>
      ) : services.length ? (
        <div className="mt-1 flex flex-col">
          <div className="grid grid-cols-[minmax(0,1fr)_64px_64px_56px_76px_28px] gap-x-2 px-1 text-[9px] uppercase tracking-wide text-muted-foreground">
            <span />
            <span className="text-right">{t('bc.sum.decode')}</span>
            <span className="text-right">{t('bc.sum.prefill')}</span>
            <span className="text-right">TTFT</span>
            <span>{t('bc.sum.source')}</span>
            <span />
          </div>
          {shown.map((s) => {
            const r = s.latest;
            const h = r.headline ?? {};
            const tid = s.target?.id ?? '';
            const live = runningIds.has(tid);
            const run = live ? running.find((x) => x.target?.id === tid) : undefined;
            return (
              <button key={s.key} type="button"
                      onClick={() => openBenchmarkCenter(openable(tid) ? tid : undefined)}
                      title={t('bc.sum.rowTip')}
                      className={`grid grid-cols-[minmax(0,1fr)_64px_64px_56px_76px_28px] items-center gap-x-2 rounded px-1 py-0.5 text-left font-mono text-[10px] hover:bg-muted/40 ${tid && tid === activeId ? 'bg-primary/10' : ''}`}>
                <span className="flex min-w-0 items-center gap-1.5">
                  <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${live ? 'animate-pulse bg-emerald-500' : 'bg-transparent'}`}
                        title={live ? `${t('bc.sum.running')}: ${run?.stage ?? ''}` : undefined} />
                  <span className="truncate" title={s.target?.model ?? undefined}>{s.target?.name ?? s.key}</span>
                  {live && typeof run?.percent === 'number' ? (
                    <span className="shrink-0 text-emerald-500">{Math.round(run.percent)}%</span>
                  ) : null}
                </span>
                <span className="text-right">{num(h.decode_tps)}</span>
                <span className="text-right" title={estimated(r) ? t('bc.sum.estimated') : undefined}>
                  {estimated(r) && typeof h.prefill_tps === 'number' ? '~' : ''}{num(h.prefill_tps, 0)}
                </span>
                <span className="text-right">{num(h.ttft_ms, 0)}</span>
                <span className="truncate text-muted-foreground">{source(r)}</span>
                <span className="text-right text-muted-foreground">{ago(r.finished || r.created)}</span>
              </button>
            );
          })}
          {services.length > SHOW ? (
            <button type="button" onClick={() => setAll((v) => !v)}
                    className="mt-0.5 self-start px-1 text-[10px] text-muted-foreground hover:underline">
              {all ? t('bc.sum.less') : t('bc.sum.more', { n: services.length - SHOW })}
            </button>
          ) : null}
          <div className="mt-0.5 px-1 text-[9px] text-muted-foreground">{t('bc.sum.units')}</div>
        </div>
      ) : null}
      </>
      ) : null}
    </div>
  );
}
