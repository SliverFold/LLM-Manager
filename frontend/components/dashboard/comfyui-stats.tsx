'use client';

import { useEffect, useRef, useState } from 'react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { Palette, PowerOff, FileText, Play, ExternalLink, Zap, ChevronDown } from 'lucide-react';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import { toast } from 'sonner';
import type { GPUInfo } from '@/lib/types';
import { openWebUI } from '@/lib/open-webui';
import { VendorChips, type VendorState } from '@/components/dashboard/installer-section';
import { CustomSelect } from '@/components/ui/custom-select';
import { pollMs } from '@/hooks/use-dashboard-data';

interface ComfyUIDevice {
  name: string;
}

interface ComfyUIStatus {
  running: boolean;
  queue_running: number;
  queue_pending: number;
  devices: ComfyUIDevice[];
  avg_gen_s: number | null;
  last_gen_s: number | null;
  total_images: number;
  current_gen_s: number | null;
  port: number | null;
  // Persistent media counters (totals ledger) — cumulative since the
  // manager first tracked this ComfyUI, independent of stop/start cycles.
  media_images?: number;
  media_videos?: number;
  media_audio?: number;
}

// --- Media engines (/api/media/status): Radiance .rad engines and the
// Paiton single-model media launchers. Containers, not services.json
// entries, so starting one never needs a manager restart. ---
interface RadianceModel {
  name: string;
  kind: string;
  size: string;
  tp: number;
  downloaded: boolean;
}
interface PaitonModel {
  slug: string;
  name: string;
  kind: string;
  running: boolean;
  port: number;
  note: string;
  url: string;
  experimental?: boolean;
}
// Media backend engines (InvokeAI/WanGP/Fugue/LocalAI/ACE-Step/DiffRhythm/
// MusicGPT): installed via the Backend Installers cards, started from here,
// each with its own interface port.
interface MediaBackendRow {
  slug: string;
  name: string;
  kind: string;
  port: number | null;
  ui: boolean;
  url: string;
  installed: boolean;
  note: string;
  running: boolean;
  startable?: boolean;
  llm?: boolean;
  experimental?: boolean;
  gpus?: Record<string, string> | null;
  active?: { vendor: string; stack?: string } | null;
  outputs?: { images: number; videos: number; audio: number };
}
interface MediaStatus {
  radiance: { running: boolean; model: string | null; port: number; url: string; models: RadianceModel[]; gpu?: VendorState | null; experimental?: boolean; installed?: boolean };
  paiton: PaitonModel[];
  paiton_installed?: boolean;
  paiton_gpu?: VendorState | null;
  comfyui?: { running: boolean; port: number | null; url: string; gpu?: VendorState | null };
  backends?: MediaBackendRow[];
}

// Engine id: 'comfyui' | 'radiance' | 'paiton' | any installed backend slug.
type Engine = string;

const KIND_TAG: Record<string, string> = {
  image: 'cu.kindImage',
  video: 'cu.kindVideo',
  audio: 'cu.kindAudio',
  music: 'cu.kindMusic',
  media: 'cu.kindMedia',
  llm: 'cu.kindLlm',
};

// Capability chips (user palette): Photo = yellow, Video = purple,
// Audio = orange. Unsupported stays a light tint of its hue; supported
// goes bright (fill + ring + bold) — same lit/dim language as VENDOR_CHIP.
const MEDIA_CHIP: Record<string, { on: string; off: string }> = {
  image: {
    on: 'border-yellow-300/70 bg-yellow-500/15 text-yellow-300 ring-1 ring-yellow-300/50 font-semibold',
    off: 'border-yellow-500/25 bg-yellow-500/5 text-yellow-500/60',
  },
  video: {
    on: 'border-violet-400/70 bg-violet-500/25 text-violet-300 ring-1 ring-violet-400/50 font-semibold',
    off: 'border-violet-500/25 bg-violet-500/5 text-violet-500/60',
  },
  audio: {
    on: 'border-orange-400/70 bg-orange-500/25 text-orange-300 ring-1 ring-orange-400/50 font-semibold',
    off: 'border-orange-500/25 bg-orange-500/5 text-orange-500/60',
  },
};

// One-line "what this is + what happens once loaded" per engine/backend
// (i18n key per slug; hardware facts belong to the VendorChips row, not
// the prose). Slugs without an entry fall back to the catalog 'note'.
const ENGINE_DESC_KEY: Record<string, string> = {
  comfyui: 'cu.descComfyui',
  radiance: 'cu.descRadiance',
  paiton: 'cu.descPaiton',
  invokeai: 'cu.descInvokeai',
  wangp: 'cu.descWangp',
  fugue: 'cu.descFugue',
  localai: 'cu.descLocalai',
  acestep: 'cu.descAcestep',
  diffrhythm: 'cu.descDiffrhythm',
  musicgpt: 'cu.descMusicgpt',
  sglang: 'cu.descSglang',
  tensorrt: 'cu.descTensorrt',
  koboldcpp: 'cu.descKoboldcpp',
  llamafile: 'cu.descLlamafile',
  basalt: 'cu.descBasalt',
};

