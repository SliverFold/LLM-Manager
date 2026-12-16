'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import {
  BookOpen, Boxes, Check, Copy, Download, FileText, FlaskConical, GraduationCap, Play, Plus,
  RefreshCw, Search, Square, Trash2, Upload, ExternalLink, Info,
} from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';
import { copyText } from '@/lib/clipboard';
import { selectionInPre } from '@/lib/selection';
import { openWebUI } from '@/lib/open-webui';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { CustomSelect } from '@/components/ui/custom-select';
import { CollapsibleCard } from './collapsible-card';
import { ModelPicker } from './installer-section';
import { HoverNote } from './hover-note';
import { toast } from 'sonner';

// Training Center card — LoRA/QLoRA fine-tuning on the Unsloth engine.
// Backend install/update runs through the same installer-job machinery the
// service cards use (/api/installer/logs?job=). Everything else lives under
// /api/traincenter/*: base-model picker (local safetensors repos or a
// HuggingFace id), dataset library, one-at-a-time training runs with live
// logs, and the adapter library the next step will attach to services.

interface Backend { installed: boolean; checkout: string; venv: string | null; version: string | null }
interface Studio { running: boolean; port: number; url: string }
interface Gpu { index: number; name: string; vendor: string; memory_total: number; memory_used: number }
interface Job { id: string; kind: string; status: string; started_at: string }
interface HwEngine { status: string; badge: string; note: string; caveats: string[]; arches: string[] }
interface Status {
  ok: boolean; engine?: string; engines?: Record<string, Backend>;
  backend: Backend; studio: Studio; gpus: Gpu[]; jobs: Job[];
  hardware?: { arches: string[]; engines: Record<string, HwEngine> };
  active_run: Run | null;
}
interface Model { name: string; path: string; size_gb: number; source: string; trainable: boolean; reason?: string | null }
interface Preset { id: string; label: string; note: string; quant: string; rank: number; seq: number; batch: number; epochs: number }
interface Dataset { id: string; kind: string; records: number; source: string; created: string }
interface CatItem {
  id: string; cat: string; blurb: string; subset?: string; split?: string;
  license?: string; rows?: string; downloads?: number; likes?: number; updated?: string;
  downloaded?: boolean; local_id?: string;
}
interface Run {
  id: string; status: string; model_name: string; preset: string; started: string;
  seq: number; batch: number; epochs: number; gpu: number | null;
  progress?: { loss: number | null; epoch: number | null; step: number | null; of: number | null };
  estimate?: { need_gb?: number; free_gb?: number; fit?: string } | null;
}
interface Adapter { id: string; base_model: string | null; rank: number | null; size_mb: number; created: string }
type Est = { model_gb?: number; need_gb?: number; free_gb?: number; fit?: string; ratio?: number } | null;

const lsGet = (k: string, d = '') => { try { return localStorage.getItem(k) ?? d; } catch { return d; } };
const lsSet = (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } };

