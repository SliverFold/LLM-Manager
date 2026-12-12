'use client';

import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Play, Square, FileText, HardDrive, Gauge, Loader2, ChevronDown, RotateCcw } from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import type { ServiceInfo, GPUInfo } from '@/lib/types';
import { useState, useEffect, useRef, useCallback } from 'react';
import { useLoaders, useSystemInfo, pollMs } from '@/hooks/use-dashboard-data';
import { toast } from 'sonner';
import { getApiUrl, readJson } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { ServiceNamePicker } from '@/components/dashboard/service-picker';
import { VENDOR_CHIP } from '@/components/dashboard/installer-section';
import { ctxGpuLine, ctxTip } from '@/components/dashboard/benchmark-scores-card';
import type { RunCtx } from '@/components/dashboard/benchmark-scores-card';
import { HoverNote } from '@/components/dashboard/hover-note';
import { CustomSelect } from '@/components/ui/custom-select';

// What a Strata container is doing before its API answers, in one line, from
// the phase the backend read out of the container's own log. The switch is
// here rather than inline because the list of honest answers keeps growing to
// match what the image prints.
function phaseText(
  t: (key: string, vars?: Record<string, string | number>) => string,
  phase: NonNullable<ServiceInfo['phase']>,
) {
  const gb = { have: phase.have_gb ?? 0, total: phase.total_gb ?? 0 };
  switch (phase.kind) {
    case 'verifying':
      return t('sd.phaseVerifying', gb);
    case 'files':
      return t('sd.phaseFiles', gb);
    case 'extra':
      return t('sd.phaseExtra', gb);
    case 'net':
      return t('sd.phaseNet', { seconds: phase.seconds ?? 0 });
    case 'preparing':
      return t('sd.phasePreparing', { minutes: phase.minutes ?? 0 });
    default:
      return t('sd.phaseTuning');
  }
}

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

interface ServiceDetailProps {
  serviceKey: string;
  service: ServiceInfo;
  availableGpus: GPUInfo[];
  onViewLogs: (serviceKey: string, serviceName: string) => void;
  onRemoved?: (serviceKey: string) => void;
  // All configured services + a switch callback. When both are given, the card
  // title becomes a searchable picker (service-picker.tsx): click the name,
  // see every service, type to narrow, click one and the card refills with it.
  services?: Record<string, ServiceInfo>;
  onServiceChange?: (key: string) => void;
  /** Min-height (px) the page measures from the Total Generation card across
   *  the grid gap, applied while collapsed so both columns' first row ends
   *  at the same line. 0/undefined = natural height. */
  collapsedMinH?: number;
  /** Dashboard refresh dial (seconds) — scales this card's own feeds. */
  pollSeconds?: number;
}