// Vendor prefixes cut from picker options so the closed select fits.
function shortHwName(name: string): string {
  return cleanGpuName(name).replace(/^(AMD |NVIDIA |Intel(\(R\))?)/, '').replace(/\s+/g, ' ').trim() || cleanGpuName(name);
}

function cleanGpuName(name: string): string {
  return (name || '').replace(/^cuda:\d+\s+/, '').replace(/\s*:\s*native$/, '');
}

function Metric({ label, value, accent }: { label: string; value: string; accent?: boolean }) {
  return (
    <div className="flex items-center justify-between gap-2">
      <span className="text-muted-foreground">{label}</span>
      <span className={`font-mono truncate ${accent ? 'text-primary' : 'text-foreground'}`}>{value}</span>
    </div>
  );
}

// Kind chip (Photo/Video/Audio) — same visual language as the installer
// picker chips, so tags read the same everywhere.
function KindTag({ kind }: { kind: string }) {
  const { t } = useLang();
  const key = KIND_TAG[kind];
  if (!key) return null;
  return (
    <span className="rounded bg-primary/10 text-primary px-1.5 py-0.5 text-[10px] font-medium shrink-0">
      {t(key)}
    </span>
  );
}

// Persistent media counters (totals ledger). Full-width row under the
// metrics — shown even while stopped, since the numbers are cumulative
// across stop/start cycles. The API port lives at the far end of this
// row (bottom-left of the card); the ComfyUI API counter (generations the
// server served, kept only while it runs) rides in front of the file
// counts on the same line; omitted at 0 so the row stays honest when the
// server restarted.
function MediaCounters({ s, dim, port }: { s: ComfyUIStatus; dim?: boolean; port?: number | null }) {
  const { t } = useLang();
  const value = `${s.media_images ?? 0} ${t('cu.images')} · ${s.media_videos ?? 0} ${t('cu.videos')} · ${s.media_audio ?? 0} ${t('cu.audio')}`;
  return (
    <div className="flex items-center gap-3">
      {port != null && (
        <span className="text-muted-foreground shrink-0">
          {t('cu.port')} <span className="font-mono text-primary">{`:${port}`}</span>
        </span>
      )}
      {(s.total_images ?? 0) > 0 && (
        <span className="text-muted-foreground shrink-0">
          {t('cu.apiGens')}: <span className="font-mono text-foreground">{s.total_images}</span>
        </span>
      )}
      <span className="text-muted-foreground shrink-0 ml-auto">{t('cu.generated')}:</span>
      <span className={`font-mono truncate ${dim ? 'text-muted-foreground' : 'text-foreground'}`}>{value}</span>
    </div>
  );
}

// Same counters for the media-engine cards: installed backends get real
// numbers from a disk scan of their output dirs (backend 'outputs'); the
// API-only engines (Radiance, Paiton) return media in the response, so
// they legitimately show zeros. The API port rides at the bottom-left of
// the card, opposite the counters.
function EngineCounters({ o, port }: { o?: { images: number; videos: number; audio: number }; port?: number | null }) {
  const { t } = useLang();
  const n = o || { images: 0, videos: 0, audio: 0 };
  return (
    <div className="flex items-center gap-3">
      {port != null && (
        <span className="text-muted-foreground shrink-0">
          {t('cu.port')} <span className="font-mono text-primary">{`:${port}`}</span>
        </span>
      )}
      <span className="text-muted-foreground shrink-0 ml-auto">{t('cu.generated')}:</span>
      <span className="font-mono truncate text-foreground">
        {n.images} {t('cu.images')} · {n.videos} {t('cu.videos')} · {n.audio} {t('cu.audio')}
      </span>
    </div>
  );
}

