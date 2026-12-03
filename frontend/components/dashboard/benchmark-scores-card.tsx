'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  LabelList,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { Brain, ChevronDown } from 'lucide-react';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { CollapsibleCard } from './collapsible-card';
import { HoverNote } from './hover-note';

interface IntelScore { label: string; value: number }
interface IntelRun { ts: string; scores: IntelScore[] }
interface PerfRun { ts: string; output_tps: number | null; ttft_ms: number | null }
interface IntelModel { key: string; brains?: IntelRun; tools?: IntelRun; livebench?: IntelRun; perf?: PerfRun }
interface RefModel {
  id: string; vendor: string; label: string;
  scores: Record<string, number>;
  source?: string;
}
interface ScoresData {
  success?: boolean;
  models?: IntelModel[];
  reference?: { as_of?: string; note?: string; tasks?: string[]; models?: RefModel[] } | null;
}

const BRAIN_TASKS = ['IFEval', 'GSM8K', 'MMLU-Pro', 'LiveBench'];
const TOOLS_METRIC = 'TOOLS';

function axisLabel(s: string): string {
  // Thin bars pack ~20 columns into the card width; keep tick text short and
  // let the tooltip carry the full model name.
  return s.length > 12 ? s.slice(0, 11).trimEnd() + '…' : s;
}

function shortLabel(key: string): string {
  // Service keys look like 'strata_qwen3_8_flash_next_iq3_s'; keep the
  // front of the name readable at chart width.
  const s = key.replace(/_/g, ' ');
  return s.length > 22 ? s.slice(0, 21).trimEnd() + '…' : s;
}