const formatUptime = (secs: number) => {
  const d = Math.floor(secs / 86400);
  const h = Math.floor((secs % 86400) / 3600);
  const m = Math.floor((secs % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
};

export function ServiceDetail({ serviceKey, service, availableGpus = [], onViewLogs, onRemoved, services, onServiceChange, collapsedMinH, pollSeconds }: ServiceDetailProps) {
  const { data: loaders } = useLoaders();
  // Measured hardware (RAM, per-card memory, CPU) — read-only, see
  // loaders/hardware.py. Used by the Strata fit block below. Scaled off the
  // refresh dial: an unscaled useSystemInfo() here shares the /api/system SWR
  // key with the page and would silently pin that feed to the 2s default no
  // matter what the dial says.
  const { data: system } = useSystemInfo(pollMs(pollSeconds));
  const { t } = useLang();
  const [isLoading, setIsLoading] = useState(false);
  const [hermesContext, setHermesContext] = useState<number | null>(null);
  const [hermesCtxLoading, setHermesCtxLoading] = useState(false);
  const [contextLength, setContextLength] = useState<number | null>(null);
  const [contextLoading, setContextLoading] = useState(false);
  const [maxModelLen, setMaxModelLen] = useState<number | null>(null);
  const [maxModelLenLoading, setMaxModelLenLoading] = useState(false);
  const [estimatedMaxCtx, setEstimatedMaxCtx] = useState<number | null>(null);
  // Bumped by the 'Defaults' button; dependency of every effect that loads a
  // card option, so the controls re-read the cleared default_params at once.
  const [resetNonce, setResetNonce] = useState(0);
  // Set by the Defaults handler; makes the param-sync effects below apply
  // pure defaults instead of re-reading service props that the poller
  // hasn't refreshed yet (they'd restore the just-cleared values).
  const justResetRef = useRef(false);
  // Benchmark (GuideLLM): dialog + live job log + saved results.
  const [benchOpen, setBenchOpen] = useState(false);
  const [benchSuite, setBenchSuite] = useState<'quick' | 'full' | 'brains' | 'tools' | 'livebench'>('quick');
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
  // Collapsed service card: just the name (still the model/service picker),
  // the loaded model on one line, and the action row. The choice is stored
  // per service; picking a service through the name picker clears its entry
  // before the per-service remount, so the selected card always pops open.
  const collapseKey = `dashboard.svcCollapsed.${serviceKey}`;
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try { return localStorage.getItem(`dashboard.svcCollapsed.${serviceKey}`) === '1'; } catch { return false; }
  });
  const toggleCollapsed = () =>
    setCollapsed((c) => {
      try {
        if (c) localStorage.removeItem(collapseKey);
        else localStorage.setItem(collapseKey, '1');
      } catch {}
      return !c;
    });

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
    if (benchOpen) refreshBenchRuns();
  }, [benchOpen, refreshBenchRuns]);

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

  // true only while a job is actually in flight (fresh tab = no job = not busy)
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

  // Chat harness selection (the dropdown next to Start/Stop). Only installed
  // harnesses are offered; whatever is picked here is what the sidebar Chat
  // button opens for this service — the backend resolves the choice through
  // the same webapp-link call the button already makes.
  const [installedHarnesses, setInstalledHarnesses] = useState<string[]>([]);
  const [harnessSaving, setHarnessSaving] = useState(false);
  useEffect(() => {
    fetch(getApiUrl('/api/installer/status'))
      .then((r) => r.json())
      .then((d) => {
        // Note: this endpoint answers with the per-kind objects directly —
        // no top-level success flag — so read the entries defensively.
        if (d && typeof d === 'object') setInstalledHarnesses(['opencode', 'openclaw', 'openhands', 'localai', 'litellm'].filter((k) => d[k]?.installed));
      })
      .catch(() => {});
  }, []);
  const chatHarness: string = (service as any).chat_harness || 'hermes';
  const HARNESS_LABELS: Record<string, string> = { opencode: 'OpenCode', openclaw: 'OpenClaw', openhands: 'OpenHands', localai: 'LocalAI', litellm: 'LiteLLM Gateway' };
  const harnessOptions = Array.from(new Set(
    installedHarnesses.concat(chatHarness !== 'hermes' ? [chatHarness] : [])
  )).map((k) => ({ kind: k, label: HARNESS_LABELS[k] || k }));
  const setChatHarness = useCallback(async (kind: string) => {
    setHarnessSaving(true);
    try {
      const res = await fetch(getApiUrl(`/api/services/${encodeURIComponent(serviceKey)}/chat-harness`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ harness: kind }),
      });
      const data = await res.json();
      if (!data.success) toast.error(data.message || t('sd.harnessSetFailed'));
    } catch (e: any) {
      toast.error(e?.message || String(e));
    } finally {
      setHarnessSaving(false);
    }
  }, [serviceKey, t]);
  // KV cache quantization (8-bit fp8 / 4-bit fp4) — a per-service setting,
  // shown for every backend that supports it (vLLM, Paiton, LM Studio,
  // llama.cpp, Strata). It's persisted per loader vocabulary (fp4 -> kv4 for Paiton,
  // q4_0 for LM Studio, the raw --cache-type-k/v type for llama.cpp, the raw
  // --kv type for Strata) via POST /api/service/<key>/kv-cache.
  const kvQuantSupported = ['vllm', 'paiton', 'lmstudio', 'llama_cpp', 'strata'].includes(service.loader || 'vllm');
  type KvQuant = 'fp8' | 'fp4' | 'auto' | 'f16' | 'q8_0' | 'q5_0' | 'q4_0' | 'int8' | 'k8v4' | 'fp16';
  const LLAMA_KV_TYPES: string[] = ['f16', 'q8_0', 'q5_0', 'q4_0'];
  const STRATA_KV_TYPES: string[] = ['int8', 'q4_0', 'k8v4', 'fp16'];
  const [kvQuant, setKvQuant] = useState<KvQuant>(() => {
    const dp = service.default_params;
    if (service.loader === 'llama_cpp') {
      // llama.cpp persists the raw --cache-type-k/v value (f16 = engine default).
      const kv = String((dp && dp.kv_cache_type) || 'f16');
      return LLAMA_KV_TYPES.includes(kv) ? (kv as KvQuant) : 'f16';
    }
    if (service.loader === 'strata') {
      // Strata persists the raw --kv value; int8 is the engine's default.
      const kv = String((dp && dp.kv) || 'int8');
      return STRATA_KV_TYPES.includes(kv) ? (kv as KvQuant) : 'int8';
    }
    const kv = (dp && (dp.kv_cache || dp.kv_cache_quant)) || '';
    if (service.loader === 'lmstudio') {
      // LM Studio also runs on 'auto' (the engine default, f16 KV) — the
      // card must not pretend it's 8-bit just because the value isn't 4-bit.
      if (kv === 'q4_0') return 'fp4';
      if (kv === 'q8_0' || kv === 'fp8') return 'fp8';
      return 'auto';
    }
    return (kv === 'fp4' || kv === 'kv4' || kv === 'q4_0') ? 'fp4' : 'fp8';
  });
  const handleKvQuant = async (q: KvQuant) => {
    setKvQuant(q);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/kv-cache`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kv_cache: q }),
      });
      const data = await res.json();
      if (!data.success) {
        toast.error(data.message || t('sd.kvSetFailed'));
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.kvSetFailed'));
    }
  };
  // The component doesn't remount when the selected service changes, so the
  // useState initializer above only runs once. Re-sync the toggle from the new
  // service's persisted params on every service switch. Keyed on serviceKey
  // only (not the params reference) so periodic re-renders don't clobber a
  // fresh click before the next poll reflects the POST.
  useEffect(() => {
    if (justResetRef.current) {
      const ldr = service.loader || 'vllm';
      setKvQuant(ldr === 'llama_cpp' ? 'f16' : ldr === 'strata' ? 'int8' : ldr === 'lmstudio' ? 'auto' : 'fp8');
      return;
    }
    const dp = service.default_params;
    if (service.loader === 'llama_cpp') {
      const kv = String((dp && dp.kv_cache_type) || 'f16');
      setKvQuant(LLAMA_KV_TYPES.includes(kv) ? (kv as KvQuant) : 'f16');
      return;
    }
    if (service.loader === 'strata') {
      const kv = String((dp && dp.kv) || 'int8');
      setKvQuant(STRATA_KV_TYPES.includes(kv) ? (kv as KvQuant) : 'int8');
      return;
    }
    const kv = (dp && (dp.kv_cache || dp.kv_cache_quant)) || '';
    if (service.loader === 'lmstudio') {
      setKvQuant(kv === 'q4_0' ? 'fp4' : (kv === 'q8_0' || kv === 'fp8') ? 'fp8' : 'auto');
    } else {
      setKvQuant((kv === 'fp4' || kv === 'kv4' || kv === 'q4_0') ? 'fp4' : 'fp8');
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serviceKey, resetNonce]);

  // CPU expert offload (vLLM only): GB of weights pinned in system RAM so a
  // model bigger than the card still loads — the engine streams the few
  // active MoE experts over PCIe per token. vLLM never does this by itself;
  // the flag only appears when this number is > 0. Requires that much FREE
  // physical RAM to pin. POST /api/service/<key>/cpu-offload; applies on
  // the next start.
  const [offloadGb, setOffloadGb] = useState<number>(() => Number((service.default_params as Record<string, unknown> | undefined)?.cpu_offload_gb) || 0);
  const [offloadSaving, setOffloadSaving] = useState(false);
  useEffect(() => {
    if (!justResetRef.current) setOffloadGb(Number((service.default_params as Record<string, unknown> | undefined)?.cpu_offload_gb) || 0);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serviceKey, resetNonce]);
  const handleSetOffload = async () => {
    setOffloadSaving(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/cpu-offload`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ cpu_offload_gb: offloadGb }),
      });
      const data = await res.json();
      if (!data.success) toast.error(data.message || t('sd.offloadSetFailed'));
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.offloadSetFailed'));
    } finally {
      setOffloadSaving(false);
    }
  };
  // 'Defaults' — clears every option override on the card (%VRAM, context,
  // KV quant, offload, perf arms, Strata memory) so the next start runs on
  // the engine's own defaults. Cards, port and the model are identity, not
  // options, and stay. resetNonce re-runs all the option-loading effects
  // (kv, offload, perf, config, strata) so controls show the cleared state.
  const [resetSaving, setResetSaving] = useState(false);
  const handleResetDefaults = async () => {
    setResetSaving(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/reset-params`), { method: 'POST' });
      const data = await res.json();
      if (data.success) {
        justResetRef.current = true;
        setResetNonce((n) => n + 1);
        // The option controls are component state (drafts); the polled
        // service prop still carries the pre-reset params for a beat, so
        // clear them client-side instead of re-reading it. These mirror the
        // loader defaults the effects fall back to when a key is absent.
        setContextLength(null);
        setOffloadGb(0);
        setStrataForm({});
        const loader = service.loader || 'vllm';
        setKvQuant(loader === 'llama_cpp' ? 'f16' : loader === 'strata' ? 'int8' : loader === 'lmstudio' ? 'auto' : 'fp8');
        toast.success(t('sd.defaultsDone'));
      } else {
        toast.error(data.message || t('sd.defaultsFailed'));
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.defaultsFailed'));
    } finally {
      setResetSaving(false);
    }
  };

  // Perf preset (benchmark arms): the dropdown lists the loader's catalog —
  // impact-ordered, vendor-filtered server-side. Selection is inert until
  // the next Start (the generated launch script bakes flags/exports/config
  // fields in), so the note under the control says 'applied on next start'.
  const [perfPresets, setPerfPresets] = useState<{ id: string; label: string; note: string; cpu_mode?: string }[]>([]);
  // Collapsed by default: the header shows the active count + resolved chain,
  // the list only expands on click (a loader catalog can run to ~20 arms).
  const [perfOpen, setPerfOpen] = useState(false);
  // Ordered multi-select: the array IS the load order — the flags bake into
  // the start script in this sequence, and the numbers on the rows show it.
  const [perfValue, setPerfValue] = useState<string[]>([]);
  // The vendor baseline arms (GET 'defaults'): shown pre-selected with a
  // 'dflt' badge while perfValue is unset — and baked by the start script
  // then too (server-side perf_entries resolves the same way). Explicit
  // states: ['default'] = engine-only (baseline suppressed), [ids] = exactly
  // those arms, [] = untouched → vendor baseline.
  const [perfDefaults, setPerfDefaults] = useState<string[]>([]);
  const perfEngineOnly = perfValue.includes('default');
  const perfBaselineOn = perfValue.length === 0;
  const perfSelected = perfEngineOnly ? [] : (perfBaselineOn ? perfDefaults : perfValue);
  const [perfSaving, setPerfSaving] = useState(false);
  const [perfLoaded, setPerfLoaded] = useState(false);
  // The GPU vendor(s) this service sits on. Derived straight from the card
  // selection (availableGpus x default_params.gpus) so the chips follow the
  // card menu the moment the user toggles a card; the perf-presets response
  // 'vendors' is the fallback before the poll catches up. A mixed selection
  // (AMD + NVIDIA cards on one service) lights ALL of their chips, and the
  // preset list is filtered server-side to the union of those vendors.
  const perfVendorsSel: string[] = [];
  for (const gi of ((service.default_params as { gpus?: number[] })?.gpus || [])) {
    const v = availableGpus.find((g) => g.index === gi)?.vendor;
    if (v && !perfVendorsSel.includes(v)) perfVendorsSel.push(v);
  }
  const [perfVendorsLive, setPerfVendorsLive] = useState<string[]>([]);
  const [perfVendorSupport, setPerfVendorSupport] = useState<Record<string, string>>({});
  const perfVendors = perfVendorsSel.length ? perfVendorsSel : perfVendorsLive;
  useEffect(() => {
    // every loader may declare arms now (strata/radiance/paiton included);
    // an empty catalog comes back as [] and the strip hides itself.
    let live = true;
    fetch(getApiUrl(`/api/service/${serviceKey}/perf-presets`))
      .then((r) => r.json())
      .then((d) => { if (live && d?.success) { setPerfPresets(d.presets || []); setPerfVendorsLive(Array.isArray(d.vendors) ? d.vendors : (d.vendor ? [d.vendor] : [])); setPerfVendorSupport(d.vendor_support || {}); setPerfValue(Array.isArray(d.current) ? d.current : (d.current ? [d.current] : [])); setPerfDefaults(Array.isArray(d.defaults) ? d.defaults : []); setPerfLoaded(true); } })
      .catch(() => {});
    return () => { live = false; };
  }, [serviceKey, service.loader, resetNonce]);
  async function savePerfArms(next: string[]) {
    setPerfSaving(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/perf-preset`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ presets: next }),
      });
      const d = await res.json();
      if (d?.success) setPerfValue(Array.isArray(d.perf_presets) ? d.perf_presets : next);
      else toast.error(d?.message || t('sd.perfSetFailed'));
    } catch { toast.error(t('sd.perfSetFailed')); }
    finally { setPerfSaving(false); }
  }
  function togglePerfArm(id: string) {
    // Materialize what the card SHOWS (the vendor baseline when untouched),
    // flip this row, then collapse back to the implicit baseline when the
    // result equals it again — so 'everything back to default' is one click.
    const base = perfSelected.slice();
    const i = base.indexOf(id);
    const next = i >= 0 ? base.filter((x) => x !== id) : [...base, id];
    const sameAsBaseline =
      next.length === perfDefaults.length && perfDefaults.every((x) => next.includes(x));
    savePerfArms(sameAsBaseline ? [] : next);
  }
  function toggleEngineOnly() {
    savePerfArms(perfEngineOnly ? [] : ['default']);
  }
  function movePerfArm(id: string, dir: -1 | 1) {
    const next = perfSelected.slice();
    const i = next.indexOf(id);
    const j = i + dir;
    if (i < 0 || j < 0 || j >= next.length) return;
    [next[i], next[j]] = [next[j], next[i]];
    savePerfArms(next);
  }
  // Strata's Memory & CPU settings. These decide where the model lives: experts
  // pinned in RAM (fast) or read from the file when the RAM budget is too small
  // (slower, same answers), how much of the KV cache stays in VRAM, how much
  // VRAM is left unclaimed for the desktop, and how many CPU threads answer.
  // The fields mirror the polled default_params, so they show what the next
  // start will bake into the container; a selection is kept in strataForm so it
  // reads as changed before the next poll arrives, and cleared again on service
  // switch. A number left empty (or 0) means "let Strata size it".
  const STRATA_NUMBERS: { key: string; label: string; title: string }[] = [
    { key: 'ram_budget_gib', label: t('sd.strataRamBudget'), title: t('sd.strataRamBudgetNote') },
    { key: 'ram_keep_gib', label: t('sd.strataRamKeep'), title: t('sd.strataRamKeepNote') },
    { key: 'kv_resident_cells', label: t('sd.strataKvResident'), title: t('sd.strataKvResidentNote') },
    { key: 'pool_workers', label: t('sd.strataWorkers'), title: t('sd.strataWorkersNote') },
    { key: 'vram_reserve_mib', label: t('sd.strataVramReserve'), title: t('sd.strataVramReserveNote') },
  ];
  const [strataForm, setStrataForm] = useState<Record<string, string>>({});
  const [strataSaving, setStrataSaving] = useState(false);
  useEffect(() => {
    setStrataForm({});
    justResetRef.current = false;
  }, [serviceKey, resetNonce]);
  const strataValue = (key: string) => {
    const draft = strataForm[key];
    if (draft !== undefined) return draft;
    // 'vrc0'..'vrc3' draft the per-card reserve list, not a scalar param.
    if (key.startsWith('vrc')) {
      const arr = (service.default_params as Record<string, unknown> | undefined)
        ?.vram_reserve_cards as (number | null)[] | undefined;
      const v = arr?.[Number(key.slice(3))];
      return v === undefined || v === null ? '' : String(v);
    }
    const v = (service.default_params as Record<string, unknown> | undefined)?.[key];
    return v === undefined || v === null || v === '' ? '' : String(v);
  };
  const postStrata = async (fields: Record<string, string | number | (number | null)[]>) => {
    setStrataSaving(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/strata-params`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(fields),
      });
      const data = await res.json();
      if (!data.success) {
        toast.error(data.message || t('sd.strataSetFailed'));
        return false;
      }
      return true;
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.strataSetFailed'));
      return false;
    } finally {
      setStrataSaving(false);
    }
  };
  const applyStrataNumbers = async () => {
    const fields: Record<string, number | (number | null)[]> = {};
    STRATA_NUMBERS.forEach((f) => {
      const n = parseInt(strataValue(f.key), 10);
      fields[f.key] = Number.isFinite(n) && n > 0 ? n : 0;  // 0 = let Strata size it
    });
    // Per-card floors ride with the same Set click. Aligned with the service's
    // gpus; empty entries mean "same as the base Keep-off-the-card value", and
    // an all-empty list clears the feature entirely.
    if (strataCardGpus.length > 1) {
      const cards = strataCardGpus.map((_, i) => {
        const n = parseInt(strataValue(`vrc${i}`), 10);
        return Number.isFinite(n) && n > 0 ? n : null;
      });
      fields['vram_reserve_cards'] = cards.some((c) => c !== null) ? cards : [];
    }
    if (await postStrata(fields)) {
      setStrataForm({});
      toast.success(t('sd.strataSetDone'));
    }
  };
  // Cards the per-card floors apply to: the service's own gpu picks, capped
  // at 4 (the backend's limit). One card -> the row never renders.
  const strataCardGpus = (((service.default_params as Record<string, unknown> | undefined)
    ?.gpus as number[] | undefined) ?? []).slice(0, 4);
  const setStrataChoice = async (key: string, value: string) => {
    setStrataForm((prev) => ({ ...prev, [key]: value }));
    if (!(await postStrata({ [key]: value }))) {
      setStrataForm((prev) => { const next = { ...prev }; delete next[key]; return next; });
    }
  };
  // The estimate's inputs, used to tie the %VRAM and context sliders together.
  const [estimateInfo, setEstimateInfo] = useState<{
    total_vram_gb: number; model_size_gb: number; kv_per_token_bytes: number; overhead_gb: number;
    // What a start right NOW would get per card (advisory; the slider budget
    // itself is static — the full card). Keyed by card index as a string.
    free_vram_gb_by_card?: Record<string, number> | null;
    rope_scaling?: { type: string; factor: number; max_position_embeddings: number | null; effective_max_window: number | null } | null;
    // True when a start above the native window gets a YaRN flag baked in
    // automatically (radiance/vLLM/llama.cpp). lmstudio & strata: false.
    yarn_extendable?: boolean;
    config?: { num_hidden_layers: number | null; num_key_value_heads: number | null; head_dim: number | null; max_position_embeddings: number | null };
    tp?: number | null; bottleneck_gpu?: number | null;
    overhead_floor_gb?: number | null; overhead_frac?: number | null;
    tp_options?: { tp: number; tokens: number; bottleneck_gpu: number; per_gpu: { gpu: number; vram_gb: number; claim_gb: number; headroom_gb: number; tokens: number; ovh_gb?: number; kv_fixed_gb?: number }[] }[];
  } | null>(null);
  const isRunning = service.status === 'running';

  // Context slider bounds, clamped so the range input is never invalid
  // (min <= value <= max), regardless of what the estimate endpoint returns.
  // Radiance's bound can exceed the native window (YaRN stretch), so its
  // fallback is the engine's 1M ceiling, not 262K.
  const ctxMin = estimatedMaxCtx && estimatedMaxCtx < 64000 ? estimatedMaxCtx : 64000;
  const ctxMax = Math.max(ctxMin, estimatedMaxCtx ?? (service.loader === 'radiance' ? 1048576 : 262144));
  const ctxValue = Math.min(Math.max(maxModelLen ?? (estimatedMaxCtx ?? 102400), ctxMin), ctxMax);

  // The sliders budget the card's FULL VRAM, so they stay settable while
  // another model (ComfyUI, Strata, another service) sits on the card. That
  // makes the honest question "would a START right now fit?": compare what a
  // start would get per card (free_vram_gb_by_card, this service's own
  // occupancy already excluded) against the claim these settings make at the
  // current context. When it wouldn't fit, warn in amber — saving is still
  // fine, and the start path / engine are the final word. Same claim equation
  // the %VRAM <-> context sync uses, so the warning can't disagree with the
  // sliders.
  const vramNowWarn = (() => {
    const free = estimateInfo?.free_vram_gb_by_card;
    if (!free || !estimateInfo) return null;
    const kvCtx = ctxValue * estimateInfo.kv_per_token_bytes / 1024 ** 3;
    let worst: { gpu: number; free: number; want: number } | null = null;
    const opt = estimateInfo.tp_options
      ? (estimateInfo.tp_options.find((o) => o.tp === estimateInfo.tp) ?? estimateInfo.tp_options[0])
      : null;
    if (opt) {
      const floor = estimateInfo.overhead_floor_gb ?? 2.5;
      const frac = estimateInfo.overhead_frac ?? 0.18;
      const w = opt.tp > 1 ? estimateInfo.model_size_gb / opt.tp : estimateInfo.model_size_gb;
      for (const p of opt.per_gpu) {
        const kvFixed = p.kv_fixed_gb ?? 0;
        const claim = Math.max(w + floor + kvFixed + kvCtx / opt.tp,
                               (w + kvFixed + kvCtx / opt.tp) / (1 - frac));
        const f = free[String(p.gpu)];
        if (f != null && f + 0.05 < claim && (!worst || claim - f < worst.want - worst.free)) {
          worst = { gpu: p.gpu, free: f, want: claim };
        }
      }
    } else {
      const want = estimateInfo.model_size_gb + estimateInfo.overhead_gb + kvCtx;
      for (const [g, f] of Object.entries(free)) {
        if (f != null && f + 0.05 < want && (!worst || want - f < worst.want - worst.free)) {
          worst = { gpu: Number(g), free: f, want };
        }
      }
    }
    return worst;
  })();

  // The service's loader (default to vllm for legacy services without the field)
  const loaderKey = service.loader || 'vllm';
  const loader = loaders?.[loaderKey];

  // Load the service's current config: VRAM % for vLLM/Paiton/Radiance,
  // context length for LM Studio (the card-level sliders). Re-runs on every
  // service switch (not just mount) so a previous card's slider values and
  // max-context estimate don't leak onto the newly selected service.
  useEffect(() => {
    (async () => {
      try {
        setEstimatedMaxCtx(null);
        setEstimateInfo(null);
        const res = await fetch(getApiUrl(`/api/service/${serviceKey}/config`));
        const data: { success: boolean; config?: { gpu_memory_utilization?: number; context_length?: number; max_model_len?: number } } = await res.json();
        if (data.success && data.config) {
          if (loaderKey === 'lmstudio') {
            // Only set if the config has a value (don't reset to 60000 on re-mount)
            if (data.config.context_length != null) {
              setContextLength(data.config.context_length);
            }
          } else {
            // Show the saved VRAM % (null -> the input falls back to 97)
            setHermesContext(data.config.gpu_memory_utilization != null
              ? Math.round(data.config.gpu_memory_utilization * 100) : null);
            // Always reset to THIS service's saved context (or null -> the
            // estimate fills in its own max), so switching services doesn't
            // leak the previous card's slider position onto this one.
            setMaxModelLen(data.config.max_model_len != null ? data.config.max_model_len : null);
          }
        }
      } catch (e) {
        console.error('Failed to load service config', e);
      }
    })();
  }, [serviceKey]);

  // Estimate the max context for vLLM/Paiton/LM Studio/Radiance services based
  // on the model's architecture, the GPU's VRAM, and the KV cache quantization.
  // Works for any machine: VRAM comes from the selected GPU(s), model size +
  // architecture from the model itself (radiance: catalog repo + local .rad).
  // Tracks the previous KV quant so we can tell when the estimate re-runs
  // because the user switched 8-bit/4-bit (in which case the context slider
  // jumps to the new max that fits) vs. a model/GPU change (where the user's
  // current context setting is kept).
  const prevKvQuantRef = useRef(kvQuant);
  // Stable string of the service's card selection — the estimate effect's dep,
  // so switching cards (card select or Start dialog) re-runs the context max.
  const gpusSel = (((service.default_params?.gpus as number[]) || [0])).join(',');
  const prevGpusRef = useRef(gpusSel);
  // The last serviceKey for which we synced the %VRAM slider from the service's
  // configured gpu_mem_util. Used to show the configured value on initial load
  // WITHOUT clobbering the user's manual slider movement on every 2s status poll.
  const initialVramRef = useRef<string | null>(null);
  useEffect(() => {
    const kvChanged = kvQuant !== prevKvQuantRef.current;
    prevKvQuantRef.current = kvQuant;
    const gpusChanged = gpusSel !== prevGpusRef.current;
    prevGpusRef.current = gpusSel;
    if (loaderKey !== 'vllm' && loaderKey !== 'paiton' && loaderKey !== 'lmstudio' && loaderKey !== 'radiance' && loaderKey !== 'llama_cpp') return;
    const model = service.model;
    if (!model) return;
    const gpus = (service.default_params?.gpus || [0]) as number[];
    const gpuIndex = gpus[0] || 0;
    const gmu = (service.default_params?.gpu_memory_utilization ?? 0.97) as number;
    fetch(getApiUrl('/api/vllm/estimate-max-context'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, gpu_index: gpuIndex, gpus, gpu_memory_utilization: gmu, kv_cache_dtype: kvQuant, service_key: serviceKey, tp: (service.default_params?.tp as string) || (service.default_params?.tensor_parallel_size != null ? String(service.default_params.tensor_parallel_size) : 'auto') }),
    })
      .then((res) => res.json())
      .then((data) => {
        if (data.success) {
          setEstimatedMaxCtx(data.max_context);
          setEstimateInfo({
            total_vram_gb: data.total_vram_gb,
            model_size_gb: data.model_size_gb,
            kv_per_token_bytes: data.kv_per_token_bytes,
            overhead_gb: data.overhead_gb ?? 2.0,
            free_vram_gb_by_card: data.free_vram_gb_by_card ?? null,
            rope_scaling: data.rope_scaling ?? null,
            yarn_extendable: data.yarn_extendable ?? false,
            config: data.config ?? null,
            tp: data.tp ?? null,
            bottleneck_gpu: data.bottleneck_gpu ?? null,
            overhead_floor_gb: data.overhead_floor_gb ?? null,
            overhead_frac: data.overhead_frac ?? null,
            tp_options: data.tp_options ?? null,
          });
          // Show the %VRAM the service is actually configured with — but ONLY on the
          // initial load for this service (not on every poll re-run), so the user's
          // manual slider movement isn't clobbered.
          if (data.gpu_mem_util != null && initialVramRef.current !== serviceKey) {
            setHermesContext(Math.round(data.gpu_mem_util * 100));
            initialVramRef.current = serviceKey;
          }
          // KV quant changed: jump the context slider to the new max that fits
          if (kvChanged) {
            if (loaderKey === 'lmstudio') {
              setContextLength(data.max_context);
            } else {
              setMaxModelLen(data.max_context);
            }
          }
          // Card selection changed: if the user's context setting no longer fits
          // the new cards' max, bring it down (the new selection sets the max).
          if (gpusChanged && maxModelLen != null && data.max_context != null && maxModelLen > data.max_context) {
            setMaxModelLen(data.max_context);
          }
        }
      })
      .catch(() => setEstimatedMaxCtx(null));
  }, [loaderKey, service.model, gpusSel, service.default_params?.gpu_memory_utilization, kvQuant, serviceKey]);

  // Card selection (radiance / vLLM / Paiton): each card individually, plus
  // one multi-card option per size for radiance / vLLM — 2 cards, 3 cards,
  // 4 cards (the first N in index order; picker capped at the first 4).
  // Paiton runs ONE card per server (its launchers take a single --devices
  // and the release is R9700-only), so its picker offers the cards
  // individually only — the estimate compares them side by side.
  // Persisted via POST /gpus; the parent's 2s poll refreshes the service
  // prop and the estimate effect above (dep on gpusSel) re-runs the context
  // max for the new cards. The Start dialog preselects the same cards + tp.
  const [gpusSaving, setGpusSaving] = useState(false);
  const savedGpus = ((service.default_params?.gpus as number[]) || []);
  // The fit block's card names come from the measured profile (decimal GB, the
  // unit the catalog uses), with the live /api/gpu name as a fallback and a bare
  // index when neither has a name — an Intel card with no vendor tool has one.
  const fitHw = system?.hardware;
  const fitCards = (savedGpus.length > 0 ? savedGpus : [0]).map((i) => {
    const c = fitHw?.cards.find((x) => x.index === i);
    const live = availableGpus.find((g) => g.index === i);
    const name = c?.name || live?.name || (c && c.vendor !== 'other' ? c.vendor.toUpperCase() : `GPU ${i}`);
    const gb = c?.vram_gb || (live ? Math.round((live.memory_total * 1024 ** 2) / 1e9 * 10) / 10 : 0);
    return gb > 0 ? `${name} ${gb} GB` : name;
  }).join(', ');
  const pickerGpus = availableGpus.slice(0, 4);
  const pickerIdx = pickerGpus.map((g) => g.index);
  // Configs: each card individually, then the multi-card prefixes —
  // [0, 1], [0, 1, 2], [0, 1, 2, 3] (2 cards, 3 cards, 4 cards). Paiton is
  // one card per server, so its configs are the singles only.
  const cardCombos: number[][] = [
    ...pickerIdx.map((i) => [i]),
    ...(loaderKey === 'paiton'
      ? []
      : pickerIdx.slice(1).map((_, i) => pickerIdx.slice(0, i + 2))),
  ];
  const comboKey = (gs: number[]) => gs.slice().sort((a, b) => a - b).join('+');
  // Strata reads its card list in order and the first entry is the main card, so
  // the label has to say which card leads. It's the biggest one in the selection —
  // the same order POST /api/service/<key>/gpus persists for strata (paging the
  // smaller card was measured at several times the cost of the bigger one).
  const strataMain = (combo: number[]) =>
    combo.slice().sort((a, b) =>
      ((availableGpus.find((g) => g.index === b)?.memory_total) || 0)
      - ((availableGpus.find((g) => g.index === a)?.memory_total) || 0))[0];
  const cardSelValue =
    savedGpus.length > 0 && cardCombos.some((c) => comboKey(c) === comboKey(savedGpus))
      ? `combo:${comboKey(savedGpus)}`
      : 'custom';
  // LM Studio GPU split strategy — the card's multi-GPU options follow the
  // app's own hardware gating (from its main bundle): NVIDIA/CUDA runtimes
  // offer evenly | priorityOrder | tensor, every other vendor evenly only.
  const lmVendor = availableGpus[0]?.vendor;
  type LmStrategy = 'evenly' | 'priorityOrder' | 'tensor';
  const [lmStrategy, setLmStrategy] = useState<LmStrategy>(() => {
    const s = service.default_params?.lmstudio_gpu_strategy as string | undefined;
    return s === 'priorityOrder' || s === 'tensor' ? (s as LmStrategy) : 'evenly';
  });
  const [lmPriority, setLmPriority] = useState<number[]>(() => {
    const p = service.default_params?.lmstudio_gpu_priority as number[] | undefined;
    const g = (service.default_params?.gpus as number[] | undefined) || [0];
    return p && p.length === g.length && [...p].sort((a, b) => a - b).join(',') === [...g].sort((a, b) => a - b).join(',')
      ? p : [...g].sort((a, b) => a - b);
  });
  const saveLmGpu = async (gpus: number[], strategy: LmStrategy, priority: number[]) => {
    setGpusSaving(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/gpus`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ gpus, strategy, priority }),
      });
      const data: { success: boolean; message?: string } = await res.json();
      if (!data.success) toast.error(data.message || t('sd.gpuSelFailed'));
      return data.success;
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.gpuSelFailed'));
      return false;
    } finally {
      setGpusSaving(false);
    }
  };
  const handleLmCards = async (v: string) => {
    if (!v.startsWith('combo:')) return; // custom selection — not editable here
    const gpus = v.slice(6).split('+').map((s) => parseInt(s, 10));
    let strategy = lmStrategy;
    let priority = lmPriority;
    if (gpus.length === 1) {
      strategy = 'evenly'; // nothing to split on one card
      priority = gpus;
    } else if (lmVendor !== 'nvidia') {
      strategy = 'evenly'; // the app's ROCm menu offers evenly only
      priority = [...gpus].sort((a, b) => a - b);
    } else if (strategy === 'priorityOrder') {
      priority = [...gpus].sort((a, b) => a - b); // re-order after a card change
    }
    const ok = await saveLmGpu(gpus, strategy, priority);
    if (ok) {
      setLmStrategy(strategy);
      setLmPriority(priority);
      toast.success(
        gpus.length > 1
          ? t('sd.nowSplitting', { combo: gpus.join('+'), strategy: strategy === 'tensor' ? t('sd.stratTensor') : strategy === 'priorityOrder' ? t('sd.stratPriority') : t('sd.stratEven') })
          : t('sd.nowPinned', { index: gpus[0] })
      );
    }
  };
  const handleLmStrategy = async (s: LmStrategy) => {
    const gpus = savedGpus.length > 0 ? savedGpus : [0];
    const priority = s === 'priorityOrder' ? (lmPriority.length === gpus.length ? lmPriority : [...gpus].sort((a, b) => a - b)) : lmPriority;
    const ok = await saveLmGpu(gpus, s, priority);
    if (ok) {
      setLmStrategy(s);
      if (s === 'priorityOrder') setLmPriority([...gpus].sort((a, b) => a - b));
    }
  };
  const moveLmPriority = async (i: number, dir: -1 | 1) => {
    const j = i + dir;
    if (j < 0 || j >= lmPriority.length) return;
    const next = [...lmPriority];
    [next[i], next[j]] = [next[j], next[i]];
    const gpus = savedGpus.length > 0 ? savedGpus : [0];
    const ok = await saveLmGpu(gpus, 'priorityOrder', next);
    if (ok) setLmPriority(next);
  };
  const handleRadianceCards = async (v: string) => {
    let gpus: number[];
    let tp: string;
    if (v.startsWith('combo:')) {
      gpus = v.slice(6).split('+').map((s) => parseInt(s, 10));
      tp = gpus.length > 1 ? String(gpus.length) : 'auto';
    } else {
      return; // custom selection — edited via the Start dialog
    }
    setGpusSaving(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/gpus`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ gpus, tp }),
      });
      const data: { success: boolean; message?: string } = await res.json();
      if (data.success) {
        toast.success(
          gpus.length > 1
            ? t('sd.nowUsingTps', { combo: gpus.join('+'), tp: gpus.length })
            : t('sd.nowUsing', { index: gpus[0] })
        );
      } else {
        toast.error(data.message || t('sd.cardsFailed'));
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.cardsFailed'));
    } finally {
      setGpusSaving(false);
    }
  };

  const handleSetHermesContext = async () => {
    // Default 97 when the service has no saved gpu_memory_utilization
    const vramPct = hermesContext ?? 97;
    setHermesCtxLoading(true);
    try {
      // The context slider is tied to this % (moving one moves the other), so
      // persist BOTH values the card currently shows: saving only the % would
      // start the service with the context that fit the OLD % (radiance: a KV
      // pool smaller than the advertised window; vLLM: KV allocation OOM).
      // Co-persist only with estimateInfo, where the tie is real math.
      const jobs: Promise<unknown>[] = [
        fetch(getApiUrl(`/api/service/${serviceKey}/vram`), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ vram_pct: vramPct }),
        }).then((r) => r.json()),
      ];
      if (estimateInfo && maxModelLen !== null) {
        jobs.push(
          fetch(getApiUrl(`/api/service/${serviceKey}/max-model-len`), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ max_model_len: maxModelLen }),
          }).then((r) => r.json())
        );
      }
      const results = await Promise.all(jobs);
      const data = results[0] as { success: boolean; message?: string; vram_pct?: number };
      const ctxResult = jobs.length > 1
        ? results[1] as { success: boolean; message?: string; max_model_len?: number }
        : null;
      if (data.success) {
        setHermesContext(data.vram_pct ?? hermesContext);
        if (ctxResult) setMaxModelLen(ctxResult.max_model_len ?? maxModelLen);
        toast.success(
          ctxResult
            ? t('sd.vramSetCtx', { n: ctxResult.max_model_len ?? maxModelLen ?? 0 })
            : data.message || t('sd.vramUpdated')
        );
        if (ctxResult && !ctxResult.success) {
          toast.error(ctxResult.message || t('sd.maxLenFailed'));
        }
      } else {
        toast.error(data.message || t('sd.vramFailed'));
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.vramFailed'));
    } finally {
      setHermesCtxLoading(false);
    }
  };

  const handleSetContextLength = async () => {
    if (contextLength === null) return;
    setContextLoading(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/context`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ context_length: contextLength }),
      });
      const data: { success: boolean; message?: string; context_length?: number } = await res.json();
      if (data.success) {
        toast.success(data.message || t('sd.ctxUpdated'));
        setContextLength(data.context_length ?? contextLength);
      } else {
        toast.error(data.message || t('sd.ctxFailed'));
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.ctxFailed'));
    } finally {
      setContextLoading(false);
    }
  };

  const handleSetLmContext = async () => {
    // LM Studio's %VRAM row: persist BOTH the fit budget and the context the
    // card currently shows (the slider is linked to the %), so a next start
    // matches what the card advertised — the same co-persist contract as the
    // other cards' Set button (they save % + max-model-len together).
    const vramPct = hermesContext ?? 97;
    if (contextLength === null) return;
    setHermesCtxLoading(true);
    try {
      const [vramRes, ctxRes] = await Promise.all([
        fetch(getApiUrl(`/api/service/${serviceKey}/vram`), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ vram_pct: vramPct }),
        }).then((r) => r.json()) as Promise<{ success: boolean; message?: string; vram_pct?: number }>,
        fetch(getApiUrl(`/api/service/${serviceKey}/context`), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ context_length: contextLength }),
        }).then((r) => r.json()) as Promise<{ success: boolean; message?: string; context_length?: number }>,
      ]);
      if (vramRes.success && ctxRes.success) {
        toast.success(t('sd.budgetSaved', { pct: vramRes.vram_pct ?? vramPct, n: ctxRes.context_length ?? contextLength }));
        setHermesContext(vramRes.vram_pct ?? vramPct);
        setContextLength(ctxRes.context_length ?? contextLength);
      } else {
        toast.error((!vramRes.success ? vramRes.message : ctxRes.message) || t('sd.budgetFailed'));
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.budgetFailed'));
    } finally {
      setHermesCtxLoading(false);
    }
  };

  const handleSetMaxModelLen = async () => {
    if (maxModelLen === null) return;
    setMaxModelLenLoading(true);
    try {
      // The %VRAM field is tied to the context slider (moving one moves the
      // other), so persist BOTH values the card currently shows: saving only
      // the context would start the service with the VRAM claim that fit the
      // OLD context (radiance: pool < advertised window → 400/kv_exhausted).
      // Co-persist only with estimateInfo, where the tie is real math.
      const jobs: Promise<unknown>[] = [
        fetch(getApiUrl(`/api/service/${serviceKey}/max-model-len`), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ max_model_len: maxModelLen }),
        }).then((r) => r.json()),
      ];
      if (estimateInfo && hermesContext !== null) {
        jobs.push(
          fetch(getApiUrl(`/api/service/${serviceKey}/vram`), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ vram_pct: hermesContext }),
          }).then((r) => r.json())
        );
      }
      const results = await Promise.all(jobs);
      const data = results[0] as { success: boolean; message?: string; max_model_len?: number };
      const vramResult = jobs.length > 1
        ? results[1] as { success: boolean; message?: string; vram_pct?: number }
        : null;
      if (data.success) {
        setMaxModelLen(data.max_model_len ?? maxModelLen);
        if (vramResult) setHermesContext(vramResult.vram_pct ?? hermesContext);
        toast.success(data.message || t('sd.maxLenUpdated'));
        if (vramResult && !vramResult.success) {
          toast.error(vramResult.message || t('sd.vramFailed'));
        }
      } else {
        toast.error(data.message || t('sd.maxLenFailed'));
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : t('sd.maxLenFailed'));
    } finally {
      setMaxModelLenLoading(false);
    }
  };

  // Start just launches the service with the settings saved on the card — the
  // backend reads the service's default_params (cards, port, tp, %VRAM,
  // context) directly. Tune a setting on the card first; the next start picks
  // it up. There is no per-start override dialog: the card is the single
  // source of truth.
  const handleStartClick = async () => {
    setIsLoading(true);
    try {
      const response = await fetch(getApiUrl(`/api/service/${serviceKey}/start`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      // readJson, not response.json(): a launch keeps this request open while the
      // backend regenerates the script and runs it, so a proxy/backend hiccup
      // during that window used to land in the toast as "… is not valid JSON".
      const result = await readJson<{ success: boolean; message?: string; error?: string; warnings?: string[] }>(response);
      if (result.success) {
        toast.success(t('sd.startSuccess'));
        // A 27B on two consumer cards does not answer for a minute or two (and a
        // cold compile-cache start can take ten). Without this the card looks
        // hung and the next click is Stop, which kills a load that was fine.
        toast.info(t('sd.startSlowNote'), { duration: 12000 });
        // The launch went through, but the VRAM pre-flight may have trimmed the
        // card's %VRAM claim or flagged a context that cannot fit the card.
        // Show it — a service that dies a minute into loading otherwise looks
        // like an unexplained crash, and the guard is an estimate, not a veto.
        for (const w of (Array.isArray(result.warnings) ? result.warnings : []).slice(0, 3)) {
          toast.warning(w, { duration: 12000 });
        }
      } else {
        // The backend reports a script failure as {message, error(stderr)}: show
        // both, otherwise the toast just says "Failed to start service" and the
        // real reason (the script's stderr) is invisible.
        const detail = [result.message, result.error].filter(Boolean).join(': ');
        toast.error(t('sd.startFailed', { msg: detail || t('page.unknownError') }));
      }
    } catch (error) {
      toast.error(t('sd.startFailed', { msg: error instanceof Error ? error.message : t('page.unknownError') }));
    } finally {
      setIsLoading(false);
    }
  };

  const handleStop = async () => {
    setIsLoading(true);
    try {
      const response = await fetch(getApiUrl(`/api/service/${serviceKey}/stop`), { method: 'POST' });
      const result = await readJson<{ success: boolean; message?: string; error?: string }>(response);
      if (result.success) toast.success(t('sd.stopSuccess'));
      else toast.error(t('sd.stopFailed', { msg: [result.message, result.error].filter(Boolean).join(': ') || t('page.unknownError') }));
    } catch (error) {
      toast.error(t('sd.stopFailed', { msg: error instanceof Error ? error.message : t('page.unknownError') }));
    } finally {
      setIsLoading(false);
    }
  };

  const handleAddToHermes = async () => {
    setIsLoading(true);
    try {
      const response = await fetch(getApiUrl('/api/hermes/add-service'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service: serviceKey }),
      });
      const result = await response.json();
      if (result.success) toast.success(t('sd.addToHermesSuccess', { profile: result.profile }));
      else toast.error(t('sd.addToHermesFailed', { msg: result.message }));
    } catch (error) {
      toast.error(t('sd.addToHermesFailed', { msg: error instanceof Error ? error.message : t('page.unknownError') }));
    } finally {
      setIsLoading(false);
    }
  };

  // KV cache quantization — every backend that supports it. Pulled out as a
  // fragment because the card now renders it in the middle of the control
  // stack (after %VRAM, before the Context Window slider), which both backend
  // branches share; keeping one copy here means the two branches can't drift.
  // The selector buttons are shrunk to the same 24px line as the action row
  // above (h-8 -> h-6, px-3 -> px-2, text-sm -> text-[11px]) so the group reads
  // as one compact strip instead of tall pills.
  // Strata's strip shows the engine's own --kv vocabulary, with the two
  // quantized steps named the same way the other backends name them.
  const kvLabel = (q: string) =>
    q === 'auto' ? t('sd.kvAuto16')
    : q === 'fp8' ? t('sd.kv8')
    : q === 'fp4' ? t('sd.kv4')
    : loaderKey === 'strata' && q === 'int8' ? t('sd.kv8')
    : loaderKey === 'strata' && q === 'q4_0' ? t('sd.kv4')
    : q;
  const kvStrip = kvQuantSupported ? (
    <div className="flex items-center gap-2 py-0.5">
      <label className="text-xs font-medium">{t('sd.kvCache')}</label>
      <div
        className="flex gap-1"
        title={loaderKey === 'llama_cpp' ? t('sd.kvLlamaNote') : loaderKey === 'strata' ? t('sd.kvStrataNote') : undefined}
      >
        {(loaderKey === 'lmstudio' ? (['auto', 'fp8', 'fp4'] as const) : loaderKey === 'llama_cpp' ? (['f16', 'q8_0', 'q5_0', 'q4_0'] as const) : loaderKey === 'strata' ? (['int8', 'q4_0', 'k8v4', 'fp16'] as const) : (['fp8', 'fp4'] as const)).map((q) => (
          <Button
            key={q}
            size="sm"
            variant={kvQuant === q ? 'default' : 'outline'}
            className="h-6 rounded px-1.5 text-[11px]"
            onClick={() => handleKvQuant(q)}
          >
            {kvLabel(q)}
          </Button>
        ))}
      </div>
      {/* The paragraph that used to sit under the buttons is gone — replaced by
          this short inline hint on the same line. The full per-format
          explanation (f16 = full precision, q8_0/q5_0/q4_0 quantize the cache
          at a tiny quality cost) now rides on the buttons' hover tooltip, so
          nothing is lost, just folded away. */}
      <span className="text-[10px] text-muted-foreground">{t('sd.kvShrinkNote')}</span>
    </div>
  ) : null;

  // Vendor chips (VENDOR_CHIP palette shared with VendorChips: Nvidia green,
  // AMD red, Intel blue, CPU grey — active vendor bright, rest muted). Order
  // is fixed Nvidia/AMD/Intel/CPU, same as the backend installer cards.
  const perfSupported = perfLoaded && perfPresets.some((p) => p.id !== 'default');
  // Multi-select arm list under a collapsible 'Flags/Options' header: the
  // whole header row toggles (chevron is decorative), the collapsed state
  // still shows the active count + resolved chain so the card stays dense.
  // Numbered by load order (1,2,3,...). Clicking a row appends/removes;
  // up/down reorder inside a scrollable body. Arms the loader resolves per
  // vendor are already filtered by the API. The note line lists what the
  // selected arms resolve to; the benchmark record stamps the same flags.
  const perfStrip = perfSupported ? (
    <div className="space-y-1 pb-1">
      <div role="button" tabIndex={0} aria-expanded={perfOpen}
        onClick={() => setPerfOpen((o) => !o)}
        onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setPerfOpen((o) => !o); } }}
        className="flex w-full cursor-pointer select-none items-center gap-2">
        <span aria-hidden className="text-[10px] text-muted-foreground">{perfOpen ? '▼' : '▶'}</span>
        <label className="text-sm font-medium">{t('sd.flagsTitle')}</label>
        {perfVendors.length > 0 && Object.keys(perfVendorSupport).length > 0 && (
          // Full vendor row in VendorChips order (Nvidia, AMD, Intel, CPU),
          // same support matrix the backend installer cards print (✓ yes,
          // ◐ partial, ✗ none). Every vendor among the cards this service
          // runs on is lit bright in its colour; the rest stay in colour
          // but muted.
          <span className="flex shrink-0 items-center gap-1.5">
            <span className="flex items-center gap-1">
              {(['nvidia', 'amd', 'intel', 'cpu'] as const)
                .filter((k) => perfVendorSupport[k])
                .map((k) => {
                  const lvl = perfVendorSupport[k];
                  const isActive = perfVendors.includes(k);
                  const v = VENDOR_CHIP[k];
                  return (
                    <span key={k}
                      title={`${v.label}: ${lvl === 'yes' ? t('vendorChipYes') : lvl === 'partial' ? t('vendorChipPartial') : t('vendorChipNone')}`}
                      className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${isActive ? v.on : v.off}`}>
                      {v.label} {lvl === 'yes' ? '✓' : lvl === 'partial' ? '◐' : '✗'}
                    </span>
                  );
                })}
            </span>
          </span>
        )}
        {perfSelected.length > 0 && (
          <span className="rounded bg-primary/15 px-1 text-[10px] font-medium text-primary">{perfSelected.length}</span>
        )}
        {perfSelected.length > 0 && perfBaselineOn && (
          <span title={t('sd.perfBaselineNote')}
            className="rounded bg-emerald-500/15 px-1 text-[10px] font-medium text-emerald-500">{t('sd.perfDefaultTag')}</span>
        )}
        {perfValue.length > 0 && !perfOpen && (
          <button type="button" disabled={perfSaving} onClick={(e) => { e.stopPropagation(); savePerfArms([]); }}
            className="text-[10px] text-muted-foreground underline-offset-2 hover:underline">
            {t('sd.perfClear')}
          </button>
        )}
        {/* Defaults rides the Flags/Options header (user placement) — it still
            clears the WHOLE option stack, the title/hover note says so.
            stopPropagation or its click also toggles the panel. */}
        <span className="ml-auto" onClick={(e) => e.stopPropagation()}>
          <Button
            size="sm"
            variant="ghost"
            className="h-6 gap-1 px-2 text-[11px] text-muted-foreground hover:text-foreground"
            onClick={handleResetDefaults}
            disabled={resetSaving}
            title={t('sd.defaultsNote')}
          >
            <RotateCcw className="h-3 w-3" />
            {resetSaving ? t('sd.setting') : t('sd.defaultsBtn')}
          </Button>
        </span>
      </div>
      {perfOpen && (
        <div className="flex max-h-[260px] flex-col gap-1 overflow-y-auto pr-0.5">
          {(() => {
            // Vendor baseline rows float to the top, in baseline order; the
            // rest keep the catalog's impact order.
            const arms = perfPresets.filter((p) => p.id !== 'default');
            const ordered: typeof arms = [];
            for (const id of perfDefaults) { const p = arms.find((a) => a.id === id); if (p) ordered.push(p); }
            for (const p of arms) if (!perfDefaults.includes(p.id)) ordered.push(p);
            return ordered.map((p) => {
              const idx = perfSelected.indexOf(p.id);
              const on = idx >= 0;
              return (
                <div key={p.id} role="button" tabIndex={0} title={p.note || undefined}
                  onClick={() => !perfSaving && togglePerfArm(p.id)}
                  onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') togglePerfArm(p.id); }}
                  className={`flex w-full shrink-0 cursor-pointer items-center gap-1.5 rounded-md border px-2 py-1 text-xs ${on ? (perfBaselineOn ? 'border-emerald-500/40 bg-emerald-500/10' : 'border-primary/50 bg-primary/10') : 'border-input bg-transparent hover:bg-accent/40'}`}>
                  <span className={`flex h-4 w-4 shrink-0 items-center justify-center rounded text-[10px] font-mono ${on ? (perfBaselineOn ? 'bg-emerald-600 text-white' : 'bg-primary text-primary-foreground') : 'bg-muted text-muted-foreground'}`}>
                    {on ? idx + 1 : '+'}
                  </span>
                  <span className="flex-1 truncate">{p.label}</span>
                  {perfDefaults.includes(p.id) && (
                    <span title={t('sd.perfBaselineNote')} className="shrink-0 rounded bg-transparent px-1 text-[9px] text-emerald-500 ring-1 ring-emerald-500/40">{t('sd.perfDefaultTag')}</span>
                  )}
                  {p.cpu_mode === 'cpu' && (
                    <span className="shrink-0 rounded bg-transparent px-1 text-[9px] text-amber-500 ring-1 ring-amber-500/40">{t('sd.flagsCpuTag')}</span>
                  )}
                  {p.cpu_mode === 'hybrid' && (
                    <span className="shrink-0 rounded bg-transparent px-1 text-[9px] text-sky-500 ring-1 ring-sky-500/40">{t('sd.flagsHybridTag')}</span>
                  )}
                  {on && (
                    <span className="flex shrink-0 gap-0.5">
                      <span role="button" tabIndex={0} onClick={(e) => { e.stopPropagation(); movePerfArm(p.id, -1); }}
                        className="px-0.5 text-muted-foreground hover:text-foreground">▲</span>
                      <span role="button" tabIndex={0} onClick={(e) => { e.stopPropagation(); movePerfArm(p.id, 1); }}
                        className="px-0.5 text-muted-foreground hover:text-foreground">▼</span>
                    </span>
                  )}
                </div>
              );
            });
          })()}
          <div role="button" tabIndex={0} title={t('sd.perfEngineOnlyNote')}
            onClick={() => !perfSaving && toggleEngineOnly()}
            onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') toggleEngineOnly(); }}
            className={`flex w-full shrink-0 cursor-pointer items-center gap-1.5 rounded-md border px-2 py-1 text-xs ${perfEngineOnly ? 'border-primary/50 bg-primary/10' : 'border-dashed border-input bg-transparent hover:bg-accent/40'}`}>
            <span className={`flex h-4 w-4 shrink-0 items-center justify-center rounded text-[10px] font-mono ${perfEngineOnly ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground'}`}>
              {perfEngineOnly ? '–' : '+'}
            </span>
            <span className="flex-1 truncate">{t('sd.perfEngineOnly')}</span>
          </div>
        </div>
      )}
      <p className="text-xs text-muted-foreground">
        {perfEngineOnly
          ? (perfOpen ? t('sd.perfEngineOnlyNote') : t('sd.flagsNoneOn'))
          : perfSelected.length > 0
            ? perfSelected.map((id) => perfPresets.find((p) => p.id === id)?.label || id).join(' → ') + '. ' + (perfBaselineOn ? t('sd.perfBaselineNote') : t('sd.perfNote'))
            : (perfOpen ? '' : t('sd.flagsNoneOn'))}
      </p>
    </div>
  ) : null;

  // 'This machine' readout — the backend's measured hardware profile plus the
  // card(s) THIS service sits on. It sets nothing; it is the measurement the
  // %VRAM / Memory / KV / Context controls above it are read against. Rendered
  // as the footer of both backend branches (loader-agnostic by design: RAM,
  // card memory, capacity, CPU are machine facts, and every branch's card
  // selection means 'this service runs on these cards'), so the two branches
  // can't drift. One flowing paragraph with an inline label (not a heading +
  // bullets) to keep the cards tight, and no padding of its own — the parent's
  // small rhythm is enough.
  const hwFitBlock = fitHw ? (
    <p className="text-[10px] leading-snug text-muted-foreground">
      <span className="font-medium text-foreground/75">{t('sd.hwFitLabel')}</span>
      {' — '}
      {fitHw.checked
        ? t('sd.hwFitMachine', {
            ram: fitHw.ram_gb,
            vram: fitHw.vram_gb,
            cards: fitHw.cards.length,
            cap: fitHw.capacity_gb,
          })
        : t('sd.hwFitUnknown')}
      {' '}
      {t('sd.hwFitCards', { list: fitCards })}
      {' · '}
      {fitHw.cpu.model ? `${fitHw.cpu.model} · ${fitHw.cpu.threads}` : `${fitHw.cpu.threads} threads`}
      {fitHw.cpu.avx2 === false ? ` — ${t('sd.hwFitNoAvx2')}` : ''}
    </p>
  ) : null;

  // 'Defaults' — one small button clearing every dial on the card (VRAM %,
  // context, KV, offload, perf arms, Strata memory) back to the engine's
  // own defaults. Normally it rides the Flags/Options header row (user
  // placement); this standalone row is the fallback for when that panel
  // isn't rendered, so the button is never missing.
  const defaultsRow = (
    <div className="flex justify-end pb-1">
      <Button
        size="sm"
        variant="ghost"
        className="h-6 gap-1 px-2 text-[11px] text-muted-foreground hover:text-foreground"
        onClick={handleResetDefaults}
        disabled={resetSaving}
        title={t('sd.defaultsNote')}
      >
        <RotateCcw className="h-3 w-3" />
        {resetSaving ? t('sd.setting') : t('sd.defaultsBtn')}
      </Button>
    </div>
  );

  return (
    // Tighter vertical rhythm than the Card defaults (py-4 / gap-4): the card
    // had slack above the title and below the last control, and the width was
    // already right. The running state is now carried by the card itself —
    // green border plus a faint green ring, matching the green status dot in
    // the title — so the Running/Stopped badge could go.
    <Card
      className={`gap-2 py-2 ${
        isRunning
          ? 'border-emerald-500/60 ring-1 ring-emerald-500/25'
          : 'border border-border/50'
      } ${collapsed ? 'min-h-[91px]' : ''}`}
      style={collapsed && collapsedMinH ? { minHeight: collapsedMinH } : undefined}
    >
      {/* Pin the collapsed content: the header gets the same fixed-height zone
          in BOTH states, with its three rows centered inside it. Collapsed the
          card is that height, so the content sits vertically centered instead
          of hugging the top; expanded, the zone is unchanged, so nothing
          shifts when the body appears below it. */}
      <CardHeader className="gap-1.5"
        style={collapsedMinH ? { minHeight: Math.max(collapsedMinH - 16, 0), alignContent: 'center' } : undefined}>
        <CardTitle className="relative flex items-center gap-2">
          {/* The name is the switcher: one click lists every configured service
              (searchable), picking one refills this card. Replaces the
              standalone "Service:" select that used to sit above the card. */}
          {services && onServiceChange ? (
            <ServiceNamePicker
              services={services}
              activeKey={serviceKey}
              onSelect={(k) => {
                try { localStorage.removeItem(`dashboard.svcCollapsed.${k}`); } catch {}
                onServiceChange?.(k);
              }}
            />
          ) : (
            <span className={`text-base font-bold font-display tracking-tight ${isRunning ? 'text-foreground' : 'text-muted-foreground/70'}`}>
              {service.name}
            </span>
          )}
          {/* The dead space between the picker and the chevron toggles too —
              a click just left of the expand button should do what it looks
              like it does. Invisible flex-1 hit zone; the chevron stays the
              keyboard-reachable control (tabIndex -1 avoids a second tab stop). */}
          <button
            type="button"
            tabIndex={-1}
            onClick={toggleCollapsed}
            title={collapsed ? t('ui.expandCard') : t('ui.collapseCard')}
            aria-label={collapsed ? t('ui.expandCard') : t('ui.collapseCard')}
            className="self-stretch -my-1 -ml-2 flex-1 cursor-pointer"
          />
          {/* Expand chevron rides the same line as the picker but floats in
              the card's right padding (right:-8): the picker is 370px and
              the row only has 395, so inline placement would collide. */}
          <button
            type="button"
            onClick={toggleCollapsed}
            title={collapsed ? t('ui.expandCard') : t('ui.collapseCard')}
            className="absolute right-[-8px] top-1/2 -translate-y-1/2 shrink-0 p-1 text-muted-foreground hover:text-foreground transition-colors"
          >
            <ChevronDown className={`h-4 w-4 transition-transform ${collapsed ? '' : 'rotate-180'}`} />
          </button>
        </CardTitle>
        {/* No separate "Model:" line while collapsed: the picker row above
            already prints the selected service's backend + model file, so a
            second copy of the name was just noise. */}
        {/* Actions live on ONE line: Start/Stop, the chat harness picker,
            Logs, Benchmark and the live context readout, in that order —
            Remove pinned to the far right (ml-auto) so a stray click next
            to the control you use most can't delete a running service.
            flex-wrap is only the safety valve for a very narrow card
            column. */}
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            size="sm"
            variant={isRunning ? 'destructive' : 'default'}
            className="h-6 gap-1 px-2 text-[11px] font-semibold"
            onClick={isRunning ? handleStop : handleStartClick}
            disabled={isLoading || service.model_loading}
          >
            {service.model_loading ? <Loader2 className="h-3 w-3 animate-spin" /> :
              isRunning ? <Square className="h-3 w-3" /> : <Play className="h-3 w-3" />}
            {service.model_loading ? t('sd.modelLoading') : isRunning ? t('sd.stop') : t('sd.start')}
          </Button>
          {/* Which chat app the sidebar Chat button opens for this service.
              Hermes is always first (recommended default); installed
              experimental harnesses follow. Hidden when nothing else is
              installed so cards stay compact. */}
          {harnessOptions.length > 0 && (
            <CustomSelect
              value={chatHarness}
              onChange={(v) => setChatHarness(v)}
              disabled={harnessSaving}
              title={t('sd.chatHarnessHint')}
              className="w-28 shrink-0"
              triggerClassName="h-6 w-full shrink-0 border border-border bg-background text-[11px]"
              items={[
                { value: 'hermes', label: 'Hermes' },
                ...harnessOptions.map((o) => ({ value: o.kind, label: o.label })),
              ]}
            />
          )}
          <Button
            size="sm"
            variant="outline"
            className="h-6 gap-1 px-2 text-[11px]"
            onClick={() => onViewLogs(serviceKey, service.name)}
            title={t('sd.logs')}
          >
            <FileText className="h-3 w-3" />
            {t('sd.logs')}
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="h-6 gap-1 px-2 text-[11px]"
            onClick={() => setBenchOpen(true)}
            disabled={isLoading || !isRunning}
            title={!isRunning ? t('sd.benchNeedRunning') : collapsed ? t('sd.benchmark') : undefined}
          >
            <Gauge className="h-3 w-3" />
            {t('sd.benchmark')}
          </Button>
          {/* Live context window — the number the engine actually serves
              with, so a wrong slider or a silently-clamped KV cache is
              visible at a glance. Shown collapsed too (per request) — the
              action row simply wraps to a second line while collapsed
              instead of shrinking buttons to icons. */}
          <span className="text-[11px] text-muted-foreground whitespace-nowrap" title={t('sd.contextHint')}>
            {t('sd.context')}: <span className="font-mono text-foreground">{typeof service.context === 'number' ? service.context.toLocaleString('en-US') : '—'}</span>
          </span>
          {/* The per-card Remove button is GONE (user, 2026-12-11): it sat
              in the action row right beside Start/Stop. Removing cards now
              happens once, from the header's "Remove Service" button
              (components/dashboard/remove-service-dialog.tsx). */}
        </div>
      </CardHeader>

      {!collapsed && (
      <CardContent className="space-y-2.5">
        <div className="grid grid-cols-2 gap-2 text-xs">
          <div className="flex items-center gap-1 text-muted-foreground">
            <span>{t('sd.port')}</span>
            <span className="font-mono text-foreground">{service.port}</span>
          </div>
          <div className="flex items-center gap-1 text-muted-foreground">
            <HardDrive className="h-3 w-3" />
            <span>{t('sd.gpu')}</span>
            <span className="font-mono text-foreground">
              {service.gpu_managed_by_lmstudio ? 'LM Studio' : service.gpus.join(', ')}
            </span>
          </div>
          {loader && (
            <div className="flex items-center gap-1 text-muted-foreground">
              <span>{t('sd.backend')}</span>
              <span className="font-mono text-foreground">{loader.name}</span>
            </div>
          )}
          {(service.full_name || service.model) && (
            <div className="flex items-center gap-1 text-muted-foreground">
              <span>{t('sd.model')}</span>
              <span className="font-mono text-foreground">{service.full_name || service.model}</span>
            </div>
          )}
          {isRunning && !service.gpu_managed_by_lmstudio && (
            <>
              {/* Two plain grid cells: PID under Port (col 1), the
                  start date+time+uptime under Backend/Model (col 2) — so the
                  Started block begins at the same x as the Model value above
                  it, instead of floating off the right edge. */}
              <div className="flex items-center gap-1 text-muted-foreground text-[10px]">
                <span>{t('sd.pid')}</span>
                <span className="font-mono text-foreground">{service.pid}</span>
              </div>
              <div className="flex flex-wrap items-center gap-1 text-muted-foreground text-[10px]">
                <span>{t('sd.started')}</span>
                <span className="font-mono">{service.uptime}</span>
                {service.uptime_seconds !== undefined && (
                  <span className="font-mono text-foreground">
                    ({formatUptime(service.uptime_seconds)})
                  </span>
                )}
              </div>
              {service.phase && (
                // Up but not answering yet: the container says in its own log
                // whether it is pulling tens of GB, checking files it already
                // has, tuning itself for these cards, or waiting on the
                // network. Without this the card just glows green while an
                // 84 GB download or a 20 minute tuning pass crawls along,
                // which reads as a hang — and stopping it throws the work away.
                <div className="flex items-center gap-1 col-span-2 items-start text-[10px] text-muted-foreground">
                  <Loader2 className="h-3 w-3 mt-[1px] animate-spin" />
                  <span>{phaseText(t, service.phase)}</span>
                </div>
              )}
            </>
          )}
        </div>

        {/* Control stack, top to bottom: which card(s) the service runs on,
            then the Perf arms (flag choice is a hardware decision made right
            under the card pick), then the %VRAM budget, then KV cache
            quantization, then the Context Window slider at the bottom — the
            lower controls are computed from the upper ones, so they read in
            cause-then-effect order. (Logs and Benchmark live on
            the action line under the name, so there is no second header row.)
            The KV strip is one shared fragment (kvStrip) rendered by both
            backend branches instead of a copy per branch. */}
        <div className="pt-1 border-t border-border/50">
          {!perfSupported && defaultsRow}
          {loaderKey === 'lmstudio' ? (
            // LM Studio branch: card selection, the shared perf strip, then
            // the %VRAM fit budget, the shared KV strip, the context slider,
            // and 'This machine' as the footer. space-y-1 matches the other branch's tightened rhythm.
            <div className="space-y-1">
              {/* GPU selector (LM Studio) — same card picker as the other
                  backends, but the multi-card options follow the app's own
                  hardware gating: NVIDIA (CUDA) offers even split / priority
                  order / tensor parallelism, AMD (ROCm) even split only. The
                  selection pins the model (disabledGpus in the app's
                  hardware-config.json) — applies on next start. */}
              {!service.gpu_managed_by_lmstudio && availableGpus.length > 0 && (
                <div className="space-y-1.5 pb-1">
                  <div className="space-y-1">
                    <label className="text-sm font-medium">{t('sd.cardsLabel')}</label>
                    {/* Full card width at the model selector's size (h-9,
                        text-sm) — same tier of control as the picker above. */}
                    <CustomSelect
                      value={cardSelValue}
                      disabled={gpusSaving}
                      onChange={(v) => handleLmCards(v)}
                      triggerClassName="h-9 w-full min-w-0 border border-input bg-transparent text-sm"
                      menuClassName="w-full"
                      items={[
                        ...(cardSelValue === 'custom'
                          ? [{ value: 'custom', label: savedGpus.length > 0
                              ? `${savedGpus.slice().sort((a, b) => a - b).join('+')}${t('sd.cardsSavedSuffix')}`
                              : t('sd.cardsNone') }]
                          : []),
                        ...cardCombos.map((c) => ({
                          value: `combo:${comboKey(c)}`,
                          label: c.length === 1
                            ? t('sd.cardOpt1', { index: c[0], name: pickerGpus.find((g) => g.index === c[0])?.name || c[0] })
                            : t('sd.cardOptSplit', { n: c.length, combo: c.join('+') }),
                        })),
                      ]}
                    />
                    <p className="text-xs text-muted-foreground">{t('sd.appliesNext')}</p>
                  </div>
                  {savedGpus.length > 1 && lmVendor === 'nvidia' && (
                    <>
                      <div className="space-y-1">
                        <label className="text-sm font-medium">{t('sd.lmStratLabel')}</label>
                        <CustomSelect
                          value={lmStrategy}
                          disabled={gpusSaving}
                          onChange={(v) => handleLmStrategy(v as LmStrategy)}
                          triggerClassName="h-9 w-full min-w-0 border border-input bg-transparent text-sm"
                          menuClassName="w-full"
                          items={[
                            { value: 'evenly', label: t('sd.lmStratEven') },
                            { value: 'priorityOrder', label: t('sd.lmStratPriority') },
                            { value: 'tensor', label: t('sd.lmStratTensor') },
                          ]}
                        />
                      </div>
                      {lmStrategy === 'priorityOrder' && lmPriority.length > 1 && (
                        <div className="flex flex-wrap items-center gap-1.5 pl-5">
                          <span className="text-xs text-muted-foreground">{t('sd.lmOrder')}</span>
                          {lmPriority.map((g, i) => (
                            <span key={g} className="flex items-center gap-1 rounded-md border border-input px-1.5 py-0.5 text-xs font-mono">
                              <button
                                type="button"
                                disabled={i === 0 || gpusSaving}
                                onClick={() => moveLmPriority(i, -1)}
                                className="disabled:opacity-40"
                              >
                                ↑
                              </button>
                              [{g}] {pickerGpus.find((x) => x.index === g)?.name || g}
                              <button
                                type="button"
                                disabled={i === lmPriority.length - 1 || gpusSaving}
                                onClick={() => moveLmPriority(i, 1)}
                                className="disabled:opacity-40"
                              >
                                ↓
                              </button>
                            </span>
                          ))}
                        </div>
                      )}
                      <p className="text-xs text-muted-foreground">
                        {lmStrategy === 'tensor'
                          ? t('sd.lmStratNoteTensor')
                          : lmStrategy === 'priorityOrder'
                            ? t('sd.lmStratNotePriority')
                            : t('sd.lmStratNoteEven')}
                      </p>
                    </>
                  )}
                  {savedGpus.length > 1 && lmVendor !== 'nvidia' && (
                    <p className="text-xs text-muted-foreground">
                      {t('sd.lmRocmNote')}
                    </p>
                  )}
                  {savedGpus.length === 1 && (
                    <p className="text-xs text-muted-foreground">
                      {t('sd.lmPinnedNote')}
                    </p>
                  )}
                </div>
              )}
              {/* Perf arms sit directly under card selection: which flags the
                  engine gets is a per-card-hardware choice, and the VRAM /
                  KV / context trio below is computed around whatever loads. */}
              {perfStrip}
              {/* %VRAM here is a FIT BUDGET, not an engine flag: llama.cpp
                  has no VRAM clamp (it auto-fits and spills to RAM), so Set
                  persists the budget + the linked context, and the estimate
                  below reports what fits that budget. The full text rides on a
                  hover pop-out from the label instead of a printed paragraph. */}
              <div className="flex items-center gap-2">
                <HoverNote
                  label={t('sd.vramPctLabel')}
                  text={t('sd.lmFitNote', { scope: savedGpus.length > 1 ? t('sd.vramScopePooled') : t('sd.vramScopeCard'), tail: savedGpus.length > 1 ? t('sd.vramUnevenTail') : '' })}
                />
                <input
                  type="number"
                  min={0}
                  max={97}
                  value={hermesContext ?? 97}
                  onChange={(e) => {
                    const pct = Math.min(97, parseInt(e.target.value) || 0);
                    setHermesContext(pct);
                    // Link the context slider: the same equation the estimate
                    // uses — (budget - model - overhead) / bytes-per-KV-token,
                    // snapped to the slider's 5K step.
                    if (estimateInfo) {
                      const kvGb = (pct / 100) * estimateInfo.total_vram_gb - estimateInfo.model_size_gb - estimateInfo.overhead_gb;
                      const ctx = Math.floor(kvGb * 1024**3 / estimateInfo.kv_per_token_bytes / 1024) * 1024;
                      setContextLength(Math.max(30000, Math.min(260000, Math.round(ctx / 5000) * 5000)));
                    }
                  }}
                  className="flex h-9 w-28 rounded-md border border-input bg-transparent px-3 py-1 text-sm font-mono"
                />
                <Button
                  size="sm"
                  variant="outline"
                  onClick={handleSetLmContext}
                  disabled={hermesCtxLoading || contextLength === null}
                >
                  {hermesCtxLoading ? t('sd.setting') : t('sd.set')}
                </Button>
              </div>
              {/* The cap note used to print here; it now rides on the %VRAM label's
                  hover pop-out. KV strip, context slider — 'This machine' is the
                  footer at the bottom of the card. */}
              {kvStrip}
              {/* Context Window: the four notes that used to print under the
                  slider (range, Hermes 60K floor, the max that fits the current
                  %VRAM budget, RoPE support) now live in a hover pop-out on the
                  label. The amber over-budget warning stays inline on purpose —
                  it's a warning, not documentation. */}
              <div className="flex items-center justify-between">
                <HoverNote
                  label={
                    <>
                      {t('sd.ctxLenLabel')}
                      <span className="ml-1.5 text-[10px] font-normal text-muted-foreground/80">{t('sd.ctxDynamic')}</span>
                    </>
                  }
                  text={
                    <>
                      {t('sd.ctxSizeNote')}
                      <br />
                      {t('sd.hermesCtxMin')}
                      <br />
                      {t('sd.ropeYarnNote')}
                    </>
                  }
                />
                <span className="text-sm font-mono text-muted-foreground">
                  {(contextLength ?? 60000).toLocaleString()}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <input
                  type="range"
                  min={30000}
                  max={260000}
                  step={5000}
                  value={contextLength ?? 60000}
                  onChange={(e) => setContextLength(parseInt(e.target.value))}
                  className="flex-1 h-2 bg-secondary rounded-lg cursor-pointer"
                />
                <Button
                  size="sm"
                  variant="outline"
                  onClick={handleSetContextLength}
                  disabled={contextLoading || contextLength === null}
                >
                  {contextLoading ? 'Setting…' : 'Set'}
                </Button>
              </div>
              {contextLength != null && estimatedMaxCtx != null && contextLength > estimatedMaxCtx && (
                <p className="text-xs text-amber-500">
                  {t('sd.ctxExceeds', { k: (contextLength / 1000).toFixed(1), max: (estimatedMaxCtx / 1000).toFixed(1) })}
                </p>
              )}
              {hwFitBlock}
            </div>
          ) : (
            // Everything else (vLLM / Paiton / Radiance / llama.cpp): card
            // selection, then the %VRAM slider, the shared KV strip, then the
            // context slider.
            // space-y-1 (4px) is deliberate: the section blocks below carry
            // their own small pt, and 8px here stacked on top of it left
            // visible gaps between 'This machine', Memory & CPU, KV and the
            // Context slider.
            <div className="space-y-1">
              {/* Which card(s) the service runs on (Radiance / vLLM / Paiton /
                  llama.cpp / Strata). The context max below depends on the selection,
                  so the switch lives here too — each card individually, plus
                  2 / 3 / 4 cards (first N in index order), n cards = TPn for
                  radiance and vLLM (applies on start). Paiton: single cards
                  only — its launchers run one card per server. llama.cpp:
                  the default layer split pipelines across the selected cards.
                  Strata: the extra card is a helper, not a second rank, so its
                  label names the main card (the biggest one) instead of a tp. */}
              {(loaderKey === 'radiance' || loaderKey === 'vllm' || loaderKey === 'paiton' || loaderKey === 'llama_cpp' || loaderKey === 'strata') && availableGpus.length > 0 && (
                <div className="space-y-1 pb-1">
                  <label className="text-sm font-medium">{t('sd.cardsLabel')}</label>
                  {/* Full card width at the model selector's size (h-9, text-sm):
                      the picker above is the widest control on the card, so a
                      narrower/shorter select here read as a different tier of
                      control. Label on its own line, note below the field. */}
                  <CustomSelect
                    value={cardSelValue}
                    disabled={gpusSaving}
                    onChange={(v) => handleRadianceCards(v)}
                    triggerClassName="h-9 w-full min-w-0 border border-input bg-transparent text-sm"
                    menuClassName="w-full"
                    items={[
                      ...(cardSelValue === 'custom'
                        ? [{ value: 'custom', label: t('sd.cardOptCustom', { combo: savedGpus.slice().sort((a, b) => a - b).join('+') }) }]
                        : []),
                      ...cardCombos.map((c) => ({
                        value: `combo:${comboKey(c)}`,
                        label: c.length === 1
                          ? t('sd.cardOpt1', { index: c[0], name: pickerGpus.find((g) => g.index === c[0])?.name || c[0] })
                          : loaderKey === 'strata'
                            ? t('sd.cardOptStrata', {
                                main: pickerGpus.find((g) => g.index === strataMain(c))?.name || strataMain(c),
                                rest: c.filter((g) => g !== strataMain(c)).sort((a, b) => a - b).join('+'),
                              })
                            : loaderKey === 'llama_cpp'
                              ? t('sd.cardOptPipeline', { n: c.length, combo: c.join('+') })
                              : (c.length === pickerIdx.length && pickerGpus.length === availableGpus.length)
                                ? t('sd.cardOptAll', { combo: c.join('+'), tp: c.length })
                                : t('sd.cardOptTP', { n: c.length, combo: c.join('+'), tp: c.length }),
                      })),
                    ]}
                  />
                  <p className="text-xs text-muted-foreground">{t('sd.appliesNext')}</p>
                </div>
              )}
              {/* Perf arms right under card selection (same as the other
                  branch): flags first, then the VRAM / KV / context trio. */}
              {perfStrip}
              {/* %VRAM: the share of the card the engine is allowed to claim.
                  Strata has no such knob — it sizes itself against the selected
                  cards and the RAM budget below — so the row is hidden there
                  instead of sitting on the card doing nothing. */}
              {loaderKey !== 'strata' && (
              <div className="flex items-center gap-2">
                <HoverNote
                  label={t('sd.vramPctLabel')}
                  text={`${loaderKey === 'radiance'
                    ? t('sd.vramNoteRadiance')
                    : loaderKey === 'vllm'
                      ? t('sd.vramNoteVllm')
                      : loaderKey === 'paiton'
                        ? t('sd.vramNotePaiton')
                        : t('sd.vramNoteDefault')} ${t('sd.vramCapped97')}`}
                />
                <input
                  type="number"
                  min={0}
                  max={97}
                  value={hermesContext ?? 97}
                  onChange={(e) => {
                    const pct = Math.min(97, parseInt(e.target.value) || 0);
                    setHermesContext(pct);
                    // Sync the context slider: exact mapping (model size +
                    // overhead are fixed offsets, so pct -> context is not linear)
                    if (estimateInfo) {
                      if (estimateInfo.tp_options?.length) {
                        // Multi-card backends (radiance / vLLM) claim one
                        // UNIFORM value on the selected card(s) — the
                        // smallest sets it (never the big card's share, never
                        // the sum) — tp splits weights + KV across ranks, and
                        // per rank the engine spends a fixed overhead before
                        // any token. Same model the estimate endpoint uses —
                        // keep in sync. Budget the option that matches the
                        // split the card will actually start with: same tp,
                        // and — for single-card backends like Paiton, where
                        // every option is tp=1 — the same bottleneck card.
                        const opt = estimateInfo.tp_options.find((o) => o.tp === estimateInfo.tp && o.bottleneck_gpu === estimateInfo.bottleneck_gpu)
                          ?? estimateInfo.tp_options.find((o) => o.tp === estimateInfo.tp)
                          ?? estimateInfo.tp_options[0];
                        const minVram = Math.min(...opt.per_gpu.map((p) => p.vram_gb));
                        const claim = (pct / 100) * minVram;
                        const ovh = Math.max(estimateInfo.overhead_floor_gb ?? 2.5, claim * (estimateInfo.overhead_frac ?? 0.18));
                        const kvFixed = opt.per_gpu[0].kv_fixed_gb ?? 0;
                        const headroom = claim - (opt.tp > 1 ? estimateInfo.model_size_gb / opt.tp : estimateInfo.model_size_gb) - ovh - kvFixed;
                        const ctx = Math.floor(headroom * 1024**3 / (estimateInfo.kv_per_token_bytes / opt.tp) / 1024) * 1024;
                        setMaxModelLen(Math.max(2048, Math.min(ctxMax, Math.max(0, ctx))));
                      } else {
                        const kvGb = (pct / 100) * estimateInfo.total_vram_gb - estimateInfo.model_size_gb - estimateInfo.overhead_gb;
                        const ctx = Math.floor(kvGb * 1024**3 / estimateInfo.kv_per_token_bytes / 1024) * 1024;
                        setMaxModelLen(Math.max(2048, Math.min(ctxMax, Math.max(0, ctx))));
                      }
                    } else {
                      const maxCtx = estimatedMaxCtx ?? 262144;
                      const ctx = Math.round((pct / 100) * maxCtx / 1024) * 1024;
                      setMaxModelLen(Math.max(2048, Math.min(maxCtx, ctx)));
                    }
                  }}
                  className="flex h-9 w-28 rounded-md border border-input bg-transparent px-3 py-1 text-sm font-mono"
                />
                <Button
                  size="sm"
                  variant="outline"
                  onClick={handleSetHermesContext}
                  disabled={hermesCtxLoading || hermesContext === null}
                >
                  {hermesCtxLoading ? t('sd.setting') : t('sd.set')}
                </Button>
              </div>
              )}
              {/* CPU expert offload (vLLM only) — for models bigger than the
                  card. N GB of weights stay pinned in system RAM and the
                  engine streams the few active MoE experts over PCIe per
                  token. 0 = everything on the card (engine default); the
                  number must fit in FREE RAM and stay pinned, so free the
                  ramdisk first. Applies on next start. */}
              {loaderKey === 'vllm' && (
                <div className="flex items-center gap-2">
                  <HoverNote label={t('sd.offloadLabel')} text={t('sd.offloadNote')} />
                  <input
                    type="number"
                    min={0}
                    max={512}
                    value={offloadGb}
                    onChange={(e) => setOffloadGb(Math.max(0, Math.min(512, parseInt(e.target.value) || 0)))}
                    className="flex h-9 w-28 rounded-md border border-input bg-transparent px-3 py-1 text-sm font-mono"
                  />
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={handleSetOffload}
                    disabled={offloadSaving}
                  >
                    {offloadSaving ? t('sd.setting') : t('sd.set')}
                  </Button>
                </div>
              )}
              {/* The cap note used to print here; it now rides on the %VRAM
                  label's hover pop-out. 'This machine' moved to the card's
                  footer, below the context slider. */}
              {/* Strata only: where the model actually lives. A big mixture of
                  experts never fits on the cards, so Strata pins part of it in
                  RAM and only reads the rest from the file when that RAM budget
                  runs short — which is exactly the difference between our fast
                  container runs and the ones that stalled for a minute waiting
                  for memory. Empty / 0 hands the decision to Strata's own sizing
                  rules. Nothing here moves a running container: the settings are
                  baked as `-e` lines when the start script is regenerated. */}
              {loaderKey === 'strata' && (
                <div className="space-y-1.5 pt-0.5">
                  <HoverNote label={t('sd.strataMemoryLabel')} text={t('sd.strataMemoryNote')} />
                  <div className="grid grid-cols-2 gap-x-3 gap-y-1.5">
                    {STRATA_NUMBERS.map((f) => (
                      <label key={f.key} className="flex flex-col gap-1" title={f.title}>
                        <span className="text-[10px] text-muted-foreground">{f.label}</span>
                        <input
                          type="number"
                          min={0}
                          value={strataValue(f.key)}
                          placeholder={t('sd.strataAuto')}
                          disabled={strataSaving}
                          onChange={(e) => setStrataForm((prev) => ({ ...prev, [f.key]: e.target.value }))}
                          className="h-6 w-full min-w-0 rounded-md border border-input bg-transparent px-2 text-[11px] font-mono"
                        />
                      </label>
                    ))}
                    {/* The number grid has an odd count, so the cell beside the
                        last field ('Keep off the card') is empty — the Set
                        button lives there now, right where the row it saves
                        ends, instead of on its own line under the grid. */}
                    <div className="flex flex-col gap-1">
                      {/* Invisible label of the same line-height keeps the
                          button exactly level with the inputs in the grid. */}
                      <span className="invisible text-[10px]">.</span>
                      <div className="flex items-center gap-2">
                        <Button
                          size="sm"
                          className="h-6 shrink-0 gap-1 px-2 text-[11px]"
                          onClick={applyStrataNumbers}
                          disabled={strataSaving}
                        >
                          {strataSaving ? t('sd.setting') : t('sd.set')}
                        </Button>
                        <span className="text-[10px] leading-tight text-muted-foreground">{t('sd.strataEmptyAuto')}</span>
                      </div>
                    </div>
                  </div>
                  {/* Multi-card only: per-card keep-free floors. The engine
                      has one reserve number for every card, so the smallest
                      entry becomes that flag and each bigger card gets its
                      difference claimed by a holder at container start —
                      the engine sizes around the VRAM actually free at load,
                      so the hold lands as an extra floor on that card only. */}
                  {strataCardGpus.length > 1 && (
                    <div
                      className="flex flex-wrap items-center gap-x-2 gap-y-1 pt-0.5"
                      title={t('sd.strataVramCardsNote')}
                    >
                      <span className="text-[10px] text-muted-foreground">{t('sd.strataVramCards')}</span>
                      {strataCardGpus.map((g, i) => (
                        <span key={i} className="flex items-center gap-1">
                          <span className="text-[10px] font-mono text-muted-foreground">#{g}</span>
                          <input
                            type="number"
                            min={0}
                            value={strataValue(`vrc${i}`)}
                            placeholder={t('sd.strataBase')}
                            disabled={strataSaving}
                            onChange={(e) => setStrataForm((prev) => ({ ...prev, [`vrc${i}`]: e.target.value }))}
                            className="h-6 w-16 min-w-0 rounded-md border border-input bg-transparent px-2 text-[11px] font-mono"
                          />
                        </span>
                      ))}
                    </div>
                  )}
                  <div className="grid grid-cols-2 gap-x-3 gap-y-1.5">
                    {([
                      { key: 'drafting', label: t('sd.strataDrafting'), note: t('sd.strataDraftingNote'), dflt: 'auto', options: ['auto', 'mtp', 'dflash2', 'off'] },
                      { key: 'tune', label: t('sd.strataTune'), note: t('sd.strataTuneNote'), dflt: 'quick', options: ['auto', 'quick', 'thorough', 'skip'] },
                      { key: 'parallel', label: t('sd.strataStreams'), note: t('sd.strataStreamsNote'), dflt: 'auto', options: ['auto', '1', '2', '3', '4', '6', '8'] },
                      { key: 'vision', label: t('sd.strataVision'), note: t('sd.strataVisionNote'), dflt: 'on', options: ['on', 'off', 'gpu', 'cpu'] },
                    ] as const).map((f) => (
                      <div key={f.key} className="flex flex-col gap-1" title={f.note}>
                        <span className="text-[10px] text-muted-foreground">{f.label}</span>
                        <CustomSelect
                          value={strataValue(f.key) || f.dflt}
                          disabled={strataSaving}
                          onChange={(v) => setStrataChoice(f.key, v)}
                          triggerClassName="h-6 w-full min-w-0 border border-input bg-transparent text-[11px] px-1.5"
                          items={f.options.map((o) => ({ value: o, label: o === 'auto' ? t('sd.strataAuto') : o }))}
                        />
                      </div>
                    ))}
                  </div>
                </div>
              )}
              {/* KV cache strip — sits directly above the Context slider here
                  because the quantization chosen here sets how much context
                  actually fits (the same coupling the two sliders share). */}
              {kvStrip}
              {/* Max model length slider (vLLM / Paiton) */}
              <div className="space-y-1 pt-0.5">
                <div className="flex items-center justify-between">
                  {/* Context Window — same treatment as %VRAM: the "max that
                      fits right now" readout (plus the other tensor-parallel
                      options), the minimum-context floor, and the RoPE / native
                      window note all open from the label on hover instead of
                      printing as three paragraphs under the slider. */}
                  <HoverNote
                    label={
                    <>
                      {t('sd.ctxWinLabel')}
                      {/* Short static description of what the slider actually
                          does, kept dimmer/smaller than the label itself; the
                          long notes stay behind the hover pop-out. */}
                      <span className="ml-1.5 text-[10px] font-normal text-muted-foreground/80">{t('sd.ctxDynamic')}</span>
                    </>
                  }
                    text={
                      <>
                        {t('sd.ctxSizeNote')}
                        <br />
                        {t('sd.hermesCtxMin')}
                        <br />
                        {t('sd.ropeYarnNote')}
                      </>
                    }
                  />
                  <span className="text-sm font-mono text-muted-foreground">
                    {ctxValue.toLocaleString()}
                  </span>
                </div>
                <div className="flex items-center gap-2">
                  <input
                    type="range"
                    min={ctxMin}
                    max={ctxMax}
                    step={1}
                    value={ctxValue}
                    onChange={(e) => {
                      const ctx = parseInt(e.target.value);
                      setMaxModelLen(ctx);
                      // Sync the VRAM % field: exact mapping. The %VRAM field and this
                      // slider are two linked views of one state (the same lockstep the
                      // Radiance card uses) — moving either moves the other, and each
                      // Set co-persists both.
                      if (estimateInfo) {
                        if (estimateInfo.tp_options?.length) {
                          // Uniform claim on the selected card(s) (smallest
                          // card sets it), with the same per-rank overhead
                          // model as the %VRAM->context sync: claim =
                          // weights/tp + max(floor, frac*claim) + KV-for-ctx.
                          const opt = estimateInfo.tp_options.find((o) => o.tp === estimateInfo.tp) ?? estimateInfo.tp_options[0];
                          const minVram = Math.min(...opt.per_gpu.map((p) => p.vram_gb));
                          const floor = estimateInfo.overhead_floor_gb ?? 2.5;
                          const frac = estimateInfo.overhead_frac ?? 0.18;
                          const kvFixed = opt.per_gpu[0].kv_fixed_gb ?? 0;
                          const w = opt.tp > 1 ? estimateInfo.model_size_gb / opt.tp : estimateInfo.model_size_gb;
                          const kvCtx = ctx * estimateInfo.kv_per_token_bytes / opt.tp / 1024**3;
                          const claim = Math.max(w + floor + kvFixed + kvCtx, (w + kvFixed + kvCtx) / (1 - frac));
                          setHermesContext(Math.max(0, Math.min(100, Math.round(claim / minVram * 100))));
                        } else {
                          const vramNeeded = estimateInfo.model_size_gb + estimateInfo.overhead_gb + ctx * estimateInfo.kv_per_token_bytes / 1024**3;
                          setHermesContext(Math.max(0, Math.min(100, Math.round(vramNeeded / estimateInfo.total_vram_gb * 100))));
                        }
                      } else {
                        const pct = Math.round((ctx / (estimatedMaxCtx ?? 262144)) * 100);
                        setHermesContext(Math.max(0, Math.min(100, pct)));
                      }
                    }}
                    className="flex-1 h-2 bg-secondary rounded-lg cursor-pointer"
                  />
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={handleSetMaxModelLen}
                    disabled={maxModelLenLoading || maxModelLen === null}
                  >
                    {maxModelLenLoading ? t('sd.setting') : t('sd.set')}
                  </Button>
                </div>
              </div>
              {/* Static budgets mean the sliders can be set past what is free
                  right now — this is where that honesty surfaces: an amber
                  advisory when a START at these settings wouldn't fit the
                  free VRAM. The setting still saves (unload the competitor,
                  then start). */}
              {vramNowWarn && (
                <p className="text-xs text-amber-500">
                  {t('sd.ctxFreeNow', {
                    gpu: vramNowWarn.gpu,
                    free: vramNowWarn.free.toFixed(1),
                    want: vramNowWarn.want.toFixed(1),
                  })}
                </p>
              )}
              {/* 'This machine' facts for every loader — what the box can hold
                  and which cards this service was put on — as the card's footer,
                  below the context slider, so the controls fill the top of the
                  card. It decides nothing; it is the measurement the knobs above
                  are read against. When card memory could not be read it says
                  so instead of inventing a capacity. */}
              {hwFitBlock}
            </div>
          )}
        </div>
      </CardContent>
      )}

      {/* Benchmark dialog (GuideLLM) */}
      <Dialog open={benchOpen} onOpenChange={setBenchOpen}>
        <DialogContent className="sm:max-w-4xl max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{t('sd.benchTitle', { model: service.model || service.name })}</DialogTitle>
            <DialogDescription>{t('sd.benchDesc')}</DialogDescription>
          </DialogHeader>

          <div className="grid grid-cols-2 gap-2">
            {(['quick', 'full', 'brains', 'tools', 'livebench'] as const).map((su) => (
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
            <Button onClick={startBench} disabled={benchBusy || benchStarting || !isRunning} className="flex-1">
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
        </DialogContent>
      </Dialog>
    </Card>
  );
}