export function ComfyUIStats({ onViewLogs, pollSeconds }: { onViewLogs: (engine: string, slug?: string) => void; pollSeconds?: number }) {
  const { t } = useLang();
  // One card, three engines (the header dropdown switches between them).
  // The choice rides in localStorage so it survives reloads.
  const [engine, setEngine] = useState<Engine>(() => {
    if (typeof window === 'undefined') return 'comfyui';
    const e = localStorage.getItem('lm_media_engine');
    return e || 'comfyui';
  });
  const [status, setStatus] = useState<ComfyUIStatus | null>(null);
  // Collapse: the title row (Start/Stop, engine picker, Logs) stays put.
  // stays; hardware chips, GPU/model pickers, hints and stats hide —
  // same pattern (and persistence habit) as the Total Generation card.
  const [open, setOpen] = useState<boolean>(() => {
    try { return (localStorage.getItem('dashboard.mediaGenOpen') ?? '1') === '1'; } catch { return true; }
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.mediaGenOpen', open ? '1' : '0'); } catch {}
  }, [open]);
  const [media, setMedia] = useState<MediaStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [stopping, setStopping] = useState(false);
  const [gpus, setGpus] = useState<GPUInfo[]>([]);
  const [selectedGpu, setSelectedGpu] = useState<number | null>(null);
  // Radiance takes a CARD SET (cards: [..] in its yaml), so it also offers
  // the both-cards combo in the inline picker; two cards = tensor parallel 2.
  const [selectedGpus, setSelectedGpus] = useState<number[]>([]);
  const [starting, setStarting] = useState(false);
  const [radModel, setRadModel] = useState<string>('');
  const [paitonSlug, setPaitonSlug] = useState<string>('');
  // Client-side smoothing for the "Current" timer: the server value is only
  // sampled every 2s poll, so between polls we extrapolate from the last
  // received (value, timestamp) anchor. Smooth 0.1s ticks, zero extra load.
  const [smoothGenS, setSmoothGenS] = useState<number | null>(null);
  const latestGenRef = useRef<number | null>(null);
  const baseRef = useRef<{ value: number; at: number } | null>(null);

  useEffect(() => {
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl('/api/comfyui/status'));
        const data = await res.json();
        if (!cancelled) {
          latestGenRef.current = data.current_gen_s != null ? data.current_gen_s : null;
          if (data.current_gen_s != null) {
            baseRef.current = { value: data.current_gen_s, at: Date.now() };
          }
          setStatus(data);
          setLoading(false);
        }
      } catch {
        // ignore transient poll failures
      }
    };
    const pollMedia = async () => {
      try {
        const res = await fetch(getApiUrl('/api/media/status'));
        const data = await res.json();
        if (!cancelled) setMedia(data);
      } catch {
        // ignore
      }
    };
    poll();
    pollMedia();
    const id = setInterval(poll, pollMs(pollSeconds));
    const mid = setInterval(pollMedia, pollMs(pollSeconds, 2));
    const ticker = setInterval(() => {
      if (latestGenRef.current == null || !baseRef.current) {
        setSmoothGenS(null);
        return;
      }
      setSmoothGenS(baseRef.current.value + (Date.now() - baseRef.current.at) / 1000);
    }, 100);
    return () => {
      cancelled = true;
      clearInterval(id);
      clearInterval(mid);
      clearInterval(ticker);
    };
  }, [pollSeconds]);

  // Sensible defaults once the media catalog arrives: first downloaded
  // Radiance model, first Paiton launcher.
  useEffect(() => {
    if (!media) return;
    if (!radModel) {
      const dl = media.radiance.models.find((m) => m.downloaded) || media.radiance.models[0];
      if (dl) setRadModel(dl.name);
    }
    if (!paitonSlug) setPaitonSlug(media.paiton[0]?.slug || '');
  }, [media, radModel, paitonSlug]);

  // The GPU list feeds the inline hardware picker. Free VRAM drifts while
  // engines run, so refresh on mount, on engine change, and every 15s.
  useEffect(() => {
    let cancelled = false;
    const load = () => fetch(getApiUrl('/api/gpu'))
      .then((r) => r.json())
      .then((data) => { if (!cancelled && Array.isArray(data)) setGpus(data); })
      .catch(() => {});
    load();
    const id = setInterval(load, pollMs(pollSeconds, 7.5));
    return () => { cancelled = true; clearInterval(id); };
  }, [engine, pollSeconds]);

  // Default to the GPU with the most free VRAM whenever the list arrives
  // and nothing is picked yet (or the picked card disappeared).
  useEffect(() => {
    if (gpus.length === 0) return;
    if (selectedGpu === null || !gpus.some((g) => g.index === selectedGpu)) {
      const best = defaultGpu();
      setSelectedGpu(best);
      setSelectedGpus([best]);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [gpus]);

  // Radiance models declare their tensor-parallel size; a 2-card model
  // pre-selects the both-cards combo (still editable).
  useEffect(() => {
    if (engine !== 'radiance' || gpus.length < 2) return;
    const tp = media?.radiance.models.find((m) => m.name === radModel)?.tp || 1;
    if (tp >= 2) setSelectedGpus(gpus.map((g) => g.index).sort().slice(0, tp));
  }, [engine, radModel, media, gpus]);

  const pickEngine = (e: Engine) => {
    setEngine(e);
    try { localStorage.setItem('lm_media_engine', e); } catch {}
  };

  // A persisted engine choice can outlive the engine: Radiance/Paiton
  // uninstalls must drop the card back to ComfyUI instead of showing an
  // option-less dropdown / phantom start buttons. 'litellm' is also healed:
  // the gateway left this card (0.5.553) — its Start/Stop lives on the
  // Network card now, and an old saved pick must not resurrect it here.
  useEffect(() => {
    if (engine === 'litellm') { pickEngine('comfyui'); return; }
    if (!media) return;
    const radUp = !!media.radiance && (media.radiance.installed || media.radiance.running);
    if (engine === 'radiance' && !radUp) pickEngine('comfyui');
    if (engine === 'paiton' && !media.paiton_installed) pickEngine('comfyui');
  }, [media, engine]);

  // Media backend row for the current engine id (undefined for the three
  // classic engines) — drives body, Start/Stop, Open UI and labels.
  const backendFor = (e: string) => media?.backends?.find((b) => b.slug === e);
  const engineLabel = (e: string) =>
    e === 'comfyui' ? t('cu.engine_comfyui')
    : e === 'radiance' ? t('cu.engine_radiance')
    : e === 'paiton' ? t('cu.engine_paiton')
    : backendFor(e)?.name || e;

  // Hardware support chips for the showing engine: the three classic
  // engines get gpus/active from /api/media/status (installer.main_gpu_info),
  // installed backends carry them on their row. 'active' lights up the one
  // chip this install actually runs on.
  const gpuInfo: VendorState | null =
    engine === 'comfyui' ? (media?.comfyui?.gpu ?? null)
    : engine === 'radiance' ? (media?.radiance?.gpu ?? null)
    : engine === 'paiton' ? (media?.paiton_gpu ?? null)
    : (backendFor(engine) ? { gpus: backendFor(engine)!.gpus, active: backendFor(engine)!.active } : null);

  // 'What can this app make?' chips (Photo/Video/Audio) — same pill language
  // as the VendorChips hardware row above. Derivation is data-driven where
  // the status already carries it: Paiton/Radiance take the union of their
  // catalog model kinds, backend rows parse their catalog 'kind' string
  // (may be multi, 'video/image/audio'). comfyui is static (node-graph
  // studio: images, video, and audio via its output nodes); localai's card
  // kind is 'llm' but its one-click gallery ships SD image + TTS/transcribe
  // audio models, so it gets an explicit extra.
  const caps: Record<string, boolean> = (() => {
    const add = (kinds: string[], into: Record<string, boolean>) => {
      for (const raw of kinds) {
        const k = raw.trim() === 'music' ? 'audio' : raw.trim();
        if (k === 'image' || k === 'video' || k === 'audio') into[k] = true;
      }
    };
    const out: Record<string, boolean> = {};
    if (engine === 'comfyui') {
      add(['image', 'video', 'audio'], out);
    } else if (engine === 'radiance') {
      add(media?.radiance.models.map((m) => m.kind) ?? [], out);
      if (!Object.keys(out).length) out.video = true; // catalog unreadable
    } else if (engine === 'paiton') {
      add(media?.paiton.map((m) => m.kind) ?? [], out);
    } else {
      const b = backendFor(engine);
      if (b) add((b.kind || '').split('/'), out);
      if (engine === 'localai') add(['image', 'audio'], out);
    }
    return out;
  })();

  // 'What this backend does + what happens once loaded' (see ENGINE_DESC_KEY).
  const engineDesc = (b?: MediaBackendRow | null): string => {
    if (b) return t(ENGINE_DESC_KEY[b.slug] || '') || b.note || '';
    return t(ENGINE_DESC_KEY[engine] || '') || '';
  };

  // Radiance and Paiton media are experimental: Start/Stop, logs and VRAM
  // arbitration work, but the images ship no UI we host and their media comes
  // back in the response, so the gallery stays empty and generating means
  // bring-your-own client. The backend sends the flag so it can retire the
  // badge per engine without a frontend change; default true while loading.
  const experimental = engine === 'radiance' ? (media?.radiance?.experimental ?? true)
                       : engine === 'paiton'   ? (media?.paiton?.[0]?.experimental ?? true)
                       : !!backendFor(engine)?.experimental;
  // Radiance/Paiton's note is about the missing generate UI; an experimental
  // BACKEND (Llamafile) does have a UI, it is just not proven on this hardware.
  const experimentalNoteKey = backendFor(engine)
    ? 'cu.experimentalNoteBackend' : 'cu.experimentalNote';

  // The header badge / green border follow whichever engine is showing.
  const running =
    engine === 'comfyui' ? !!status?.running
    : engine === 'radiance' ? !!media?.radiance.running
    : engine === 'paiton' ? !!media?.paiton.some((m) => m.running)
    : !!backendFor(engine)?.running;

  const stop = async () => {
    setStopping(true);
    try {
      if (engine === 'comfyui') {
        const res = await fetch(getApiUrl('/api/comfyui/stop'), { method: 'POST' });
        const data: { ok: boolean; error?: string } = await res.json();
        if (data.ok) toast.success(t('cu.stoppedToast'));
        else toast.error(data.error || t('cu.stopFailed'));
      } else if (backendFor(engine)) {
        const res = await fetch(getApiUrl('/api/media/backend/stop'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ slug: engine }),
        });
        const data: { success: boolean; message?: string } = await res.json();
        if (data.success) toast.success(t('cu.stoppedToast'));
        else toast.error(data.message || t('cu.stopFailed'));
      } else {
        const res = await fetch(getApiUrl('/api/media/stop'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ engine, ...(engine === 'paiton' ? { slug: paitonSlug } : {}) }),
        });
        const data: { success: boolean; message?: string } = await res.json();
        if (data.success) toast.success(t('cu.stoppedToast'));
        else toast.error(data.message || t('cu.stopFailed'));
      }
    } catch (e: any) {
      toast.error(t('cu.stopFailed', { msg: e?.message || String(e) }));
    }
    setStopping(false);
  };

  // --- Start (inline GPU picker) ---
  // Default to the GPU with the most free VRAM — that's the card with the
  // headroom for a workflow.
  const defaultGpu = () => {
    let best: GPUInfo | null = null;
    for (const g of gpus) {
      const free = g.memory_total - g.memory_used;
      if (!best || free > best.memory_total - best.memory_used) best = g;
    }
    return best ? best.index : 0;
  };

  // Engines that accept more than one card today: radiance (tensor
  // parallel) and ComfyUI (both cards visible; GGUF/MultiGPU-style nodes
  // pin their model section to a card via their device input). Everything
  // else starts single-GPU by pinning HIP/CUDA_VISIBLE_DEVICES to the
  // picked card.
  const multiCapable = engine === 'radiance' || engine === 'comfyui';
  const multiOn = multiCapable && selectedGpus.length > 1;
  const pickHw = (v: string) => {
    if (v === 'multi') {
      setSelectedGpus(gpus.map((g) => g.index).sort());
    } else {
      const idx = Number(v);
      setSelectedGpu(idx);
      setSelectedGpus([idx]);
    }
  };
  const hwValue = multiOn ? 'multi' : String(selectedGpu ?? gpus[0]?.index ?? 0);

  const start = async () => {
    setStarting(true);
    try {
      let res: Response;
      if (engine === 'comfyui') {
        // A box with no GPU list has nothing to select, so send no gpu key at
        // all and let the backend start on CPU. It used to be unstartable: the
        // picker had no index to offer, this call sent gpu=null, and the gate
        // answered 400 — while the guard below returned without even trying.
        const noGpus = gpus.length === 0;
        if (!multiOn && selectedGpu === null && !noGpus) { setStarting(false); return; }
        const payload: Record<string, unknown> =
          (noGpus && !multiOn && selectedGpu === null)
            ? {}
            : { gpu: multiOn ? [...selectedGpus].sort((a, b) => a - b) : selectedGpu };
        res = await fetch(getApiUrl('/api/comfyui/start'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
      } else if (engine === 'radiance') {
        if (!radModel || selectedGpus.length === 0) { setStarting(false); return; }
        res = await fetch(getApiUrl('/api/media/radiance/start'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: radModel, gpus: selectedGpus }),
        });
      } else if (backendFor(engine)) {
        if (selectedGpu === null) { setStarting(false); return; }
        res = await fetch(getApiUrl('/api/media/backend/start'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ slug: engine, gpu: selectedGpu }),
        });
      } else {
        if (selectedGpu === null) { setStarting(false); return; }
        res = await fetch(getApiUrl('/api/media/paiton/start'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ slug: paitonSlug, gpu: selectedGpu }),
        });
      }
      const data: { success: boolean; message?: string } = await res.json();
      if (data.success) {
        toast.success(t('cu.startedEngine', { engine: engineLabel(engine) }));
      } else {
        toast.error(data.message || t('cu.startFailed'));
      }
    } catch (e: any) {
      toast.error(t('cu.startFailed', { msg: e?.message || String(e) }));
    } finally {
      setStarting(false);
    }
  };

  // per-backend phrasing for the no-web-UI label (installer status 'ui')
  const uiModeText = (slug: string) =>
    slug === 'fugue' ? t('cu.uiDesktopApp')
    : slug === 'tensorrt' ? t('cu.uiApiOnly')
    : slug === 'diffrhythm' ? t('cu.uiScripts')
    : t('cu.backendNoUi');

  const openUi = () => {
    const b = backendFor(engine);
    if (b) {
      // MEDIA_BACKENDS['url'] is the project HOMEPAGE (the installer's source
      // link) — a UI backend with a port must open its LOCAL app here, not
      // github.com (burned: KoboldCpp opened the repo, LocalAI localai.io).
      // Keep the homepage only for backends that cannot serve a UI.
      if (b.ui && b.port && b.installed) {
        openWebUI(`http://127.0.0.1:${b.port}/`, b.name || 'UI', 'media');
      } else if (b.url) {
        window.open(b.url, '_blank', 'noopener');
      }
      return;
    }
    if (engine === 'comfyui') {
      openWebUI(`http://127.0.0.1:${status?.port || 8188}`, 'ComfyUI', 'comfyui');
    } else if (engine === 'radiance') {
      openWebUI(media?.radiance.url || 'http://127.0.0.1:8004/', 'Radiance', 'media');
    } else {
      const m = media?.paiton.find((p) => p.slug === paitonSlug);
      if (m) openWebUI(`http://127.0.0.1:${m.port}/`, m.name || 'UI', 'media');
    }
  };

  if (loading || !status) {
    return (
      <Card className="bg-card border border-border/50">
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            {t('tot.media')}
          </CardTitle>
        </CardHeader>
        <CardContent>
          <Skeleton className="h-16 w-full" />
        </CardContent>
      </Card>
    );
  }

  const gpu = status.devices.map((d) => cleanGpuName(d.name)).filter(Boolean).join(', ') || '—';
  const desc = engineDesc(backendFor(engine));
  const radSel = media?.radiance.models.find((m) => m.name === radModel);
  const paitonSel = media?.paiton.find((p) => p.slug === paitonSlug);

  return (
    // Running state rides on the card border itself — same green border +
    // faint ring as a running service card, so the state reads at a glance.
    <Card className={`bg-card border ${running ? 'border-emerald-500/60 ring-1 ring-emerald-500/25' : 'border-border/50'}`}>
      <CardHeader className="gap-1.5" style={{ alignContent: 'flex-start' }}>
        {/* 'Media Generation' sits where the service card's name picker sits
            (row 1, x=17); the Start/picker/Logs row below lands on that card's
            action-row line. The row heights are fixed, so collapsing or
            expanding never shifts these controls. */}
        {/* Whole title row is the hit zone (service-card convention): icon,
            the 'Media Generation' text and the dead space between them all
            toggle. The chevron stays for looks + keyboard, but stops its own
            click from bubbling so it toggles once, not twice. */}
        <CardTitle
          className="relative -ml-5 flex h-[26px] cursor-pointer select-none items-center gap-2 pr-8"
          onClick={() => setOpen(v => !v)}
        >
          <Palette className="h-4 w-4 shrink-0 text-primary" />
          <span className="text-base font-bold font-display tracking-tight text-foreground/80">
            {t('tot.media')}
          </span>
          {/* The collapse chevron is absolutely positioned INSIDE the title
              row — it never wraps onto its own line and stays pinned to the
              row whether the card is collapsed or expanded. */}
          <span
            title={open ? t('ui.collapseCard') : t('ui.expandCard')}
            className="absolute right-0 top-1/2 -translate-y-1/2 p-1 text-muted-foreground cursor-pointer"
            onClick={(e) => { e.stopPropagation(); setOpen(v => !v); }}
          >
            <ChevronDown className={`h-4 w-4 transition-transform ${open ? 'rotate-180' : ''}`} />
          </span>
        </CardTitle>
        <div className="-ml-5 flex items-center gap-1.5">
          {running && (
              <Button
                variant="outline"
                size="sm"
                className="h-6 w-[65px] justify-center gap-1 px-2 text-[11px] border-destructive/40 text-destructive hover:bg-destructive/10"
                disabled={stopping}
                onClick={stop}
              >
                <PowerOff className="h-3 w-3" />
                {stopping ? t('cu.stopping') : t('cu.stop')}
              </Button>
            )}
            {!running && backendFor(engine)?.startable !== false && backendFor(engine)?.installed !== false && (
              <Button
                size="sm"
                className="h-6 w-[65px] justify-center gap-1 px-2 text-[11px]"
                disabled={starting || (engine !== 'comfyui' && !media) || gpus.length === 0 ||
                  (multiCapable ? selectedGpus.length === 0 : selectedGpu === null)}
                onClick={start}
              >
                <Play className="h-3 w-3" />
                {starting ? t('cu.starting') : t('cu.start')}
              </Button>
            )}
            {/* Engine switch: ComfyUI node graphs, Radiance media engines,
                Paiton single-model media launchers — one card, one Start. */}
            <CustomSelect
              value={engine}
              onChange={(v) => pickEngine(v as Engine)}
              className="w-[94px]"
              triggerClassName="h-6 w-full border border-border bg-background px-2 text-[11px] font-medium"
              items={[
                { value: 'comfyui', label: t('cu.engine_comfyui') },
                ...(media?.radiance?.installed || media?.radiance?.running
                  ? [{ value: 'radiance', title: t('cu.experimentalNote'), label: t('cu.engine_radiance') }]
                  : []),
                ...(!!media?.paiton_installed
                  ? [{ value: 'paiton', title: t('cu.experimentalNote'), label: t('cu.engine_paiton') }]
                  : []),
                // Only installed backends appear here — start them from the
                // Backend Installers cards first. The LiteLLM gateway is NOT
                // a media generator (0.5.553): its installer card AND its
                // Start/Stop live on the Network card.
                ...(media?.backends?.filter((b) => b.installed && b.slug !== 'litellm').map((b) => ({
                  value: b.slug,
                  title: b.experimental ? t('cu.experimentalNoteBackend') : undefined,
                  label: b.name,
                })) ?? []),
              ]}
            />
            <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]"
              onClick={() => onViewLogs(engine === 'comfyui' ? 'comfyui' : engine,
                                        engine === 'paiton' ? paitonSlug : undefined)}>
              <FileText className="h-3 w-3" />
              {t('cu.logs')}
            </Button>
            {running && (!backendFor(engine) || backendFor(engine)!.ui) && (
              <Button
                variant="outline"
                size="sm"
                className="h-6 gap-1 px-2 text-[11px]"
                onClick={openUi}
              >
                <ExternalLink className="h-3 w-3" />
                {t('cu.openUi')}
              </Button>
            )}
          {/* Experimental engines get an honest pill before anyone presses
              Start: launcher only, no generate UI, results not saved. */}
            {experimental && (
              <Badge variant="secondary" title={t(experimentalNoteKey)}
                     className="ml-auto bg-amber-500/15 text-amber-600 dark:text-amber-400">
                {t('cu.experimentalBadge')}
              </Badge>
            )}
          {/* No-web-UI backends are labeled up front so Start's behavior
              is obvious: Fugue pops a desktop AppImage window, TensorRT
              serves an API only, DiffRhythm is scripts-only. */}
          {backendFor(engine) && !backendFor(engine)!.ui && (
            <Badge variant="secondary"
                   className="ml-auto bg-amber-500/15 text-amber-600 dark:text-amber-400">
              {uiModeText(backendFor(engine)!.slug)}
            </Badge>
          )}
        </div>
        {open && (<>
        {/* One row under the header buttons: hardware support chips on the
            LEFT (lit for the vendor this install uses), what this app can
            create (Photo/Video/Audio) on the RIGHT. Below them: pick the
            hardware, the 'an LLM can drive all of this' hint, then what
            the engine does, then (in the body) its model picker. No
            not-running / install / start-to-see-stats chatter — the
            Start/Stop button and the card border already say it. */}
        <div className="pt-1 flex items-center justify-between gap-x-3 gap-y-1.5 flex-wrap">
          {gpuInfo && <VendorChips gpus={gpuInfo.gpus} active={gpuInfo.active} />}
          <div className="flex items-center gap-1.5 flex-wrap ml-auto">
            {(['image', 'video', 'audio'] as const).map((k) => {
              const c = MEDIA_CHIP[k];
              const yes = !!caps[k];
              return (
                <span
                  key={k}
                  className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${yes ? c.on : c.off}`}
                >
                  {t(KIND_TAG[k])} {yes ? '✓' : '✗'}
                </span>
              );
            })}
          </div>
        </div>
        {!running && backendFor(engine)?.startable !== false && backendFor(engine)?.installed !== false && gpus.length > 0 && (
          <div className="pt-2">
            <CustomSelect
              value={hwValue}
              onChange={(v) => pickHw(v)}
              title={t('cu.hwSelectTitle')}
              className="w-full max-w-xs"
              triggerClassName="h-8 w-full border border-border bg-background px-2 text-xs"
              items={[
                ...gpus.map((g) => ({
                  value: String(g.index),
                  label: <>GPU {g.index} — {shortHwName(g.name)} · {t('cu.hwFree', { n: ((g.memory_total - g.memory_used) / 1024).toFixed(0) })}</>,
                })),
                ...(multiCapable && gpus.length > 1
                  ? [{ value: 'multi', label: <>{engine === 'comfyui' ? t('cu.hwMultiSplit', { n: gpus.length }) : t('cu.hwMulti', { n: gpus.length })}</> }]
                  : []),
              ]}
            />
          </div>
        )}
        {/* These engines are all driveable over the manager's API — an LLM
            with the manager open can start, run and watch them unattended. */}
        <p className="text-xs text-muted-foreground/80 italic pt-2 flex items-center gap-1.5">
          <Zap className="h-3 w-3 shrink-0 text-primary/70" />
          {t('cu.llmHint')}
        </p>
        {desc && (
          <p className="text-xs text-muted-foreground leading-snug pt-1.5">{desc}</p>
        )}
        {experimental && (
          <p className="text-xs text-amber-600/90 dark:text-amber-400/90 leading-snug pt-1.5">
            {t(experimentalNoteKey)}
          </p>
        )}
        </>)}
      </CardHeader>

      {open && (
      <CardContent>
        {engine === 'comfyui' && !status.running && (
          <div className="text-xs">
            <MediaCounters s={status} dim port={status.port ?? media?.comfyui?.port ?? 8188} />
          </div>
        )}
        {engine === 'comfyui' && status.running && (
          <div className="grid grid-cols-2 gap-x-6 gap-y-1.5 text-xs">
            <Metric label={t('cu.gpu')} value={gpu} />
            <Metric label={t('cu.queue')} value={t('cu.queueVal', { r: status.queue_running, p: status.queue_pending })} />
            <Metric
              label={t('cu.avgGenTime')}
              value={status.avg_gen_s != null ? `${status.avg_gen_s.toFixed(1)} s` : '—'}
              accent
            />
            <Metric label={t('cu.lastGen')} value={status.last_gen_s != null ? `${status.last_gen_s.toFixed(1)} s` : '—'} />
            <Metric
              label={t('cu.current')}
              value={smoothGenS != null ? t('cu.elapsed', { n: smoothGenS.toFixed(1) }) : t('cu.idle')}
              accent={smoothGenS != null}
            />
            <div className="col-span-2 border-t border-border/40 pt-1.5">
              <MediaCounters s={status} port={status.port ?? media?.comfyui?.port ?? 8188} />
            </div>
          </div>
        )}

        {engine === 'radiance' && (
          <div className="text-xs space-y-2">
            {/* Pick which .rad generator the engine serves — say why the
                picker is there: one model per server instance. */}
            <p className="text-muted-foreground">{t('cu.modelPickerRadiance')}</p>
            <CustomSelect
              value={radModel}
              onChange={(v) => setRadModel(v)}
              className="w-full"
              triggerClassName="h-8 w-full border border-border bg-background px-2 text-xs"
              // The ✓ mark carries what the green option color used to say —
              // listbox items have no per-option color.
              items={media?.radiance.models.map((m) => ({
                value: m.name,
                label: <>{m.downloaded ? '✓ ' : ''}{m.name} · {m.size} · {m.kind}</>,
              })) ?? []}
            />
            {media?.radiance.running ? (
              <div className="grid grid-cols-2 gap-x-6 gap-y-1.5">
                <Metric label={t('cu.model')} value={media.radiance.model || '—'} accent />
                <div className="col-span-2 flex items-center gap-2 pt-1 border-t border-border/40">
                  <KindTag kind={media.radiance.models.find((m) => m.name === media.radiance.model)?.kind || ''} />
                </div>
              </div>
            ) : (
              <div className="space-y-1.5">
                {radSel && !radSel.downloaded && (
                  <p className="text-destructive/80">{t('cu.dlHint')}</p>
                )}
                <p className="text-muted-foreground">{t('cu.radianceNote')}</p>
              </div>
            )}
            {/* Radiance returns media in the API response — the server keeps
                no files, so these counters stay at zero by design. */}
            <div className="pt-1 border-t border-border/40">
              <EngineCounters port={media?.radiance.port} />
            </div>
          </div>
        )}

        {engine === 'paiton' && (
          <div className="text-xs space-y-2">
            {/* One launcher at a time from this picker (several servers can
                run at once, but the card starts/monitors the selected one). */}
            <p className="text-muted-foreground">{t('cu.modelPickerPaiton')}</p>
            <CustomSelect
              value={paitonSlug}
              onChange={(v) => setPaitonSlug(v)}
              className="w-full"
              triggerClassName="h-8 w-full border border-border bg-background px-2 text-xs"
              items={media?.paiton.map((m) => ({ value: m.slug, label: <>{m.name} · {m.kind}</> })) ?? []}
            />
            {paitonSel && (
              <div className="flex items-center gap-2">
                <KindTag kind={paitonSel.kind} />
                <span className="text-muted-foreground line-clamp-2">{paitonSel.note}</span>
              </div>
            )}
            {/* One status line for the selected launcher — more than one can
                run at once, but they are picked from the dropdown above. */}
            {paitonSel && (
              <div className="flex items-center gap-2 pt-1 border-t border-border/40">
                <span className={`h-1.5 w-1.5 rounded-full shrink-0 ${paitonSel.running ? 'bg-emerald-500' : 'bg-muted-foreground/40'}`} />
                <span className="truncate">{paitonSel.name}</span>
              </div>
            )}
            {/* Paiton media servers speak the OpenAI media APIs — generations
                come back in the response, nothing on disk, so zero is true. */}
            <div className="pt-1 border-t border-border/40">
              <EngineCounters port={paitonSel?.port} />
            </div>
          </div>
        )}

        {(() => {
          const b = backendFor(engine);
          if (!b) return null;
          return (
            <div className="text-xs space-y-2">
              <div className="flex items-center gap-2">
                <KindTag kind={b.kind} />
                {b.installed && (
                  <span className="text-muted-foreground line-clamp-2">{t('cu.modelNoteBackend')}</span>
                )}
              </div>
              {!b.ui && (
                <p className="text-muted-foreground">{uiModeText(b.slug)}</p>
              )}
              <div className="pt-1 border-t border-border/40">
                {/* No model rows here on purpose: download/adopt lives on the
                    backend's installer card; Start auto-serves the first
                    downloaded model, the app loads the rest in its own UI. */}
                <EngineCounters o={b.outputs} port={b.port} />
              </div>
            </div>
          );
        })()}
      </CardContent>
      )}

          </Card>
  );
}