export function TrainingCard() {
  const { t } = useLang();
  const [expanded, setExpanded] = useState(() => lsGet('dashboard.trainingOpen', '1') === '1');
  useEffect(() => { lsSet('dashboard.trainingOpen', expanded ? '1' : '0'); }, [expanded]);

  const [status, setStatus] = useState<Status | null>(null);
  const [models, setModels] = useState<Model[]>([]);
  const [presets, setPresets] = useState<Preset[]>([]);
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [adapters, setAdapters] = useState<Adapter[]>([]);
  const [est, setEst] = useState<Est>(null);

  // form (persisted so the card reopens exactly as you left it)
  const [model, setModel] = useState(() => lsGet('lm_train_model'));
  const [hubId, setHubId] = useState('');
  const [dataset, setDataset] = useState(() => lsGet('lm_train_dataset'));
  const [preset, setPreset] = useState(() => lsGet('lm_train_preset', 'qlora-r16'));
  const [loraHelp, setLoraHelp] = useState(false);
  const [gpu, setGpu] = useState(() => lsGet('lm_train_gpu'));
  // engine selector (Unsloth Studio | LLaMA-Factory) — persisted like the rest
  const [engine, setEngine] = useState(() => (lsGet('lm_train_engine', 'unsloth') === 'llamafactory' ? 'llamafactory' : 'unsloth'));
  const [template, setTemplate] = useState(() => lsGet('lm_train_template', 'qwen3'));
  const [seq, setSeq] = useState(() => Number(lsGet('lm_train_seq', '1024')) || 1024);
  const [batch, setBatch] = useState(() => Number(lsGet('lm_train_batch', '4')) || 4);
  const [hfId, setHfId] = useState('');
  // Data library extras: HuggingFace dataset search + adding your own data.
  const [hfResults, setHfResults] = useState<{ id: string; downloads: number; likes: number; updated: string; tags: string[] }[]>([]);
  const [hfSearching, setHfSearching] = useState(false);
  const [showAdd, setShowAdd] = useState(false);
  const [addName, setAddName] = useState('');
  const [addText, setAddText] = useState('');
  const [adding, setAdding] = useState(false);
  // Curated dataset catalog (labeled HF sets — download/delete from the card)
  const [cat, setCat] = useState<CatItem[]>([]);
  const [catOpen, setCatOpen] = useState(false);
  const [catQ, setCatQ] = useState('');
  const [catBusy, setCatBusy] = useState(false);
  useEffect(() => { lsSet('lm_train_model', model); }, [model]);
  useEffect(() => { lsSet('lm_train_dataset', dataset); }, [dataset]);
  useEffect(() => { lsSet('lm_train_preset', preset); }, [preset]);
  useEffect(() => { lsSet('lm_train_gpu', gpu); }, [gpu]);
  useEffect(() => { lsSet('lm_train_seq', String(seq)); }, [seq]);
  useEffect(() => { lsSet('lm_train_batch', String(batch)); }, [batch]);
  useEffect(() => { lsSet('lm_train_engine', engine); }, [engine]);
  useEffect(() => { lsSet('lm_train_template', template); }, [template]);

  const [busy, setBusy] = useState('');           // backend install/update/uninstall in flight
  const [installJob, setInstallJob] = useState('');
  const [installLog, setInstallLog] = useState('');
  const [runLogId, setRunLogId] = useState('');
  const [runLog, setRunLog] = useState('');
  const [busyRun, setBusyRun] = useState('');
  const logRef = useRef<HTMLPreElement | null>(null);

  const refreshStatus = useCallback(async () => {
    try {
      const r = await fetch(getApiUrl(`/api/traincenter/status?engine=${engine}`));
      const d = await r.json();
      setStatus(d);
      if (d.backend?.installed && models.length === 0) {
        const m = await (await fetch(getApiUrl('/api/traincenter/base_models'))).json();
        setModels(m.models || []);
      }
    } catch { /* backend offline — keep last state */ }
  }, [models.length, engine]);

  useEffect(() => {
    refreshStatus();
    const iv = setInterval(refreshStatus, status?.active_run ? 3000 : 15000);
    return () => clearInterval(iv);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshStatus, status?.active_run?.id]);

  useEffect(() => {
    (async () => {
      try {
        const [p, ds, ad] = await Promise.all([
          fetch(getApiUrl('/api/traincenter/presets')).then((r) => r.json()),
          fetch(getApiUrl('/api/traincenter/datasets')).then((r) => r.json()),
          fetch(getApiUrl('/api/traincenter/adapters')).then((r) => r.json()),
        ]);
        setPresets(p.presets || []);
        setDatasets(ds.datasets || []);
        setAdapters(ad.adapters || []);
      } catch { /* ignore */ }
    })();
  }, [status?.backend?.installed]);

  // live install-job log (same endpoint the service cards use)
  useEffect(() => {
    if (!installJob) return;
    let stop = false;
    const poll = async () => {
      try {
        const d = await (await fetch(getApiUrl(`/api/installer/logs?job=${encodeURIComponent(installJob)}`))).json();
        if (stop) return;
        // Never clobber a half-made selection (see lib/selection).
        if (!selectionInPre())
          setInstallLog(String(d.log || '').split('\n').slice(-40).join('\n'));
        if (d.status && d.status !== 'running') {
          setBusy('');
          setInstallJob('');
          await refreshStatus();
          toast.success(d.status === 'done' ? t('tr.backendReady') : t('tr.backendFailed'));
        }
      } catch { /* retry next tick */ }
    };
    poll();
    const iv = setInterval(poll, 4000);
    return () => { stop = true; clearInterval(iv); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [installJob]);

  // run log follow
  useEffect(() => {
    if (!runLogId) return;
    let stop = false;
    const poll = async () => {
      try {
        const d = await (await fetch(getApiUrl(`/api/traincenter/runs/${runLogId}/log?lines=80`))).json();
        if (!stop) {
          // A selection inside the log pauses the follow-refresh; releasing
          // the mouse resumes it (otherwise re-render kills the highlight).
          if (selectionInPre()) return;
          setRunLog(d.log || '');
          requestAnimationFrame(() => { if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight; });
        }
      } catch { /* ignore */ }
    };
    poll();
    const iv = setInterval(poll, 3000);
    return () => { stop = true; clearInterval(iv); };
  }, [runLogId]);

  // VRAM estimate whenever the pairing changes
  useEffect(() => {
    const q = hubId || model;
    if (!q || !preset) { setEst(null); return; }
    let cancel: AbortController | null = null;
    const to = setTimeout(async () => {
      cancel = new AbortController();
      try {
        const d = await (await fetch(getApiUrl(
          `/api/traincenter/estimate?model=${encodeURIComponent(q)}&preset=${preset}` +
          `&gpus=${encodeURIComponent(gpu)}&seq=${seq}&batch=${batch}`), { signal: cancel.signal })).json();
        setEst(d.estimate || null);
      } catch { /* aborted */ }
    }, 350);
    return () => { clearTimeout(to); cancel?.abort(); };
  }, [model, hubId, preset, gpu, seq, batch]);

  const backend = status?.backend;
  const studio = status?.studio;
  const activeRun = status?.active_run;
  const installBusy = busy !== '';

  const startBackend = async (update = false) => {
    setBusy(update ? 'update' : 'install');
    try {
      const r = await (await fetch(getApiUrl('/api/traincenter/backend/install'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ engine, ...(update ? { update: true } : {}) }),
      })).json();
      if (r.error) { toast.error(r.error); setBusy(''); return; }
      setInstallJob(r.job);
    } catch { toast.error(t('tr.startFailed')); setBusy(''); }
  };
  const uninstallBackend = async () => {
    if (!confirm(t('tr.uninstallConfirm'))) return;
    setBusy('uninstall');
    try {
      const r = await (await fetch(getApiUrl('/api/traincenter/backend/uninstall'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ engine }),
      })).json();
      if (r.error) { toast.error(r.error); } else { setInstallJob(r.job); return; }
    } catch { toast.error(t('tr.startFailed')); }
    setBusy('');
  };
  const toggleStudio = async (action: 'start' | 'stop') => {
    setBusy(`studio-${action}`);
    try {
      const r = await (await fetch(getApiUrl('/api/traincenter/studio'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action, engine }),
      })).json();
      if (r.error || r.success === false) toast.error(r.message || r.error || t('tr.startFailed'));
      else if (action === 'start') toast.success(t('tr.studioStarted'));
    } catch { toast.error(t('tr.startFailed')); }
    setBusy('');
    refreshStatus();
  };

  const addSample = async () => {
    const r = await (await fetch(getApiUrl('/api/traincenter/datasets/sample'), { method: 'POST' })).json();
    if (r.dataset) { setDataset(r.dataset.id); refreshDatasets(); toast.success(t('tr.sampleAdded')); }
  };
  const downloadHf = async (idArg?: string) => {
    const id = (typeof idArg === 'string' ? idArg : hfId).trim();
    if (!id) return;
    try {
      const r = await (await fetch(getApiUrl('/api/traincenter/datasets/download'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ hf_id: id }),
      })).json();
      if (r.error) toast.error(r.error);
      else { toast.success(t('tr.dlStarted')); if (typeof idArg !== 'string') setHfId(''); setTimeout(refreshDatasets, 8000); }
    } catch { toast.error(t('tr.startFailed')); }
  };
  const refreshDatasets = async () => {
    try { setDatasets((await (await fetch(getApiUrl('/api/traincenter/datasets'))).json()).datasets || []); } catch { /* ignore */ }
  };
  // Search HuggingFace datasets (name + download count) — one click then
  // queues the same download+normalize job as typing an exact id.
  const searchHf = async () => {
    const q = hfId.trim();
    if (!q) return;
    setHfSearching(true);
    try {
      const r = await (await fetch(getApiUrl(`/api/traincenter/datasets/hf_search?q=${encodeURIComponent(q)}`))).json();
      if (r.error) { toast.error(r.error); setHfResults([]); }
      else setHfResults(r.results || []);
    } catch { toast.error(t('tr.startFailed')); }
    setHfSearching(false);
  };
  // Your own data: pasted rows or a picked .jsonl/.json file, validated and
  // normalized by the backend (same import path as the other sources).
  const addOwn = async () => {
    if (!addText.trim()) return;
    setAdding(true);
    try {
      const r = await (await fetch(getApiUrl('/api/traincenter/datasets/add'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: addName.trim(), content: addText }),
      })).json();
      if (r.error) toast.error(r.error);
      else {
        toast.success(t('tr.ownAdded'));
        setAddText(''); setAddName(''); setShowAdd(false);
        if (r.dataset?.id) setDataset(r.dataset.id);
        refreshDatasets();
      }
    } catch { toast.error(t('tr.startFailed')); }
    setAdding(false);
  };
  const delDataset = async (id: string) => {
    await fetch(getApiUrl(`/api/traincenter/datasets/${id}`), { method: 'DELETE' });
    if (dataset === id) setDataset('');
    refreshDatasets();
    if (catOpen) fetchCatalog();  // clear the "on disk" flag in the catalog list
  };
  // Curated catalog: the backend list is static; sizes/licenses refresh from HF
  // (24h server cache), on-disk state is recomputed fresh on every call.
  const fetchCatalog = useCallback(async (refresh = false) => {
    setCatBusy(true);
    try {
      const d = await (await fetch(getApiUrl(
        `/api/traincenter/datasets/catalog${refresh ? '?refresh=1' : ''}`))).json();
      setCat(d.datasets || []);
    } catch { /* keep the last list */ }
    setCatBusy(false);
  }, []);
  const downloadCat = async (e: CatItem) => {
    try {
      const r = await (await fetch(getApiUrl('/api/traincenter/datasets/download'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ hf_id: e.id, split: e.split || 'train',
          subset: e.subset || '', max_records: 10000 }),
      })).json();
      if (r.error) toast.error(r.error);
      else toast.success(t('tr.dlStarted'));
    } catch { toast.error(t('tr.startFailed')); }
  };

  const startRun = async () => {
    const q = hubId || model;
    if (!q || !dataset || !preset) { toast.error(t('tr.pickAll')); return; }
    setBusyRun('start');
    try {
      const r = await (await fetch(getApiUrl('/api/traincenter/runs'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model: q, dataset, preset,
          gpus: gpu === '' ? [] : gpuList.map(Number), seq, batch,
          engine, template: engine === 'llamafactory' ? template : undefined }),
      })).json();
      if (r.error) toast.error(r.error);
      else { setHubId(''); toast.success(t('tr.runStarted')); }
    } catch { toast.error(t('tr.startFailed')); }
    setBusyRun('');
    refreshStatus();
  };
  const stopRun = async (id: string) => {
    setBusyRun(id);
    await fetch(getApiUrl(`/api/traincenter/runs/${id}/stop`), { method: 'POST' });
    setBusyRun('');
    refreshStatus();
  };
  const refreshRuns = async () => { refreshStatus(); };

  const trainable = models.filter((m) => m.trainable);
  const blocked = models.filter((m) => !m.trainable);
  const freeGb = (g: Gpu) => Math.round(((g.memory_total || 0) - (g.memory_used || 0)) / 1024);
  // GPU form state stays a comma-joined string ('lm_train_gpu' = '0' or
  // '0,2'): one localStorage key, and the estimate URL is a plain query.
  const gpuList: string[] = gpu === '' ? [] : String(gpu).split(',');
  const selectedPreset = presets.find((p) => p.id === preset);
  const dlJobs = (status?.jobs || []).filter((j) => j.kind === 'dataset_download');
  // When a download job finishes, refresh both the dataset library and the
  // catalog's on-disk flags (status polling keeps jobs visible for a while).
  const dlRunning = dlJobs.some((j) => j.status === 'running');
  const dlWasRunning = useRef(false);
  useEffect(() => {
    if (dlWasRunning.current && !dlRunning) { refreshDatasets(); if (catOpen) fetchCatalog(); }
    dlWasRunning.current = dlRunning;
  }, [dlRunning, catOpen, refreshDatasets, fetchCatalog]);

  const statusChip = (s: Run) => {
    const cls = s.status === 'running' ? 'border-emerald-400/70 bg-emerald-500/25 text-emerald-300'
      : s.status === 'done' ? 'border-emerald-500/25 bg-emerald-500/10 text-emerald-500/80'
      : s.status === 'failed' ? 'border-red-400/50 bg-red-500/15 text-red-300'
      : 'border-border bg-muted/40 text-muted-foreground';
    return <span className={`shrink-0 rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${cls}`}>{t(`tr.st.${s.status}`)}</span>;
  };

  // Hardware verdict for the selected engine — viability on THIS machine
  // comes from /api/traincenter/hardware (sourced support matrix).
  const hw = status?.hardware?.engines?.[engine];
  const hwLabel = (s?: string) =>
    s === 'works' ? t('tr.hwWorks') : s === 'limited' ? t('tr.hwLimited')
    : s === 'untested' ? t('tr.hwUntested') : s === 'none' ? t('tr.hwNone') : '';
  const hwClass = (b?: string) =>
    b === 'emerald' ? 'text-emerald-400 border-emerald-500/30 bg-emerald-500/10'
    : b === 'red' ? 'text-red-400 border-red-500/30 bg-red-500/10'
    : 'text-amber-400 border-amber-500/30 bg-amber-500/10';
  const hwMeta = (e?: HwEngine) =>
    e ? (e.status === 'works' ? (e.arches.join('/') || 'GPU')
       : e.status === 'none' ? t('tr.hwNone') : hwLabel(e.status)) : undefined;

  return (
    <CollapsibleCard
      icon={<GraduationCap className="h-5 w-5 shrink-0 text-primary" />}
      title={<span className="inline-flex items-center gap-2">{t('tr.title')}<span className="rounded-md border border-amber-500/30 bg-amber-500/15 px-1.5 py-0 text-[9px] leading-4 font-medium text-amber-600 dark:text-amber-400">{t('inst.experimental')}</span></span>}
      statusBadges={
        <span className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${
          backend?.installed ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400'
            : 'border-border bg-muted/40 text-muted-foreground'}`}>
          {backend?.installed ? t('tr.installedV') + (backend.version ? ` v${backend.version}` : '') : t('tr.notInstalled')}
        </span>
      }
      headerRight={
        backend?.installed && studio && (
          <span className="flex items-center gap-1.5" onClick={(e) => e.stopPropagation()}>
            <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]"
              onClick={() => toggleStudio(studio.running ? 'stop' : 'start')} disabled={busy.startsWith('studio')}>
              {studio.running ? <Square className="h-3 w-3" /> : <Play className="h-3 w-3" />}
              {busy === `studio-${studio.running ? 'stop' : 'start'}` ? '…' : studio.running ? t('tr.stop') : t('tr.studio')}
            </Button>
            {studio.running && (
              <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]"
                onClick={() => openWebUI(studio.url, engine === 'llamafactory' ? 'LLaMA Board' : 'Unsloth Studio')}>
                <ExternalLink className="h-3 w-3" /> UI
              </Button>
            )}
          </span>
        )
      }
      expanded={expanded}
      onToggle={() => setExpanded((o) => !o)}
    >
      {/* ── Engine ── */}
      <div className="flex flex-wrap items-center gap-2">
        <Boxes className="h-4 w-4 shrink-0 text-muted-foreground" />
        <span className="text-sm text-foreground">{t('tr.engineLabel')}</span>
        <ModelPicker
          width="w-[320px] max-w-full"
          placeholder=""
          showFamilyHeader={false}
          entries={[
            { key: 'unsloth', name: 'Unsloth Studio',
              installed: status?.engines?.unsloth?.installed ? t('inst.installed') : undefined,
              meta: hwMeta(status?.hardware?.engines?.unsloth) },
            { key: 'llamafactory', name: 'LLaMA-Factory',
              installed: status?.engines?.llamafactory?.installed ? t('inst.installed') : undefined,
              meta: hwMeta(status?.hardware?.engines?.llamafactory) },
          ]}
          value={engine}
          onChange={(v) => setEngine(v === 'llamafactory' ? 'llamafactory' : 'unsloth')}
        />
        {/* What a run does — the card intro used to print this under the
            engine row; it rides on a hover now (0.5.514 wordiness pass). */}
        <HoverNote label={<Info className="h-3.5 w-3.5" />} className="text-muted-foreground"
          text={t('tr.blurb')} />
      </div>

      {/* ── Backend ── */}
      <div className="flex flex-wrap items-center gap-2">
        <FlaskConical className="h-4 w-4 shrink-0 text-muted-foreground" />
        <span className="text-sm text-foreground">{t('tr.backendTitle')}</span>
        <HoverNote label={<Info className="h-3.5 w-3.5" />} className="text-muted-foreground"
          text={engine === 'llamafactory' ? t('tr.backendBlurbLf') : t('tr.backendBlurb')} />
        {hw && (
          <HoverNote
            className=""
            label={<span className={`inline-flex items-center shrink-0 rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${hwClass(hw.badge)}`}>
              {hwLabel(hw.status)}
            </span>}
            text={<div className="flex flex-col gap-1">
              <span>{hw.note}</span>
              {hw.caveats.map((c, i) => (
                <div key={i} className="flex gap-1.5">
                  <span className="shrink-0">•</span><span>{c}</span></div>
              ))}
            </div>} />
        )}
        {!backend?.installed && !installJob && (
          <Button size="sm" className="h-7 gap-1 text-xs" onClick={() => startBackend(false)} disabled={installBusy}>
            <Download className="h-3 w-3" /> {t('tr.install')}
          </Button>
        )}
        {backend?.installed && !installJob && (
          <>
            <Button variant="outline" size="sm" className="h-7 gap-1 text-xs" onClick={() => startBackend(true)} disabled={installBusy}>
              <RefreshCw className="h-3 w-3" /> {t('tr.update')}
            </Button>
            <Button variant="outline" size="sm" className="h-7 gap-1 text-xs text-red-400 hover:text-red-300"
              onClick={uninstallBackend} disabled={installBusy}>
              <Trash2 className="h-3 w-3" /> {t('tr.uninstall')}
            </Button>
          </>
        )}
      </div>
      {installJob && (
        <div className="space-y-1">
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <RefreshCw className="h-3 w-3 animate-spin" /> {t('tr.backendWorking')}
            <span className="flex-1" />
            <LogCopy text={installLog} />
          </div>
          <pre ref={logRef} className="max-h-40 overflow-y-auto rounded-md border border-border/50 bg-black/40 p-2 text-[10px] leading-tight text-muted-foreground custom-scrollbar">{installLog}</pre>
        </div>
      )}

      {/* ── Start a run ── */}
      {backend?.installed && (
        /* 0.5.514 layout: one selection per row, full card width — the 2-col
           grid squeezed the dataset column into a cramped half. Order: base
           model + model id, dataset, method, GPU, then start. */
        <div className="flex flex-col gap-3">
          <div className="flex flex-col gap-1.5">
            <label className="text-[11px] font-medium text-muted-foreground">{t('tr.baseModel')}</label>
            <CustomSelect
              items={[
                ...trainable.map((m) => ({ value: m.name, label: `${m.name} · ${m.size_gb} GB` })),
                ...(blocked.length ? [{ value: '—', label: t('tr.prequantized'), disabled: true }] : []),
                ...blocked.map((m) => ({ value: m.path, label: `${m.name} — ${m.reason}`, disabled: true, title: m.reason || '' })),
              ]}
              value={model}
              onChange={(v) => { setModel(v); setHubId(''); }}
              placeholder={trainable.length ? t('tr.pickModel') : t('tr.noLocalModels')}
              triggerClassName="h-8 w-full rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground hover:bg-muted/60 flex items-center justify-between gap-2"
            />
            <input value={hubId} onChange={(e) => setHubId(e.target.value)}
              placeholder={t('tr.hubPlaceholder')}
              className="h-8 rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary" />
          </div>
          <div className="flex flex-col gap-1">
            <label className="text-[11px] font-medium text-muted-foreground">{t('tr.dataset')}</label>
            <div className="flex items-center gap-1.5">
              <CustomSelect
                className="min-w-0 flex-1"
                items={datasets.map((d) => ({ value: d.id, label: `${d.id} · ${d.records} ${d.kind}` }))}
                value={dataset}
                onChange={setDataset}
                placeholder={t('tr.pickDataset')}
                triggerClassName="h-8 w-full rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground hover:bg-muted/60 flex items-center justify-between gap-2"
              />
              <Button variant="outline" size="sm" className="h-8 shrink-0 gap-1 text-xs" onClick={addSample} title={t('tr.sampleTitle')}>
                <Plus className="h-3 w-3" /> {t('tr.sample')}
              </Button>
            </div>
            <div className="flex items-center gap-1.5">
              <input value={hfId} onChange={(e) => setHfId(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && (hfResults.length ? searchHf() : downloadHf())}
                placeholder={t('tr.hfDlPlaceholder')}
                className="h-8 min-w-0 flex-1 rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary" />
              <Button variant="outline" size="sm" className="h-8 shrink-0 gap-1 text-xs" onClick={searchHf}
                disabled={!hfId.trim() || hfSearching} title={t('tr.hfSearchTitle')}>
                <Search className={`h-3 w-3 ${hfSearching ? 'animate-pulse' : ''}`} /> {t('tr.hfSearch')}
              </Button>
              <Button variant="outline" size="sm" className="h-8 shrink-0 gap-1 text-xs" onClick={() => downloadHf()}
                disabled={!hfId.trim() || !backend?.installed} title={t('tr.hfDlTitle')}>
                <Download className="h-3 w-3" />
              </Button>
            </div>
            {hfResults.length > 0 && (
              <div className="max-h-40 overflow-y-auto rounded-md border border-border/50 bg-muted/20">
                {hfResults.map((r) => (
                  <div key={r.id} className="flex items-center gap-2 border-b border-border/30 px-2 py-1 last:border-b-0">
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-[11px] text-foreground" title={r.tags.join(', ')}>{r.id}</div>
                      <div className="text-[10px] text-muted-foreground">{r.downloads.toLocaleString()} dl · {r.likes.toLocaleString()} ♥{r.updated ? ` · ${r.updated}` : ''}</div>
                    </div>
                    <button className="shrink-0 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                      title={t('tr.catLink')} onClick={() => openWebUI(`https://huggingface.co/datasets/${r.id}`, r.id)}>
                      <ExternalLink className="h-3 w-3" />
                    </button>
                    <Button variant="outline" size="sm" className="h-6 shrink-0 gap-1 px-2 text-[10px]"
                      onClick={() => downloadHf(r.id)} disabled={!backend?.installed}>
                      <Download className="h-3 w-3" /> {t('tr.download')}
                    </Button>
                  </div>
                ))}
              </div>
            )}
            <div className="flex flex-wrap items-center gap-1.5">
              <Button variant="outline" size="sm" className="h-7 gap-1 text-[11px]"
                onClick={() => { setCatOpen((v) => !v); if (!cat.length) fetchCatalog(); }}
                title={t('tr.catalogTitle')}>
                <BookOpen className="h-3 w-3" /> {t('tr.catalog')}
              </Button>
              <HoverNote className=""
                label={<Button variant="outline" size="sm" className="h-7 gap-1 text-[11px]"
                  onClick={() => setShowAdd((v) => !v)} title={t('tr.addOwnTitle')}>
                  <Plus className="h-3 w-3" /> {t('tr.addOwn')}
                </Button>}
                text={t('tr.addOwnHint')} />
            </div>
            {catOpen && (
              <div className="flex flex-col gap-1.5 rounded-md border border-border/50 bg-muted/20 p-2">
                <div className="flex items-center gap-1.5">
                  <input value={catQ} onChange={(e) => setCatQ(e.target.value)} placeholder={t('tr.catSearch')}
                    className="h-7 min-w-0 flex-1 rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary" />
                  <Button variant="outline" size="sm" className="h-7 shrink-0 px-2" onClick={() => fetchCatalog(true)}
                    disabled={catBusy} title={t('tr.catRefresh')}>
                    <RefreshCw className={`h-3 w-3 ${catBusy ? 'animate-spin' : ''}`} />
                  </Button>
                </div>
                <p className="text-[10px] leading-snug text-muted-foreground">{t('tr.catNote')}</p>
                <div className="max-h-72 overflow-y-auto custom-scrollbar">
                  {(['Chat', 'Code', 'Math', 'Tool-calling', 'Reasoning', 'Multilingual', 'Domain (medical)'] as const).map((cg) => {
                    const q = catQ.trim().toLowerCase();
                    const items = cat.filter((e) => e.cat === cg &&
                      (!q || `${e.id} ${e.cat} ${e.blurb}`.toLowerCase().includes(q)));
                    if (!items.length) return null;
                    return (
                      <div key={cg} className="mb-1">
                        <div className="px-1 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/70">{cg}</div>
                        {items.map((e) => (
                          <div key={e.id} className="flex items-center gap-2 border-b border-border/30 px-1 py-1 last:border-b-0">
                            <div className="min-w-0 flex-1">
                              <div className="flex items-center gap-1.5">
                                <span className="truncate text-[11px] text-foreground" title={e.id}>{e.id.split('/').pop()}</span>
                                {e.downloaded && (
                                  <span className="shrink-0 rounded bg-emerald-500/15 px-1 text-[9px] text-emerald-400">{t('tr.catOnDisk')}</span>
                                )}
                              </div>
                              <div className="text-[10px] text-muted-foreground">
                                {[e.rows, e.license, e.likes ? `${e.likes.toLocaleString()} ♥` : '', e.updated]
                                  .filter(Boolean).join(' · ')}
                              </div>
                              <div className="text-[10px] leading-snug text-muted-foreground/80">{e.blurb}</div>
                            </div>
                            <div className="flex shrink-0 items-center gap-1">
                              <button className="rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                                title={t('tr.catLink')}
                                onClick={() => openWebUI(`https://huggingface.co/datasets/${e.id}`, e.id)}>
                                <ExternalLink className="h-3 w-3" />
                              </button>
                              {e.downloaded ? (
                                <button className="rounded p-1 text-muted-foreground hover:text-red-400"
                                  title={t('tr.delete')} onClick={() => e.local_id && delDataset(e.local_id)}>
                                  <Trash2 className="h-3 w-3" />
                                </button>
                              ) : (
                                <Button variant="outline" size="sm" className="h-6 shrink-0 gap-1 px-2 text-[10px]"
                                  onClick={() => downloadCat(e)} disabled={!backend?.installed}>
                                  <Download className="h-3 w-3" /> {t('tr.download')}
                                </Button>
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
            {showAdd && (
              <div className="flex flex-col gap-1.5 rounded-md border border-border/50 bg-muted/20 p-2">
                <div className="flex items-center gap-1.5">
                  <input value={addName} onChange={(e) => setAddName(e.target.value)}
                    placeholder={t('tr.ownNamePlaceholder')}
                    className="h-7 min-w-0 flex-1 rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary" />
                  <label className="inline-flex h-7 cursor-pointer items-center gap-1 rounded-md border border-border/60 bg-muted/40 px-2 text-[11px] text-muted-foreground hover:bg-muted/60" title={t('tr.ownFileTitle')}>
                    <Upload className="h-3 w-3" /> {t('tr.ownFile')}
                    <input type="file" accept=".jsonl,.json,.txt" className="hidden"
                      onChange={(e) => {
                        const f = e.target.files?.[0];
                        if (!f) return;
                        f.text().then((txt) => {
                          setAddText(txt);
                          if (!addName) setAddName(f.name.replace(/\.(jsonl|json|txt)$/i, ''));
                        });
                        e.target.value = '';
                      }} />
                  </label>
                </div>
                <textarea value={addText} onChange={(e) => setAddText(e.target.value)}
                  placeholder={t('tr.ownTextPlaceholder')} spellCheck={false}
                  className="h-24 w-full resize-y rounded-md border border-border/60 bg-muted/40 px-2 py-1.5 font-mono text-[11px] text-foreground focus:outline-none focus:ring-1 focus:ring-primary" />
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[10px] text-muted-foreground">{t('tr.ownFormat')}</span>
                  <Button size="sm" className="h-7 gap-1 text-[11px]" onClick={addOwn}
                    disabled={!addText.trim() || adding}>
                    <Plus className="h-3 w-3" /> {adding ? t('tr.adding') : t('tr.ownAdd')}
                  </Button>
                </div>
              </div>
            )}
            {dlJobs.map((j) => (
              <div key={j.id} className="text-[10px] text-muted-foreground">
                {j.kind === 'dataset_download' ? t('tr.dlJob') : j.kind}: <span className={j.status === 'running' ? 'text-emerald-400' : j.status === 'failed' ? 'text-red-400' : ''}>{j.status}</span>
              </div>
            ))}
            {datasets.length > 0 && (
              <div className="flex flex-wrap gap-1">
                {datasets.slice(-6).map((d) => (
                  <span key={d.id} className="inline-flex items-center gap-1 rounded border border-border/50 bg-muted/30 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                    {d.id}
                    <button className="hover:text-red-400" onClick={() => delDataset(d.id)} title={t('tr.delete')}><Trash2 className="h-2.5 w-2.5" /></button>
                  </span>
                ))}
              </div>
            )}
          </div>
          <div className="flex flex-col gap-1">
            <div className="flex items-center gap-1">
              <HoverNote label={t('tr.preset')} className="text-[11px] font-medium text-muted-foreground"
                text={selectedPreset?.note || t('tr.presetNoteNone')} />
              <button type="button" onClick={() => setLoraHelp(true)} title={t('tr.loraHelp')}
                      className="rounded p-0.5 text-muted-foreground hover:bg-muted hover:text-foreground">
                <Info className="h-3.5 w-3.5" />
              </button>
            </div>
            <CustomSelect
              items={presets.map((p) => ({ value: p.id, label: p.label }))}
              value={preset}
              onChange={setPreset}
              triggerClassName="h-8 w-full rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground hover:bg-muted/60 flex items-center justify-between gap-2"
            />
            <Dialog open={loraHelp} onOpenChange={setLoraHelp}>
              <DialogContent className="max-w-md">
                <DialogHeader>
                  <DialogTitle className="text-sm">{t('tr.loraHelpTitle')}</DialogTitle>
                </DialogHeader>
                <div className="flex flex-col gap-2 text-[12px] leading-relaxed text-muted-foreground">
                  <p>{t('tr.loraHelpIntro')}</p>
                  <p><span className="font-medium text-foreground">{t('tr.loraHelpWhereH')}</span> {t('tr.loraHelpWhere')}</p>
                  <p><span className="font-medium text-foreground">{t('tr.loraHelpLimitsH')}</span> {t('tr.loraHelpLimits')}</p>
                </div>
              </DialogContent>
            </Dialog>
            {engine === 'llamafactory' && (
              <div className="flex flex-col gap-1">
                <label className="text-[11px] font-medium text-muted-foreground">{t('tr.template')}</label>
                <CustomSelect
                  items={['qwen3', 'qwen3_moe', 'qwen2_5', 'qwen2', 'llama3', 'gemma3', 'gemma',
                    'mistral', 'deepseek', 'phi3', 'chatml', 'glm4', 'yi'].map((v) => ({ value: v, label: v }))}
                  value={template}
                  onChange={setTemplate}
                  triggerClassName="h-8 w-full rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground hover:bg-muted/60 flex items-center justify-between gap-2"
                />
              </div>
            )}
          </div>
          <div className="flex flex-col gap-1">
            <div className="flex items-center gap-1.5">
              <label className="text-[11px] font-medium text-muted-foreground">{t('tr.gpu')}</label>
              {gpuList.length > 1 && (
                <span className="rounded-md border border-amber-500/30 bg-amber-500/15 px-1.5 py-0 text-[9px] leading-4 font-medium text-amber-600 dark:text-amber-400">{t('inst.experimental')}</span>
              )}
              <HoverNote label={<Info className="h-3.5 w-3.5" />} className="text-muted-foreground"
                text={t('tr.multiGpuNote')} />
            </div>
            {/* Multi-select up to 4 (0.5.516): DDP via torchrun; every card
                holds a full model copy, so selection is chips with live
                free-VRAM, not a single picker. */}
            <div className="flex flex-wrap gap-1.5">
              {(status?.gpus || []).map((g) => {
                const on = gpuList.includes(String(g.index));
                const capped = !on && gpuList.length >= 4;
                return (
                  <button key={g.index} type="button" disabled={capped}
                    title={capped ? t('tr.gpuMax') : `${g.name} · ${freeGb(g)} GB free`}
                    onClick={() => setGpu(on
                      ? gpuList.filter((x) => x !== String(g.index)).join(',')
                      : [...gpuList, String(g.index)].join(','))}
                    className={`rounded-md border px-2 py-1 text-xs transition-colors ${
                      on ? 'border-primary/50 bg-primary/10 text-foreground'
                         : 'border-border/60 bg-muted/40 text-muted-foreground hover:bg-muted/60'
                    } ${capped ? 'cursor-not-allowed opacity-40' : ''}`}>
                    {g.name} · {freeGb(g)} GB free
                  </button>
                );
              })}
            </div>
            {gpuList.length > 1 && (
              <div className="text-[10px] text-muted-foreground">{t('tr.ddpLine', { n: gpuList.length })}</div>
            )}
            <div className="flex items-center gap-2">
              <label className="text-[11px] text-muted-foreground">{t('tr.seq')}
                <input type="number" min={256} max={8192} step={256} value={seq}
                  onChange={(e) => setSeq(Number(e.target.value) || 1024)}
                  className="ml-1 h-7 w-20 rounded-md border border-border/60 bg-muted/40 px-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary" />
              </label>
              <label className="text-[11px] text-muted-foreground">{t('tr.batch')}
                <input type="number" min={1} max={16} value={batch}
                  onChange={(e) => setBatch(Number(e.target.value) || 1)}
                  className="ml-1 h-7 w-14 rounded-md border border-border/60 bg-muted/40 px-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary" />
              </label>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" className="h-8 gap-1.5 text-xs" onClick={startRun}
              disabled={!!activeRun || busyRun === 'start' || !(hubId || model) || !dataset || !preset}>
              <Play className="h-3.5 w-3.5" /> {t('tr.startRun')}
            </Button>
            {est && est.need_gb != null && (
              <HoverNote className=""
                label={<span className={`text-[11px] ${est.fit === 'no' ? 'text-red-400' : est.fit === 'warn' ? 'text-amber-400' : 'text-emerald-400'}`}>
                  {t('tr.fits')} ≈ {est.need_gb} GB{est.free_gb != null ? ` / ${est.free_gb} GB ${t('tr.freeOnCard')}` : ''}
                  {est.fit === 'no' ? ` · ${t('tr.fitNo')}` : est.fit === 'warn' ? ` · ${t('tr.fitWarn')}` : ''}
                </span>}
                text={t('tr.fitHint')} />
            )}
            {(!est || est.need_gb == null) && (hubId || model) && (
              <span className="text-[11px] text-muted-foreground">{t('tr.sizeUnknown')}</span>
            )}
            {activeRun && <span className="text-[11px] text-amber-400">{t('tr.oneRunOnly')}</span>}
          </div>
        </div>
      )}

      {/* ── Runs ── */}
      {backend?.installed && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-2">
            <BookOpen className="h-4 w-4 shrink-0 text-muted-foreground" />
            <span className="text-sm text-foreground">{t('tr.runs')}</span>
            <Button variant="outline" size="sm" className="ml-auto h-6 gap-1 px-2 text-[11px]" onClick={refreshRuns}>
              <RefreshCw className="h-3 w-3" />
            </Button>
          </div>
          <RunList status={status} runLogId={runLogId} setRunLogId={setRunLogId} runLog={runLog} logRef={logRef}
            busyRun={busyRun} stopRun={stopRun} statusChip={statusChip} t={t} />
        </div>
      )}

      {/* ── Adapters ── */}
      {backend?.installed && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-2">
            <FileText className="h-4 w-4 shrink-0 text-muted-foreground" />
            <span className="text-sm text-foreground">{t('tr.adapters')}</span>
            <span className="text-[11px] text-muted-foreground">{t('tr.adaptersNext')}</span>
          </div>
          {adapters.length === 0 && <p className="text-xs text-muted-foreground">{t('tr.noAdapters')}</p>}
          {adapters.map((a) => (
            <div key={a.id} className="flex items-center gap-2 text-xs">
              <span className="min-w-0 flex-1 truncate font-medium text-foreground">{a.id}</span>
              <span className="truncate text-muted-foreground">{a.base_model || ''}</span>
              <span className="shrink-0 text-muted-foreground">r{a.rank ?? '?'} · {a.size_mb} MB</span>
              <span className="shrink-0 text-muted-foreground">{a.created?.slice(0, 10)}</span>
              <button className="shrink-0 text-muted-foreground hover:text-red-400" title={t('tr.delete')}
                onClick={async () => {
                  if (!confirm(`${t('tr.delete')} ${a.id}?`)) return;
                  const r = await (await fetch(getApiUrl(`/api/traincenter/adapters/${a.id}`), { method: 'DELETE' })).json();
                  if (r.error) toast.error(r.error); else setAdapters((xs) => xs.filter((x) => x.id !== a.id));
                }}>
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      )}
    </CollapsibleCard>
  );
}

function RunList({ status, runLogId, setRunLogId, runLog, logRef, busyRun, stopRun, statusChip, t }: {
  status: Status | null; runLogId: string; setRunLogId: (v: string) => void; runLog: string;
  logRef: React.MutableRefObject<HTMLPreElement | null>; busyRun: string;
  stopRun: (id: string) => void; statusChip: (s: Run) => React.ReactNode; t: (k: string) => string;
}) {
  const [runs, setRuns] = useState<Run[]>([]);
  useEffect(() => {
    (async () => {
      try { setRuns((await (await fetch(getApiUrl('/api/traincenter/runs'))).json()).runs || []); } catch { /* ignore */ }
    })();
  }, [status?.active_run?.id, status?.active_run?.status]);
  if (!runs.length) return <p className="text-xs text-muted-foreground">{t('tr.noRuns')}</p>;
  return (
    <>
      {runs.slice().reverse().slice(0, 8).map((r) => (
        <div key={r.id} className="space-y-1">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className="min-w-0 max-w-[40%] truncate font-medium text-foreground">{r.model_name || r.id}</span>
            <span className="truncate text-muted-foreground">{r.preset} · seq{r.seq} · b{r.batch}</span>
            {statusChip(r)}
            {r.progress?.step != null && r.progress.of ? (
              <span className="text-muted-foreground">{r.progress.step}/{r.progress.of}
                {r.progress.loss != null ? ` · loss ${r.progress.loss}` : ''}</span>
            ) : r.progress?.loss != null ? (
              <span className="text-muted-foreground">loss {r.progress.loss}</span>
            ) : null}
            <span className="ml-auto flex shrink-0 items-center gap-1.5">
              <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]"
                onClick={() => setRunLogId(runLogId === r.id ? '' : r.id)}>
                <FileText className="h-3 w-3" /> {t('tr.log')}
              </Button>
              {r.status === 'running' && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px] text-red-400"
                  onClick={() => stopRun(r.id)} disabled={busyRun === r.id}>
                  <Square className="h-3 w-3" /> {t('tr.stop')}
                </Button>
              )}
            </span>
          </div>
          {r.progress?.step != null && r.progress.of ? (
            <div className="h-1 w-full overflow-hidden rounded bg-muted/40">
              <div className="h-full bg-primary transition-all" style={{ width: `${Math.min(100, Math.round((r.progress.step / r.progress.of) * 100))}%` }} />
            </div>
          ) : null}
          {runLogId === r.id && (
            <div className="flex flex-col gap-1">
              <div className="flex justify-end">
                <LogCopy text={runLog} />
              </div>
              <pre ref={logRef} className="max-h-52 overflow-y-auto rounded-md border border-border/50 bg-black/40 p-2 text-[10px] leading-tight text-muted-foreground custom-scrollbar">{runLog}</pre>
            </div>
          )}
        </div>
      ))}
    </>
  );
}


// Tiny Copy button above every log <pre> — highlight-then-Ctrl+C also
// works (the pollers stop re-rendering while a selection is open), but
// inside the AppImage window a button is the dependable path.
function LogCopy({ text }: { text: string }) {
  const { t } = useLang();
  const [copied, setCopied] = useState(false);
  return (
    <Button size="sm" variant="ghost"
            className="h-6 gap-1 px-1.5 text-[10px] text-muted-foreground"
            disabled={!text}
            onClick={async () => {
              if (await copyText(text)) {
                setCopied(true);
                setTimeout(() => setCopied(false), 1500);
              }
            }}>
      {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />} {t('lv.copy')}
    </Button>
  );
}
