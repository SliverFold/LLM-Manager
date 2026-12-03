'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  LabelList,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { Brain } from 'lucide-react';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { CollapsibleCard } from './collapsible-card';
import { HoverNote } from './hover-note';

interface IntelScore { label: string; value: number }
interface IntelRun { ts: string; scores: IntelScore[] }
interface PerfRun { ts: string; output_tps: number | null; ttft_ms: number | null; model?: string }
interface IntelModel { key: string; model?: string; brains?: IntelRun; tools?: IntelRun; livebench?: IntelRun; perf?: PerfRun }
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
const PERF_METRIC = 'GUIDELLM';

function shortLabel(key: string): string {
  // Fallback label when a report carries no model name: service keys look
  // like 'strata_qwen3_8_flash_next_iq3_s'.
  const s = key.replace(/_/g, ' ');
  return s.length > 22 ? s.slice(0, 21).trimEnd() + '…' : s;
}

// Brand palette: every bar and x-axis label takes the color of the model's
// parent company, so the chart reads as families of models at a glance.
const COMPANY_COLORS: Array<[RegExp, string]> = [
  [/openai|gpt/i, '#10a37f'],
  [/claude|anthropic/i, '#d97757'],
  [/gemini|gemma|google/i, '#4285f4'],
  [/grok|xai/i, '#64748b'],
  [/deepseek/i, '#4d6bfe'],
  [/qwen/i, '#615ced'],
  [/kimi|moonshot/i, '#12a594'],
  [/mistral|mixtral|devstral/i, '#e8890c'],
  [/llama|meta/i, '#0668e1'],
  [/glm|zhipu/i, '#2f9e44'],
  [/minimax/i, '#0b7285'],
];
function companyColor(name: string): string {
  for (const [re, color] of COMPANY_COLORS) if (re.test(name)) return color;
  return 'var(--primary)';
}

