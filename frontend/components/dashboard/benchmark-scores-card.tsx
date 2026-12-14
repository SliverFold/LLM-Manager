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
import { CustomSelect, type SelectItem } from '@/components/ui/custom-select';
import { pollMs } from '@/hooks/use-dashboard-data';
import { BenchmarkCenterSummary } from './benchmark-center-summary';

interface IntelScore { label: string; value: number }
// Hardware + launch-options snapshot baked into a run when it starts (the
// whole equation): GPU cards with VRAM and power cap, CPU, non-default
// Flags/Options, tokenizer. A 210W-capped 9070 and an uncapped one are not
// the same benchmark, so every run carries its own context.
interface RunCtx {
  loader?: string;
  gpus?: { name: string; vram_gib?: number; watts?: number }[];
  n_gpu?: number; gpu_auto?: boolean;
  cpu?: string;
  opts?: Record<string, unknown>;
  tokenizer?: string;
}
// 'RX 9070 + RX 9070 XT @440W' — the one-line hardware stamp.
function ctxGpuLine(c?: RunCtx | null): string {
  const g = c?.gpus ?? [];
  if (!g.length) return '';
  const short = (n: string) => n
    .replace(/^AMD\s+/i, '').replace(/^NVIDIA\s+/i, '')
    .replace(/\s*Graphics$/i, '').replace(/\s*GeForce(R?)\s*/i, '');
  const w = g.every((x) => x.watts) ? ` @${g.reduce((s, x) => s + (x.watts || 0), 0)}W` : '';
  const more = g.length > 1 && c?.gpu_auto ? 'all ' : '';
  return `${more}${g.map((x) => short(x.name)).join(' + ')}${w}`;
}
// Full multi-line context for tooltips.
function ctxTip(c?: RunCtx | null): string | undefined {
  if (!c) return undefined;
  const lines: string[] = [];
  const gpu = ctxGpuLine(c);
  if (gpu) {
    const detail = (c.gpus ?? []).map((g) =>
      `${g.name}${g.vram_gib ? ` · ${g.vram_gib} GiB` : ''}${g.watts ? ` · cap ${g.watts} W` : ''}`).join('\n  ');
    lines.push(`GPU: ${gpu}\n  ${detail}`);
  }
  if (c.cpu) lines.push(`CPU: ${c.cpu}`);
  if (c.opts && Object.keys(c.opts).length) {
    lines.push(`Options: ${Object.entries(c.opts).map(([k, v]) => `${k}=${v}`).join(' ')}`);
  }
  if (c.tokenizer) lines.push(`Tokenizer: ${c.tokenizer}`);
  if (c.loader && c.loader !== 'vllm') lines.push(`Loader: ${c.loader}`);
  return lines.length ? lines.join('\n') : undefined;
}
interface IntelRun {
  ts: string; scores: IntelScore[];
  // Settings the run used ('fa-on + mmq-kernels'; '' = default; older
  // reports carry no stamp). runs[] = that suite's history, newest first —
  // it powers the same-model run-vs-run comparison.
  preset?: string | null;
  ctx?: RunCtx | null;
  runs?: IntelRun[];
}
interface PerfRun {
  ts: string; output_tps: number | null; ttft_ms: number | null;
  model?: string; preset?: string | null; ctx?: RunCtx | null; runs?: PerfRun[];
}
// Benchmark Center quality score from the newest finished Center run:
// the same numbers the Center shows, as a flat dict.
interface CenterScore {
  overall?: number; strict_overall?: number;
  tool_call_validity?: number; unit_test_pass_rate?: number;
  categories?: Record<string, number>;
  strict_categories?: Record<string, number>;
}
interface CenterRun { ts: string; run_id: string; run_name?: string; scores: CenterScore }
interface IntelModel { key: string; model?: string; brains?: IntelRun; tools?: IntelRun; livebench?: IntelRun; center?: CenterRun; perf?: PerfRun }
interface RefModel {
  id: string; vendor: string; label: string;
  scores: Record<string, number>;
  // LiveBench v1 per-category subscores (official release table).
  sub?: Record<string, number>;
  source?: string;
}
interface ScoresData {
  success?: boolean;
  models?: IntelModel[];
  reference?: { as_of?: string; note?: string; tasks?: string[]; models?: RefModel[] } | null;
}

// Metric ids selectable in the card. Classic suite labels pass through
// as-is; Benchmark Center options carry a 'C:' prefix (C:overall, C:tool,
// C:cat:coding, ...) and LiveBench category subscores an 'LB:' prefix
// (LB:Math, ...) — the prefixes drive the source dropdown. 'LiveBench'
// stays the LiveBench-overall id so saved selections keep working.
const CLASSIC_TASKS = ['IFEval', 'GSM8K', 'MMLU-Pro'];
const TOOLS_METRIC = 'TOOLS';
const PERF_METRIC = 'GUIDELLM';
const CENTER_PREFIX = 'C:';
const LB_PREFIX = 'LB:';
const CENTER_OPTIONS: [string, string][] = [
  ['C:overall', 'bc.cOverall'], ['C:strict', 'bc.cStrict'],
  ['C:tool', 'bc.cTool'], ['C:tests', 'bc.cTests'],
];
const CENTER_FIXED: Record<string, 'overall' | 'strict_overall' | 'tool_call_validity' | 'unit_test_pass_rate'> =
  { overall: 'overall', strict: 'strict_overall', tool: 'tool_call_validity', tests: 'unit_test_pass_rate' };