// Per-model intelligence scores: the newest Brains (IFEval/GSM8K/MMLU-Pro)
// and Tools (function-calling) runs for every service, charted side by side,
// with an optional published-score reference bar for a cloud model on the
// same test (config/bench_reference.json on the backend — same idea as the
// Totals card's cloud price comparison, but for capability).
export function BenchmarkScoresCard({ activeServiceKey }: { activeServiceKey?: string }) {
  const { t } = useLang();
  const [data, setData] = useState<ScoresData | null>(null);
  const [metric, setMetric] = useState<string>(() => {
    try { return localStorage.getItem('dashboard.benchMetric') || 'IFEval'; } catch { return 'IFEval'; }
  });
  const [cloudId, setCloudId] = useState<string>(() => {
    try { return localStorage.getItem('dashboard.benchCloud') ?? ''; } catch { return ''; }
  });
  const [expanded, setExpanded] = useState<boolean>(() => {
    try { return (localStorage.getItem('dashboard.benchScoresOpen') ?? '1') === '1'; } catch { return true; }
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.benchMetric', metric); } catch {}
  }, [metric]);
  useEffect(() => {
    try {
      if (cloudId) localStorage.setItem('dashboard.benchCloud', cloudId);
      else localStorage.removeItem('dashboard.benchCloud');
    } catch {}
  }, [cloudId]);
  useEffect(() => {
    try { localStorage.setItem('dashboard.benchScoresOpen', expanded ? '1' : '0'); } catch {}
  }, [expanded]);

  // Reports change only when a suite finishes, so a slow poll is plenty.
  const jsonRef = useRef<string>('');
  useEffect(() => {
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl('/api/benchmarks/scores'));
        const d: ScoresData = await res.json();
        // Only commit when the payload actually changed — a fresh object every
        // 30 s would otherwise re-render the chart and re-trigger its
        // enter-animation (visible as label flicker).
        if (!cancelled && d.success && JSON.stringify(d) !== jsonRef.current) {
          jsonRef.current = JSON.stringify(d);
          setData(d);
        }
      } catch {
        // Backend may be mid-restart; the next poll recovers.
      }
    };
    poll();
    const iv = setInterval(poll, 30_000);
    return () => { cancelled = true; clearInterval(iv); };
  }, []);

  const models = data?.models ?? [];
  const ref = data?.reference ?? null;
  const isTools = metric === TOOLS_METRIC;

  // One row per model that has a score for the selected metric. Local bars
  // first; the selected cloud reference rides along as a muted bar.
  const rows = useMemo(() => {
    const out: { name: string; full: string; value: number; kind: 'local' | 'cloud';
                 id?: string; ts?: string; source?: string; active?: boolean }[] = [];
    for (const m of models) {
      const run = isTools ? m.tools : metric === 'LiveBench' ? m.livebench : m.brains;
      if (!run) continue;
      const hit = run.scores.find((s) => s.label === (isTools ? 'Overall' : metric));
      if (!hit || typeof hit.value !== 'number') continue;
      const s = shortLabel(m.key);
      out.push({ name: axisLabel(s), full: s, value: hit.value, kind: 'local', ts: run.ts,
                 active: m.key === activeServiceKey });
    }
    if (!isTools && ref?.models) {
      // Every published reference with a score for this metric rides in the
      // chart; the dropdown only highlights one of them.
      for (const c of ref.models) {
        const v = c.scores[metric];
        if (typeof v === 'number') {
          out.push({ name: axisLabel(c.label), full: c.label, value: v, kind: 'cloud',
                     id: c.id, source: c.source });
        }
      }
    }
    // Current model pinned on the far left, then highest to lowest.
    out.sort((a, b) => (Number(!!b.active) - Number(!!a.active)) || (b.value - a.value));
    return out;
  }, [models, metric, ref, isTools, activeServiceKey]);

  // Detail chips: every score of the newest runs, so the sub-scores of the
  // Tools suite (and the per-task Brains numbers) stay visible.
  const chips = useMemo(() => {
    const out: { key: string; ts: string; kind: 'brains' | 'tools' | 'livebench'; scores: IntelScore[] }[] = [];
    for (const m of models) {
      if (m.brains) out.push({ key: m.key, ts: m.brains.ts, kind: 'brains', scores: m.brains.scores });
      if (m.tools) out.push({ key: m.key, ts: m.tools.ts, kind: 'tools', scores: m.tools.scores });
      if (m.livebench) out.push({ key: m.key, ts: m.livebench.ts, kind: 'livebench', scores: m.livebench.scores });
    }
    return out;
  }, [models]);

  const cloudVendors = useMemo(() => {
    const list = (ref?.models ?? []).filter((c) => BRAIN_TASKS.some((k) => typeof c.scores[k] === 'number'));
    const byVendor = new Map<string, RefModel[]>();
    for (const c of list) {
      const arr = byVendor.get(c.vendor) ?? [];
      arr.push(c);
      byVendor.set(c.vendor, arr);
    }
    return [...byVendor.entries()];
  }, [ref]);

  const cloudLabel = !isTools && cloudId
    ? ref?.models?.find((x) => x.id === cloudId)?.label
    : undefined;

  // Newest GuideLLM performance run per model (speed, separate section).
  const perfRows = useMemo(
    () => models.filter((m) => m.perf).map((m) => ({ key: m.key, ...m.perf! })),
    [models],
  );

  const descKey = isTools ? 'bc.descTools'
    : metric === 'GSM8K' ? 'bc.descGsm8k'
    : metric === 'MMLU-Pro' ? 'bc.descMmupro'
    : metric === 'LiveBench' ? 'bc.descLiveBench'
    : 'bc.descIfeval';

  return (
    <CollapsibleCard
      icon={<Brain className="h-4 w-4 shrink-0 text-primary" />}
      title={t('bc.title')}
      statusBadges={
        rows.length ? (
          <span className="font-mono text-[11px] text-muted-foreground">
            {rows.filter((r) => r.kind === 'local').length} × {isTools ? t('bc.toolsMetric') : metric}
          </span>
        ) : null
      }
      expanded={expanded}
      onToggle={() => setExpanded((v) => !v)}
    >
      <div className="text-[11px] font-semibold text-foreground">{t('bc.secIntel')}</div>
      <div className="mt-0.5 text-[11px] leading-snug text-muted-foreground">{t('bc.descIntel')}</div>

      <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px]">
        <span className="text-muted-foreground">{t('bc.test')}</span>
        <select
          value={metric}
          onChange={(e) => setMetric(e.target.value)}
          className="rounded border border-border bg-background px-1.5 py-0.5 font-mono text-[11px] text-foreground"
        >
          {BRAIN_TASKS.map((k) => <option key={k} value={k}>{k}</option>)}
          <option value={TOOLS_METRIC}>{t('bc.toolsMetric')}</option>
        </select>
        {!isTools ? (
          <>
            {metric === 'LiveBench' ? (
              <span className="text-muted-foreground italic">{t('bc.livebenchNote')}</span>
            ) : null}
            <span className="text-muted-foreground ml-2" title={ref?.note ?? undefined}>{t('bc.cloud')}</span>
            <select
              value={cloudId}
              onChange={(e) => setCloudId(e.target.value)}
              title={ref?.as_of ? t('bc.refNote', { asOf: ref.as_of }) : undefined}
              className="ml-auto max-w-[240px] rounded border border-border bg-background px-1.5 py-0.5 font-mono text-[11px] text-foreground"
            >
              <option value="">{t('bc.cloudOff')}</option>
              {cloudVendors.map(([vendor, tiers]) => (
                <optgroup key={vendor} label={vendor}>
                  {tiers.map((tier) => (
                    <option key={tier.id} value={tier.id} title={tier.source}>
                      {tier.label}
                      {typeof tier.scores[metric] === 'number' ? ` (${tier.scores[metric].toFixed(1)})` : ''}
                    </option>
                  ))}
                </optgroup>
              ))}
            </select>
          </>
        ) : (
          <span className="ml-2 text-muted-foreground italic">{t('bc.toolsNote')}</span>
        )}
      </div>
      <div className="mt-1 text-[11px] leading-snug text-muted-foreground">{t(descKey)}</div>

      {rows.length === 0 ? (
        <div className="py-4 text-center text-xs text-muted-foreground">{t('bc.noData')}</div>
      ) : (
        <div className="h-[220px] w-full min-w-0">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={rows} margin={{ top: 18, right: 8, left: -18, bottom: 0 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
              <XAxis dataKey="name" tick={{ fontSize: 9, fill: 'var(--muted-foreground)' }} interval={0} angle={-38} textAnchor="end" height={58} />
              <YAxis domain={[0, 100]} tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }} />
              <Tooltip
                cursor={{ fill: 'var(--muted)', opacity: 0.3 }}
                contentStyle={{ background: 'var(--popover)', border: '1px solid var(--border)', borderRadius: 8, fontSize: 11 }}
                labelStyle={{ color: 'var(--muted-foreground)' }}
                itemStyle={{ color: 'var(--foreground)' }}
                formatter={((v: any, _n: any, item: any) => [
                  `${Number(item?.payload?.value).toFixed(1)} / 100`,
                  item?.payload?.kind === 'cloud' ? `${item?.payload?.full} — ${t('bc.cloudRef')}` : item?.payload?.full,
                ]) as any}
                labelFormatter={() => (isTools ? t('bc.toolsMetric') : metric)}
              />
              <Bar dataKey="value" radius={[2, 2, 0, 0]} maxBarSize={14} isAnimationActive={false}>
                <LabelList dataKey="value" position="top" formatter={((v: any) => Number(v).toFixed(1)) as any} style={{ fontSize: 9, fill: 'var(--foreground)' }} />
                {rows.map((r, i) => (
                  <Cell key={i}
                        fill={r.kind === 'cloud' ? 'var(--muted-foreground)' : 'var(--primary)'}
                        fillOpacity={r.kind === 'cloud' ? (r.id && r.id === cloudId ? 0.95 : 0.45) : (r.active ? 1 : 0.8)} />
                ))}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}

      {cloudLabel ? (
        <div className="text-[11px] text-muted-foreground">
          {cloudLabel} · {t('bc.cloudRef')} — {ref?.models?.find((x) => x.id === cloudId)?.source}
        </div>
      ) : null}

      {chips.length ? (
        <div className="space-y-1">
          {chips.map((c) => (
            <div key={`${c.key}-${c.kind}`} className="flex flex-wrap items-center gap-1.5 text-[11px]">
              <span className="text-muted-foreground" title={c.key}>{shortLabel(c.key)} · {c.kind}</span>
              {c.scores.map((s) => (
                <HoverNote
                  key={s.label}
                  className="rounded bg-muted px-1.5 py-0.5 font-mono"
                  label={<>{s.label} {typeof s.value === 'number' ? s.value.toFixed(1) : s.value}</>}
                  text={t(
                    {
                      'Choice': 'bc.tipChoice', 'None': 'bc.tipNone',
                      'Parallel': 'bc.tipParallel', 'Simple': 'bc.tipSimple',
                      'IFEval': 'bc.tipIfeval', 'GSM8K': 'bc.tipGsm8k',
                      'MMLU-Pro': 'bc.tipMmupro', 'LiveBench': 'bc.tipLivebench',
                      'Reasoning': 'bc.tipLbReasoning', 'Math': 'bc.tipLbMath',
                      'Data_analysis': 'bc.tipLbData', 'Instruction_following': 'bc.tipLbIf',
                      'Language': 'bc.tipLbLang',
                    }[s.label] ?? 'bc.tipSimple'
                  )}
                />
              ))}
              <span className="text-muted-foreground/70">{c.ts}</span>
            </div>
          ))}
        </div>
      ) : null}

      <div className="mt-3 border-t border-border pt-2.5">
        <div className="text-[11px] font-semibold text-foreground">{t('bc.secPerf')}</div>
        <div className="mt-0.5 text-[11px] leading-snug text-muted-foreground">{t('bc.descPerf')}</div>
        {perfRows.length ? (
          <table className="mt-2 w-full text-[11px]">
            <thead>
              <tr className="text-left text-muted-foreground">
                <th className="pb-1 font-normal">{t('bc.perfModel')}</th>
                <th className="pb-1 text-right font-normal">{t('bc.perfTps')}</th>
                <th className="pb-1 text-right font-normal">{t('bc.perfTtft')}</th>
                <th className="pb-1 text-right font-normal">{t('bc.perfTs')}</th>
              </tr>
            </thead>
            <tbody className="font-mono">
              {perfRows.map((p) => (
                <tr key={p.key} className="border-t border-border/60">
                  <td className="font-sans py-1" title={p.key}>{shortLabel(p.key)}</td>
                  <td className="py-1 text-right">{p.output_tps != null ? p.output_tps.toFixed(1) : '-'}</td>
                  <td className="py-1 text-right">{p.ttft_ms != null ? p.ttft_ms.toFixed(0) : '-'}</td>
                  <td className="py-1 text-right text-muted-foreground/70">{p.ts}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <div className="mt-1.5 text-[11px] text-muted-foreground">{t('bc.noPerf')}</div>
        )}
      </div>
    </CollapsibleCard>
  );
}