// Per-model benchmark scores: the newest Brains / Tools / LiveBench /
// GuideLLM runs for every service plus every published cloud reference that
// has a score for the selected test, charted side by side. A comparison
// selector under the chart (local models AND cloud references) highlights one
// bar and shows that model's full score breakdown.
export function BenchmarkScoresCard({ activeServiceKey }: { activeServiceKey?: string }) {
  const { t } = useLang();
  const [data, setData] = useState<ScoresData | null>(null);
  const [metric, setMetric] = useState<string>(() => {
    try { return localStorage.getItem('dashboard.benchMetric') || 'IFEval'; } catch { return 'IFEval'; }
  });
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const [cmpId, setCmpId] = useState<string>(() => {
    try { return localStorage.getItem('dashboard.benchCmp') ?? ''; } catch { return ''; }
  });
  const [expanded, setExpanded] = useState<boolean>(() => {
    try { return (localStorage.getItem('dashboard.benchScoresOpen') ?? '1') === '1'; } catch { return true; }
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.benchMetric', metric); } catch {}
  }, [metric]);
  useEffect(() => {
    try {
      if (cmpId) localStorage.setItem('dashboard.benchCmp', cmpId);
      else localStorage.removeItem('dashboard.benchCmp');
    } catch {}
  }, [cmpId]);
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
  const isPerf = metric === PERF_METRIC;
  const isIntel = !isTools && !isPerf;

  const localName = (m: IntelModel) => m.model || shortLabel(m.key);
  const metricLabel = isPerf ? 'GuideLLM' : isTools ? t('bc.toolsMetric') : metric;

  // One row per model that has a score for the selected metric. GuideLLM is
  // local-only (published cloud leaderboards don't carry speed numbers).
  const rows = useMemo(() => {
    const out: { id: string; name: string; value: number; kind: 'local' | 'cloud';
                 ts?: string; source?: string; ttft?: number | null;
                 active?: boolean; color: string }[] = [];
    for (const m of models) {
      if (isPerf) {
        if (!m.perf || typeof m.perf.output_tps !== 'number') continue;
        const name = localName(m);
        out.push({ id: `loc:${m.key}`, name, value: m.perf.output_tps, kind: 'local',
                   ts: m.perf.ts, ttft: m.perf.ttft_ms,
                   active: m.key === activeServiceKey, color: companyColor(name) });
        continue;
      }
      const run = isTools ? m.tools : metric === 'LiveBench' ? m.livebench : m.brains;
      if (!run) continue;
      const hit = run.scores.find((s) => s.label === (isTools ? 'Overall' : metric));
      if (!hit || typeof hit.value !== 'number') continue;
      const name = localName(m);
      out.push({ id: `loc:${m.key}`, name, value: hit.value, kind: 'local', ts: run.ts,
                 active: m.key === activeServiceKey, color: companyColor(name) });
    }
    if (isIntel && ref?.models) {
      // Every published reference with a score for this metric rides in the
      // chart; the comparison selector only highlights one of them.
      for (const c of ref.models) {
        const v = c.scores[metric];
        if (typeof v === 'number') {
          out.push({ id: `ref:${c.id}`, name: c.label, value: v, kind: 'cloud',
                     source: c.source, color: companyColor(`${c.label} ${c.vendor}`) });
        }
      }
    }
    // Current model pinned on the far left, then highest to lowest.
    out.sort((a, b) => (Number(!!b.active) - Number(!!a.active)) || (b.value - a.value));
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [models, metric, ref, isTools, isPerf, isIntel, activeServiceKey]);

  const fmt = (v: number) => v.toFixed(1);

  // One column template for every score row (names flush left, scores one
  // fixed column over) so the whole comparison area reads as a table and
  // numbers line up top-to-bottom for easy comparison.
  const SCORE_GRID = 'grid w-full grid-cols-[140px_56px_auto] items-baseline gap-x-2';

  // Score breakdown of a model: its runs grouped by suite type (Brains,
  // LiveBench, Tools — alphabetical), newest run per suite.
  type RunKind = 'brains' | 'livebench' | 'tools';
  const KIND_ORDER: RunKind[] = ['brains', 'livebench', 'tools'];
  const KIND_LABEL: Record<RunKind, string> = {
    brains: 'bc.kindBrains', livebench: 'bc.kindLiveBench', tools: 'bc.kindTools',
  };
  const groupsFor = (m: IntelModel) =>
    KIND_ORDER.filter((k) => m[k]).map((k) => ({
      kind: k, label: t(KIND_LABEL[k]), ts: m[k]!.ts, scores: m[k]!.scores,
    }));
  const modelGroups = useMemo(
    () => models.map((m) => ({ key: m.key, name: localName(m), groups: groupsFor(m) }))
                 .filter((g) => g.groups.length),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [models],
  );

  const tipFor = (label: string) =>
    ({
      'Choice': 'bc.tipChoice', 'None': 'bc.tipNone',
      'Parallel': 'bc.tipParallel', 'Simple': 'bc.tipSimple',
      'IFEval': 'bc.tipIfeval', 'GSM8K': 'bc.tipGsm8k',
      'MMLU-Pro': 'bc.tipMmupro', 'LiveBench': 'bc.tipLivebench',
      'Reasoning': 'bc.tipLbReasoning', 'Math': 'bc.tipLbMath',
      'Data_analysis': 'bc.tipLbData', 'Instruction_following': 'bc.tipLbIf',
      'Language': 'bc.tipLbLang',
    }[label] ?? 'bc.tipSimple');

  const scoreChip = (s: IntelScore, keyPrefix: string) => (
    <HoverNote
      key={`${keyPrefix}-${s.label}`}
      className={`${SCORE_GRID} rounded px-1 py-0.5 font-mono text-[10px] hover:bg-muted/40`}
      label={<>
        <span className="truncate" title={s.label}>{s.label}</span>
        <span>{typeof s.value === 'number' ? s.value.toFixed(1) : s.value}</span>
      </>}
      text={t(tipFor(s.label))}
    />
  );

  // Comparison options: every local model (per current metric) + every cloud
  // reference (intelligence metrics only — cloud leaderboards have no speed).
  const localOpts = useMemo(() => {
    const out: { id: string; label: string; score: number | null }[] = [];
    for (const m of models) {
      let v: number | null = null;
      if (isPerf) v = typeof m.perf?.output_tps === 'number' ? m.perf.output_tps : null;
      else {
        const run = isTools ? m.tools : metric === 'LiveBench' ? m.livebench : m.brains;
        const hit = run?.scores.find((s) => s.label === (isTools ? 'Overall' : metric));
        v = hit && typeof hit.value === 'number' ? hit.value : null;
      }
      out.push({ id: `loc:${m.key}`, label: localName(m), score: v });
    }
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [models, metric, isTools, isPerf]);

  const cloudVendors = useMemo(() => {
    const list = (ref?.models ?? []).filter((c) => typeof c.scores[metric] === 'number');
    const byVendor = new Map<string, RefModel[]>();
    for (const c of list) {
      const arr = byVendor.get(c.vendor) ?? [];
      arr.push(c);
      byVendor.set(c.vendor, arr);
    }
    return [...byVendor.entries()];
  }, [ref, metric]);

  const activeRow = rows.find((r) => r.active && r.kind === 'local') ?? null;
  const selfOptId = activeRow ? activeRow.id : '';
  // Selecting the current model in the picker (or a stale stored id equal to it)
  // means 'no comparison' — never compare a model against itself.
  const cmpRow = rows.find((r) => r.id === cmpId && r.id !== selfOptId) ?? null;
  // Full breakdown for a local comparison: every suite it has run, grouped
  // by type exactly like the current-results section below.
  const cmpModel = cmpRow && cmpRow.kind === 'local'
    ? models.find((x) => x.key === cmpRow.id.slice(4)) ?? null
    : null;

  // Model/file names ride INSIDE the bars — rotated 90° so the first letter
  // sits at the bottom and the last at the top — instead of hanging diagonally
  // under the axis (that label band was mostly dead space). Names truncate to
  // whatever the bar height fits; the hover tooltip carries the full name.
  const textOn = (hex: string) => {
    // Relative luminance of the bar fill, so the label picks black or white
    // for readable contrast against any company color.
    const m = /^#?([0-9a-f]{6})$/i.exec(hex);
    if (!m) return '#ffffff';
    const [r, g, b] = [0, 2, 4].map((i) => {
      const c = parseInt(m[1].slice(i, i + 2), 16) / 255;
      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.45 ? '#111111' : '#ffffff';
  };
  const barNameLabel = (p: any) => {
    const row = rows[Number(p.index)];
    if (!row || p.height == null || p.width == null) return null;
    const fs = 8;
    // vertical text advance ~0.6em per character; keep a small vertical pad
    const max = Math.floor((p.height - 6) / (fs * 0.6));
    if (max < 3) return null;
    const name = row.name.length > max ? ellide(row.name, max) : row.name;
    const cx = p.x + p.width / 2;
    const cy = p.y + p.height / 2;
    return (
      <text transform={`translate(${cx},${cy}) rotate(-90)`} textAnchor="middle"
            dominantBaseline="central" fontSize={fs} fontWeight={600}
            fill={textOn(row.color)}>
        {name}
      </text>
    );
  };
  const ellide = (name: string, max: number) => {
    // keep the head and tail of the file name, ellipsis in the middle
    const keep = max - 1;
    const head = Math.ceil(keep * 0.6);
    return name.slice(0, head) + '…' + name.slice(name.length - (keep - head));
  };

  const descKey = isPerf ? 'bc.descPerf'
    : isTools ? 'bc.descTools'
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
            {rows.filter((r) => r.kind === 'local').length} × {metricLabel}
          </span>
        ) : null
      }
      expanded={expanded}
      onToggle={() => setExpanded((v) => !v)}
    >
      <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px]">
        <span className="text-muted-foreground">{t('bc.test')}</span>
        <select
          value={metric}
          onChange={(e) => setMetric(e.target.value)}
          className="rounded border border-border bg-background px-1.5 py-0.5 font-mono text-[11px] text-foreground"
        >
          {BRAIN_TASKS.map((k) => <option key={k} value={k}>{k}</option>)}
          <option value={TOOLS_METRIC}>{t('bc.toolsMetric')}</option>
          <option value={PERF_METRIC}>GuideLLM</option>
        </select>
        {metric === 'LiveBench' ? (
          <span className="text-muted-foreground italic">{t('bc.livebenchNote')}</span>
        ) : null}
      </div>
      <div className="mt-1 text-[11px] leading-snug text-muted-foreground">{t(descKey)}</div>

      {rows.length === 0 ? (
        <div className="py-4 text-center text-xs text-muted-foreground">{t('bc.noData')}</div>
      ) : (
        <div className="h-[240px] w-full min-w-0">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={rows} margin={{ top: 18, right: 8, left: -18, bottom: 0 }}
                      onMouseLeave={() => setHoverIdx(null)}>
              <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
              {hoverIdx != null && rows[hoverIdx] ? (
                // Highlighting a bar throws a red guide across the whole plot at
                // its score, so it can be read against every other bar.
                <ReferenceLine y={rows[hoverIdx].value} stroke="#ef4444" strokeWidth={1.5} ifOverflow="extendDomain" />
              ) : null}
              <XAxis dataKey="name" tick={false} interval={0} height={14} tickMargin={0} />
              <YAxis domain={isPerf ? [0, 'auto'] : [0, 100]} tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }} />
              <Tooltip
                cursor={{ fill: 'var(--muted)', opacity: 0.3 }}
                contentStyle={{ background: 'var(--popover)', border: '1px solid var(--border)', borderRadius: 8, fontSize: 11 }}
                labelStyle={{ color: 'var(--muted-foreground)' }}
                itemStyle={{ color: 'var(--foreground)' }}
                formatter={((v: any, _n: any, item: any) => {
                  const r = item?.payload;
                  const val = isPerf
                    ? `${fmt(Number(r?.value))} tok/s${r?.ttft != null ? ` · TTFT ${Number(r.ttft).toFixed(0)} ms` : ''}`
                    : `${fmt(Number(r?.value))} / 100`;
                  const who = r?.kind === 'cloud' ? `${r?.name} — ${t('bc.cloudRef')}` : r?.name;
                  return [val, who];
                }) as any}
                labelFormatter={() => metricLabel}
              />
              <Bar dataKey="value" radius={[2, 2, 0, 0]} maxBarSize={14} isAnimationActive={false}
                   onMouseOver={((_: any, i: number) => setHoverIdx(i)) as any}>
                <LabelList dataKey="value" position="top"
                           formatter={((v: any) => fmt(Number(v))) as any}
                           style={{ fontSize: 9, fill: 'var(--foreground)' }} />
                <LabelList content={barNameLabel as any} />
                {rows.map((r) => (
                  <Cell key={r.id} fill={r.color}
                        fillOpacity={cmpId ? (r.id === cmpId || r.active ? 1 : 0.5) : (r.active ? 1 : 0.85)} />
                ))}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}

      {/* Comparison picker + the selected model's own stats, right under the
          chart where the current runs are listed. */}
      <div className="mt-1 flex items-center gap-2 text-[11px]">
        {/* The loaded/selected model leads the row; the comparison picker sits
            directly across from it, defaulting to that same model — picking it
            again means 'no comparison'. */}
        {activeRow ? (
          <div className="min-w-0 flex-1 truncate font-semibold" style={{ color: activeRow.color }}
               title={activeRow.id.slice(4)}>
            {activeRow.name}
          </div>
        ) : <span className="flex-1" />}
        <select
          value={cmpId || selfOptId}
          onChange={(e) => setCmpId(e.target.value === selfOptId ? '' : e.target.value)}
          title={ref?.as_of ? t('bc.refNote', { asOf: ref.as_of }) : undefined}
          className="max-w-[280px] shrink-0 rounded border border-border bg-background px-1.5 py-0.5 font-mono text-[11px] text-foreground"
        >
          {selfOptId ? (
            <option value={selfOptId}>{activeRow!.name}</option>
          ) : (
            <option value="">{t('bc.cmpOff')}</option>
          )}
          <optgroup label={t('bc.localGroup')}>
            {localOpts.filter((o) => o.id !== selfOptId).map((o) => (
              <option key={o.id} value={o.id} disabled={o.score == null}>
                {o.label}{o.score != null ? ` (${fmt(o.score)}${isPerf ? ' tok/s' : ''})` : ''}
              </option>
            ))}
          </optgroup>
          {isIntel && cloudVendors.map(([vendor, tiers]) => (
            <optgroup key={vendor} label={vendor}>
              {tiers.map((tier) => (
                <option key={`ref:${tier.id}`} value={`ref:${tier.id}`} title={tier.source}>
                  {tier.label} ({fmt(tier.scores[metric])})
                </option>
              ))}
            </optgroup>
          ))}
        </select>
        <span className="text-muted-foreground" title={isIntel ? (ref?.note ?? undefined) : undefined}>{t('bc.cmp')}</span>
      </div>
      {cmpRow ? (
        <div className="mt-1">
          {cmpRow.kind === 'cloud' ? (
            <div className={`${SCORE_GRID} mt-0.5 px-1 text-[10px]`}>
              <span className="text-muted-foreground truncate">{metricLabel}</span>
              <span className="font-mono">{fmt(cmpRow.value)}</span>
              <span className="font-mono text-muted-foreground">{isPerf ? 'tok/s' : '/ 100'} · {t('bc.cloudRef')}</span>
            </div>
          ) : null}
          {isPerf && cmpModel?.perf ? (
            <div className={`${SCORE_GRID} mt-0.5 px-1 text-[10px] font-mono`}>
              <span className="text-muted-foreground font-sans">GuideLLM</span>
              <span>{fmt(cmpModel.perf.output_tps ?? 0)}</span>
              <span className="text-muted-foreground">tok/s{cmpModel.perf.ttft_ms != null ? ` · TTFT ${Number(cmpModel.perf.ttft_ms).toFixed(0)} ms` : ''} · {cmpModel.perf.ts}</span>
            </div>
          ) : null}
          {cmpModel ? groupsFor(cmpModel).map((g) => (
            <div key={g.kind} className="mt-0.5">
              <div className="flex items-baseline gap-2 px-1 text-[10px]">
                <span className="text-muted-foreground">{g.label}</span>
                <span className="font-mono text-[9px] text-muted-foreground/70">{g.ts}</span>
              </div>
              <div className="flex flex-col">
                {g.scores.map((s) => scoreChip(s, `cmp-${g.kind}`))}
              </div>
            </div>
          )) : null}
          {cmpRow.kind === 'cloud' && cmpRow.source ? (
            <div className="mt-0.5 text-[10px] text-muted-foreground">{cmpRow.source}</div>
          ) : null}
        </div>
      ) : null}

      {modelGroups.length ? (
        <div className="mt-2 space-y-1.5">
          {modelGroups.map((g) => (
            <div key={g.key}>
              {g.key !== activeServiceKey ? (
                <div className="font-semibold text-[11px]" style={{ color: companyColor(g.name) }} title={g.key}>
                  {g.name}
                </div>
              ) : null}
              {g.groups.map((gr) => (
                <div key={gr.kind} className="mt-0.5">
                  <div className="flex items-baseline gap-2 px-1 text-[10px]">
                    <span className="text-muted-foreground">{gr.label}</span>
                    <span className="font-mono text-[9px] text-muted-foreground/70">{gr.ts}</span>
                  </div>
                  <div className="flex flex-col">
                    {gr.scores.map((s) => scoreChip(s, `${g.key}-${gr.kind}`))}
                  </div>
                </div>
              ))}
            </div>
          ))}
        </div>
      ) : null}
    </CollapsibleCard>
  );
}