function centerVal(cs: CenterScore | null | undefined, metric: string): number | null {
  if (!cs) return null;
  const sfx = metric.slice(CENTER_PREFIX.length);
  if (sfx.startsWith('cat:')) return cs.categories?.[sfx.slice(4)] ?? null;
  const k = CENTER_FIXED[sfx];
  return k ? cs[k] ?? null : null;
}
const cap1 = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
// Official LiveBench category subscores (ref 'sub') mapped onto the row
// labels local livebench runs use ('Math', 'Data_Analysis', ...).
const LB_SUBS: [string, string][] = [
  ['Reasoning', 'Reasoning'], ['Mathematics', 'Math'], ['Coding', 'Coding'],
  ['Agentic Coding', 'Agentic Coding'], ['Data Analysis', 'Data_Analysis'],
  ['Language', 'Language'], ['IF', 'Instruction_following'],
];
// One-line explanation for a LiveBench category (reuses the table tips).
const LB_TIP: Record<string, string> = {
  Reasoning: 'bc.tipLbReasoning', Math: 'bc.tipLbMath',
  Data_Analysis: 'bc.tipLbData', Data_analysis: 'bc.tipLbData',
  Instruction_following: 'bc.tipLbIf', Coding: 'bc.tipLbIf',
  'Agentic Coding': 'bc.tipLbIf', Language: 'bc.tipLbLang',
};
function lbLabel(metric: string): string {
  return metric === 'LiveBench' ? 'LiveBench' : metric.slice(LB_PREFIX.length);
}
// A cloud reference's score for a metric: overall scores pass through,
// LB:<category> resolves through the published subscore table.
function refScore(c: RefModel, metric: string): number | undefined {
  if (metric === 'LiveBench') return c.scores[metric];
  if (metric.startsWith(LB_PREFIX)) {
    const key = LB_SUBS.find(([, row]) => row === metric.slice(LB_PREFIX.length))?.[0];
    return key != null ? c.sub?.[key] : undefined;
  }
  return c.scores[metric];
}

function shortLabel(key: string): string {
  // Fallback label when a report carries no model name: service keys look
  // like 'strata_qwen3_8_flash_next_iq3_s'.
  const s = key.replace(/_/g, ' ');
  return s.length > 22 ? s.slice(0, 21).trimEnd() + '…' : s;
}

// Brand palette: every bar and label takes the color of the model's parent
// company, so the chart reads as families of models at a glance.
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
export { companyColor, ctxGpuLine, ctxTip };
export type { RunCtx };

// Per-model benchmark scores: every Brains / Tools / LiveBench / GuideLLM run
// for every service plus every published cloud reference with a score for the
// selected test, charted side by side. Under the chart TWO pickers (one per
// column) select the left and right model — they may be the SAME model, which
// compares its newest run against the previous one (different perf presets,
// CUDA/ROCm versions, ...). Bench rows are shared: the same benchmark sits on
// the same row in both columns so scores read straight across.
export function BenchmarkScoresCard({ activeServiceKey, pollSeconds }: { activeServiceKey?: string; pollSeconds?: number }) {
  const { t } = useLang();
  const [data, setData] = useState<ScoresData | null>(null);
  const [metric, setMetric] = useState<string>(() => {
    try { return localStorage.getItem('dashboard.benchMetric') || 'IFEval'; } catch { return 'IFEval'; }
  });
  // Hover shows the comparison line; a CLICK pins it (survives mouse-out).
  // Id-based so pin/hover survive the X-axis slider panning the window.
  const [hoverId, setHoverId] = useState<string | null>(null);
  const [pinId, setPinId] = useState<string | null>(null);
  const [xStart, setXStart] = useState(0);
  // Left side ('' = the currently loaded model) and right side ('' = none).
  const [cmpAId, setCmpAId] = useState<string>(() => {
    try { return localStorage.getItem('dashboard.benchCmpA') ?? ''; } catch { return ''; }
  });
  const [cmpId, setCmpId] = useState<string>(() => {
    try { return localStorage.getItem('dashboard.benchCmp') ?? ''; } catch { return ''; }
  });
  // Which entry of the model's run history each column shows (run-vs-run
  // mode): 0 = newest, 1 = previous, ... — how older dated runs get picked.
  const [aRunIdx, setARunIdx] = useState(0);
  const [bRunIdx, setBRunIdx] = useState(1);
  const [expanded, setExpanded] = useState<boolean>(() => {
    try { return (localStorage.getItem('dashboard.benchScoresOpen') ?? '1') === '1'; } catch { return true; }
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.benchMetric', metric); } catch {}
  }, [metric]);
  useEffect(() => {
    try {
      if (cmpAId) localStorage.setItem('dashboard.benchCmpA', cmpAId);
      else localStorage.removeItem('dashboard.benchCmpA');
    } catch {}
  }, [cmpAId]);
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
    const iv = setInterval(poll, pollMs(pollSeconds, 15));
    return () => { cancelled = true; clearInterval(iv); };
  }, [pollSeconds]);

  useEffect(() => { setHoverId(null); setPinId(null); setXStart(0); }, [metric]);

  const models = data?.models ?? [];
  const ref = data?.reference ?? null;
  const isTools = metric === TOOLS_METRIC;
  const isPerf = metric === PERF_METRIC;
  const isCenter = metric.startsWith(CENTER_PREFIX);
  const isLB = metric === 'LiveBench' || metric.startsWith(LB_PREFIX);
  const isIntel = !isTools && !isPerf;

  // Source dropdown: Benchmark Center / classic suites / LiveBench. The
  // second dropdown lists the concrete options of the selected source;
  // switching sources returns to the option last used there.
  type Source = 'center' | 'classic' | 'livebench';
  const source: Source = isCenter ? 'center' : isLB ? 'livebench' : 'classic';
  // Last option picked inside each source — kept in localStorage so source
  // switching lands on your choice across reloads, not just in-session.
  const lastBySource = useRef<Record<string, string>>({});
  if (typeof window !== 'undefined') {
    try { lastBySource.current = JSON.parse(localStorage.getItem('dashboard.benchLastSrc') || '{}'); } catch { /* fresh */ }
    lastBySource.current[source] = metric;
    try { localStorage.setItem('dashboard.benchLastSrc', JSON.stringify(lastBySource.current)); } catch { /* private mode */ }
  }
  const pickSource = (s: Source) => setMetric(
    lastBySource.current[s] ?? (s === 'center' ? 'C:overall' : s === 'livebench' ? 'LiveBench' : 'IFEval'));

  const localName = (m: IntelModel) => m.model || shortLabel(m.key);
  const centerMetricLabel = (CENTER_OPTIONS.find(([v, k]) => v === metric))
    ? t((CENTER_OPTIONS.find(([v]) => v === metric) as [string, string])[1])
    : cap1(metric.slice(metric.lastIndexOf(':') + 1));
  const metricLabel = isPerf ? 'GuideLLM' : isTools ? t('bc.toolsMetric')
    : isCenter ? centerMetricLabel : lbLabel(metric);

  // One row per model that has a score for the selected metric. GuideLLM is
  // local-only (published cloud leaderboards don't carry speed numbers).
  const rows = useMemo(() => {
    const out: { id: string; name: string; value: number; kind: 'local' | 'cloud';
                 ts?: string; preset?: string | null; ctx?: RunCtx | null;
                 source?: string; ttft?: number | null;
                 active?: boolean; color: string }[] = [];
    for (const m of models) {
      if (isPerf) {
        if (!m.perf || typeof m.perf.output_tps !== 'number') continue;
        const name = localName(m);
        out.push({ id: `loc:${m.key}`, name, value: m.perf.output_tps, kind: 'local',
                   ts: m.perf.ts, preset: m.perf.preset, ctx: m.perf.ctx, ttft: m.perf.ttft_ms,
                   active: m.key === activeServiceKey, color: companyColor(name) });
        continue;
      }
      if (isCenter) {
        const v = centerVal(m.center?.scores, metric);
        if (typeof v !== 'number') continue;
        const cname = localName(m);
        out.push({ id: `loc:${m.key}`, name: cname, value: v, kind: 'local', ts: m.center?.ts,
                   active: m.key === activeServiceKey, color: companyColor(cname) });
        continue;
      }
      const run = isTools ? m.tools : isLB ? m.livebench : m.brains;
      if (!run) continue;
      const hit = run.scores.find((s) => s.label === (isTools ? 'Overall' : lbLabel(metric)));
      if (!hit || typeof hit.value !== 'number') continue;
      const name = localName(m);
      out.push({ id: `loc:${m.key}`, name, value: hit.value, kind: 'local', ts: run.ts,
                 preset: run.preset, ctx: run.ctx,
                 active: m.key === activeServiceKey, color: companyColor(name) });
    }
    if (isIntel && ref?.models) {
      // Every published reference with a score for this metric rides in the
      // chart; the comparison pickers only highlight the chosen ones.
      for (const c of ref.models) {
        const v = refScore(c, metric);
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

  // X-axis window: with a full leaderboard (~43 bars) only CHART_WINDOW bars
  // are drawn at a time; the slider below the chart pans across the rest.
  const CHART_WINDOW = 14;
  const maxStart = Math.max(0, rows.length - CHART_WINDOW);
  const winStart = Math.min(Math.max(xStart, 0), maxStart);
  const visible = maxStart > 0 ? rows.slice(winStart, winStart + CHART_WINDOW) : rows;
  // The comparison base: hovered bar if any, else the pinned (clicked) one.
  const baseId = hoverId ?? pinId;
  const baseRow = baseId != null ? rows.find((r) => r.id === baseId) ?? null : null;

  // Two comparison columns + a shared bench-name column: every row is ONE
  // benchmark, and the same bench sits on the SAME row in both columns, so
  // the numbers line up straight across.
  const CMP_GRID = 'grid w-full grid-cols-[minmax(90px,140px)_minmax(0,1fr)_minmax(0,1fr)] items-baseline gap-x-2';

  // Score breakdown of a model: runs grouped by suite type; runIdx 1 = that
  // suite's previous run (run-vs-run mode).
  type RunKind = 'brains' | 'livebench' | 'tools' | 'center';
  const KIND_ORDER: RunKind[] = ['brains', 'livebench', 'tools', 'center'];
  const HOME_GROUP: Record<string, RunKind> = {
    // Which comparison section a selected test's overall score belongs to.
    // A cloud reference must never sprinkle its overall into every group.
    IFEval: 'brains', GSM8K: 'brains', 'MMLU-Pro': 'brains',
    LiveBench: 'livebench', TOOLS: 'tools',
  };
  const homeOf = (m: string): RunKind =>
    m.startsWith(CENTER_PREFIX) ? 'center'
      : (m === 'LiveBench' || m.startsWith(LB_PREFIX)) ? 'livebench'
      : HOME_GROUP[m] ?? 'brains';
  const KIND_LABEL: Record<RunKind, string> = {
    brains: 'bc.kindBrains', livebench: 'bc.kindLiveBench', tools: 'bc.kindTools',
    center: 'bc.srcCenter',
  };
  const runOf = (m: IntelModel, k: Exclude<RunKind, 'center'>, idx: number): IntelRun | null => {
    const r = m[k];
    if (!r) return null;
    if (idx <= 0) return r;
    return r.runs && r.runs[idx] ? r.runs[idx] : null;
  };
  const perfOf = (m: IntelModel, idx: number): PerfRun | null => {
    const p = m.perf;
    if (!p) return null;
    if (idx <= 0) return p;
    return p.runs && p.runs[idx] ? p.runs[idx] : null;
  };
  // 'run stamp · preset · GPUs' — '' preset renders as an explicit "Default
  // settings" so run-vs-run shows WHICH config each column used.
  const metaOf = (r: { ts?: string; preset?: string | null; ctx?: RunCtx | null }) => {
    const ctxS = ctxGpuLine(r.ctx);
    return `${r.ts ?? ''}${r.preset ? ` · ${r.preset}` : r.preset === '' ? ` · ${t('bc.defaultCfg')}` : ''}${ctxS ? ` · ${ctxS}` : ''}`;
  };

  // The two sides of the comparison table.
  type Side = { kind: 'local'; model: IntelModel; id: string } | { kind: 'cloud'; refm: RefModel; id: string };
  // A-side default: the currently loaded service. Center is the exception —
  // the loaded service may have no Center run (another instance of the same
  // model does), and an empty Center table until the user finds the right
  // entry reads as broken. Fall back to the newest Center run instead.
  const selfOptId = (() => {
    const own = activeServiceKey ? `loc:${activeServiceKey}` : '';
    if (source !== 'center') return own;
    const ownModel = activeServiceKey ? models.find((m) => m.key === activeServiceKey) : undefined;
    if (ownModel?.center) return own;
    const alt = models.filter((m) => m.center)
      .sort((a, b) => ((b.center?.ts ?? '') > (a.center?.ts ?? '') ? 1 : -1))[0];
    return alt ? `loc:${alt.key}` : own;
  })();
  const sideFor = (id: string): Side | null => {
    if (!id) return null;
    if (id.startsWith('loc:')) {
      const m = models.find((x) => x.key === id.slice(4));
      return m ? { kind: 'local', model: m, id } : null;
    }
    const c = (ref?.models ?? []).find((x) => `ref:${x.id}` === id);
    return c ? { kind: 'cloud', refm: c, id } : null;
  };
  const A: Side | null = sideFor(cmpAId) ?? sideFor(selfOptId);
  const B: Side | null = sideFor(cmpId);
  // Same model in both pickers = compare that model against its OWN previous
  // run (different perf presets, CUDA/ROCm versions, quant builds, ...).
  const runVsRun = !!(A && B && A.kind === 'local' && B.kind === 'local' && A.model.key === B.model.key);
  // Run history of the suite matching the current test, newest first — the
  // option list for the run pickers below the model pickers. Each side gets
  // its OWN history so any dated run of either side can be picked, no matter
  // which model that column holds (same model on different hardware, or two
  // different models entirely).
  const histKey: 'brains' | 'livebench' | 'tools' | 'perf' | 'center' =
    isPerf ? 'perf' : isTools ? 'tools' : isCenter ? 'center' : isLB ? 'livebench' : 'brains';
  const histOf = (m: IntelModel): { ts?: string; preset?: string | null; ctx?: RunCtx | null }[] => {
    // Center runs keep their own history inside the Benchmark Center.
    const r: any = histKey === 'perf' ? m.perf : histKey === 'center' ? null : m[histKey];
    if (!r) return [];
    return r.runs && r.runs.length ? r.runs : [r];
  };
  const aHist = A && A.kind === 'local' ? histOf(A.model) : [];
  const bHist = B && B.kind === 'local' ? histOf(B.model) : [];
  // Column run indexes: which entry of each side's history that column shows.
  const aIdx = aHist.length ? Math.min(aRunIdx, aHist.length - 1) : 0;
  const bIdx = bHist.length ? Math.min(bRunIdx, bHist.length - 1) : 0;
  const hasPrevRun = !runVsRun || aHist.length > 1 || bHist.length > 1;
  // Switching model or test resets to newest-vs-previous.
  useEffect(() => {
    setARunIdx(0);
    setBRunIdx(Math.min(1, Math.max(0, bHist.length - 1)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [A?.id, B?.id, metric]);
  const sideColor = (s: Side | null) =>
    !s ? 'var(--muted-foreground)'
      : s.kind === 'local' ? companyColor(localName(s.model))
      : companyColor(`${s.refm.label} ${s.refm.vendor}`);

  // Build the merged score table: kind groups, shared bench rows.
  type TRow = { label: string; a: number | null; b: number | null };
  type TGrp = { key: string; label: string; aMeta?: string; bMeta?: string;
                aTip?: string; bTip?: string; rows: TRow[] };
  const groups = useMemo(() => {
    const out: TGrp[] = [];
    if (!A) return out;
    const aCloud = A.kind === 'cloud' ? A.refm.scores[metric] : undefined;
    const bCloud = B?.kind === 'cloud' ? B.refm.scores[metric] : undefined;
    if (isPerf) {
      const pa = A.kind === 'local' ? perfOf(A.model, aIdx) : null;
      const pb = B && B.kind === 'local' ? perfOf(B.model, bIdx) : null;
      if (pa || pb) {
        out.push({
          key: 'perf', label: 'GuideLLM',
          aMeta: pa ? metaOf(pa) : undefined, bMeta: pb ? metaOf(pb) : undefined,
          aTip: pa ? ctxTip(pa.ctx) : undefined, bTip: pb ? ctxTip(pb.ctx) : undefined,
          rows: [
            { label: t('bc.perfOut'), a: pa?.output_tps ?? null, b: pb?.output_tps ?? null },
            { label: t('bc.perfTtft'), a: pa?.ttft_ms ?? null, b: pb?.ttft_ms ?? null },
          ],
        });
      }
      return out;
    }
    for (const k of KIND_ORDER) {
      if (k === 'center') {
        // The Center side of the table: fixed metrics plus every category
        // either side's newest run scored. Cloud references have no Center.
        const ca = A.kind === 'local' ? A.model.center ?? null : null;
        const cb = B && B.kind === 'local' ? B.model.center ?? null : null;
        if (!ca && !cb) continue;
        const defs: [string, string][] = CENTER_OPTIONS.map(([m, key]) => [m, t(key)]);
        const cats = new Set<string>();
        for (const c of [ca, cb]) for (const x of Object.keys(c?.scores.categories ?? {})) cats.add(x);
        for (const c of [...cats].sort()) defs.push([CENTER_PREFIX + 'cat:' + c, cap1(c)]);
        out.push({
          key: 'center', label: t('bc.srcCenter'),
          aMeta: ca ? `run ${ca.ts}` : undefined, bMeta: cb ? `run ${cb.ts}` : undefined,
          rows: defs.map(([m, label]) => ({
            label, a: centerVal(ca?.scores, m), b: centerVal(cb?.scores, m),
          })),
        });
        continue;
      }
      const ra = A.kind === 'local' ? runOf(A.model, k, aIdx) : null;
      const rb = B && B.kind === 'local' ? runOf(B.model, k, bIdx) : null;
      if (!ra && !rb && aCloud == null && bCloud == null) continue;
      const labels: string[] = [];
      for (const s of ra?.scores ?? []) labels.push(s.label);
      for (const s of rb?.scores ?? []) if (!labels.includes(s.label)) labels.push(s.label);
      // A cloud reference only ever has the selected test — it fills that
      // row's cell instead of getting its own block, and the test belongs to
      // exactly ONE section (its overall already shows there; repeating it at
      // the bottom of the other sections is noise).
      const metricRow = lbLabel(metric);
      if ((aCloud != null || bCloud != null) && homeOf(metric) === k &&
          !labels.includes(metricRow)) labels.push(metricRow);
      // LiveBench additionally carries published per-category subscores for
      // the cloud references (official v1 release table) — surface them as
      // rows so a cloud side is more than one overall number.
      if (k === 'livebench' && isLB &&
          (A.kind === 'cloud' ? A.refm.sub
           : B?.kind === 'cloud' ? B.refm.sub : undefined)) {
        for (const [, row] of LB_SUBS) if (!labels.includes(row)) labels.push(row);
      }
      if (!labels.length) continue;
      const cloudVal = (s: RefModel, lb: string): number | null => {
        if (lb === lbLabel(metric)) return refScore(s, metric) ?? null;
        if (isLB) {
          const key = LB_SUBS.find(([, row]) => row === lb)?.[0];
          return (key != null ? s.sub?.[key] : undefined) ?? null;
        }
        return null;
      };
      out.push({
        key: k, label: t(KIND_LABEL[k]),
        aMeta: ra ? metaOf(ra) : aCloud != null ? t('bc.cloudRef') : undefined,
        bMeta: rb ? metaOf(rb) : bCloud != null ? t('bc.cloudRef') : undefined,
        aTip: ra ? ctxTip(ra.ctx) : undefined, bTip: rb ? ctxTip(rb.ctx) : undefined,
        rows: labels.map((lb) => ({
          label: lb,
          a: ra?.scores.find((s) => s.label === lb)?.value
             ?? (A.kind === 'cloud' ? cloudVal(A.refm, lb) : null),
          b: rb?.scores.find((s) => s.label === lb)?.value
             ?? (B && B.kind === 'cloud' ? cloudVal(B.refm, lb) : null),
        })),
      });
    }
    if (!out.length && (aCloud != null || bCloud != null)) {
      out.push({ key: 'cloud', label: t('bc.cloudRef'),
                 aMeta: aCloud != null ? t('bc.cloudRef') : undefined,
                 bMeta: bCloud != null ? t('bc.cloudRef') : undefined,
                 rows: [{ label: metric, a: aCloud ?? null, b: bCloud ?? null }] });
    }
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [A?.id, B?.id, metric, isPerf, ref, aRunIdx, bRunIdx]);

  const tipFor = (label: string) =>
    ({
      'Choice': 'bc.tipChoice', 'None': 'bc.tipNone',
      'Parallel': 'bc.tipParallel', 'Simple': 'bc.tipSimple',
      'IFEval': 'bc.tipIfeval', 'GSM8K': 'bc.tipGsm8k',
      'MMLU-Pro': 'bc.tipMmupro', 'LiveBench': 'bc.tipLivebench',
      'Reasoning': 'bc.tipLbReasoning', 'Math': 'bc.tipLbMath',
      'Data_Analysis': 'bc.tipLbData', 'Data_analysis': 'bc.tipLbData',
      'Instruction_following': 'bc.tipLbIf',
      'Coding': 'bc.tipLbIf', 'Agentic Coding': 'bc.tipLbIf',
      'Language': 'bc.tipLbLang',
    }[label] ?? 'bc.tipSimple');

  // Comparison pickers: every local model (per current metric) + every cloud
  // reference (intelligence metrics only — cloud leaderboards have no speed).
  const localOpts = useMemo(() => {
    const out: { id: string; label: string; score: number | null }[] = [];
    for (const m of models) {
      let v: number | null = null;
      if (isPerf) v = typeof m.perf?.output_tps === 'number' ? m.perf.output_tps : null;
      else if (isCenter) v = centerVal(m.center?.scores, metric);
      else {
        const run = isTools ? m.tools : isLB ? m.livebench : m.brains;
        const hit = run?.scores.find((s) => s.label === (isTools ? 'Overall' : lbLabel(metric)));
        v = hit && typeof hit.value === 'number' ? hit.value : null;
      }
      out.push({ id: `loc:${m.key}`, label: localName(m), score: v });
    }
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [models, metric, isTools, isPerf]);

  const cloudVendors = useMemo(() => {
    const list = (ref?.models ?? []).filter((c) => typeof refScore(c, metric) === 'number');
    const byVendor = new Map<string, RefModel[]>();
    for (const c of list) {
      const arr = byVendor.get(c.vendor) ?? [];
      arr.push(c);
      byVendor.set(c.vendor, arr);
    }
    return [...byVendor.entries()];
  }, [ref, metric]);

  // Options for the second dropdown, per source. Center categories and
  // LiveBench labels are discovered from the runs/references themselves, so
  // the dropdown only offers what was actually scored.
  const centerCats = useMemo(() => {
    const s = new Set<string>();
    for (const m of models) for (const k of Object.keys(m.center?.scores.categories ?? {})) s.add(k);
    return [...s].sort();
  }, [models]);
  const lbCats = useMemo(() => {
    const s = new Set<string>();
    for (const m of models) for (const sc of m.livebench?.scores ?? []) if (sc.label !== 'LiveBench') s.add(sc.label);
    if (!s.size) for (const [, row] of LB_SUBS) s.add(row);
    return [...s].sort();
  }, [models]);
  const optionItems = useMemo(() => {
    if (source === 'center') return [
      ...CENTER_OPTIONS.map(([v, k]) => ({ value: v, label: t(k) })),
      ...centerCats.map((c) => ({ value: `${CENTER_PREFIX}cat:${c}`, label: cap1(c) })),
    ];
    if (source === 'livebench') return [
      { value: 'LiveBench', label: 'LiveBench' },
      ...lbCats.map((c) => ({ value: `${LB_PREFIX}${c}`, label: c })),
    ];
    return [
      ...CLASSIC_TASKS.map((k) => ({ value: k, label: k })),
      { value: TOOLS_METRIC, label: t('bc.toolsMetric') },
      { value: PERF_METRIC, label: 'GuideLLM' },
    ];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [source, centerCats, lbCats, t]);

  // The old optgroup captions became disabled header rows — as close as a div
  // listbox gets.
  const sharedItems: SelectItem[] = [
    { value: '__group:local', label: t('bc.localGroup'), disabled: true },
    ...localOpts.map((o) => ({
      value: o.id,
      disabled: o.score == null,
      label: <>{o.label}{o.score != null ? ` (${fmt(o.score)}${isPerf ? ' tok/s' : ''})` : ''}</>,
    })),
    ...(isIntel
      ? cloudVendors.flatMap(([vendor, tiers]) => [
          { value: `__group:${vendor}`, label: vendor, disabled: true },
          ...tiers.map((tier) => ({
            value: `ref:${tier.id}`,
            title: tier.source,
            label: <>{tier.label} ({fmt(refScore(tier, metric) ?? 0)})</>,
          })),
        ])
      : []),
  ];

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
    const row = visible[Number(p.index)];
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
  // Above each bar: normally its score. While a bar is hovered, every OTHER
  // bar shows its % difference from the hovered one (+green / -red).
  const topLabel = (p: any) => {
    const i = Number(p.index);
    const row = visible[i];
    if (!row || p.y == null || p.width == null) return null;
    const row2 = visible[i];
    const hovered = baseId != null && row2?.id === baseId;
    const base = baseRow?.value ?? null;
    let txt = fmt(row.value);
    let fill = 'var(--foreground)';
    if (base != null && base !== 0 && !hovered) {
      const pct = ((row.value - base) / Math.abs(base)) * 100;
      txt = `${pct > 0 ? '+' : ''}${Math.abs(pct) >= 10 ? pct.toFixed(0) : pct.toFixed(1)}%`;
      fill = pct > 0 ? '#22c55e' : pct < 0 ? '#ef4444' : 'var(--muted-foreground)';
    }
    return (
      <text x={p.x + p.width / 2} y={p.y - 4} textAnchor="middle" fontSize={9}
            fontWeight={hovered ? 700 : 400} fill={fill}>
        {txt}
      </text>
    );
  };

  // Hover pop-out for a bar: score + run stamp + the SETTINGS that run used,
  // so preset/CUDA/ROCm differences are visible right on the chart.
  const ChartTip = ({ active, payload }: any) => {
    if (!active || !payload?.length) return null;
    const r = payload[0].payload as (typeof rows)[number];
    const lines: string[] = [];
    lines.push(r.kind === 'cloud'
      ? `${fmt(r.value)} / 100 · ${t('bc.cloudRef')}`
        : isPerf
          ? `${fmt(r.value)} tok/s${r.ttft != null ? ` · TTFT ${Number(r.ttft).toFixed(0)} ms` : ''}`
          : `${fmt(r.value)} / 100`);
    if (r.kind === 'local') {
      if (r.ts) lines.push(`run ${r.ts}`);
      if (r.preset !== undefined && r.preset !== null) lines.push(`⚙ ${r.preset || t('bc.defaultCfg')}`);
      if (r.ctx) {
        const g = ctxGpuLine(r.ctx);
        if (g) lines.push(`🖥 ${g}`);
        if (r.ctx.cpu) lines.push(`🧠 ${r.ctx.cpu}`);
        if (r.ctx.tokenizer) lines.push(`⌨ ${r.ctx.tokenizer}`);
      }
    } else if (r.source) {
      lines.push(r.source);
    }
    return (
      <div style={{ background: 'var(--popover)', border: '1px solid var(--border)', borderRadius: 8,
                    padding: '6px 8px', fontSize: 11 }}>
        <div style={{ color: 'var(--muted-foreground)', marginBottom: 2 }}>{r.name}</div>
        {lines.map((l, i) => (
          <div key={i} style={{ color: i === 0 ? 'var(--foreground)' : 'var(--muted-foreground)' }}>
            {l}
          </div>
        ))}
      </div>
    );
  };

  const descKey = isPerf ? 'bc.descPerf'
    : isTools ? 'bc.descTools'
    : metric === 'C:overall' ? 'bc.descCenter'
    : metric === 'C:strict' ? 'bc.descCenterStrict'
    : metric === 'C:tool' ? 'bc.descCenterTool'
    : metric === 'C:tests' ? 'bc.descCenterTests'
    : isCenter ? 'bc.descCenterCat'
    : metric.startsWith(LB_PREFIX) ? (LB_TIP[metric.slice(LB_PREFIX.length)] ?? 'bc.tipSimple')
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
      <BenchmarkCenterSummary activeServiceKey={activeServiceKey} pollSeconds={pollSeconds} />
      <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px]">
        <span className="text-muted-foreground">{t('bc.source')}</span>
        <CustomSelect
          value={source}
          onChange={(v) => pickSource(v as Source)}
          triggerClassName="py-0.5 border border-border bg-background px-1.5 font-mono text-[11px]"
          items={[
            { value: 'center', label: t('bc.srcCenter') },
            { value: 'classic', label: t('bc.srcClassic') },
            { value: 'livebench', label: t('bc.srcLiveBench') },
          ]}
        />
        <span className="text-muted-foreground">{t('bc.test')}</span>
        <CustomSelect
          value={metric}
          onChange={(v) => setMetric(v)}
          triggerClassName="py-0.5 border border-border bg-background px-1.5 font-mono text-[11px]"
          items={optionItems}
        />
        {isLB ? (
          <span className="text-muted-foreground italic">{t('bc.livebenchNote')}</span>
        ) : null}
      </div>
      <div className="mt-1 text-[11px] leading-snug text-muted-foreground">{t(descKey)}</div>

      {rows.length === 0 ? (
        <div className="py-4 text-center text-xs text-muted-foreground">{t('bc.noData')}</div>
      ) : (
        <div className="h-[240px] w-full min-w-0">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={visible} margin={{ top: 18, right: 8, left: -18, bottom: 0 }}
                      onMouseLeave={() => setHoverId(null)}>
              <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
              {baseRow ? (
                // Hovering throws a thin white guide at that bar's value; every
                // other bar shows its % difference from it. CLICKING pins the
                // line (thicker) so the comparison stays while the mouse moves
                // away or the X slider pans — click the same bar to unpin.
                <ReferenceLine y={baseRow.value} stroke="#ffffff" strokeOpacity={0.85}
                               strokeWidth={baseId === pinId ? 1.4 : 0.75} ifOverflow="extendDomain" />
              ) : null}
              <XAxis dataKey="name" tick={false} interval={0} height={14} tickMargin={0} />
              <YAxis domain={isPerf ? [0, 'auto'] : [0, 100]} tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }} />
              <Tooltip cursor={{ fill: 'var(--muted)', opacity: 0.3 }} content={<ChartTip />} />
              <Bar dataKey="value" radius={[2, 2, 0, 0]} maxBarSize={14} isAnimationActive={false}
                   onMouseOver={((_: any, i: number) => setHoverId(visible[i]?.id ?? null)) as any}
                   onClick={((_: any, i: number) => {
                     const id = visible[i]?.id;
                     if (id) setPinId((p) => (p === id ? null : id));
                   }) as any}>
                <LabelList content={topLabel as any} />
                <LabelList content={barNameLabel as any} />
                {visible.map((r) => {
                  const sel = new Set([A?.id, B?.id].filter(Boolean) as string[]);
                  return (
                    <Cell key={r.id} fill={r.color}
                          fillOpacity={sel.size ? (sel.has(r.id) ? 1 : 0.5)
                                   : (r.active || r.id === pinId ? 1 : 0.85)} />
                  );
                })}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}
      {maxStart > 0 ? (
        // X-axis slider: pan the bar window across the whole leaderboard.
        <div className="mt-1 flex items-center gap-2 text-[10px] text-muted-foreground">
          <input type="range" min={0} max={maxStart} step={1} value={winStart}
                 onChange={(e) => setXStart(Number(e.target.value))}
                 className="w-full accent-primary" />
          <span className="whitespace-nowrap font-mono">{winStart + 1}–{winStart + visible.length} / {rows.length}</span>
        </div>
      ) : null}

      {/* Two pickers laid out over the two score columns: left defaults to the
          loaded model, right defaults to none. Both may hold the SAME model —
          that compares its newest run against its previous run. */}
      {A ? (
        <>
          <div className="mt-1.5 grid w-full grid-cols-[minmax(90px,140px)_minmax(0,1fr)_minmax(0,1fr)] items-center gap-x-2 text-[11px]">
            <span className="text-muted-foreground" title={isIntel ? (ref?.note ?? undefined) : undefined}>{t('bc.cmp')}</span>
            <CustomSelect
              value={cmpAId || selfOptId}
              onChange={(v) => setCmpAId(v === selfOptId ? '' : v)}
              title={ref?.as_of ? t('bc.refNote', { asOf: ref.as_of }) : undefined}
              className="min-w-0 w-full"
              triggerClassName="w-full border border-border bg-background px-1.5 py-0.5 font-mono text-[11px]"
              items={sharedItems}
            />
            <CustomSelect
              value={cmpId}
              onChange={(v) => setCmpId(v)}
              title={ref?.as_of ? t('bc.refNote', { asOf: ref.as_of }) : undefined}
              className="min-w-0 w-full"
              triggerClassName="w-full border border-border bg-background px-1.5 py-0.5 font-mono text-[11px]"
              items={[{ value: '', label: t('bc.cmpOff') }, ...sharedItems]}
            />
          </div>
          {runVsRun ? (
            <div className="mt-0.5 text-[10px] italic text-muted-foreground">
              {hasPrevRun ? t('bc.runVsRun') : t('bc.onlyOneRun')}
            </div>
          ) : null}
          {/* Run pickers: choose ANY dated run for either column — each side's
              own saved history for the selected test, newest first. Works no
              matter which model each column holds, so you can line up, say,
              the same model benched on different cards, or two specific runs
              from different days. Options carry the run's hardware stamp. */}
          {aHist.length > 1 || bHist.length > 1 ? (
            <div className={`${CMP_GRID} mt-1 items-center text-[11px]`}>
              <span className="text-muted-foreground" title={t('bc.runSelTip')}>{t('bc.runSel')}</span>
              {[aHist, bHist].map((hist, col) => {
                const idx = col === 0 ? aIdx : bIdx;
                const setIdx = col === 0 ? setARunIdx : setBRunIdx;
                return (
                  <CustomSelect key={col}
                    value={String(Math.min(idx, Math.max(0, hist.length - 1)))}
                    onChange={(v) => setIdx(Number(v))}
                    disabled={!hist.length}
                    className="min-w-0 w-full"
                    triggerClassName="w-full border border-border bg-background px-1.5 py-0.5 font-mono text-[11px]"
                    items={[
                      ...(hist.length === 0 ? [{ value: '0', label: t('bc.cmpOff') }] : []),
                      ...hist.map((r, i) => {
                        const ctxS = ctxGpuLine(r.ctx);
                        return {
                          value: String(i),
                          title: ctxTip(r.ctx),
                          label: <>{r.ts}{r.preset ? ` · ${r.preset}` : r.preset === '' ? ` · ${t('bc.defaultCfg')}` : ''}{ctxS ? ` · ${ctxS}` : ''}{i === 0 ? ` (${t('bc.runNewest')})` : ''}</>,
                        };
                      }),
                    ]}
                  />
                );
              })}
            </div>
          ) : null}
          {/* The bottom table swaps to the source picked above — showing every
              suite at once buries the one you actually selected. Classic keeps
              its own groups (Brains/LiveBench/Tools/perf) and just drops the
              Center block. */}
          {groups.filter((g) => source === 'center' ? g.key === 'center'
                                  : source === 'livebench' ? g.key === 'livebench'
                                  : g.key !== 'center').map((g) => (
            <div key={g.key} className="mt-1">
              <div className={`${CMP_GRID} px-1 text-[10px]`}>
                <span className="text-muted-foreground">{g.label}</span>
                <span className="truncate font-mono text-[9px] opacity-70"
                      style={{ color: sideColor(A) }} title={g.aTip}>{g.aMeta}</span>
                <span className="truncate font-mono text-[9px] opacity-70"
                      style={{ color: sideColor(B) }} title={g.bTip}>{g.bMeta}</span>
              </div>
              <div className="flex flex-col">
                {g.rows.map((r) => (
                  <HoverNote
                    key={`${g.key}-${r.label}`}
                    className={`${CMP_GRID} rounded px-1 py-0.5 font-mono text-[10px] hover:bg-muted/40`}
                    label={<>
                      <span className="truncate" title={r.label}>{r.label}</span>
                      <span>{typeof r.a === 'number' ? fmt(r.a) : '—'}</span>
                      <span>{typeof r.b === 'number' ? fmt(r.b) : '—'}</span>
                    </>}
                    text={t(tipFor(r.label))}
                  />
                ))}
              </div>
            </div>
          ))}
        </>
      ) : null}
    </CollapsibleCard>
  );
}