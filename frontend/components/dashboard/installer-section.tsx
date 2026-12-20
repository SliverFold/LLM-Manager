'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { CardDescription } from '@/components/ui/card';
import { CollapsibleCard } from '@/components/dashboard/collapsible-card';
import { CompactionControls } from '@/components/dashboard/compaction-controls';
import { HoverNote } from '@/components/dashboard/hover-note';
import { ModelMapCard } from '@/components/dashboard/model-map-card';
import { MediaCurationCard } from '@/components/dashboard/media-curation-card';
import { TrainingCard } from '@/components/dashboard/training-card';
import { NetworkCard } from '@/components/dashboard/network-card';
import { CloudCard } from './cloud-card';
import { Orderable } from '@/components/dashboard/orderable';
import { ComfyUIStats } from '@/components/dashboard/comfyui-stats';
import { BasaltTuning } from '@/components/dashboard/basalt-tuning';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { CustomSelect } from '@/components/ui/custom-select';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { toast } from 'sonner';
import { getApiUrl } from '@/lib/api-config';
import { openWebUI, isInApp } from '@/lib/open-webui';
import { pollMs } from '@/hooks/use-dashboard-data';
import { useLang } from '@/lib/i18n';
import { copyText } from '@/lib/clipboard';
import { useSectionOpen } from './card-section';
import { Cpu, Bot, Download, ExternalLink, Play, PowerOff, RefreshCw, CheckCircle2, AlertCircle, Trash2, XCircle, Image as ImageIcon, Sparkles, Brain, ChevronDown, Search, Zap, Gauge, Terminal, Boxes, FileText, Copy, Palette, Link2, SlidersHorizontal, Container } from 'lucide-react';

export type VendorState = {
  gpus?: Record<string, string> | null;
  active?: { vendor: string; stack?: string } | null;
};

// Per-vendor chip palette (user scheme, used EVERYWHERE these chips appear:
// installer cards, media backend cards, ComfyUI stats, service cards):
// Nvidia green, AMD red, Intel blue, CPU grey. Inactive chips stay in their
// vendor colour but muted; the active one goes bright (fill + ring + bold).
// Compatibility is carried by the mark (✓ yes, ◐ partial, ✗ none), not the
// colour. Exported so the service card can share one source of truth.
export const VENDOR_CHIP: Record<string, { label: string; on: string; off: string }> = {
  nvidia: {
    label: 'Nvidia',
    on: 'border-emerald-400/70 bg-emerald-500/25 text-emerald-300 ring-1 ring-emerald-400/50 font-semibold',
    off: 'border-emerald-500/25 bg-emerald-500/5 text-emerald-500/70',
  },
  amd: {
    label: 'AMD',
    on: 'border-red-400/70 bg-red-500/25 text-red-300 ring-1 ring-red-400/50 font-semibold',
    off: 'border-red-500/25 bg-red-500/5 text-red-500/70',
  },
  intel: {
    label: 'Intel',
    on: 'border-blue-400/70 bg-blue-500/25 text-blue-300 ring-1 ring-blue-400/50 font-semibold',
    off: 'border-blue-500/25 bg-blue-500/5 text-blue-500/70',
  },
  cpu: {
    label: 'CPU',
    on: 'border-zinc-300/70 bg-zinc-400/25 text-zinc-200 ring-1 ring-zinc-300/50 font-semibold',
    off: 'border-zinc-500/25 bg-zinc-500/5 text-zinc-400/70',
  },
};

// Basalt-style vendor chips for every installer card. Not installed: the
// vendor support matrix straight from upstream docs (✓ supported, ◐ partial,
// ✗ none). Installed: only the stack actually in use stays lit (ring +
// bold), the rest dim out, and the detected stack version prints alongside
// (ROCm 6.4, CUDA 12.8, Vulkan…). active comes from install artifacts —
// torch wheel tag, CMake flags, bundled runtime dirs, binary names.
export function VendorChips({ gpus, active }: VendorState) {
  const { t } = useLang();
  if (!gpus || !Object.keys(gpus).length) return null;
  const order = ['nvidia', 'amd', 'intel', 'cpu'] as const;
  return (
    <div className="flex items-center gap-1.5 flex-wrap">
      {order
        .filter((k) => gpus[k])
        .map((k) => {
          const lvl = gpus[k];
          const isActive = active?.vendor === k;
          const dim = Boolean(active) && !isActive;
          const v = VENDOR_CHIP[k];
          return (
            <span
              key={k}
              title={`${v.label}: ${lvl === 'yes' ? t('vendorChipYes') : lvl === 'partial' ? t('vendorChipPartial') : t('vendorChipNone')}`}
              className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${isActive ? v.on : v.off} ${dim ? 'opacity-40' : ''}`}
            >
              {v.label} {lvl === 'yes' ? '✓' : lvl === 'partial' ? '◐' : '✗'}
            </span>
          );
        })}
      {active?.stack && (
        <span className="text-[10px] text-muted-foreground font-mono">{active.stack}</span>
      )}
    </div>
  );
}

interface InstallerStatus {
  system: {
    vendor: string;
    vendor_detail: string;
    python: string | null;
    python312: string | null;
    uv: string | null;
    disk_free_gb: number;
  };
  vllm: { installed: boolean; venv: string; version: string | null; rocm_version: string | null; cuda_version?: string | null; installed_at?: string | null; detail: string; gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null };
  docker: { installed: boolean; running: boolean; detail: string };
  searxng?: { installed: boolean; running: boolean; api_ok?: boolean; docker?: boolean; port: number; container?: string; dir?: string };
  paiton_docker: {
    installed: boolean;
    running: boolean;
    image: string | null;
    version: string | null;
    detail: string;
    images?: { tag: string; created: string | null }[];
    weights?: string[];
    installed_at?: string | null;
    gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null;
  };
  paiton: { installed: boolean; version: string | null; detail: string; gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null };
  strata: {
    installed: boolean;
    image: string | null;
    version: string | null;
    cli: boolean;
    cli_version?: string | null;
    detail: string;
    containers: { name: string; running: boolean; status: string }[];
    installed_at?: string | null;
    // Which Strata image family this computer needs (loaders/strata.py resolves
    // it from the card): 'rocm-gfx120x', its vendor ('amd' | 'nvidia' | 'intel')
    // and whether the card has no published image at all.
    family?: string;
    family_backend?: string;
    family_unsupported?: boolean;
    family_note?: string;
    gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null;
  };
  radiance: {
    installed: boolean;
    image: string | null;
    version: string | null;
    detail: string;
    containers: { name: string; running: boolean; status: string }[];
    installed_at?: string | null;
    gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null;
  };
  qwen: { installed: boolean; agent: boolean; code: boolean; version?: string | null; installed_at?: string | null; detail: string; connected_to?: string | null };
  qwen_tools: { installed: boolean; agent: boolean; code: boolean; version?: string | null; installed_at?: string | null; detail: string; connected_to?: string | null };
  codex: { installed: boolean; version: string | null; detail: string; connected_to: string | null };
  aider: { installed: boolean; version: string | null; detail: string; connected_to: string | null };
  opencode: { installed: boolean; version: string | null; detail: string };
  openclaw: { installed: boolean; version: string | null; detail: string };
  openhands: { installed: boolean; version: string | null; detail: string };
  hermes: {
    installed: boolean;
    version: string | null;
    webapp_enabled: boolean | null;
    webapp_reachable: boolean;
    installed_at?: string | null;
    detail: string;
  };
  comfyui: { installed: boolean; dir: string; version: string | null; installed_at?: string | null; detail: string; gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null };
  unsloth: { installed: boolean; dir?: string; venv?: string | null; version: string | null; installed_at?: string | null; detail: string };
  llamafactory: { installed: boolean; dir?: string; venv?: string | null; version: string | null; installed_at?: string | null; detail: string };
  lmstudio: {
    installed: boolean;
    lms: string | null;
    version: string | null;
    installed_at?: string | null;
    detail: string;
    gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null;
  };
  llamacpp: { installed: boolean; version: string | null; installed_at?: string | null; detail: string; gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null };
  ollama: { installed: boolean; version: string | null; installed_at?: string | null; detail: string; gpus?: Record<string, string> | null; active?: { vendor: string; stack?: string } | null };
  guidellm: {
    installed: boolean;
    venv: string;
    version: string | null;
    detail: string;
  };
  intel: {
    installed: boolean;
    venv: string;
    version: string | null;
    detail: string;
  };
  openviking: {
    installed: boolean;
    server: boolean;
    server_version: string | null;
    embed: boolean;
    plugin: boolean;
    hermes_configured: boolean;
    // Will the services come back at next login? null = no service manager to ask.
    // Optional because an older backend simply does not answer the question.
    autostart?: boolean | null;
    mode?: 'service' | 'manager' | null;
    owner?: 'service' | 'manager' | 'both' | 'none' | null;
    service_available?: boolean;
    // 'Will it come back after a reboot?' -- a promise about the chosen mode, not
    // about what is answering right now, so it needs its own word on the card.
    reboot?: 'service' | 'manager' | 'mixed' | 'off' | 'unknown' | null;
    profile?: string;
    profiles?: {
      id: string;
      plugin: boolean;
      configured: boolean;
      is_default: boolean;
    }[];
    installed_at?: string | null;
    detail: string;
  };
  vcc: {
    installed: boolean;
    version: string | null;
    engine: string | null;
    profile: string;
    hermes: boolean;
    detail: string;
    profiles?: {
      id: string;
      installed: boolean;
      version: string | null;
      engine: string | null;
      is_default: boolean;
    }[];
    service_profiles?: Record<string, string>;
  };
  jobs: { kind: string; status: string; log_file: string; started_at: string }[];
  // Windows only: installer kinds that work there; other cards are hidden.
  windows_kinds?: string[];
}

// Picker entries that configure rather than install, so they work everywhere.
const CONFIG_KEYS = new Set(['hermesProfiles', 'modelmap']);

// Hermes Desktop sub-row (0.5.532): unlike system daemons, Hermes Desktop is
// per-user (no root), so the Manager drives it end to end — detect, build as a
// normal installer job (`hermes desktop --build-only`), and launch detached.
// Self-contained: it fetches its own status and hands the build job to the
// section's shared log viewer via onJob.
function HermesDesktopRow({ onJob, jobRunning }: { onJob: (job: string) => void; jobRunning: boolean }) {
  const { t } = useLang();
  const [ds, setDs] = useState<null | { supported: boolean; built: boolean; desktop_entry: boolean; running: boolean; buildable?: boolean; msix?: boolean }>(null);
  const [launching, setLaunching] = useState(false);
  const reload = useCallback(() => {
    fetch(getApiUrl('/api/hermes/desktop'))
      .then(r => r.json())
      .then(d => { if (d.success) setDs(d); })
      .catch(() => {});
  }, []);
  useEffect(() => {
    reload();
    const iv = setInterval(reload, 20000);
    return () => clearInterval(iv);
  }, [reload]);
  const build = useCallback(async () => {
    try {
      const res = await fetch(getApiUrl('/api/installer/hermes-desktop'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      });
      const d = await res.json();
      if (d.success && d.job) onJob(d.job);
      else toast.error(d.message || t('inst.hermesDesktopBuildFail'));
    } catch (e: any) {
      toast.error(`${t('inst.hermesDesktopBuildFail')}: ${e?.message || String(e)}`);
    }
  }, [onJob, t]);
  const launch = useCallback(async () => {
    setLaunching(true);
    try {
      const res = await fetch(getApiUrl('/api/hermes/desktop/launch'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
      });
      const d = await res.json();
      if (d.success) toast.success(t('inst.hermesDesktopLaunched', { pid: d.pid }));
      else toast.error(d.message || t('inst.hermesDesktopLaunchFail'));
      reload();
    } catch (e: any) {
      toast.error(`${t('inst.hermesDesktopLaunchFail')}: ${e?.message || String(e)}`);
    } finally {
      setLaunching(false);
    }
  }, [t, reload]);
  if (!ds || !ds.supported) return null;
  return (
    <div className="mt-2 flex items-center gap-2 flex-wrap border-t border-border/40 pt-2">
      <span className="text-[11px] font-medium">{t('inst.hermesDesktopTitle')}</span>
      {ds.running ? (
        <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
          <CheckCircle2 className="mr-1 h-3 w-3" />{t('inst.hermesDesktopRunning')}
        </Badge>
      ) : ds.built ? (
        <Badge variant="outline">{t('inst.hermesDesktopBuilt')}</Badge>
      ) : (
        <Badge variant="outline">{t('inst.hermesDesktopNotBuilt')}</Badge>
      )}
      {ds.desktop_entry && <Badge variant="outline">{t('inst.hermesDesktopEntry')}</Badge>}
      {ds.buildable !== false && (
        <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                onClick={build} disabled={jobRunning || launching}>
          <Download className="h-3 w-3" />
          {jobRunning ? t('inst.hermesDesktopBuilding') : t('inst.hermesDesktopBuild')}
        </Button>
      )}
      {ds.built && (
        <Button size="sm" variant="ghost" className="h-6 gap-1 px-2 text-[11px]"
                onClick={launch} disabled={launching || jobRunning || ds.running}>
          <Play className="h-3 w-3" />
          {launching ? t('inst.hermesDesktopLaunching') : t('inst.hermesDesktopLaunch')}
        </Button>
      )}
    </div>
  );
}

// The Paiton release models available in the paiton-vllm-plugin repo. The slug
// is passed to the backend's install_paiton.sh; the name is the dropdown label.
// `bits` is the served quantization (so users know the precision they get);
// `size` is the total download estimate (image + weights, which are a separate
// download — the docker image does NOT bundle the weights).
// Download status is fetched from the backend on mount.

// A collapsible installer card: the header (icon + title + status badge +
// chevron) is always visible and clickable; clicking it toggles the full
// content. Collapsed cards show only the minimal "installed / not installed"
// status so the section stays clean.
interface HpProfile {
  id: string;
  live: boolean;
  engine?: string;
  size: number;
  sessions: number;
}

interface HpStatus {
  profiles: HpProfile[];
  live_count: number;
  orphan_count: number;
  vcc?: { policy: string; on: number };
}

function fmtHpSize(bytes: number): string {
  if (bytes >= 1048576) return (bytes / 1048576).toFixed(1) + ' MB';
  if (bytes >= 1024) return (bytes / 1024).toFixed(0) + ' KB';
  return bytes + ' B';
}

// Shared searchable, grouped model picker (the Radiance-style dropdown), now
// used by all installer model downloaders (Paiton / vLLM / LM Studio / Strata
// / Radiance): a search input, an optional row of category chips, models
// grouped by family with a per-model readout, and a ✓ on downloaded models.
export interface ModelPickerEntry {
  key: string;
  name: string;
  family?: string;
  meta?: string;
  tag?: string;
  note?: string;
  downloaded?: boolean;
  pct?: number;
  // Section label rendered above this row inside the dropdown (e.g.
  // 'Benchmarks' before the benchmark installers). Non-clickable.
  header?: string;
  // Small muted annotation after the name ('(Chat/Agent)', a one-line what-
  // it-is for entries whose name alone doesn't say, e.g. OpenViking).
  desc?: string;
  // Sub-tool rows (Hermes VCC under Hermes) sit indented under their parent.
  indent?: boolean;
  // "Installed" chip for the three installer group pickers (Backend /
  // Frontend / System): the label arrives already translated, and the field is
  // simply absent when the thing isn't on the machine. It answers "have I
  // already got this?" while you are still typing in the search box, instead
  // of making you open each card to check.
  installed?: string;
}
// What a model in a picker is FOR — drives the small per-row label chip
// (LLM / Video / Photo / Audio / 3D) and the category chips above the list.
// Backend 'kind' values normalize here: embedding counts as LLM, tts/music/
// audio as Audio, image as Photo.
function useOf(kind?: string): string {
  switch (kind) {
    case 'image': return 'photo';
    case 'video': return 'video';
    case 'tts': case 'music': case 'audio': return 'audio';
    case '3d': return '3d';
    default: return 'llm';
  }
}

const USE_STYLES: Record<string, string> = {
  llm: 'border-sky-500/30 bg-sky-500/10 text-sky-600 dark:text-sky-400',
  photo: 'border-violet-500/30 bg-violet-500/10 text-violet-600 dark:text-violet-400',
  video: 'border-amber-500/30 bg-amber-500/10 text-amber-600 dark:text-amber-400',
  audio: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400',
  '3d': 'border-orange-500/30 bg-orange-500/10 text-orange-600 dark:text-orange-400',
};

// Category chip row for the multimodal pickers (Paiton, Radiance).
function useChips(t: (k: string) => string, uses: string[]) {
  return [
    { key: 'all', label: t('use.all'), match: () => true },
    ...uses.map((u) => ({ key: u, label: t('use.' + u), match: (e: ModelPickerEntry) => useOf(e.tag) === u })),
  ];
}

// Human-readable byte sizes for the live Unsloth catalog (HF returns exact
// byte counts; catalogs elsewhere store pre-formatted strings).
function fmtBytes(n: number): string {
  if (!n || n <= 0) return '?';
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)} GB`;
  if (n >= 1e6) return `${Math.round(n / 1e6)} MB`;
  return `${n} B`;
}

// The selected model's page (Hugging Face) at the bottom of every installer
// card, outside the picker menu — click opens it in a new tab so the user can
// verify the weights/quant/README before downloading.
function ModelSourceLink({ url, name }: { url?: string; name?: string }) {
  if (!url) return null;
  return (
    <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground min-w-0">
      <ExternalLink className="h-3 w-3 shrink-0" />
      <a
        href={url}
        target="_blank"
        rel="noreferrer"
        title={`${name || ''} — ${url}`}
        className="font-mono truncate hover:text-foreground hover:underline underline-offset-2"
      >
        {url.replace(/^https?:\/\//, '')}
      </a>
    </div>
  );
}

// The Docker prerequisite, shown on the cards that run on that engine (Paiton,
// Strata). Until now a red badge was the end of the road: nothing here
// could install Docker, and one sentence mixed together three states with three
// different fixes (nothing installed / client present but no daemon answering /
// socket this account may not write). The probe now names which one it is, and
// the button starts the install job and opens its log -- when the machine needs
// root, or a UAC answer an unattended session cannot give, the exact commands
// written to that log ARE the result.
function DockerGate({ docker, t, onInstall, busy, disabled }: {
  docker?: { installed: boolean; running: boolean; detail?: string } | null;
  t: (k: string) => string;
  onInstall: () => void;
  busy: boolean;
  disabled: boolean;
}) {
  if (!docker) return null;
  return (
    <>
      {docker.installed && docker.running ? (
        <Badge className="bg-sky-500/15 text-sky-600 dark:text-sky-400">
          <CheckCircle2 className="mr-1 h-3 w-3" />
          {t('inst.paitonDockerOk')}
        </Badge>
      ) : (
        <Badge variant="destructive">
          <AlertCircle className="mr-1 h-3 w-3" />
          {t('inst.paitonNoDocker')}
        </Badge>
      )}
      {!docker.running && (
        <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
          onClick={onInstall} disabled={disabled}>
          <Download className="h-3 w-3" />
          {busy ? t('inst.dockerInstalling') : t('inst.dockerInstall')}
        </Button>
      )}
      {docker.detail && (
        <span className="max-w-[320px] truncate text-xs text-muted-foreground font-mono"
          title={docker.detail}>{docker.detail}</span>
      )}
    </>
  );
}


// Collapse arrow for the three picker cards (Backend/Frontend/System). Every
// main-window card has a clickable chevron at its right edge: with the
// group's installer open it folds the card back up; while collapsed it
// focuses the search box, which opens the picker.
function PickerChevron({ open, onCollapse, onExpandFrom }: {
  open: boolean;
  onCollapse: () => void;
  onExpandFrom: (e: { currentTarget: HTMLElement }) => void;
}) {
  const { t } = useLang();
  return (
    <button
      type="button"
      title={open ? t('ui.collapseCard') : t('ui.expandCard')}
      onClick={(e) => { e.stopPropagation(); if (open) onCollapse(); else onExpandFrom(e); }}
      className="shrink-0 p-1 text-muted-foreground transition-colors hover:text-foreground"
    >
      <ChevronDown className={`h-4 w-4 transition-transform ${open ? 'rotate-180' : ''}`} />
    </button>
  );
}

export function ModelPicker({ entries, value, onChange, width = 'w-[420px] max-w-full', placeholder = 'Search models…', disabled, chips, showFamilyHeader = true, onOpenEmpty }: {
  entries: ModelPickerEntry[];
  value: string;
  onChange: (v: string) => void;
  width?: string;
  placeholder?: string;
  disabled?: boolean;
  chips?: { key: string; label: string; match: (e: ModelPickerEntry) => boolean }[];
  showFamilyHeader?: boolean;
  // Called when the picker opens with ZERO entries. The catalogs load once on
  // mount; if the backend was mid-restart at that moment (deploy restarts it)
  // every downloader's list would stay empty forever with no way to recover
  // short of a page reload. Opening an empty picker re-hits the endpoint, and
  // the panel fills in place when the fetch lands.
  onOpenEmpty?: () => void;
}) {
  const { t } = useLang();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [chip, setChip] = useState('all');
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, [open]);
  const filtered = entries.filter((m) => {
    const q = query.trim().toLowerCase();
    const chipOk = !chips || chip === 'all' || (chips.find((c) => c.key === chip)?.match(m) ?? true);
    return chipOk && (!q || m.name.toLowerCase().includes(q) || (m.family || '').toLowerCase().includes(q) || (m.header || '').toLowerCase().includes(q));
  });
  const groups: { family: string; models: ModelPickerEntry[] }[] = [];
  for (const m of filtered) {
    const f = m.family || 'Other';
    const g = groups.find((x) => x.family === f);
    if (g) g.models.push(m);
    else groups.push({ family: f, models: [m] });
  }
  const selected = entries.find((m) => m.key === value);
  // The marker the closed field carries: "Installed" for the installer group
  // pickers, a green check for the model pickers whose selected download is
  // already on disk. Both answer "is it already here?" without opening the
  // list — previously a model card only showed the check while the list was
  // open, so a collapsed card looked like nothing had been downloaded.
  const closedMark = !open && !!(selected?.installed || selected?.downloaded);
  return (
    <div className={`relative ${width} ${disabled ? 'pointer-events-none opacity-50' : ''}`} ref={ref}>
      <Search className="pointer-events-none absolute left-2 top-2.5 h-4 w-4 text-muted-foreground" />
      <input
        value={open ? query : (selected?.name ?? '')}
        onChange={(e) => setQuery(e.target.value)}
        onFocus={() => { setQuery(''); setOpen(true); if (!entries.length) onOpenEmpty?.(); }}
        placeholder={placeholder}
        className={`w-full rounded-md border border-border bg-background py-1 pl-8 text-xs focus:outline-none focus:ring-1 focus:ring-primary ${closedMark ? 'pr-12' : 'pr-8'}`}
      />
      {/* The closed field carries the marker too (a green check by the
          chevron), so a collapsed group still says the tool is on the machine
          without opening it. The version — if any — is in the list row. */}
      {closedMark && (
        <CheckCircle2 className="pointer-events-none absolute right-8 top-2.5 h-4 w-4 text-emerald-500" />
      )}
      <ChevronDown className={`pointer-events-none absolute right-2 top-2.5 h-4 w-4 text-muted-foreground transition-transform ${open ? 'rotate-180' : ''}`} />
      {open && (
        <div className="absolute z-50 mt-1 w-full overflow-hidden rounded-md border border-border bg-popover text-popover-foreground shadow-lg">
          {chips && (
            <div className="flex flex-wrap gap-1 border-b border-border/60 p-1.5">
              {chips.map((c) => (
                <button key={c.key} type="button" onClick={() => setChip(c.key)}
                  className={`rounded-full px-2.5 py-0.5 text-xs ${chip === c.key ? 'bg-primary text-primary-foreground' : 'bg-muted text-muted-foreground hover:bg-muted/70'}`}>
                  {c.label}
                </button>
              ))}
            </div>
          )}
          <div className="max-h-72 overflow-y-auto">
            {groups.length === 0 && <div className="px-3 py-2 text-xs text-muted-foreground">No models match “{query}”</div>}
            {groups.map((g) => (
              <div key={g.family}>
                {showFamilyHeader && <div className="bg-muted/40 px-3 py-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">{g.family}</div>}
                {g.models.map((m) => (
                  <div key={m.key}>
                    {m.header && <div className="bg-muted/40 px-3 py-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">{m.header}</div>}
                    <button type="button"
                      title={m.note ? `${m.name} — ${m.note}` : undefined}
                      onClick={() => { onChange(m.key); setOpen(false); }}
                      className={`flex w-full items-center gap-2 py-1.5 pr-3 text-left text-sm transition-colors hover:bg-accent ${m.indent ? 'pl-7' : 'pl-3'} ${value === m.key ? 'bg-accent/70' : ''}`}>
                      <span className="flex-1 truncate">{m.name}{m.desc && <span className="ml-1.5 text-[11px] text-muted-foreground">{m.desc}</span>}</span>
                    {m.tag && (
                      <span className={`shrink-0 rounded border px-1 py-0.5 text-[9px] font-semibold uppercase tracking-wide ${USE_STYLES[useOf(m.tag)] || USE_STYLES.llm}`}>
                        {t('use.' + useOf(m.tag))}
                      </span>
                    )}
                    {m.meta && <span className="shrink-0 text-[11px] text-muted-foreground">{m.meta}{m.pct ? ` (${m.pct}%)` : ''}</span>}
                    {m.installed && (
                      <span className="shrink-0 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-1.5 py-0 text-[10px] font-medium text-emerald-600 dark:text-emerald-400">
                        {m.installed}
                      </span>
                    )}
                    {m.downloaded && <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />}
                    </button>
                  </div>
                ))}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

// Per-card "Logs" button: opens a dialog listing the last install/update/
// uninstall log files for that installer (from the backend's persistent log
// dir), with a live tail for a job still running. Refreshes every 3 s.
function InstallerLogsButton({ kind, label, t }: {
  kind: string; label: string;
  t: (k: string, v?: Record<string, string | number>) => string
}) {
  const [open, setOpen] = useState(false);
  const [entries, setEntries] = useState<{ file: string; action: string; mtime: number; size: number; running: boolean }[] | null>(null);
  const [selFile, setSelFile] = useState('');
  const [menuOpen, setMenuOpen] = useState(false);
  const [log, setLog] = useState('');
  const currentEntry = entries?.find((e) => e.file === selFile);
  const [loading, setLoading] = useState(false);
  const [copied, setCopied] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    try {
      const res = await fetch(getApiUrl(`/api/installer/logs/${kind}`));
      const d: { success: boolean; entries?: { file: string; action: string; mtime: number; size: number; running: boolean }[] } = await res.json();
      if (!d?.success) return;
      setEntries(d.entries ?? null);
      setSelFile((cur) => cur || d.entries?.find((e) => e.running)?.file || d.entries?.[0]?.file || '');
    } catch { /* backend down */ }
  }, [kind]);

  const loadFile = useCallback(async (file: string) => {
    if (!file) return;
    try {
      const res = await fetch(getApiUrl(`/api/installer/logs/${kind}?file=${encodeURIComponent(file)}`));
      const d: { success: boolean; log?: string } = await res.json();
      if (d?.success) setLog(d.log || '');
    } catch { /* backend down */ }
  }, [kind]);

  useEffect(() => {
    if (!open) return;
    setLoading(true);
    load().finally(() => setLoading(false));
    const iv = setInterval(() => { load(); loadFile(selFile); }, 3000);
    return () => clearInterval(iv);
  }, [open, load, selFile]);

  useEffect(() => { if (selFile) loadFile(selFile); }, [selFile, loadFile]);

  // Keep the tail pinned to the bottom while the selected log grows.
  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [log]);

  const copy = async () => {
    if (await copyText(log)) { setCopied(true); setTimeout(() => setCopied(false), 1500); }
  };

  const hasRunning = !!entries?.some((e) => e.running);

  // Kill a running install/download (e.g. a huge model download started by
  // mistake). The backend SIGTERMs the job's whole process group.
  const [cancelling, setCancelling] = useState(false);
  const cancel = async () => {
    setCancelling(true);
    try {
      await fetch(getApiUrl('/api/installer/cancel'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind }),
      });
    } catch { /* backend down */ }
    setTimeout(async () => {
      await load();
      if (selFile) loadFile(selFile);
      setCancelling(false);
    }, 800);
  };
  return (
    <>
      <Button
        variant="outline"
        size="sm"
        onClick={(e) => { e.stopPropagation(); setOpen(true); }}
        className="h-6 gap-1 px-2 text-[11px]"
        title={`${label} — ${t('inst.logsTitle')}`}
      >
        <FileText className="h-3 w-3" />
        {t('inst.logs')}
      </Button>
      <Dialog open={open} onOpenChange={(o) => { setOpen(o); if (!o) { setLog(''); setEntries([]); setSelFile(''); setMenuOpen(false); } }}>
        <DialogContent className="max-w-4xl max-h-[80vh] bg-background/95 backdrop-blur-xl border-border shadow-2xl">
          <DialogHeader>
            <DialogTitle className="font-display flex items-center gap-2">
              <FileText className="h-4 w-4 text-primary" />
              {label} — {t('inst.logsTitle')}
            </DialogTitle>
          </DialogHeader>
          {!entries ? (
            <p className="text-sm text-muted-foreground">{t('inst.logWaiting')}</p>
          ) : entries.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t('inst.logsEmpty')}</p>
          ) : (
            <div className="space-y-3">
              <div className="flex items-center gap-1.5">
                {/* Recent run times as a themed dropdown (custom listbox, so it
                    follows the app's dark/light style — a native <select>
                    options list ignores it and shows up white). */}
                <div className="relative w-full min-w-0 flex-1">
                  <button type="button" onClick={() => setMenuOpen((o) => !o)}
                    className="flex h-8 w-full items-center justify-between gap-2 rounded-md border border-border/60 bg-muted/40 px-2 text-xs text-foreground hover:bg-muted/60"
                    title={t('inst.logsTitle')}>
                    <span className="truncate">{currentEntry
                      ? currentEntry.action + ' · ' + new Date(currentEntry.mtime * 1000).toLocaleString() + (currentEntry.running ? ' — ' + t('inst.running') : '')
                      : t('inst.logsEmpty')}</span>
                    <ChevronDown className={`h-3.5 w-3.5 shrink-0 transition-transform ${menuOpen ? 'rotate-180' : ''}`} />
                  </button>
                  {menuOpen && (
                    <>
                      <div className="fixed inset-0 z-10" onClick={() => setMenuOpen(false)} />
                      <div className="custom-scrollbar absolute left-0 right-0 top-full z-20 mt-1 max-h-52 overflow-y-auto rounded-md border border-border/60 bg-popover py-1 shadow-lg">
                        {entries.map((e) => (
                          <button key={e.file} type="button"
                            onClick={() => { setSelFile(e.file); setMenuOpen(false); }}
                            className={`block w-full whitespace-nowrap px-2.5 py-1.5 text-left text-xs ${selFile === e.file ? 'bg-primary text-primary-foreground' : 'text-popover-foreground hover:bg-muted'}`}>
                            {e.action} · {new Date(e.mtime * 1000).toLocaleString()}{e.running ? ' — ' + t('inst.running') : ''}
                          </button>
                        ))}
                      </div>
                    </>
                  )}
                </div>
                <Button variant="outline" size="sm" className="h-8 shrink-0 text-xs"
                  onClick={() => { setLoading(true); Promise.all([load(), loadFile(selFile)]).finally(() => setLoading(false)); }}>
                  <RefreshCw className={`h-3 w-3 ${loading ? 'animate-spin' : ''}`} />
                </Button>
                <Button variant="outline" size="sm" className="h-8 shrink-0 gap-1 text-xs" onClick={copy} disabled={!log}>
                  <Copy className="h-3 w-3" />
                  {copied ? t('inst.copied') : t('inst.copy')}
                </Button>
              </div>
              {selFile ? (
                <div ref={scrollRef} className="min-w-0 overflow-x-auto bg-black/50 rounded-lg p-4 max-h-[55vh] overflow-y-auto border border-border/50 custom-scrollbar">
                  <pre className="min-w-0 text-xs font-mono text-foreground whitespace-pre-wrap [overflow-wrap:anywhere]">{log || t('inst.logWaiting')}</pre>
                </div>
              ) : (
                <p className="text-xs text-muted-foreground">{t('inst.logsEmpty')}</p>
              )}
              {hasRunning && (
                <div className="flex items-center justify-between gap-2">
                  <p className="flex items-center gap-1.5 text-xs text-emerald-500/90">
                    <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-500" />
                    {t('inst.running')} — {t('inst.logWaiting')}
                  </p>
                  <Button variant="outline" size="sm" onClick={cancel} disabled={cancelling}
                    className="h-7 shrink-0 gap-1 border-red-500/40 text-xs text-red-500 hover:bg-red-500/10">
                    <XCircle className="h-3 w-3" />
                    {t('inst.stop')}
                  </Button>
                </div>
              )}
            </div>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}

// ── Model tools (Qwen / Codex / Aider) — HIDDEN for now ──────────────
// The whole feature stays in the system (backend installers, status
// polling, i18n keys) — only this section's UI is hidden. NOTE: we plan
// to return to the model tools later; flip this back to true to bring the
// section back.
const SHOW_MODEL_TOOLS = false;
// Installer groups — a loaded card renders directly under its group's picker
// row, pushing the other rows below it.
const BACKEND_KEYS = new Set(['vllm', 'paiton', 'docker', 'radiance', 'lmstudio', 'llamacpp', 'ollama', 'strata', 'comfyui', 'unsloth', 'llamafactory', 'invokeai', 'wangp', 'fugue', 'localai', 'acestep', 'diffrhythm', 'musicgpt', 'sglang', 'tensorrt', 'koboldcpp', 'llamafile', 'basalt']);
// Media generation backends (backend installer cards + media service engines).
// Their catalog lives in installer.MEDIA_BACKENDS; the FE renders ONE generic
// card per open slug, formatted exactly like the ComfyUI card.
const MEDIA_SLUGS = ['invokeai', 'wangp', 'fugue', 'localai', 'litellm', 'acestep', 'diffrhythm', 'musicgpt', 'sglang', 'tensorrt', 'koboldcpp', 'llamafile', 'basalt'];
// LiteLLM is the access gateway, not a media generator: its install/start/
// stop card lives on the Network rail next to Serve and Model access, even
// though its card body reuses the generic media-backend renderer (it stays in
// MEDIA_SLUGS for that renderer).
const GATEWAY_KEYS = new Set(['litellm']);
const FRONTEND_KEYS = new Set(['hermes', 'openviking', 'vcc', 'guidellm', 'intel', 'opencode', 'openclaw', 'openhands', 'searxng']);
const SYSTEM_KEYS = new Set(['hermesProfiles', 'modelmap', 'qwen', 'codex', 'aider']);

export function InstallerSection({ activeServiceKey = '', orderLeft = [], onMoveUpCard = () => {}, onViewComfyuiLogs = () => {}, pollSeconds }: {
  activeServiceKey?: string;
  orderLeft?: string[];
  onMoveUpCard?: (id: string) => void;
  onViewComfyuiLogs?: (engine: string, slug?: string) => void;
  pollSeconds?: number;
}) {
  const { t } = useLang();
  const [status, setStatus] = useState<InstallerStatus | null>(null);
  // Bumped by install/uninstall/update completions so the Installed badges
  // flip the moment a job ends instead of waiting for the next poll tick.
  const [statusTick, setStatusTick] = useState(0);
  const [venv, setVenv] = useState('~/vllm-venv');
  const [channel, setChannel] = useState<'nightly' | 'stable'>('nightly');
  const [comfyDir, setComfyDir] = useState('~/ComfyUI-plain');
  const [qwenVenv, setQwenVenv] = useState('~/qwen-tools-venv');
  const [installing, setInstalling] = useState<null | 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'guidellm' | 'intel' | 'openviking' | 'qwen' | 'codex' | 'aider' | 'vcc' | 'llamacpp' | 'ollama' | 'opencode' | 'openclaw' | 'openhands' | 'searxng' | 'unsloth' | 'llamafactory' | 'docker'>(null);
  const [paitonInstalling, setPaitonInstalling] = useState(false);
  const [paitonDownloading, setPaitonDownloading] = useState(false);
  const [paitonDelete, setPaitonDelete] = useState(false);
  // Newest install/update/uninstall log time per kind — the small "Updated:
  // date" line under each card's Logs button. Polls every 60 s so the date
  // refreshes once an install/update/uninstall finishes.
  const [lastLogTimes, setLastLogTimes] = useState<Record<string, { ts: number; action: string } | null>>({});
  // Small date-line label — matches the newest log's action word
  const lastLogLabel = (action?: string) =>
    action === 'install' ? t('inst.installedDate')
    : action === 'uninstall' ? t('inst.uninstalled')
    : t('inst.updated');
  useEffect(() => {
    let cancelled = false;
    const load = () => {
      fetch(getApiUrl('/api/installer/last-logs'))
        .then((r) => r.json())
        .then((d) => { if (!cancelled && d?.success && d.last) setLastLogTimes(d.last); })
        .catch(() => {});
    };
    load();
    const iv = setInterval(load, 60_000);
    return () => { cancelled = true; clearInterval(iv); };
  }, [statusTick]);
  const [paitonModel, setPaitonModel] = useState('qwen4-35b');
  const [strataInstalling, setStrataInstalling] = useState(false);
  // Strata update check (the card's Update button): the check result + the
  // in-flight states.
  interface StrataUpdateCheck {
    success: boolean;
    installed: boolean;
    current: { image: string | null; cli: string | null };
    latest: { tag: string; version: string; name: string; date: string; notes: string; image: string | null } | null;
    up_to_date: boolean;
    release_pending: boolean;
    message?: string;
  }
  const [strataCheck, setStrataCheck] = useState<StrataUpdateCheck | null>(null);
  const [strataChecking, setStrataChecking] = useState(false);
  const [strataUpdating, setStrataUpdating] = useState(false);
  // Paiton update check (the card's Update button): the local paiton-vllm-plugin
  // checkout vs origin/main (new upstream commits = new release activity).
  interface PaitonUpdateCheck {
    success: boolean;
    installed: boolean;
    current: { commit: string | null; date: string | null };
    latest: { commit: string | null; date: string | null };
    up_to_date: boolean;
    ahead: number;
    behind: number;
    commits: string[];
    diffstat: string[];
    message?: string;
  }
  const [paitonCheck, setPaitonCheck] = useState<PaitonUpdateCheck | null>(null);
  const [paitonChecking, setPaitonChecking] = useState(false);
  const [paitonUpdating, setPaitonUpdating] = useState(false);
  // Strata model download (the card's model selector + Install button):
  // catalog from /api/installer/strata/models, selected model, download state.
  interface StrataModel { name: string; family: string; model: string; kind?: string; size: string; bits: string; url?: string; nvidia?: boolean; service: boolean; local?: { on_disk: boolean; bytes_gb: number; verified: boolean } }
  const [strataModels, setStrataModels] = useState<StrataModel[]>([]);
  const [strataModel, setStrataModel] = useState('');
  const [strataDownloading, setStrataDownloading] = useState(false);
  const [strataDeleting, setStrataDeleting] = useState(false);
  // Turn a downloaded model into a service from this card (Create service).
  const [strataCreating, setStrataCreating] = useState(false);
  // Display labels for the Strata family keys (shown as group headers in the picker).
  const STRATA_FAMILY_LABELS: Record<string, string> = {
    qwen: 'Qwen3.8-Flash-Next', swift: 'Swift 1.5', coder: 'Qwen3.8 Coder',
    unsloth: 'Qwen3.8 (Unsloth)', gyro: 'Qwen3.8 (Gyro)', nvfp4: 'Qwen3.8 NVFP4 (NVIDIA)',
    qwen36: 'Qwen3.6-35B', ornith: 'Ornith-1.5', 'hy4-flash': 'Hy4-Flash', 'inkling-2-mini': 'Inkling-2-Mini',
    'qwen4-35b-a3b': 'Qwen4-35B-A3B',
  };
  useEffect(() => {
    fetch(getApiUrl('/api/installer/strata/models'))
      .then((r) => r.json())
      .then((d) => {
        if (d?.success && Array.isArray(d.models)) {
          setStrataModels(d.models);
          setStrataModel((cur) => cur || d.models[0]?.name || '');
        }
      })
      .catch(() => {});
    fetch(getApiUrl('/api/installer/radiance/models'))
      .then((r) => r.json())
      .then((d) => {
        if (d?.success && Array.isArray(d.models)) {
          setRadianceModels(d.models);
          setRadianceModel((cur) => cur || d.models[0]?.name || '');
        }
      })
      .catch(() => {});
  }, []);
  // ComfyUI model catalog — re-fetched when the card's checkout dir changes so
  // the picker always reads the models dir of the dir field above it.
  useEffect(() => {
    fetch(getApiUrl(`/api/installer/comfyui/models?dir=${encodeURIComponent(comfyDir)}`))
      .then((r) => r.json())
      .then((d) => {
        if (d?.success && Array.isArray(d.models)) {
          setComfyuiModels(d.models);
          setComfyuiModel((cur) => cur || d.models[0]?.slug || '');
        }
      })
      .catch(() => {});
  }, [comfyDir]);
  // Model downloaders (vLLM + LM Studio)
  const [vllmModels, setVllmModels] = useState<{ slug: string; name: string; size: string; vram?: number | null; family?: string; kind?: string; url?: string; downloaded?: boolean; download_pct?: number }[]>([]);
  const [lmstudioModels, setLmstudioModels] = useState<{ slug: string; name: string; size: string; vram?: number | null; family?: string; kind?: string; url?: string; downloaded?: boolean; download_pct?: number }[]>([]);
  const [paitonModels, setPaitonModels] = useState<{ slug: string; name: string; bits: string; size: string; family?: string; kind?: string; url?: string; note?: string; managed?: boolean; downloaded?: boolean; download_pct?: number }[]>([]);
  const [vllmModel, setVllmModel] = useState('');
  const [lmstudioModel, setLmstudioModel] = useState('');
  const [vllmModelDownloading, setVllmModelDownloading] = useState(false);
  const [lmstudioModelDownloading, setLmstudioModelDownloading] = useState(false);
  // Model FILE deletion (the Delete button shown when the picked model is
  // already downloaded) — one busy flag per downloader card.
  const [vllmModelDeleting, setVllmModelDeleting] = useState(false);
  const [lmstudioModelDeleting, setLmstudioModelDeleting] = useState(false);
  // llama.cpp + Ollama downloaders share the curated GGUF catalog: llama.cpp
  // gets the files in ~/models/gguf (its model-scan dir), Ollama pulls the
  // same repos natively (ollama pull hf.co/<repo>:<QUANT>).
  const [llamacppModels, setLlamacppModels] = useState<{ slug: string; name: string; size: string; vram?: number | null; family?: string; kind?: string; url?: string; downloaded?: boolean; download_pct?: number }[]>([]);
  const [ollamaModels, setOllamaModels] = useState<{ slug: string; name: string; size: string; vram?: number | null; family?: string; kind?: string; url?: string; downloaded?: boolean; download_pct?: number }[]>([]);
  const [llamacppModel, setLlamacppModel] = useState('');
  const [ollamaModel, setOllamaModel] = useState('');
  const [llamacppModelDownloading, setLlamacppModelDownloading] = useState(false);
  const [ollamaModelDownloading, setOllamaModelDownloading] = useState(false);
  const [llamacppModelDeleting, setLlamacppModelDeleting] = useState(false);
  const [ollamaModelDeleting, setOllamaModelDeleting] = useState(false);
  // Unsloth card: LIVE HuggingFace catalog (30 most-downloaded unsloth/* GGUF
  // repos, newest release first) with real per-quant sizes; downloads land in
  // ~/models/gguf — the scan dir the Unsloth GGUF picker reads — so a model
  // downloaded here can be served right away.
  const [unslothModels, setUnslothModels] = useState<{
    repo: string; name: string; slug: string; updated: string; tier: string; size: number;
    downloads: number; likes: number; recommended?: string | null;
    files: { file: string; size: number; quant: string }[];
    downloaded?: boolean; download_pct?: number;
  }[]>([]);
  const [unslothModel, setUnslothModel] = useState('');
  const [unslothQuant, setUnslothQuant] = useState('');
  const [unslothModelDownloading, setUnslothModelDownloading] = useState(false);
  const [unslothModelDeleting, setUnslothModelDeleting] = useState(false);
  const [unslothRefreshing, setUnslothRefreshing] = useState(false);
  // GGUF download destinations: gguf_dirs + scanned drive mounts (from
  // /api/models/scan-roots). Shown as a picker when a drive is mounted.
  const [ggufDests, setGgufDests] = useState<string[]>([]);
  const [ggufDest, setGgufDest] = useState('');
  const [uninstalling, setUninstalling] = useState<null | 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'guidellm' | 'intel' | 'openviking' | 'strata' | 'radiance' | 'qwen' | 'codex' | 'aider' | 'llamacpp' | 'ollama' | 'opencode' | 'openclaw' | 'openhands' | 'searxng' | 'unsloth' | 'llamafactory' | 'vcc'>(null);
  const [updating, setUpdating] = useState<null | 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'guidellm' | 'intel' | 'openviking' | 'strata' | 'qwen' | 'codex' | 'aider' | 'llamacpp' | 'ollama' | 'opencode' | 'openclaw' | 'openhands' | 'unsloth' | 'llamafactory'>(null);
  const [radianceInstalling, setRadianceInstalling] = useState(false);
  const [radianceUpdating, setRadianceUpdating] = useState(false);
  const [radianceDownloading, setRadianceDownloading] = useState(false);
  const [radianceDeleting, setRadianceDeleting] = useState(false);
  const [radianceModels, setRadianceModels] = useState<{ name: string; repo: string; url?: string; file: string; size: string; tp: number; kind: string; family?: string; downloaded?: boolean }[]>([]);
  const [radianceModel, setRadianceModel] = useState('');
  // ComfyUI model downloader (curated photo/video/audio catalog — quants and
  // turbo/fast variants included); same picker + badge + delete flow as the
  // other backend downloaders.
  const [comfyuiModels, setComfyuiModels] = useState<{ slug: string; name: string; family?: string; kind: string; size: string; url?: string; note?: string; downloaded?: boolean }[]>([]);
  const [comfyuiModel, setComfyuiModel] = useState('');
  const [comfyuiDownloading, setComfyuiDownloading] = useState(false);
  const [comfyuiDeleting, setComfyuiDeleting] = useState(false);
  // Media backends: rows from /api/installer/media/backends + per-slug model
  // catalogs + busy flags (one slug at a time per flag, like the comfy group).
  interface MediaBackendRow { slug: string; name: string; kind: string; url: string; dir: string; port: number | null; ui: boolean; note: string; installed: boolean; version: string | null; running: boolean; gpus?: Record<string, string>; active?: { vendor: string; stack?: string } | null; win_installable?: boolean; win_note?: string }
  interface MediaModelRow { slug: string; name: string; family?: string; kind: string; size: string; url?: string; note?: string; downloaded?: boolean; managed?: boolean; elsewhere?: string[] }
  const [mediaBackends, setMediaBackends] = useState<MediaBackendRow[]>([]);
  const [mediaModels, setMediaModels] = useState<Record<string, MediaModelRow[]>>({});
  const [mediaModelSel, setMediaModelSel] = useState<Record<string, string>>({});
  const [mediaInstalling, setMediaInstalling] = useState<string | null>(null);
  const [mediaUninstalling, setMediaUninstalling] = useState<string | null>(null);
  const [mediaUpdating, setMediaUpdating] = useState<string | null>(null);
  const [mediaDownloading, setMediaDownloading] = useState<string | null>(null);
  const [mediaAdopting, setMediaAdopting] = useState<string | null>(null);
  const [mediaDeleting, setMediaDeleting] = useState<string | null>(null);
  // Which unportable-on-Windows media row has its reason spelled out (the chip
  // is a button so phones, which have no hover, can still read the why).
  const [mediaWhy, setMediaWhy] = useState<string | null>(null);
  // LiteLLM gateway runtime (0.5.553): Start/Stop moved off the Media
  // Generation card onto the gateway's installer card on the Network card.
  const [gwToggling, setGwToggling] = useState<null | 'start' | 'stop'>(null);

  const [removeVenv, setRemoveVenv] = useState(false);
  const [removeCheckout, setRemoveCheckout] = useState(false);
  const [removeWorkspace, setRemoveWorkspace] = useState(false);
  const [vccProfile, setVccProfile] = useState('');
  const [ovProfile, setOvProfile] = useState('');
  // Windows only, and only because there is nothing to fall back to there:
  // llama-cpp-python publishes no Windows wheel, so an install that guesses
  // "local embedder" writes a config pointing at a port nothing listens on. The
  // card asks instead. POSIX always builds its own embedder and hides this.
  const [ovEmbed, setOvEmbed] = useState('');
  const [ovLocalEmbed, setOvLocalEmbed] = useState(false);
  const [vccToggling, setVccToggling] = useState<null | 'vcc' | 'compressor'>(null);
  const [hpData, setHpData] = useState<HpStatus | null>(null);
  const [hpChecking, setHpChecking] = useState(false);
  const [hpRemoving, setHpRemoving] = useState('');
  const [hpConfirm, setHpConfirm] = useState(false);
  const [vccAllBusy, setVccAllBusy] = useState(false);
  // "Connect to a model" for the model tools (codex/aider): the manager's
  // services (for the select), the selected service, and which tool is
  // being connected right now.
  const [svcOptions, setSvcOptions] = useState<{ key: string; name: string; running: boolean }[]>([]);
  const [connectService, setConnectService] = useState('');
  const [connecting, setConnecting] = useState<null | 'codex' | 'aider' | 'qwen'>(null);
  useEffect(() => {
    fetch(getApiUrl('/api/services'))
      .then((r) => r.json())
      .then((d) => {
        const list = Object.entries(d || {}).map(([key, s]: [string, any]) => ({
          key,
          name: s.name || s.model || key,
          running: s.status === 'running',
        }));
        setSvcOptions(list);
        // Default to the running service (that's the "active model").
        setConnectService((cur) => {
          if (cur) return cur;
          return list.find((s) => s.running)?.key || list[0]?.key || '';
        });
      })
      .catch(() => {});
  }, []);
  // Initial profile scan on mount: the card should show the latest scan
  // instead of "Not checked" — the GET is a read-only directory scan, so
  // running it once in the background is cheap.
  useEffect(() => {
    fetch(getApiUrl('/api/hermes/profiles'))
      .then((r) => r.json())
      .then((d) => { if (d && Array.isArray(d.profiles)) setHpData(d); })
      .catch(() => {});
  }, []);
  const [logJob, setLogJob] = useState<string | null>(null);
  const [logJobType, setLogJobType] = useState<'install' | 'uninstall' | 'update'>('install');
  const [logText, setLogText] = useState('');
  const [logStatus, setLogStatus] = useState('running');
  const [restartingGateway, setRestartingGateway] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  // The installer card shown under the pickers. Cards render FULL — there is
  // no collapsed state: clicking a card's title row closes it, and picking a
  // different installer from any picker swaps in that card (open), removing
  // the one that was there.
  // Installer cards open independently per group — up to one per group
  // (backend/frontend/system) at a time, so several can be open at once.
  // Picking an entry opens that card (replacing any card in the same group);
  // the card's title row or the group's label/icon closes it.
  const [openCards, setOpenCards] = useState<Set<string>>(() => {
    // Which installer card is open per group survives reloads — collapsing the
    // Backend (or Frontend/System) card no longer re-expands on refresh.
    try {
      const raw = localStorage.getItem('dashboard.installerOpen');
      if (raw !== null) return new Set(JSON.parse(raw) as string[]);
    } catch {}
    return new Set(['vllm']);
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.installerOpen', JSON.stringify([...openCards])); } catch {}
  }, [openCards]);
  // 0.5.557: the LiteLLM gateway installer is a named, collapsible SECTION at
  // the top of the Network card body — its own persisted open/closed state, no
  // header dropdown and no entry in the installer picker groups. It belongs
  // there because the gateway is what LAN and tailnet model access both run
  // through (Model access publishes it, peers route through it).
  const gwRow = mediaBackends.find((b) => b.slug === 'litellm');
  const [gwOpen, setGwOpen] = useSectionOpen('netGateway', true);
  // On Windows only the kinds the backend lists have an installer there.
  // Remembered across reloads: the first status after a backend restart can
  // take seconds, and the Linux-only cards must not flash up meanwhile.
  const [savedWinKinds, setSavedWinKinds] = useState<string[] | null>(() => {
    try { return JSON.parse(localStorage.getItem('dashboard.windowsKinds') || 'null') as string[] | null; } catch { return null; }
  });
  const statusWinKinds = status ? (status.windows_kinds ?? null) : undefined;
  const statusWinKey = statusWinKinds === undefined ? undefined : JSON.stringify(statusWinKinds);
  useEffect(() => {
    if (statusWinKey === undefined) return;  // no status yet: keep the saved list
    setSavedWinKinds(JSON.parse(statusWinKey) as string[] | null);
    try { localStorage.setItem('dashboard.windowsKinds', statusWinKey); } catch {}
  }, [statusWinKey]);
  const winKinds = savedWinKinds ? new Set(savedWinKinds) : null;
  const allowedKey = (k: string) => !winKinds || winKinds.has(k) || CONFIG_KEYS.has(k);
  const openKeyFor = (group: Set<string>) => {
    for (const k of group) if (openCards.has(k) && allowedKey(k)) return k;
    return '';
  };
  const pickInstaller = (key: string) => {
    rememberPick(key);
    setOpenCards((prev) => {
      const next = new Set(prev);
      for (const g of [BACKEND_KEYS, FRONTEND_KEYS, SYSTEM_KEYS, GATEWAY_KEYS]) {
        if (g.has(key)) {
          g.forEach((k) => next.delete(k)); // one card per group
          next.add(key);
          break;
        }
      }
      return next;
    });
  };
  const collapseGroup = (group: Set<string>) => {
    rememberPick(openKeyFor(group)); // even never-picked defaults survive the fold
    setOpenCards((prev) => {
      const next = new Set(prev);
      let changed = false;
      group.forEach((k) => { if (next.delete(k)) changed = true; });
      return changed ? next : prev;
    });
  };
  const closeCard = (key: string) => {
    setOpenCards((prev) => {
      if (!prev.has(key)) return prev;
      const next = new Set(prev);
      next.delete(key);
      return next;
    });
    rememberPick(key);
  };

  // Last picked installer per group. The collapsed picker bar shows it (so the
  // group always names what it last showed), and the group's title/chevron
  // re-open THAT card instead of dropping to the search dropdown.
  const [lastPick, setLastPick] = useState<Record<string, string>>(() => {
    try { return JSON.parse(localStorage.getItem('dashboard.installerLastPick') || '{}') as Record<string, string>; } catch { return {}; }
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.installerLastPick', JSON.stringify(lastPick)); } catch {}
  }, [lastPick]);
  const groupOfKey = (key: string) =>
    GATEWAY_KEYS.has(key) ? 'network' : BACKEND_KEYS.has(key) ? 'backend' : FRONTEND_KEYS.has(key) ? 'frontend' : SYSTEM_KEYS.has(key) ? 'system' : '';
  const rememberPick = (key: string) => {
    const g = groupOfKey(key);
    if (!g) return;
    setLastPick((prev) => (prev[g] === key ? prev : { ...prev, [g]: key }));
  };
  const lastKeyFor = (group: 'backend' | 'frontend' | 'system' | 'network') => {
    const k = lastPick[group] || '';
    return allowedKey(k) ? k : '';
  };
  const expandGroup = (group: 'backend' | 'frontend' | 'system' | 'network', groupKeys: Set<string>, from?: HTMLElement | null) => {
    const last = lastKeyFor(group);
    if (last && groupKeys.has(last)) { pickInstaller(last); return; }
    // Nothing picked yet: opening the search dropdown is the best we can do.
    const input = (from?.parentElement ?? null)?.querySelector('input') as HTMLInputElement | null;
    input?.focus();
  };

  // Poll the detection status (venv changes what we check for vLLM).
  useEffect(() => {
    let active = true;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl(`/api/installer/status?venv=${encodeURIComponent(venv)}&comfy_dir=${encodeURIComponent(comfyDir)}&tools_venv=${encodeURIComponent(qwenVenv)}&vcc_profile=${encodeURIComponent(vccProfile)}&ov_profile=${encodeURIComponent(ovProfile)}`));
        const data: InstallerStatus = await res.json();
        if (active) setStatus(data);
      } catch {
        // backend briefly down — ignore
      }
    };
    poll();
    const id = setInterval(poll, pollMs(pollSeconds, 2.5));
    return () => {
      active = false;
      clearInterval(id);
    };
  }, [venv, comfyDir, qwenVenv, vccProfile, ovProfile, pollSeconds, statusTick]);

  // Preselect the hermes default profile for VCC + OpenViking on first load
  // (never overrides a profile the user picked).
  useEffect(() => {
    const list = status?.vcc?.profiles;
    if (list && list.length > 0) {
      const def = (list.find((p) => p.is_default) || list[0]).id;
      if (vccProfile === '') setVccProfile(def);
      if (ovProfile === '') setOvProfile(def);
    }
  }, [status, vccProfile, ovProfile]);

  // Sync the VCC profile dropdown to the ACTIVE service card's Hermes
  // profile: switch cards and the VCC card follows, so it shows the install
  // state of the profile that card's chat actually uses. Re-fires only when
  // the active card, the mapping, or the profile list actually changes, so a
  // manual pick sticks until the next card switch.
  const vccSp = status?.vcc?.service_profiles;
  const spSig = vccSp ? JSON.stringify(vccSp) : '';
  const profSig = (status?.vcc?.profiles || []).map((p) => p.id).join(',');
  useEffect(() => {
    if (!activeServiceKey || !vccSp) return;
    const target = vccSp[activeServiceKey];
    const list = status?.vcc?.profiles || [];
    if (target && list.some((p) => p.id === target)) {
      setVccProfile(target);
      setOvProfile(target);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeServiceKey, spSig, profSig]);

  // Fetch the curated model lists for the vLLM + LM Studio downloaders.
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const [vres, lres, pres, cres, ores, rres] = await Promise.all([
          fetch(getApiUrl('/api/installer/vllm-models')),
          fetch(getApiUrl('/api/installer/lmstudio-models')),
          fetch(getApiUrl('/api/installer/paiton-models')),
          fetch(getApiUrl('/api/installer/llamacpp-models')),
          fetch(getApiUrl('/api/installer/ollama-models')),
          fetch(getApiUrl('/api/models/scan-roots')),
        ]);
        let rdata: any = null;
        try { rdata = await rres.json(); } catch { rdata = null; }
        if (active && rdata?.success && Array.isArray(rdata.gguf_roots)) {
          setGgufDests(rdata.gguf_roots);
          setGgufDest((cur) => (cur && rdata.gguf_roots.includes(cur) ? cur : rdata.gguf_roots[0] || ''));
        }
        const vdata = await vres.json();
        const ldata = await lres.json();
        const pdata = await pres.json();
        const cdata = await cres.json();
        const odata = await ores.json();
        if (vdata.success) {
          setVllmModels(vdata.models);
          // Only default when the box is empty or holds a slug the catalog
          // doesn't offer — a retry must never stomp a model the user picked.
          if (vdata.models.length) setVllmModel((cur) => (vdata.models.some((m: any) => m.slug === cur) ? cur : vdata.models[0].slug));
        }
        if (ldata.success) {
          setLmstudioModels(ldata.models);
          if (ldata.models.length) setLmstudioModel((cur) => (ldata.models.some((m: any) => m.slug === cur) ? cur : ldata.models[0].slug));
        }
        if (pdata.success) {
          setPaitonModels(pdata.models);
        }
        if (cdata.success) {
          setLlamacppModels(cdata.models);
          if (cdata.models.length) setLlamacppModel((cur) => (cdata.models.some((m: any) => m.slug === cur) ? cur : cdata.models[0].slug));
        }
        if (odata.success) {
          setOllamaModels(odata.models);
          if (odata.models.length) setOllamaModel((cur) => (odata.models.some((m: any) => m.slug === cur) ? cur : odata.models[0].slug));
        }
      } catch {
        // backend briefly down — ignore
      }
    };
    load();
    // Retry once at +4 s and +9 s: the backend restarts during deploys, and a
    // frontend that mounts into that window would otherwise keep empty model
    // catalogs for its entire lifetime (every downloader's search box blank).
    const retryTimers = [4000, 9000].map((ms) => setTimeout(() => { if (active) load(); }, ms));
    return () => { active = false; retryTimers.forEach(clearTimeout); };
  }, []);

  // Unsloth GGUF catalog (top 30 HF repos, newest first): fetched on its own
  // because a cold catalog means ~30 HuggingFace tree calls (~5-8 s) and must
  // never delay the other cards' lists. Fetched once; the card's refresh
  // button re-hits it with ?refresh=1.
  useEffect(() => {
    const fetchUnsloth = () =>
      fetch(getApiUrl('/api/installer/unsloth-models'))
        .then((r) => r.json())
        .then((d) => { if (d?.success && Array.isArray(d.models)) setUnslothModels(d.models); })
        .catch(() => { /* offline — the endpoint serves its last-good cache anyway */ });
    fetchUnsloth();
    const t = setTimeout(fetchUnsloth, 7000);  // cold backend at mount — try again
    return () => clearTimeout(t);
  }, []);

  // Live log while an install job is running (or just finished).
  // Re-fetch one card's model catalog (same endpoint the card loads on mount)
  // so a finished download/delete flips the picker's downloaded badge and the
  // Download/Delete button without a full reload. Selection is kept as-is.
  // Declared before the job-polling effect below, which calls it on completion.
  const refreshModelCatalog = useCallback((kind: 'vllm' | 'lmstudio' | 'llamacpp' | 'ollama' | 'unsloth' | 'paiton' | 'radiance' | 'strata' | 'comfyui') => {
    const url = kind === 'vllm' ? '/api/installer/vllm-models'
      : kind === 'lmstudio' ? '/api/installer/lmstudio-models'
      : kind === 'llamacpp' ? '/api/installer/llamacpp-models'
      : kind === 'ollama' ? '/api/installer/ollama-models'
      : kind === 'unsloth' ? '/api/installer/unsloth-models'
      : kind === 'paiton' ? '/api/installer/paiton-models'
      : kind === 'radiance' ? '/api/installer/radiance/models'
      : kind === 'comfyui' ? `/api/installer/comfyui/models?dir=${encodeURIComponent(comfyDir)}`
      : '/api/installer/strata/models';
    fetch(getApiUrl(url))
      .then((r) => r.json())
      .then((d) => {
        if (!d?.success || !Array.isArray(d.models)) return;
        if (kind === 'vllm') setVllmModels(d.models);
        else if (kind === 'lmstudio') setLmstudioModels(d.models);
        else if (kind === 'llamacpp') setLlamacppModels(d.models);
        else if (kind === 'ollama') setOllamaModels(d.models);
        else if (kind === 'unsloth') setUnslothModels(d.models);
        else if (kind === 'paiton') setPaitonModels(d.models);
        else if (kind === 'radiance') setRadianceModels(d.models);
        else if (kind === 'comfyui') setComfyuiModels(d.models);
        else setStrataModels(d.models);
      })
      .catch(() => {});
  }, [comfyDir]);

  useEffect(() => {
    if (!logJob) return;
    let active = true;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl(`/api/installer/logs?job=${encodeURIComponent(logJob)}`));
        const data: { success: boolean; logs?: string; status?: string; message?: string } = await res.json();
        if (!active) return;
        if (data.success) {
          setLogText(data.logs || '');
          setLogStatus(data.status || 'running');
          if (data.status !== 'running') {
            setInstalling(null);
            setUninstalling(null);
            setUpdating(null);
            setStrataInstalling(false);
            setStrataUpdating(false);
            setRadianceInstalling(false);
            setRadianceUpdating(false);
            // Model-picker download buttons: a finished job (good or bad)
            // frees the button again, and a successful one flips the
            // picker's downloaded badges without a page reload.
            setPaitonDownloading(false);
            setStrataDownloading(false);
            setRadianceDownloading(false);
            setComfyuiDownloading(false);
            setVllmModelDownloading(false);
            setLmstudioModelDownloading(false);
            setLlamacppModelDownloading(false);
            setOllamaModelDownloading(false);
            setUnslothModelDownloading(false);
            setMediaInstalling(null);
            setMediaUninstalling(null);
            setMediaUpdating(null);
            setMediaDownloading(null);
            if (data.status === 'done' && logJob) {
              if (logJob.startsWith('paiton')) refreshModelCatalog('paiton');
              else if (logJob.startsWith('radiance')) refreshModelCatalog('radiance');
              else if (logJob.startsWith('strata')) refreshModelCatalog('strata');
              else if (logJob.startsWith('comfyui_dl')) refreshModelCatalog('comfyui');
              else if (logJob.startsWith('vllm-model')) refreshModelCatalog('vllm');
              else if (logJob.startsWith('lmstudio-model')) refreshModelCatalog('lmstudio');
              else if (logJob.startsWith('llamacpp-model')) refreshModelCatalog('llamacpp');
              else if (logJob.startsWith('ollama-model')) refreshModelCatalog('ollama');
              else if (logJob.startsWith('unsloth-model')) refreshModelCatalog('unsloth');
              else if (logJob.startsWith('media_dl')) refreshMediaModels(logJob.replace('media_dl-', '').split('-')[0]);
              else if (/-(invokeai|wangp|fugue|localai|acestep|diffrhythm|musicgpt)/.test(logJob)) refreshMedia();
            }
            setLogJob(null);
            setStatusTick((x) => x + 1);   // re-detect immediately: a finished
            const done = data.status === 'done';  // install/uninstall must flip
                                                 // the badges without a page reload
            const okKey = logJobType === 'uninstall' ? 'inst.uninstallDone' : logJobType === 'update' ? 'inst.updateDone' : 'inst.installDone';
            const failKey = logJobType === 'uninstall' ? 'inst.uninstallFailed' : logJobType === 'update' ? 'inst.updateFailed' : 'inst.installFailed';
            toast.success(done ? t(okKey) : t(failKey));
          }
        } else if (data.message?.includes('Unknown job')) {
          // The job was lost (e.g. the backend restarted mid-job) — clear all
          // busy states so no card stays stuck on "Installing…/Updating…".
          setInstalling(null);
          setUninstalling(null);
          setUpdating(null);
          setStrataInstalling(false);
          setStrataUpdating(false);
          setRadianceInstalling(false);
          setRadianceUpdating(false);
          setPaitonDownloading(false);
          setStrataDownloading(false);
          setRadianceDownloading(false);
          setComfyuiDownloading(false);
          setVllmModelDownloading(false);
          setLmstudioModelDownloading(false);
          setLlamacppModelDownloading(false);
          setOllamaModelDownloading(false);
          setMediaInstalling(null);
          setMediaUninstalling(null);
          setMediaUpdating(null);
          setMediaDownloading(null);
          setLogJob(null);
          setStatusTick((x) => x + 1);
        }
      } catch {
        // ignore
      }
    };
    poll();
    const id = setInterval(poll, 2000);
    return () => {
      active = false;
      clearInterval(id);
    };
  }, [logJob, logJobType, t, refreshModelCatalog]);

  // Keep the log scrolled to the bottom while new lines arrive.
  useEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [logText]);

  // Which wheel channel the installed vLLM uses: nightly builds carry a
  // '.dev<build>+git...' version. Updates stay on that channel; the picker
  // only matters before install (switching channels = uninstall first).
  const vllmChannel: 'nightly' | 'stable' =
    status?.vllm?.version && /dev\d|nightly/i.test(status.vllm.version) ? 'nightly' : 'stable';

  const startInstall = useCallback(
    async (kind: 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'guidellm' | 'intel' | 'openviking' | 'qwen' | 'codex' | 'aider' | 'vcc' | 'llamacpp' | 'ollama' | 'opencode' | 'openclaw' | 'openhands' | 'searxng' | 'unsloth' | 'llamafactory' | 'docker') => {
      const body = kind === 'vllm' ? { venv, channel: vllm?.installed ? vllmChannel : channel } : kind === 'comfyui' ? { dir: comfyDir } : kind === 'qwen' ? { venv: qwenVenv } : kind === 'vcc' ? { profile: vccProfile } : kind === 'openviking' ? { profile: ovProfile } : {};
      setInstalling(kind);
      try {
        const res = await fetch(getApiUrl(`/api/installer/${kind}`), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setInstalling(null);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setInstalling(null);
      }
    },
    [venv, channel, vllmChannel, status, qwenVenv, comfyDir, vccProfile, ovProfile, t]
  );

  // Switch a profile's compaction engine (vcc <-> compressor). Synchronous:
  // one fast CLI call behind the scenes.
  const setVccEngine = useCallback(
    async (engine: 'vcc' | 'compressor') => {
      setVccToggling(engine);
      try {
        const res = await fetch(getApiUrl('/api/installer/vcc/engine'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ engine, profile: vccProfile }),
        });
        const data: { success: boolean; engine?: string; message?: string } = await res.json();
        if (!data.success) toast.error(data.message || t('inst.startFailed'));
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
      } finally {
        setVccToggling(null);
      }
    },
    [vccProfile, t]
  );

  // Hermes profiles: scan for orphans (profile dirs with no live service
  // card) and remove them — the fresh-install case the card-removal path
  // never sees.
  const checkProfiles = useCallback(async () => {
    setHpChecking(true);
    setHpConfirm(false);
    try {
      const res = await fetch(getApiUrl('/api/hermes/profiles'));
      const d: HpStatus = await res.json();
      if (d && Array.isArray(d.profiles)) setHpData(d);
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
    } finally {
      setHpChecking(false);
    }
  }, [t]);

  const removeHermesProfile = useCallback(async (id: string) => {
    setHpRemoving(id);
    let ok = true;
    try {
      const res = await fetch(getApiUrl('/api/hermes/profiles/remove'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile: id }),
      });
      const d: { success: boolean; message?: string } = await res.json();
      if (!d.success) {
        ok = false;
        toast.error(d.message || 'remove failed');
      }
    } catch (e: any) {
      ok = false;
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
    }
    setHpRemoving('');
    if (ok) checkProfiles();
    return ok;
  }, [checkProfiles, t]);

  const removeAllOrphans = useCallback(async () => {
    if (!hpData) return;
    // Two-step: first click arms (5s window), second click removes.
    if (!hpConfirm) {
      setHpConfirm(true);
      setTimeout(() => setHpConfirm(false), 5000);
      return;
    }
    setHpConfirm(false);
    const orphans = hpData.profiles.filter((p) => !p.live);
    let failed = 0;
    for (const p of orphans) {
      if (!(await removeHermesProfile(p.id))) failed++;
    }
    if (failed > 0) toast.error(`${failed}/${orphans.length} failed`);
  }, [hpConfirm, hpData, removeHermesProfile]);

  // VCC policy across every live profile ('default' included): the plugin is
  // copied from an installed profile (local, no network) and context.engine
  // set on each; the same choice is stored as the auto-apply policy for
  // profiles created later. Reversible — switching back to stock compaction
  // leaves the plugin installed.
  const applyVccAll = useCallback(async () => {
    const engine = hpData?.vcc?.policy === 'vcc' ? 'compressor' : 'vcc';
    setVccAllBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/hermes/profiles/vcc'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ engine }),
      });
      const d: { success: boolean; updated?: number; total?: number; message?: string } = await res.json();
      if (!d.success) toast.error(d.message || 'vcc failed');
      else toast[(d.updated ?? 0) < (d.total ?? 0) ? 'error' : 'success'](t('inst.hpVccDone', { ok: d.updated ?? 0, n: d.total ?? 0 }));
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
    } finally {
      setVccAllBusy(false);
      checkProfiles();
    }
  }, [hpData, checkProfiles, t]);

  const startUninstall = useCallback(
    async (kind: 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'guidellm' | 'intel' | 'openviking' | 'strata' | 'radiance' | 'qwen' | 'codex' | 'aider' | 'llamacpp' | 'ollama' | 'opencode' | 'openclaw' | 'openhands' | 'searxng' | 'unsloth' | 'llamafactory' | 'vcc') => {
      if (kind === 'vllm') {
        if (!window.confirm(t('inst.uninstallConfirm', { venv: venv }))) return;
      } else if (kind === 'guidellm') {
        if (!window.confirm(t('inst.glUninstallConfirm'))) return;
      } else if (kind === 'intel') {
        if (!window.confirm(t('inst.intelUninstallConfirm'))) return;
      } else if (kind === 'hermes') {
        if (!window.confirm(t('inst.disableWebappConfirm'))) return;
      } else if (kind === 'comfyui') {
        if (!window.confirm(t('inst.comfyuiUninstallConfirm', { dir: comfyDir }))) return;
      } else if (kind === 'openviking') {
        if (!window.confirm(t('inst.ovUninstallConfirm'))) return;
      } else if (kind === 'strata') {
        if (!window.confirm(t('inst.strataUninstallConfirm'))) return;
      } else if (kind === 'qwen') {
        if (!window.confirm(t('inst.qwenUninstallConfirm', { venv: qwenVenv }))) return;
      } else if (kind === 'codex') {
        if (!window.confirm(t('inst.codexUninstallConfirm'))) return;
      } else if (kind === 'aider') {
        if (!window.confirm(t('inst.aiderUninstallConfirm'))) return;
      } else if (kind === 'opencode' || kind === 'openclaw' || kind === 'openhands') {
        if (!window.confirm(t('inst.harnessUninstallConfirm'))) return;
      } else if (kind === 'llamacpp') {
        if (!window.confirm(t('inst.llamacppUninstallConfirm', { dir: '~/llama.cpp' }))) return;
      } else if (kind === 'ollama') {
        if (!window.confirm(t('inst.ollamaUninstallConfirm', { dir: '~/ollama' }))) return;
      } else if (kind === 'searxng') {
        if (!window.confirm(t('inst.sxUninstallConfirm'))) return;
      } else if (kind === 'unsloth') {
        if (!window.confirm(t('inst.unslothUninstallConfirm', { dir: '~/unsloth' }))) return;
      } else if (kind === 'llamafactory') {
        if (!window.confirm(t('inst.lfUninstallConfirm', { dir: '~/llama-factory' }))) return;
      } else if (kind === 'vcc') {
        if (!window.confirm(t('inst.vccUninstallConfirm', { profile: vcc?.profile || 'default' }))) return;
      } else {
        if (!window.confirm(t('inst.lmsUninstallConfirm'))) return;
      }
      setUninstalling(kind);
      try {
        const body = {
          kind,
          ...(kind === 'vllm' ? { venv, remove_venv: removeVenv } : {}),
          ...(kind === 'comfyui' ? { dir: comfyDir, remove_checkout: removeCheckout } : {}),
          ...(kind === 'openviking' ? {
            remove_workspace: removeWorkspace,
            profile: ovProfile,
            // Only set on Windows (the controls are hidden elsewhere): an empty
            // endpoint and no local checkbox leaves the choice to the installer,
            // which probes the default port and stops with the reason if nothing
            // is there.
            ...(ovEmbed.trim() ? { embed_api_base: ovEmbed.trim() } : {}),
            ...(ovLocalEmbed ? { local_embed: true } : {}),
          } : {}),
          ...(kind === 'qwen' ? { venv: qwenVenv } : {}),
          ...(kind === 'unsloth' ? { dir: '~/unsloth' } : {}),
          ...(kind === 'llamafactory' ? { dir: '~/llama-factory' } : {}),
          ...(kind === 'vcc' ? { profile: vccProfile } : {}),
        };
        const res = await fetch(getApiUrl('/api/installer/uninstall'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('uninstall');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.uninstallStartFailed'));
          setUninstalling(null);
        }
      } catch (e: any) {
        toast.error(t('inst.uninstallStartFailed', { msg: e?.message || String(e) }));
        setUninstalling(null);
      }
    },
    [venv, removeVenv, qwenVenv, comfyDir, removeCheckout, removeWorkspace, ovProfile, ovEmbed, ovLocalEmbed, t]
  );

  // Update = re-run the idempotent install script in place. For vLLM this
  // re-resolves the latest vendor-correct PyTorch wheels (ROCm from AMD,
  // CUDA from NVIDIA) + the latest vLLM; the others do a quick refresh.
  const startUpdate = useCallback(
    async (kind: 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'guidellm' | 'intel' | 'openviking' | 'strata' | 'qwen' | 'codex' | 'aider' | 'llamacpp' | 'ollama' | 'opencode' | 'openclaw' | 'openhands' | 'unsloth' | 'llamafactory') => {
      if (kind === 'vllm') {
        if (!window.confirm(t('inst.vllmUpdateConfirm', { venv: venv }))) return;
      }
      setUpdating(kind);
      try {
        const body = kind === 'vllm'
          ? { kind, venv, channel: vllmChannel }
          : kind === 'comfyui' ? { kind, dir: comfyDir } : kind === 'qwen' ? { kind, venv: qwenVenv } : { kind };
        const res = await fetch(getApiUrl('/api/installer/update'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('update');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.updateStartFailed'));
          setUpdating(null);
        }
      } catch (e: any) {
        toast.error(t('inst.updateStartFailed', { msg: e?.message || String(e) }));
        setUpdating(null);
      }
    },
    [venv, channel, vllmChannel, qwenVenv, comfyDir, t]
  );

  // Connect a model tool's config (codex/aider) to a manager service. The
  // backend rewrites only the managed marker block inside the tool's own
  // config file — everything else the user has there is preserved.
  const connectTool = useCallback(
    async (tool: 'codex' | 'aider' | 'qwen') => {
      if (!connectService) return;
      setConnecting(tool);
      try {
        const res = await fetch(getApiUrl(`/api/model-tools/${tool}/connect`), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ service_key: connectService }),
        });
        const data: { success: boolean; detail?: string; message?: string } = await res.json();
        if (data.success) {
          const svcName = svcOptions.find((s) => s.key === connectService)?.name || connectService;
          toast.success(t('inst.connectDone', { name: svcName }));
        } else {
          toast.error(data.message || data.detail || t('inst.connectFailed'));
        }
      } catch (e: any) {
        toast.error(`${t('inst.connectFailed')}: ${e?.message || String(e)}`);
      } finally {
        setConnecting(null);
      }
    },
    [connectService, svcOptions, t]
  );

  const startPaiton = useCallback(
    async () => {
      const dockerOk = status?.docker?.installed && status?.docker?.running;
      if (!dockerOk) {
        toast.error(t('inst.paitonNoDocker'));
        return;
      }
      if (!window.confirm(t('inst.paitonConfirm'))) return;
      setPaitonInstalling(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/paiton'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: paitonModel }),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setPaitonInstalling(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setPaitonInstalling(false);
      }
    },
    [status, t, paitonModel]
  );

  const startPaitonDownload = useCallback(
    async () => {
      const dockerOk = status?.docker?.installed && status?.docker?.running;
      if (!dockerOk) {
        toast.error(t('inst.paitonNoDocker'));
        return;
      }
      if (!window.confirm(t('inst.paitonDownloadConfirm'))) return;
      setPaitonDownloading(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/paiton-download'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: paitonModel }),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setPaitonDownloading(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setPaitonDownloading(false);
      }
    },
    [status, t, paitonModel]
  );

  const startStrata = useCallback(
    async () => {
      const dockerOk = status?.docker?.installed && status?.docker?.running;
      if (!dockerOk) {
        toast.error(t('inst.paitonNoDocker'));
        return;
      }
      if (!window.confirm(t('inst.strataConfirm'))) return;
      setStrataInstalling(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/strata'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setStrataInstalling(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setStrataInstalling(false);
      }
    },
    [status, t]
  );

  // Download the selected Strata model into the volume the service for it would
  // use (no service left running — a temporary container, stopped once the
  // files are downloaded and verified).
  const startStrataDownload = useCallback(
    async () => {
      const dockerOk = status?.docker?.installed && status?.docker?.running;
      if (!dockerOk) {
        toast.error(t('inst.paitonNoDocker'));
        return;
      }
      if (!strataModel) return;
      if (!window.confirm(t('inst.strataDownloadConfirm', { model: strataModel }))) return;
      setStrataDownloading(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/strata/download'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: strataModel }),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setStrataDownloading(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setStrataDownloading(false);
      }
    },
    [status, t, strataModel]
  );

  // A downloaded Strata model straight into a service, without the Add-service
  // dialog: the picker here already chose the model, so hand it to the same
  // POST /api/services/generate the dialog uses (same defaults — first card, a
  // free port). The download step puts the files in the volume that exact
  // service key would use, so this picks up the download instead of redoing it.
  // Like the dialog, the backend is restarted afterwards (services.json is only
  // read at startup) and we wait for it to answer again before calling it done.
  const createStrataService = useCallback(
    async () => {
      if (!strataModel) return;
      setStrataCreating(true);
      try {
        const res = await fetch(getApiUrl('/api/services/generate'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ loader: 'strata', model: strataModel }),
        });
        const data: { success: boolean; key?: string; message?: string } = await res.json();
        if (!data.success || !data.key) {
          toast.error(t('inst.strataServiceFailed', { msg: data.message || t('page.unknownError') }));
          return;
        }
        toast.success(t('inst.strataServiceCreated', { key: data.key }));
        await fetch(getApiUrl('/api/manager/restart'), { method: 'POST' }).catch(() => {});
        for (let i = 0; i < 15; i++) {
          await new Promise((r) => setTimeout(r, 2000));
          try {
            const back = await fetch(getApiUrl('/api/system'));
            if (back.ok) break;
          } catch {
            // backend still restarting
          }
        }
        toast.success(t('inst.strataBackendRestarted'));
      } catch (e: any) {
        toast.error(t('inst.strataServiceFailed', { msg: e?.message || String(e) }));
      } finally {
        setStrataCreating(false);
      }
    },
    [t, strataModel]
  );

  // Check for a newer Strata release (GitHub + GHCR), then show the dialog.
  const checkStrataUpdate = useCallback(async () => {
    setStrataChecking(true);
    try {
      const res = await fetchWithTimeout(getApiUrl('/api/installer/strata/check'), {}, 600000);
      const data: StrataUpdateCheck = await res.json();
      if (data.success) {
        setStrataCheck(data);
      } else {
        toast.error(data.message || t('inst.strataCheckFailed'));
      }
    } catch (e: any) {
      toast.error(t('inst.strataCheckFailed', { msg: e?.message || String(e) }));
    } finally {
      setStrataChecking(false);
    }
  }, [t]);

  // Install the update: pull the newest ROCm image the check found + refresh the CLI.
  const applyStrataUpdate = useCallback(async () => {
    // The check returns the full image ref (ghcr.io/niko1221/strata:<tag>);
    // install_strata.sh takes the bare tag (it prefixes the image itself).
    const tag = strataCheck?.latest?.image?.split(':').pop();
    if (!tag) return;
    setStrataUpdating(true);
    try {
      const res = await fetchWithTimeout(getApiUrl('/api/installer/strata'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tag }),
      }, 900000);
      const data: { success: boolean; job?: string; message?: string } = await res.json();
      if (data.success && data.job) {
        setLogJobType('update');
        setLogJob(data.job);
        setLogText('');
        setLogStatus('running');
        setStrataCheck(null);
      } else {
        toast.error(data.message || t('inst.startFailed'));
        setStrataUpdating(false);
      }
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
      setStrataUpdating(false);
    }
  }, [strataCheck, t]);

  // Radiance: install or update (same idempotent job — pulls the latest
  // image; any running radiance service/container is untouched) + model.
  const startRadiance = useCallback(async (asUpdate = false) => {
    if (asUpdate) setRadianceUpdating(true); else setRadianceInstalling(true);
    try {
      const res = await fetchWithTimeout(getApiUrl('/api/installer/radiance'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      }, 900000);
      const data: { success: boolean; job?: string; message?: string } = await res.json();
      if (data.success && data.job) {
        setLogJobType(asUpdate ? 'update' : 'install');
        setLogJob(data.job);
        setLogText('');
        setLogStatus('running');
      } else {
        toast.error(data.message || t('inst.startFailed'));
        setRadianceInstalling(false);
        setRadianceUpdating(false);
      }
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
      setRadianceInstalling(false);
      setRadianceUpdating(false);
    }
  }, [t]);

  const startRadianceDownload = useCallback(async () => {
    if (!radianceModel) return;
    setRadianceDownloading(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/radiance/download'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model: radianceModel }),
      });
      const data: { success: boolean; job?: string; message?: string } = await res.json();
      if (data.success && data.job) {
        setLogJobType('install');
        setLogJob(data.job);
        setLogText('');
        setLogStatus('running');
      } else {
        toast.error(data.message || t('inst.startFailed'));
        setRadianceDownloading(false);
      }
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
      setRadianceDownloading(false);
    }
  }, [radianceModel, t]);

  // Media backends: picker rows + per-card model catalog (fetched lazily when
  // a card opens; refreshed when its download job finishes).
  const refreshMedia = useCallback(() => {
    fetch(getApiUrl('/api/installer/media/backends'))
      .then((r) => r.json())
      .then((d) => { if (d?.success && Array.isArray(d.backends)) setMediaBackends(d.backends); })
      .catch(() => {});
  }, []);
  // Gateway Start/Stop (0.5.553) — the SAME endpoints the Media Generation
  // card used before (start regenerates the router table from live Manager
  // state first, see app.py). The gateway needs a few seconds to bind :4000,
  // so the backend rows are re-fetched a couple of times after a start.
  const gwToggle = useCallback(async (op: 'start' | 'stop') => {
    setGwToggling(op);
    try {
      const d = await (await fetch(getApiUrl(`/api/media/backend/${op}`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ slug: 'litellm' }),
      })).json();
      if (d?.success) toast.success(d.message || (op === 'start' ? t('cu.starting') : t('cu.stopping')));
      else toast.error(d?.message || t('inst.startFailed'));
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
    } finally {
      setGwToggling(null);
      refreshMedia();
      if (op === 'start') { setTimeout(refreshMedia, 3000); setTimeout(refreshMedia, 7000); }
    }
  }, [refreshMedia, t]);
  const refreshMediaModels = useCallback((slug: string) => {
    fetch(getApiUrl(`/api/installer/media/models?slug=${encodeURIComponent(slug)}`))
      .then((r) => r.json())
      .then((d) => {
        if (!d?.success || !Array.isArray(d.models)) return;
        setMediaModels((cur) => ({ ...cur, [slug]: d.models }));
        setMediaModelSel((cur) => cur[slug] ? cur : {
          ...cur,
          [slug]: (d.models.find((m: MediaModelRow & { managed?: boolean }) => m.downloaded && m.managed !== false)
            || d.models.find((m: MediaModelRow & { managed?: boolean }) => m.managed !== false)
            || d.models[0])?.slug || '',
        });
      })
      .catch(() => {});
  }, []);
  useEffect(() => {
    refreshMedia();
    const iv = setInterval(refreshMedia, pollMs(pollSeconds, 7.5));
    return () => { clearInterval(iv); };
  }, [refreshMedia, pollSeconds]);
  useEffect(() => {
    for (const s of MEDIA_SLUGS) if (openCards.has(s) && !mediaModels[s]) refreshMediaModels(s);
  }, [openCards, mediaModels, refreshMediaModels]);

  // ComfyUI: download one catalog model into <checkout>/models (backend job,
  // log panel opens exactly like the other downloaders; the polling effect
  // refreshes the picker's downloaded badges when the job ends).
  const startComfyuiDownload = useCallback(async () => {
    if (!comfyuiModel) return;
    setComfyuiDownloading(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/comfyui/download'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model: comfyuiModel, dir: comfyDir }),
      });
      const data: { success: boolean; job?: string; message?: string } = await res.json();
      if (data.success && data.job) {
        setLogJobType('install');
        setLogJob(data.job);
        setLogText('');
        setLogStatus('running');
      } else {
        toast.error(data.message || t('inst.startFailed'));
        setComfyuiDownloading(false);
      }
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
      setComfyuiDownloading(false);
    }
  }, [t, comfyuiModel, comfyDir]);

  // Media backend install/update/uninstall/download/delete — same job/log
  // plumbing as every other installer card.
  const mediaJob = useCallback(async (url: string, body: Record<string, string>, type: 'install' | 'uninstall' | 'update', clear: (v: string | null) => void, slug: string) => {
    clear(slug);
    try {
      const res = await fetch(getApiUrl(url), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      });
      const data: { success: boolean; job?: string; message?: string } = await res.json();
      if (data.success && data.job) {
        setLogJobType(type);
        setLogJob(data.job);
        setLogText('');
        setLogStatus('running');
      } else {
        toast.error(data.message || t('inst.startFailed'));
        clear(null);
      }
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
      clear(null);
    }
  }, [t]);
  const mediaInstall = useCallback((slug: string) => { setMediaInstalling(slug); void mediaJob('/api/installer/media/install', { slug }, 'install', setMediaInstalling, slug); }, [mediaJob]);
  const mediaUninstall = useCallback((slug: string) => {
    if (!window.confirm(t('inst.mediaUninstallConfirm', { name: mediaBackends.find((x) => x.slug === slug)?.name || slug }))) return;
    setMediaUninstalling(slug);
    void mediaJob('/api/installer/uninstall', { kind: slug }, 'uninstall', setMediaUninstalling, slug);
  }, [t, mediaJob]);
  const mediaUpdate = useCallback((slug: string) => { setMediaUpdating(slug); void mediaJob('/api/installer/update', { kind: slug }, 'update', setMediaUpdating, slug); }, [mediaJob]);
  const mediaDownload = useCallback(async (slug: string) => {
    const model = mediaModelSel[slug];
    if (!model) return;
    setMediaDownloading(slug);
    try {
      const res = await fetch(getApiUrl('/api/installer/media/download'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slug, model }),
      });
      const data: { success: boolean; job?: string; message?: string } = await res.json();
      if (data.success && data.job) {
        setLogJobType('install');
        setLogJob(data.job);
        setLogText('');
        setLogStatus('running');
      } else {
        toast.error(data.message || t('inst.startFailed'));
        setMediaDownloading(null);
      }
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
      setMediaDownloading(null);
    }
  }, [t, mediaModelSel]);
  // 'Use existing': the model's exact files are already on disk from another
  // backend — symlink them here (real file stays where it was downloaded).
  const mediaAdopt = useCallback(async (slug: string) => {
    const model = mediaModelSel[slug];
    if (!model) return;
    setMediaAdopting(slug);
    try {
      const res = await fetch(getApiUrl('/api/installer/media/adopt'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slug, model }),
      });
      const data: { success: boolean; message?: string } = await res.json();
      if (data.success) { toast.success(data.message || t('inst.useExisting')); refreshMediaModels(slug); }
      else toast.error(data.message || 'Adopt failed');
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
    } finally {
      setMediaAdopting(null);
    }
  }, [t, mediaModelSel, refreshMediaModels]);
  const mediaDelete = useCallback(async (slug: string, name: string) => {
    const model = mediaModelSel[slug];
    if (!model) return;
    if (!window.confirm(t('inst.modelDeleteConfirm', { name }))) return;
    setMediaDeleting(slug);
    try {
      const res = await fetch(getApiUrl('/api/installer/model-delete'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind: slug, model }),
      });
      const data: { success: boolean; message?: string } = await res.json();
      if (data.success) { toast.success(data.message || t('inst.delete')); refreshMediaModels(slug); }
      else toast.error(data.message || 'Delete failed');
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
    } finally {
      setMediaDeleting(null);
    }
  }, [t, mediaModelSel, refreshMediaModels]);

  const startRadianceUninstall = useCallback(async () => {
    setUninstalling('radiance');
    try {
      const res = await fetchWithTimeout(getApiUrl('/api/installer/radiance/uninstall'), {
        method: 'POST',
      }, 300000);
      const data: { success: boolean; message?: string } = await res.json();
      if (data.success) {
        toast.success(data.message || t('inst.radianceUninstalled'));
      } else {
        toast.error(data.message || t('inst.uninstallFailed'));
      }
    } catch (e: any) {
      toast.error(t('inst.uninstallFailed', { msg: e?.message || String(e) }));
    } finally {
      setUninstalling(null);
      setStatusTick((x) => x + 1);
    }
  }, [t]);

  // Backstop so a hung backend can't leave an Update button stuck: the
  // finally blocks clear the busy state, but only once the fetch settles.
  function fetchWithTimeout(url: string, init: RequestInit = {}, ms = 240000) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), ms);
    return fetch(url, { ...init, signal: ctrl.signal }).finally(() => clearTimeout(timer));
  }

  // Check for newer Paiton upstream (new commits on the paiton-vllm-plugin repo
  // vs the local checkout the install scripts use), then show the dialog.
  const checkPaitonUpdate = useCallback(async () => {
    setPaitonChecking(true);
    try {
      const res = await fetchWithTimeout(getApiUrl('/api/installer/paiton/check'));
      const data: PaitonUpdateCheck = await res.json();
      if (data.success) {
        setPaitonCheck(data);
      } else {
        toast.error(data.message || t('inst.paitonCheckFailed'));
      }
    } catch (e: any) {
      toast.error(t('inst.paitonCheckFailed', { msg: e?.message || String(e) }));
    } finally {
      setPaitonChecking(false);
    }
  }, [t]);

  // Apply the Paiton update: git pull --ff-only in the plugin repo (launchers).
  const applyPaitonUpdate = useCallback(async () => {
    setPaitonUpdating(true);
    try {
      const res = await fetchWithTimeout(getApiUrl('/api/installer/paiton/update'), { method: 'POST' }, 300000);
      const data: { success: boolean; message?: string } = await res.json();
      if (data.success) {
        toast.success(data.message || t('inst.paitonUpdated'));
        setPaitonCheck(null);
      } else {
        toast.error(data.message || t('inst.startFailed'));
      }
    } catch (e: any) {
      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
    } finally {
      setPaitonUpdating(false);
    }
  }, [t]);

  const startVllmModel = useCallback(
    async () => {
      if (!vllmModel) return;
      setVllmModelDownloading(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/vllm-model'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: vllmModel }),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setVllmModelDownloading(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setVllmModelDownloading(false);
      }
    },
    [t, vllmModel]
  );

  const startLmstudioModel = useCallback(
    async () => {
      if (!lmstudioModel) return;
      setLmstudioModelDownloading(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/lmstudio-model'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: lmstudioModel }),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setLmstudioModelDownloading(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setLmstudioModelDownloading(false);
      }
    },
    [t, lmstudioModel]
  );

  const startLlamacppModel = useCallback(
    async () => {
      if (!llamacppModel) return;
      setLlamacppModelDownloading(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/llamacpp-model'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: llamacppModel, ...(ggufDests.length > 1 && ggufDest ? { dest: ggufDest } : {}) }),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setLlamacppModelDownloading(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setLlamacppModelDownloading(false);
      }
    },
    [t, llamacppModel, ggufDests, ggufDest]
  );

  // Unsloth card: download the selected repo + quant from the live HF catalog.
  // repo/file must exist in the catalog — the backend validates both.
  const startUnslothModel = useCallback(
    async () => {
      const m = unslothModels.find((x) => x.repo === unslothModel);
      const file = unslothQuant || m?.recommended || m?.files?.[0]?.file || '';
      if (!m || !file) return;
      setUnslothModelDownloading(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/unsloth-model'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ repo: m.repo, file, ...(ggufDests.length > 1 && ggufDest ? { dest: ggufDest } : {}) }),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setUnslothModelDownloading(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setUnslothModelDownloading(false);
      }
    },
    [t, unslothModel, unslothQuant, unslothModels, ggufDests, ggufDest]
  );

  const startOllamaModel = useCallback(
    async () => {
      if (!ollamaModel) return;
      setOllamaModelDownloading(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/ollama-model'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: ollamaModel }),
        });
        const data: { success: boolean; job?: string; message?: string } = await res.json();
        if (data.success && data.job) {
          setLogJobType('install');
          setLogJob(data.job);
          setLogText('');
          setLogStatus('running');
        } else {
          toast.error(data.message || t('inst.startFailed'));
          setOllamaModelDownloading(false);
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
        setOllamaModelDownloading(false);
      }
    },
    [t, ollamaModel]
  );

  // Delete a downloaded model's files from disk (the Download button becomes
  // Delete when the picked model is downloaded). Destructive and irreversible,
  // so window.confirm first — same guard as the uninstalls. The body only ever
  // carries kind + the catalog identifier; the backend resolves the files from
  // its curated catalogs and refuses while a service is using the model.
  const deleteDownloadedModel = useCallback(
    async (kind: 'vllm' | 'lmstudio' | 'llamacpp' | 'ollama' | 'unsloth' | 'paiton' | 'radiance' | 'strata' | 'comfyui', model: string, name: string, setBusy: (b: boolean) => void) => {
      if (!model) return;
      if (!window.confirm(t('inst.modelDeleteConfirm', { name }))) return;
      setBusy(true);
      try {
        const res = await fetch(getApiUrl('/api/installer/model-delete'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ kind, model, ...(kind === 'comfyui' ? { dir: comfyDir } : {}) }),
        });
        const data: { success: boolean; message?: string } = await res.json();
        if (data.success) {
          toast.success(data.message || t('inst.delete'));
          refreshModelCatalog(kind);
        } else {
          toast.error(data.message || 'Delete failed');
        }
      } catch (e: any) {
        toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
      } finally {
        setBusy(false);
      }
    },
    [t, refreshModelCatalog, comfyDir]
  );

  const restartGateway = async () => {
    if (!window.confirm(t('inst.gatewayRestartConfirm'))) return;
    setRestartingGateway(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/gateway/restart'), { method: 'POST' });
      const data: { success: boolean; message?: string } = await res.json();
      if (data.success) toast.success(data.message || t('inst.gatewayRestarting'));
      else toast.error(data.message || t('inst.gatewayRestartFailed'));
    } catch (e: any) {
      toast.error(t('inst.gatewayRestartFailed', { msg: e?.message || String(e) }));
    } finally {
      setRestartingGateway(false);
    }
  };

  // SearXNG card power toggle: docker start/stop of the container. The
  // container lives under the Docker daemon (restart=unless-stopped), so it
  // keeps running after the dashboard/AppImage closes — this toggle is the
  // only thing that stops it.
  const [sxToggling, setSxToggling] = useState(false);
  const toggleSearxng = async (action: 'start' | 'stop') => {
    setSxToggling(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/searxng/toggle'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      const data: { success: boolean; message?: string } = await res.json();
      if (!data.success) toast.error(data.message || t('inst.sxToggleFailed'));
      setStatusTick((x) => x + 1);
    } catch (e: any) {
      toast.error(t('inst.sxToggleFailed', { msg: e?.message || String(e) }));
    } finally {
      setSxToggling(false);
    }
  };

  // SearXNG engine picker: the image's default engine list (cached host-side on
  // first read while the container runs) merged with settings.yml overrides.
  // Edits are staged locally and applied in ONE POST — which also restarts the
  // container (~30 s), hence the explicit Apply button.
  const [sxEngOpen, setSxEngOpen] = useState(false);
  const [sxEngines, setSxEngines] = useState<null | { name: string; disabled: boolean; categories: string[] }[]>(null);
  const [sxEngDraft, setSxEngDraft] = useState<Record<string, boolean>>({});
  const [sxEngBusy, setSxEngBusy] = useState(false);
  const [sxEngNote, setSxEngNote] = useState('');
  const [sxEngFilter, setSxEngFilter] = useState('');
  const loadSxEngines = async () => {
    if (sxEngines) return;
    setSxEngBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/searxng/engines'));
      const data: { success: boolean; engines?: { name: string; disabled: boolean; categories: string[] }[]; message?: string } = await res.json();
      if (data.success) setSxEngines(data.engines || []);
      else setSxEngNote(t('inst.sxEngFail', { msg: data.message || 'error' }));
    } catch (e: any) {
      setSxEngNote(t('inst.sxEngFail', { msg: e?.message || String(e) }));
    } finally {
      setSxEngBusy(false);
    }
  };
  const applySxEngines = async () => {
    const updates = Object.entries(sxEngDraft).map(([name, disabled]) => ({ name, disabled }));
    if (!updates.length) return;
    setSxEngBusy(true);
    setSxEngNote(t('inst.sxEngApplying'));
    try {
      const res = await fetch(getApiUrl('/api/installer/searxng/engines'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ updates }),
      });
      const data: { success: boolean; restarted?: boolean; message?: string } = await res.json();
      if (data.success) {
        setSxEngines((prev) => (prev || []).map((e) => (e.name in sxEngDraft ? { ...e, disabled: sxEngDraft[e.name] } : e)));
        setSxEngDraft({});
        setSxEngNote(data.restarted ? t('inst.sxEngApplied') : t('inst.sxEngAppliedStopped'));
        setStatusTick((x) => x + 1);
      } else {
        setSxEngNote(t('inst.sxEngFail', { msg: data.message || 'error' }));
      }
    } catch (e: any) {
      setSxEngNote(t('inst.sxEngFail', { msg: e?.message || String(e) }));
    } finally {
      setSxEngBusy(false);
    }
  };

  // OpenViking card power toggle: the server + embedder are systemd-user
  // services (they boot with the session and outlive the dashboard/AppImage);
  // this toggle is the on/off switch for background memory when not doing AI.
  const [ovToggling, setOvToggling] = useState(false);
  const toggleOpenviking = async (action: 'start' | 'stop') => {
    setOvToggling(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/openviking/toggle'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      const data: { success: boolean; message?: string } = await res.json();
      if (!data.success) toast.error(data.message || t('inst.ovToggleFailed'));
      setStatusTick((x) => x + 1);
    } catch (e: any) {
      toast.error(t('inst.ovToggleFailed', { msg: e?.message || String(e) }));
    } finally {
      setOvToggling(false);
    }
  };

  // Startup choice for the OpenViking services — separate from the power toggle
  // above on purpose. Running now and running after a reboot are different
  // answers, and the second is the one people discover late (memory that worked
  // until the machine moved).
  const [ovAutostartBusy, setOvAutostartBusy] = useState(false);
  const setAutostartOpenviking = async (enabled: boolean) => {
    setOvAutostartBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/openviking/autostart'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      });
      const data: { success: boolean; message?: string } = await res.json();
      if (!data.success) toast.error(data.message || t('inst.ovAutostartFailed', { msg: res.status }));
      // Show the state the service manager now reports, not what we sent.
      setTimeout(() => setStatusTick((x) => x + 1), 700);
    } catch (e: any) {
      toast.error(t('inst.ovAutostartFailed', { msg: e?.message || String(e) }));
    } finally {
      setOvAutostartBusy(false);
    }
  };

  // Who OWNS Viking: the Manager's own processes, or the systemd units. One
  // owner at a time — two servers on :1934 means whichever grabbed the lock
  // first wins and nothing says which. Setting a mode hands ownership over;
  // the side that loses is stopped (and un-enabled) first, server-side.
  const [ovModeBusy, setOvModeBusy] = useState(false);
  const setOvMode = async (mode: 'service' | 'manager') => {
    setOvModeBusy(true);
    try {
      const res = await fetch(getApiUrl('/api/installer/openviking/mode'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode }),
      });
      const data: { ok: boolean; error?: string; notes?: string[] } = await res.json();
      if (!data.ok) {
        toast.error(data.error || t('inst.ovModeFailed', { msg: res.status }));
      } else if (data.notes?.length) {
        toast.success(data.notes.join(' · '));
      }
      // Re-read rather than assume: owner is detected, never remembered.
      setTimeout(() => setStatusTick((x) => x + 1), 900);
    } catch (e: any) {
      toast.error(t('inst.ovModeFailed', { msg: e?.message || String(e) }));
    } finally {
      setOvModeBusy(false);
    }
  };

  // Open the Hermes Web UI in a new tab via a one-use launch ticket (minted by
  // the gateway) — a plain :9120 tab has no session and shows the sign-in wall.
  const openWebUi = async () => {
    const inApp = isInApp();
    const win = inApp ? null : window.open('about:blank', '_blank');
    const fail = (msg: string) => {
      if (inApp) {
        toast.error('Could not open Web UI: ' + msg);
        return;
      }
      if (win) {
        win.document.title = 'Web UI failed';
        // Build DOM nodes with textContent — never innerHTML with a
        // server-provided message (an error string is not HTML-safe).
        const box = win.document.createElement('div');
        box.setAttribute('style', 'font-family:sans-serif;padding:2rem;max-width:40rem');
        const h = win.document.createElement('h2');
        h.textContent = 'Could not open Web UI';
        const p = win.document.createElement('p');
        p.textContent = msg;
        box.append(h, p);
        win.document.body.replaceChildren(box);
        win.focus();
      } else {
        alert('Could not open Web UI: ' + msg);
      }
    };
    try {
      const res = await fetch(getApiUrl('/api/hermes/webapp-link'));
      const data: { success: boolean; url?: string; message?: string } = await res.json();
      if (data.success && data.url) {
        if (inApp) openWebUI(data.url, 'Hermes Web UI', 'webui');
        else if (win) win.location.href = data.url;
        else window.open(data.url, '_blank');
      } else {
        fail(data.message || 'unknown error');
      }
    } catch (e: any) {
      fail(e?.message || String(e));
    }
  };

  const sys = status?.system;
  const docker = status?.docker;
  const paitonDocker = status?.paiton_docker;
  const strata = status?.strata;
  const radiance = status?.radiance;
  const vllm = status?.vllm;
  const qwenToolsStatus = status?.qwen_tools;
  const codexStatus = status?.codex;
  const aiderStatus = status?.aider;
  const opencodeStatus = status?.opencode;
  const openclawStatus = status?.openclaw;
  const openhandsStatus = status?.openhands;
  const hermes = status?.hermes;
  const comfyui = status?.comfyui;
  const unsloth = status?.unsloth;
  const lf = status?.llamafactory;
  const lms = status?.lmstudio;
  const llamacpp = status?.llamacpp;
  const ollama = status?.ollama;
  const gl = status?.guidellm;
  const iv = status?.intel;
  const ov = status?.openviking;
  const sx = status?.searxng;
  const vcc = status?.vcc;

  // "Connect to a model" block shared by the codex/aider cards: service
  // select (defaults to the running service) + Connect button + state.
  const connectBlock = (tool: 'codex' | 'aider' | 'qwen', installed: boolean, connectedTo: string | null) => {
    const svcName = (k: string | null) => (k ? svcOptions.find((s) => s.key === k)?.name || k : '');
    return (
      <div className="mt-3 rounded-md border border-border/60 p-3 space-y-2">
        <p className="text-xs font-medium text-muted-foreground">{t('inst.connectHeader')}</p>
        <div className="flex items-center gap-2 flex-wrap">
          <CustomSelect
            value={connectService}
            onChange={(v) => setConnectService(v)}
            triggerClassName="h-8 border border-input bg-background px-2 py-1 text-xs"
            items={[
              ...(svcOptions.length === 0 ? [{ value: '', label: t('inst.connectNoServices') }] : []),
              ...svcOptions.map((s) => ({
                value: s.key,
                label: <>{s.name}{s.running ? ' ●' : ''}</>,
              })),
            ]}
          />
          <Button
            size="sm"
            variant="outline"
            className="h-6 gap-1 px-2 text-[11px]"
            disabled={!installed || connecting !== null || !connectService}
            onClick={() => connectTool(tool)}
          >
            <Zap className={`h-3 w-3 mr-1 ${connecting === tool ? 'animate-pulse' : ''}`} />
            {connecting === tool ? t('inst.connecting') : t('inst.connectBtn')}
          </Button>
        </div>
        {connectedTo && (
          <p className="text-xs text-emerald-600 dark:text-emerald-400">
            {t('inst.connectedTo', { name: svcName(connectedTo) })}
          </p>
        )}
        {!installed && <p className="text-xs text-muted-foreground">{t('inst.connectNeedsInstall')}</p>}
      </div>
    );
  };

  // Small "Website" link for the installer cards — opens the project's site
  // in a new tab so users can see what a tool is before installing it.
  const siteLink = (href: string) => (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      onClick={(e) => e.stopPropagation()}
      className="inline-flex items-center gap-1 text-xs text-primary hover:underline"
    >
      <ExternalLink className="h-3 w-3" />
      {t('inst.website')}
    </a>
  );

  // "Updated <action> <date>" line for the card action rows — the same text the
  // card headers used to print under the Logs button; it now rides after the
  // Update button. Same lastLogLabel wording and date format, no new i18n keys.
  const updatedLine = (kind: string) => lastLogTimes[kind] ? (
    <span className="text-[10px] leading-none text-muted-foreground">
      {lastLogLabel(lastLogTimes[kind]?.action)} {new Date((lastLogTimes[kind] as { ts: number }).ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' })}
    </span>
  ) : null;

  // The loaded installer card — every gated variant in one fragment; exactly one
  // gate is non-null at a time. Rendered under its group's picker row.
  const loadedCard = (group: Set<string>) => (
    <>
        {group.has('vllm') && openCards.has('vllm') && (
          <CollapsibleCard
            icon={<Cpu className="h-4 w-4 text-primary" />}
            title="vLLM"
            headerRight={
              <div className="flex items-center gap-2">
                {siteLink('https://github.com/vllm-project/vllm')}
              </div>
            }
            statusBadges={
              vllm?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {vllm.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('vllm')}
          >
            <CardDescription>{t('inst.vllmDesc')}</CardDescription>
            <VendorChips gpus={vllm?.gpus} active={vllm?.active} />
            <div className="flex flex-wrap items-center gap-2">
              {vllm?.installed && vllm.rocm_version && (
                <Badge className="bg-sky-500/15 text-sky-600 dark:text-sky-400">
                  {t('inst.rocmVersion')} {vllm.rocm_version}
                </Badge>
              )}
              {vllm?.installed && vllm.cuda_version && (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  CUDA {vllm.cuda_version}
                </Badge>
              )}
              {vllm?.installed_at && (
                <Badge variant="outline">installed {new Date(vllm.installed_at).toLocaleDateString()}</Badge>
              )}
              {vllm?.installed && (
                <Badge variant="outline" title="channel">
                  {vllmChannel === 'nightly' ? t('inst.nightly') : t('inst.stable')}
                </Badge>
              )}
              {sys && <span className="text-xs text-muted-foreground">{sys.disk_free_gb} GB free</span>}
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center gap-2 flex-wrap">
                {vllm?.installed ? (
                  <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('vllm')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                    <Trash2 className="h-3 w-3 mr-1" />
                    {uninstalling === 'vllm' ? t('inst.uninstalling') : t('inst.uninstall')}
                  </Button>
                ) : (
                  <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('vllm')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                    <Download className="h-3 w-3 mr-1" />
                    {installing === 'vllm' ? t('inst.installing') : t('inst.install')}
                  </Button>
                )}
                <InstallerLogsButton kind="vllm" label="vLLM" t={t} />
                {vllm?.installed && (
                  <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('vllm')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                    <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'vllm' ? 'animate-spin' : ''}`} />
                    {updating === 'vllm' ? t('inst.updating') : t('inst.update')}
                  </Button>
                )}
                {updatedLine('vllm')}
                {vllm?.installed && (
                  <span className="text-xs text-muted-foreground font-mono truncate">{vllm.venv}</span>
                )}
              </div>
              {vllm?.installed && (
                <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                  <input
                    type="checkbox"
                    checked={removeVenv}
                    onChange={(e) => setRemoveVenv(e.target.checked)}
                    className="h-3 w-3 rounded border-input"
                  />
                  {t('inst.removeVenv')}
                </label>
              )}
            </div>

            {!vllm?.installed && (
            <div className="space-y-1.5">
              <HoverNote label={t('inst.channelLabel')} text={t('inst.channelNote')} className="text-xs font-medium text-muted-foreground" />
              <div className="flex gap-2">
                <Button
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  variant={channel === 'nightly' ? 'default' : 'outline'}
                  onClick={() => setChannel('nightly')}
                >
                  {t('inst.nightly')}
                </Button>
                <Button
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  variant={channel === 'stable' ? 'default' : 'outline'}
                  onClick={() => setChannel('stable')}
                >
                  {t('inst.stable')}
                </Button>
              </div>
            </div>
            )}

            {/* Model downloader (vLLM) */}
            <div className="space-y-1.5">
              <label className="text-xs font-medium text-muted-foreground">{t('inst.vllmModelLabel')}</label>
              <div className="flex items-center gap-2 flex-wrap">
                <ModelPicker
                  entries={vllmModels.map((m) => ({ key: m.slug, name: m.name, family: m.family, tag: m.kind, meta: m.size, downloaded: m.downloaded, pct: m.download_pct }))}
                  value={vllmModel}
                  onOpenEmpty={() => refreshModelCatalog('vllm')}
                  onChange={setVllmModel}
                  width="flex-1 min-w-[240px]"
                chips={useChips(t, ['llm'])}
                />
                {vllmModels.find((m) => m.slug === vllmModel)?.downloaded ? (
                  <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => deleteDownloadedModel('vllm', vllmModel, vllmModels.find((m) => m.slug === vllmModel)?.name || vllmModel, setVllmModelDeleting)} disabled={vllmModelDeleting || installing !== null || uninstalling !== null || updating !== null}>
                    <Trash2 className="h-3 w-3 mr-1" />
                    {t('inst.delete')}
                  </Button>
                ) : (
                  <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={startVllmModel} disabled={vllmModelDownloading || installing !== null || uninstalling !== null || updating !== null}>
                    {vllmModelDownloading ? <RefreshCw className="h-3 w-3 mr-1 animate-spin" /> : <Download className="h-3 w-3 mr-1" />}
                    {vllmModelDownloading ? t('inst.downloading') : t('inst.download')}
                  </Button>
                )}
              </div>
            </div>
            <ModelSourceLink url={vllmModels.find((m) => m.slug === vllmModel)?.url} name={vllmModels.find((m) => m.slug === vllmModel)?.name} />
          </CollapsibleCard>
        )}

        {/* Paiton — Docker container install (any release model) */}
        {group.has('paiton') && openCards.has('paiton') && (<>
          <CollapsibleCard
            icon={<Brain className="h-4 w-4 text-primary" />}
            title={t('inst.paitonTitle')}
            headerRight={
              <div className="flex items-center gap-2">
                {siteLink('https://github.com/Eliovp-BV/paiton-vllm-plugin')}
              </div>
            }
            statusBadges={
              <>
                {paitonDocker?.installed ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')} {paitonDocker.version}
                  </Badge>
                ) : (
                  <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                )}
                {docker && !docker.installed && (
                  <Badge variant="destructive">
                    <AlertCircle className="mr-1 h-3 w-3" />
                    {t('inst.paitonNoDocker')}
                  </Badge>
                )}
              </>
            }
            expanded
            bare
            onToggle={() => closeCard('paiton')}
          >
            <CardDescription>{t('inst.paitonDesc')}</CardDescription>
            <VendorChips gpus={paitonDocker?.gpus ?? status?.paiton?.gpus} active={paitonDocker?.active ?? status?.paiton?.active} />
            <div className="flex flex-wrap items-center gap-2">
              <DockerGate docker={docker} t={t} onInstall={() => startInstall('docker')}
                busy={installing === 'docker'}
                disabled={installing !== null || uninstalling !== null} />
              {paitonDocker?.installed && (paitonDocker.images || []).map((img) => (
                <Badge key={img.tag} variant="secondary">image {img.tag}</Badge>
              ))}
              {paitonDocker?.installed && (paitonDocker.weights || []).length > 0 && (
                <span className="text-xs text-muted-foreground font-mono">weights: {(paitonDocker.weights || []).join(', ')}</span>
              )}
              {paitonDocker?.installed_at && (
                <Badge variant="outline">installed {new Date(paitonDocker.installed_at).toLocaleDateString()}</Badge>
              )}
              <span className="text-xs text-muted-foreground">
                {t('inst.paitonSize', { size: paitonModels.find((m) => m.slug === paitonModel)?.size || '~66 GB' })}
              </span>
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              {paitonDocker?.installed ? (
                <Button
                  variant="destructive"
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  onClick={async () => {
                    if (!window.confirm(t('inst.paitonUninstallConfirm'))) return;
                    try {
                      const res = await fetch(getApiUrl('/api/installer/paiton/uninstall'), { method: 'POST' });
                      const data = await res.json();
                      setStatusTick((x) => x + 1);
                      if (data.success) toast.success(data.message || t('inst.paitonUninstalled'));
                      else toast.error(data.message || t('inst.startFailed'));
                    } catch (e: any) {
                      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
                    }
                  }}
                  disabled={installing !== null || uninstalling !== null || updating !== null}
                >
                  <Trash2 className="h-3 w-3 mr-1" />
                  {t('inst.paitonUninstall')}
                </Button>
              ) : (
                <Button
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  onClick={startPaiton}
                  disabled={paitonInstalling || installing !== null || uninstalling !== null || updating !== null || !docker?.installed || !docker?.running || paitonModels.find((m) => m.slug === paitonModel)?.managed === false}
                >
                  <Download className="h-3 w-3 mr-1" />
                  {paitonInstalling ? t('inst.paitonInstalling') : t('inst.paitonInstall')}
                </Button>
              )}
              <InstallerLogsButton kind="paiton" label="Paiton" t={t} />
              {paitonDocker?.installed && (
                <Button
                  variant="outline"
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  onClick={checkPaitonUpdate}
                  disabled={paitonChecking || paitonUpdating || paitonInstalling || installing !== null || uninstalling !== null || updating !== null}
                >
                  <Search className={`h-3 w-3 mr-1 ${paitonChecking ? 'animate-pulse' : ''}`} />
                  {paitonChecking ? t('inst.strataChecking') : t('inst.update')}
                </Button>
              )}
              {paitonDocker?.installed && (
                <span className="text-xs text-muted-foreground font-mono truncate">{paitonDocker.detail}</span>
              )}
              {updatedLine('paiton')}
              {paitonDocker?.installed && paitonDocker?.running && (
                <Button
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  onClick={async () => {
                    try {
                      const res = await fetch(getApiUrl('/api/installer/paiton/restart'), { method: 'POST' });
                      const data = await res.json();
                      if (data.success) toast.success(data.message || t('inst.paitonRestarted'));
                      else toast.error(data.message || t('inst.startFailed'));
                    } catch (e: any) {
                      toast.error(t('inst.startFailed', { msg: e?.message || String(e) }));
                    }
                  }}
                  disabled={installing !== null || uninstalling !== null || updating !== null}
                >
                  <RefreshCw className="h-3 w-3 mr-1" />
                  {t('inst.paitonRestart')}
                </Button>
              )}
            </div>

            {/* Model downloader (Paiton) */}
            <div className="space-y-1.5">
              <label className="text-xs font-medium text-muted-foreground">{t('inst.paitonModelLabel')}</label>
              <div className="flex items-center gap-2 flex-wrap">
                <ModelPicker
                  entries={paitonModels.map((m) => ({
                    key: m.slug,
                    name: m.name,
                    family: m.family,
                    tag: m.kind,
                    note: m.note,
                    meta: m.managed ? `${m.bits} · ${m.size}` : `repo launcher · ${m.size}`,
                    downloaded: m.downloaded,
                  }))}
                  value={paitonModel}
                  onOpenEmpty={() => refreshModelCatalog('paiton')}
                  onChange={setPaitonModel}
                  width="flex-1 min-w-[240px]"
                  chips={useChips(t, ['llm', 'video', 'photo', 'audio', '3d'])}
                />
                {paitonModels.find((m) => m.slug === paitonModel)?.downloaded ? (
                  <Button
                    variant="destructive"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => deleteDownloadedModel('paiton', paitonModel, paitonModels.find((m) => m.slug === paitonModel)?.name || paitonModel, setPaitonDelete)}
                    disabled={paitonDelete || paitonInstalling || installing !== null || uninstalling !== null || updating !== null || paitonModels.find((m) => m.slug === paitonModel)?.managed === false}
                  >
                    <Trash2 className="h-3 w-3 mr-1" />
                    {t('inst.delete')}
                  </Button>
                ) : (
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={startPaitonDownload}
                    disabled={paitonDownloading || paitonInstalling || installing !== null || uninstalling !== null || updating !== null || !docker?.installed || !docker?.running || paitonModels.find((m) => m.slug === paitonModel)?.managed === false}
                  >
                    <Download className={`h-3 w-3 mr-1 ${paitonDownloading ? 'animate-pulse' : ''}`} />
                    {t('inst.download')}
                  </Button>
                )}
              </div>
              {paitonModels.find((m) => m.slug === paitonModel)?.managed === false && (
                <p className="text-xs text-amber-500/90">
                  Not installable from this card — launch it from the paiton-vllm-plugin repo ({paitonModels.find((m) => m.slug === paitonModel)?.note})
                </p>
              )}
            </div>
            <ModelSourceLink url={paitonModels.find((m) => m.slug === paitonModel)?.url} name={paitonModels.find((m) => m.slug === paitonModel)?.name} />
          </CollapsibleCard>

          {/* Paiton update check dialog: local repo vs upstream (new commits) + install/decline */}
          <Dialog open={paitonCheck !== null} onOpenChange={(open) => { if (!open) setPaitonCheck(null); }}>
            <DialogContent className="max-w-lg">
              <DialogHeader>
                <DialogTitle>
                  {paitonCheck?.up_to_date ? t('inst.paitonUpToDate') : t('inst.paitonUpdateAvailable')}
                </DialogTitle>
              </DialogHeader>
              {paitonCheck && (
                <div className="space-y-3">
                  <div className="flex items-center gap-2 text-sm">
                    <span className="text-muted-foreground shrink-0">{t('inst.strataCurrent')}:</span>
                    <span className="font-mono">{paitonCheck.current?.commit || '—'}</span>
                    {paitonCheck.current?.date && (
                      <span className="text-xs text-muted-foreground">{paitonCheck.current.date}</span>
                    )}
                  </div>
                  {paitonCheck.behind > 0 && (
                    <>
                      <div className="flex items-center gap-2 text-sm">
                        <span className="text-muted-foreground shrink-0">{t('inst.strataLatest')}:</span>
                        <span className="font-mono">{paitonCheck.latest?.commit || '—'}</span>
                        {paitonCheck.latest?.date && (
                          <span className="text-xs text-muted-foreground">{paitonCheck.latest.date}</span>
                        )}
                      </div>
                      <div className="max-h-48 overflow-y-auto rounded-md border bg-muted/30 p-3 text-xs font-mono whitespace-pre-wrap">
                        {paitonCheck.commits.join('\n')}
                      </div>
                      {(paitonCheck.ahead ?? 0) > 0 && (
                        <p className="text-xs text-amber-600 dark:text-amber-400">
                          {t('inst.paitonLocalAhead', { count: paitonCheck.ahead })}
                        </p>
                      )}
                    </>
                  )}
                  <div className="flex justify-end gap-2">
                    {!paitonCheck.up_to_date && (paitonCheck.ahead ?? 0) === 0 && (
                      <Button onClick={applyPaitonUpdate} disabled={paitonUpdating}>
                        <RefreshCw className={`h-3 w-3 mr-1 ${paitonUpdating ? 'animate-spin' : ''}`} />
                        {paitonUpdating ? t('inst.strataUpdating') : t('inst.strataInstallUpdate')}
                      </Button>
                    )}
                    <Button variant="outline" onClick={() => setPaitonCheck(null)}>
                      {paitonCheck.up_to_date ? t('inst.strataOk') : t('inst.strataDecline')}
                    </Button>
                  </div>
                </div>
              )}
            </DialogContent>
          </Dialog>
        </>)}

        {/* Radiance — AMD multi-GPU inference engine (Docker) */}
        {group.has('radiance') && openCards.has('radiance') && (
          <CollapsibleCard
            icon={<Zap className="h-4 w-4 text-primary" />}
            title={t('inst.radianceTitle')}
            headerRight={
              <div className="flex items-center gap-2">
                {siteLink('https://codeberg.org/StillDeadcode/radiance')}
              </div>
            }
            statusBadges={
              <>
                {radiance?.installed ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')} {radiance.version}
                  </Badge>
                ) : (
                  <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                )}
                {docker && !docker.installed && (
                  <Badge variant="destructive">
                    <AlertCircle className="mr-1 h-3 w-3" />
                    {t('inst.paitonNoDocker')}
                  </Badge>
                )}
              </>
            }
            expanded
            bare
            onToggle={() => closeCard('radiance')}
          >
            <CardDescription>
              Modular inference engine for AMD GPUs (C++/HIP). Tensor parallelism across multiple cards,
              OpenAI-compatible API, image/video/audio generation. Kernels for RDNA4 (gfx1201), RDNA3, and Strix Halo.
            </CardDescription>
            <VendorChips gpus={radiance?.gpus} active={radiance?.active} />
            <div className="flex items-center gap-2 flex-wrap">
              {radiance?.installed && (
                <Badge variant="secondary">image {radiance.version}</Badge>
              )}
              {radiance?.installed_at && (
                <Badge variant="outline">installed {new Date(radiance.installed_at).toLocaleDateString()}</Badge>
              )}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              {radiance?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={startRadianceUninstall} disabled={uninstalling !== null || radianceInstalling || radianceUpdating || installing !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'radiance' ? 'Uninstalling…' : 'Uninstall'}
                </Button>
              ) : (
                <Button
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  onClick={() => startRadiance(false)}
                  disabled={radianceInstalling || radianceUpdating || installing !== null || uninstalling !== null || !docker?.installed || !docker?.running}
                >
                  <Download className={`h-3 w-3 mr-1 ${radianceInstalling ? 'animate-spin' : ''}`} />
                  {radianceInstalling ? 'Installing…' : 'Install'}
                </Button>
              )}
              <InstallerLogsButton kind="radiance" label="Radiance" t={t} />
              {radiance?.installed && (
                <Button
                  variant="outline"
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  onClick={() => startRadiance(true)}
                  disabled={radianceInstalling || radianceUpdating || installing !== null || uninstalling !== null || !docker?.installed || !docker?.running}
                >
                  <RefreshCw className={`h-3 w-3 mr-1 ${radianceUpdating ? 'animate-spin' : ''}`} />
                  {radianceUpdating ? 'Updating…' : 'Update'}
                </Button>
              )}
              {radiance?.detail && (
                <span className="text-xs text-muted-foreground font-mono truncate">{radiance.detail}</span>
              )}
              {updatedLine('radiance')}
            </div>
            {/* Model downloader (Radiance) */}
            <div className="space-y-1.5">
              <label className="text-xs font-medium text-muted-foreground">Model</label>
              <div className="flex items-center gap-2 flex-wrap">
                <ModelPicker
                  entries={radianceModels.map((m) => ({
                    key: m.name,
                    name: m.name,
                    family: m.family,
                    tag: m.kind,
                    meta: `${m.size} · tp${m.tp} (${m.kind})`,
                    downloaded: m.downloaded,
                  }))}
                  value={radianceModel}
                  onOpenEmpty={() => refreshModelCatalog('radiance')}
                  onChange={setRadianceModel}
                  width="flex-1 min-w-[240px]"
                  disabled={radianceModels.length === 0}
                  chips={useChips(t, ['llm', 'video', 'photo', 'audio'])}
                />
                {radianceModels.find((m) => m.name === radianceModel)?.downloaded ? (
                  <Button
                    variant="destructive"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => deleteDownloadedModel('radiance', radianceModel, radianceModel, setRadianceDeleting)}
                    disabled={radianceDeleting || radianceInstalling || radianceUpdating || installing !== null || uninstalling !== null || !radianceModel}
                  >
                    <Trash2 className="h-3 w-3 mr-1" />
                    {t('inst.delete')}
                  </Button>
                ) : (
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={startRadianceDownload}
                    disabled={radianceDownloading || radianceInstalling || installing !== null || uninstalling !== null || !docker?.installed || !docker?.running || !radianceModel}
                  >
                    <Download className={`h-3 w-3 mr-1 ${radianceDownloading ? 'animate-pulse' : ''}`} />
                    {radianceDownloading ? 'Downloading…' : 'Download'}
                  </Button>
                )}
              </div>
            </div>
            <ModelSourceLink url={radianceModels.find((m) => m.name === radianceModel)?.url} name={radianceModels.find((m) => m.name === radianceModel)?.name} />
          </CollapsibleCard>
        )}

        {/* LM Studio card */}
        {group.has('lmstudio') && openCards.has('lmstudio') && (
          <CollapsibleCard
              icon={<Sparkles className="h-4 w-4 text-primary" />}
              title={t('inst.lmsTitle')}
              headerRight={
                <div className="flex items-center gap-2">
                  {siteLink('https://lmstudio.ai')}
                </div>
              }
              statusBadges={
                lms?.installed ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')} {lms.version}
                  </Badge>
                ) : (
                  <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                )
              }
              expanded
              bare
              onToggle={() => closeCard('lmstudio')}
            >
              <CardDescription>{t('inst.lmsDesc')}</CardDescription>
              <VendorChips gpus={lms?.gpus} active={lms?.active} />
              <div className="flex items-center gap-2 flex-wrap">
                {lms?.installed ? (
                  <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('lmstudio')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                    <Trash2 className="h-3 w-3 mr-1" />
                    {uninstalling === 'lmstudio' ? t('inst.uninstalling') : t('inst.uninstall')}
                  </Button>
                ) : (
                  <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('lmstudio')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                    <Download className="h-3 w-3 mr-1" />
                    {installing === 'lmstudio' ? t('inst.installing') : t('inst.install')}
                  </Button>
                )}
                <InstallerLogsButton kind="lmstudio" label="LM Studio" t={t} />
                {lms?.installed && (
                  <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('lmstudio')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                    <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'lmstudio' ? 'animate-spin' : ''}`} />
                    {updating === 'lmstudio' ? t('inst.updating') : t('inst.update')}
                  </Button>
                )}
                {updatedLine('lmstudio')}
                {lms?.installed && (
                  <span className="text-xs text-muted-foreground font-mono truncate">{lms.lms}</span>
                )}
                {lms?.installed_at && (
                  <Badge variant="outline">installed {new Date(lms.installed_at).toLocaleDateString()}</Badge>
                )}
              </div>

              {/* Model downloader (LM Studio) */}
              <div className="space-y-1.5">
                <label className="text-xs font-medium text-muted-foreground">{t('inst.lmsModelLabel')}</label>
                <div className="flex items-center gap-2 flex-wrap">
                  <ModelPicker
                    entries={lmstudioModels.map((m) => ({ key: m.slug, name: m.name, family: m.family, tag: m.kind, meta: m.size, downloaded: m.downloaded, pct: m.download_pct }))}
                    value={lmstudioModel}
                    onOpenEmpty={() => refreshModelCatalog('lmstudio')}
                    onChange={setLmstudioModel}
                    width="flex-1 min-w-[240px]"
                  chips={useChips(t, ['llm'])}
                  />
                  {lmstudioModels.find((m) => m.slug === lmstudioModel)?.downloaded ? (
                    <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => deleteDownloadedModel('lmstudio', lmstudioModel, lmstudioModels.find((m) => m.slug === lmstudioModel)?.name || lmstudioModel, setLmstudioModelDeleting)} disabled={lmstudioModelDeleting || installing !== null || uninstalling !== null || updating !== null}>
                      <Trash2 className="h-3 w-3 mr-1" />
                      {t('inst.delete')}
                    </Button>
                  ) : (
                    <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={startLmstudioModel} disabled={lmstudioModelDownloading || installing !== null || uninstalling !== null || updating !== null}>
                      {lmstudioModelDownloading ? <RefreshCw className="h-3 w-3 mr-1 animate-spin" /> : <Download className="h-3 w-3 mr-1" />}
                      {lmstudioModelDownloading ? t('inst.downloading') : t('inst.download')}
                    </Button>
                  )}
                </div>
              </div>
            <ModelSourceLink url={lmstudioModels.find((m) => m.slug === lmstudioModel)?.url} name={lmstudioModels.find((m) => m.slug === lmstudioModel)?.name} />
            </CollapsibleCard>
        )}

        {/* llama.cpp card */}
        {group.has('llamacpp') && openCards.has('llamacpp') && (
          <CollapsibleCard
            icon={<Terminal className="h-4 w-4 text-primary" />}
            title={t('inst.llamacppTitle')}
            headerRight={
              <div className="flex items-center gap-2">
                {siteLink('https://github.com/ggml-org/llama.cpp')}
              </div>
            }
            statusBadges={
              llamacpp?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {llamacpp.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('llamacpp')}
          >
            <CardDescription>{t(winKinds ? 'inst.llamacppDescWin' : 'inst.llamacppDesc')}</CardDescription>
            <VendorChips gpus={llamacpp?.gpus} active={llamacpp?.active} />
            <div className="flex flex-wrap items-center gap-2">
              {llamacpp?.installed_at && (
                <Badge variant="outline">installed {new Date(llamacpp.installed_at).toLocaleDateString()}</Badge>
              )}
              {llamacpp?.detail && (
                <span className="text-xs text-muted-foreground font-mono truncate">{llamacpp.detail}</span>
              )}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              {llamacpp?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('llamacpp')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'llamacpp' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('llamacpp')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'llamacpp' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="llamacpp" label="llama.cpp" t={t} />
              {llamacpp?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('llamacpp')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'llamacpp' ? 'animate-spin' : ''}`} />
                  {updating === 'llamacpp' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              {updatedLine('llamacpp')}
              {llamacpp?.installed && (
                <span className="text-xs text-muted-foreground font-mono truncate">~/llama.cpp</span>
              )}
            </div>
                {/* Model downloader: the same curated GGUF catalog as the LM
                  Studio card. Files land in ~/models/gguf — the scan dir every
                  GGUF loader (llama.cpp, LM Studio, Radiance) shares, so a
                  download here shows up in those cards' model dropdowns too. */}
              <div className="space-y-1.5">
                <label className="text-xs font-medium text-muted-foreground">{t('inst.gModelLabel')}</label>
                <div className="flex items-center gap-2 flex-wrap">
                  <ModelPicker
                    entries={llamacppModels.map((m) => ({ key: m.slug, name: m.name, family: m.family, tag: m.kind, meta: m.size, downloaded: m.downloaded, pct: m.download_pct }))}
                    value={llamacppModel}
                    onOpenEmpty={() => refreshModelCatalog('llamacpp')}
                    onChange={setLlamacppModel}
                    width="flex-1 min-w-[240px]"
                    chips={useChips(t, ['llm'])}
                  />
                  {llamacppModels.find((m) => m.slug === llamacppModel)?.downloaded ? (
                    <Button
                      variant="destructive" size="sm"
                      className="h-6 gap-1 px-2 text-[11px]"
                      onClick={() => deleteDownloadedModel('llamacpp', llamacppModel, llamacppModels.find((m) => m.slug === llamacppModel)?.name || llamacppModel, setLlamacppModelDeleting)}
                      disabled={llamacppModelDeleting}
                    >
                      <Trash2 className="h-3 w-3 mr-1" />
                      {llamacppModelDeleting ? t('inst.deleting') : t('inst.delete')}
                    </Button>
                  ) : (
                    <Button
                      size="sm"
                      className="h-6 gap-1 px-2 text-[11px]"
                      onClick={startLlamacppModel}
                      disabled={!llamacppModel || llamacppModelDownloading || ollamaModelDownloading}
                    >
                      <Download className="h-3 w-3 mr-1" />
                      {llamacppModelDownloading ? t('inst.downloading') : t('inst.download')}
                    </Button>
                  )}
                </div>
                <ModelSourceLink url={llamacppModels.find((m) => m.slug === llamacppModel)?.url || `https://huggingface.co/${llamacppModel}`} name={llamacppModel} />
                {/* Drive picker: GGUF downloads can land on any scanned
                    location (a mounted drive keeps big models off the OS disk). */}
                {ggufDests.length > 1 && (
                  <div className="flex items-center gap-2 pt-0.5">
                    <label className="text-[11px] text-muted-foreground shrink-0">{t('inst.gDestLabel')}</label>
                    <CustomSelect
                      value={ggufDest}
                      onChange={(v) => setGgufDest(v)}
                      className="flex-1 min-w-[200px]"
                      triggerClassName="h-6 w-full border border-input bg-transparent px-2 text-[11px]"
                      items={ggufDests.map((r) => ({ value: r, label: r }))}
                    />
                  </div>
                )}
              </div>
        </CollapsibleCard>
        )}

        {/* Ollama card */}
        {group.has('docker') && openCards.has('docker') && (
          // Its own card, not only a badge on the Paiton card: the Paiton card is
          // absent on machines that never installed Paiton, and on those the
          // question 'is Docker here, and is anything answering it?' had no answer
          // anywhere in the dashboard even though half the backends need it.
          <CollapsibleCard
            icon={<Container className="h-4 w-4 text-primary" />}
            title={t('inst.dockerTitle')}
            headerRight={
              <div className="flex items-center gap-2">
                {siteLink('https://docs.docker.com/engine/')}
              </div>
            }
            statusBadges={
              docker?.installed && docker.running ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {docker.detail || ''}
                </Badge>
              ) : docker?.installed ? (
                <Badge variant="destructive">
                  <AlertCircle className="mr-1 h-3 w-3" />
                  {t('inst.dockerNoDaemon')}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('docker')}
          >
            <CardDescription>{t('inst.dockerDesc')}</CardDescription>
            <div className="flex flex-wrap items-center gap-2">
              <DockerGate docker={docker} t={t} onInstall={() => startInstall('docker')}
                busy={installing === 'docker'}
                disabled={installing !== null || uninstalling !== null} />
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              <InstallerLogsButton kind="docker" label="Docker" t={t} />
            </div>
          </CollapsibleCard>
        )}

        {group.has('ollama') && openCards.has('ollama') && (
          <CollapsibleCard
            icon={<Boxes className="h-4 w-4 text-primary" />}
            title={t('inst.ollamaTitle')}
            headerRight={
              <div className="flex items-center gap-2">
                {siteLink('https://ollama.com')}
              </div>
            }
            statusBadges={
              ollama?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {ollama.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('ollama')}
          >
            <CardDescription>{t('inst.ollamaDesc')}</CardDescription>
            <VendorChips gpus={ollama?.gpus} active={ollama?.active} />
            <div className="flex flex-wrap items-center gap-2">
              {ollama?.installed_at && (
                <Badge variant="outline">installed {new Date(ollama.installed_at).toLocaleDateString()}</Badge>
              )}
              {ollama?.detail && (
                <span className="text-xs text-muted-foreground font-mono truncate">{ollama.detail}</span>
              )}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              {ollama?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('ollama')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'ollama' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('ollama')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'ollama' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="ollama" label="Ollama" t={t} />
              {ollama?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('ollama')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'ollama' ? 'animate-spin' : ''}`} />
                  {updating === 'ollama' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              {updatedLine('ollama')}
              {ollama?.installed && (
                <span className="text-xs text-muted-foreground font-mono truncate">~/ollama</span>
              )}
            </div>
            {/* Model downloader: the same curated GGUF list as the llama.cpp /
                LM Studio cards, pulled natively (ollama pull hf.co/<repo>:<QUANT>)
                — Ollama fetches the GGUF straight from the Hub, no file copy. */}
            <div className="space-y-1.5">
              <label className="text-xs font-medium text-muted-foreground">{t('inst.oModelLabel')}</label>
              <div className="flex items-center gap-2 flex-wrap">
                <ModelPicker
                  entries={ollamaModels.map((m) => ({ key: m.slug, name: m.name, family: m.family, tag: m.kind, meta: m.size, downloaded: m.downloaded, pct: m.download_pct }))}
                  value={ollamaModel}
                  onOpenEmpty={() => refreshModelCatalog('ollama')}
                  onChange={setOllamaModel}
                  width="flex-1 min-w-[240px]"
                  chips={useChips(t, ['llm'])}
                />
                {ollamaModels.find((m) => m.slug === ollamaModel)?.downloaded ? (
                  <Button
                    variant="destructive" size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => deleteDownloadedModel('ollama', ollamaModel, ollamaModels.find((m) => m.slug === ollamaModel)?.name || ollamaModel, setOllamaModelDeleting)}
                    disabled={ollamaModelDeleting}
                  >
                    <Trash2 className="h-3 w-3 mr-1" />
                    {ollamaModelDeleting ? t('inst.deleting') : t('inst.delete')}
                  </Button>
                ) : (
                  <Button
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={startOllamaModel}
                    disabled={!ollamaModel || ollamaModelDownloading || llamacppModelDownloading}
                  >
                    <Download className="h-3 w-3 mr-1" />
                    {ollamaModelDownloading ? t('inst.downloading') : t('inst.download')}
                  </Button>
                )}
              </div>
              <ModelSourceLink url={ollamaModels.find((m) => m.slug === ollamaModel)?.url || `https://huggingface.co/${ollamaModel}`} name={ollamaModel} />
            </div>
          </CollapsibleCard>
        )}

        {/* Strata — local AI engine (Docker image + terminal CLI) */}
        {group.has('strata') && openCards.has('strata') && (<>
          <CollapsibleCard
            icon={<Sparkles className="h-4 w-4 text-primary" />}
            title={t('inst.strataTitle')}
            headerRight={
              <div className="flex items-center gap-2">
                {siteLink('https://github.com/niko1221/strata')}
              </div>
            }
            statusBadges={
              <>
                {strata?.installed ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')} {strata.version}
                  </Badge>
                ) : (
                  <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                )}
                {docker && !docker.installed && (
                  <Badge variant="destructive">
                    <AlertCircle className="mr-1 h-3 w-3" />
                    {t('inst.paitonNoDocker')}
                  </Badge>
                )}
              </>
            }
            expanded
            bare
            onToggle={() => closeCard('strata')}
          >
            <CardDescription>{t('inst.strataDesc')}</CardDescription>
            <VendorChips gpus={strata?.gpus} active={strata?.active} />
            <div className="flex flex-wrap items-center gap-2">
              <DockerGate docker={docker} t={t} onInstall={() => startInstall('docker')}
                busy={installing === 'docker'}
                disabled={installing !== null || uninstalling !== null} />
              {strata?.installed && (
                <Badge variant="secondary">{t('inst.strataImageOk')} {strata.version}</Badge>
              )}
              {strata?.installed && (
                strata.cli ? (
                  <Badge variant="secondary">{t('inst.strataCli')}</Badge>
                ) : (
                  <Badge variant="outline">{t('inst.strataNoCli')}</Badge>
                )
              )}
              {strata?.installed_at && (
                <Badge variant="outline">installed {new Date(strata.installed_at).toLocaleDateString()}</Badge>
              )}
            </div>

            <div className="flex items-center gap-2 flex-wrap">
              {strata?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('strata')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'strata' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  onClick={startStrata}
                  disabled={strataInstalling || installing !== null || uninstalling !== null || updating !== null || !docker?.installed || !docker?.running}
                >
                  <Download className="h-3 w-3 mr-1" />
                  {strataInstalling ? t('inst.strataInstalling') : t('inst.strataInstall')}
                </Button>
              )}
              <InstallerLogsButton kind="strata" label="Strata" t={t} />
              {strata?.installed && (
                <Button
                  variant="outline"
                  size="sm"
                  className="h-6 gap-1 px-2 text-[11px]"
                  onClick={checkStrataUpdate}
                  disabled={strataChecking || strataUpdating || strataInstalling || installing !== null || uninstalling !== null || updating !== null}
                >
                  <Search className={`h-3 w-3 mr-1 ${strataChecking ? 'animate-pulse' : ''}`} />
                  {strataChecking ? t('inst.strataChecking') : t('inst.update')}
                </Button>
              )}
              {updatedLine('strata')}
            </div>

            {/* Model downloader (Strata) */}
            <div className="space-y-1.5">
              <label className="text-xs font-medium text-muted-foreground">{t('inst.strataModelSelect')}</label>
              <div className="flex items-center gap-2 flex-wrap">
                <ModelPicker
                  entries={strataModels.map((m) => ({
                    key: m.name,
                    name: m.name,
                    tag: m.kind,
                    family: STRATA_FAMILY_LABELS[m.family] || m.family,
                    meta: `${m.bits} · ${m.size}${m.nvidia ? ' · NVIDIA only' : ''}${m.service ? ` · ${t('inst.strataHasService')}` : ''}${m.local?.on_disk ? ` · ${m.local.bytes_gb} GB on disk` : ''}`,
                    downloaded: !!m.local?.on_disk,
                  }))}
                  value={strataModel}
                  onOpenEmpty={() => refreshModelCatalog('strata')}
                  onChange={setStrataModel}
                  width="flex-1 min-w-[240px]"
                  placeholder={t('inst.strataModelSelect')}
                  disabled={strataModels.length === 0}
                chips={useChips(t, ['llm'])}
                />
                {strataModels.find((m) => m.name === strataModel)?.local?.on_disk ? (
                  <>
                    <Button
                      variant="destructive"
                      size="sm"
                      className="h-6 gap-1 px-2 text-[11px]"
                      onClick={() => deleteDownloadedModel('strata', strataModel, strataModel, setStrataDeleting)}
                      disabled={strataDeleting || strataInstalling || strataUpdating || installing !== null || uninstalling !== null || updating !== null || !strataModel}
                    >
                      <Trash2 className="h-3 w-3 mr-1" />
                      {t('inst.delete')}
                    </Button>
                    {/* The download landed in the volume this service key would
                        use, so once the files are on disk the only missing piece
                        is the service itself — offered here, next to the model it
                        belongs to, instead of making the Add-service dialog guess
                        the same model name again. Hidden once a service exists. */}
                    {!strataModels.find((m) => m.name === strataModel)?.service && (
                      <Button
                        size="sm"
                        className="h-6 gap-1 px-2 text-[11px]"
                        onClick={createStrataService}
                        disabled={strataCreating || strataDeleting || strataInstalling || strataUpdating || installing !== null || uninstalling !== null || updating !== null || !strataModel}
                      >
                        <Bot className="h-3 w-3 mr-1" />
                        {strataCreating ? t('inst.strataCreatingService') : t('inst.strataCreateService')}
                      </Button>
                    )}
                  </>
                ) : (
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={startStrataDownload}
                    disabled={strataDownloading || strataInstalling || installing !== null || uninstalling !== null || updating !== null || !docker?.installed || !docker?.running || !strataModel}
                  >
                    <Download className={`h-3 w-3 mr-1 ${strataDownloading ? 'animate-pulse' : ''}`} />
                    {strataDownloading ? t('inst.strataDownloading') : t('inst.download')}
                  </Button>
                )}
              </div>
            </div>
            <ModelSourceLink url={strataModels.find((m) => m.name === strataModel)?.url} name={strataModels.find((m) => m.name === strataModel)?.name} />
          </CollapsibleCard>

          {/* Strata update check dialog: latest release + release notes + install/decline */}
          <Dialog open={strataCheck !== null} onOpenChange={(open) => { if (!open) setStrataCheck(null); }}>
            <DialogContent className="max-w-lg">
              <DialogHeader>
                <DialogTitle>
                  {strataCheck?.up_to_date ? t('inst.strataUpToDate') : t('inst.strataUpdateAvailable')}
                </DialogTitle>
              </DialogHeader>
              {strataCheck && (
                <div className="space-y-3">
                  <div className="flex items-center gap-2 text-sm">
                    <span className="text-muted-foreground shrink-0">{t('inst.strataCurrent')}:</span>
                    <span className="font-mono">{strataCheck.current?.image || '—'}</span>
                    {strataCheck.current?.cli && (
                      <span className="text-xs text-muted-foreground font-mono">CLI {strataCheck.current.cli}</span>
                    )}
                  </div>
                  {strataCheck.latest && (
                    <>
                      <div className="flex items-center gap-2 text-sm">
                        <span className="text-muted-foreground shrink-0">{t('inst.strataLatest')}:</span>
                        <span className="font-mono">{strataCheck.latest.image || strataCheck.latest.version}</span>
                        <span className="text-xs text-muted-foreground">
                          {strataCheck.latest.name}{strataCheck.latest.date ? ` · ${strataCheck.latest.date}` : ''}
                        </span>
                      </div>
                      {strataCheck.latest.notes && (
                        <div className="max-h-48 overflow-y-auto rounded-md border bg-muted/30 p-3 text-xs whitespace-pre-wrap">
                          {strataCheck.latest.notes}
                        </div>
                      )}
                    </>
                  )}
                  {strataCheck.release_pending && (
                    <p className="text-xs text-muted-foreground">{t('inst.strataReleasePending')}</p>
                  )}
                  <div className="flex justify-end gap-2">
                    {!strataCheck.up_to_date && strataCheck.latest?.image && (
                      <Button onClick={applyStrataUpdate} disabled={strataUpdating}>
                        <RefreshCw className={`h-3 w-3 mr-1 ${strataUpdating ? 'animate-spin' : ''}`} />
                        {strataUpdating ? t('inst.strataUpdating') : t('inst.strataInstallUpdate')}
                      </Button>
                    )}
                    <Button variant="outline" onClick={() => setStrataCheck(null)}>
                      {strataCheck.up_to_date ? t('inst.strataOk') : t('inst.strataDecline')}
                    </Button>
                  </div>
                </div>
              )}
            </DialogContent>
          </Dialog>
        </>)}

        {/* Unsloth Studio card (Training Center backend) */}
        {group.has('unsloth') && openCards.has('unsloth') && (
          <CollapsibleCard
            icon={<Sparkles className="h-4 w-4 text-primary" />}
            title={t('inst.unslothTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/unslothai/unsloth')}
            </div>
          }
            statusBadges={
              unsloth?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {unsloth.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('unsloth')}
          >
            <CardDescription>{t('inst.unslothDesc')}</CardDescription>
            <div className="flex flex-wrap items-center gap-2">
              {unsloth?.installed_at && (
                <Badge variant="outline">installed {new Date(unsloth.installed_at).toLocaleDateString()}</Badge>
              )}
              {unsloth?.dir && (
                <span className="text-xs text-muted-foreground font-mono truncate">{unsloth.dir}</span>
              )}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              {unsloth?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('unsloth')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3" />
                  {uninstalling === 'unsloth' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('unsloth')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3" />
                  {installing === 'unsloth' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              {unsloth?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('unsloth')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 ${updating === 'unsloth' ? 'animate-spin' : ''}`} />
                  {updating === 'unsloth' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              <InstallerLogsButton kind="unsloth" label="Unsloth Studio" t={t} />
              {updatedLine('unsloth')}
            </div>
            {/* Model downloader: LIVE HuggingFace catalog — the 30 most
                downloaded unsloth/* GGUF repos, newest release first, each
                with its real per-quant file sizes. Files land in
                ~/models/gguf, the scan dir the Unsloth GGUF picker (and
                llama.cpp / LM Studio) read, so a download here is servable
                right away. */}
            {unsloth?.installed && (
              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <label className="text-xs font-medium text-muted-foreground">{t('inst.unslothModelsTitle')}</label>
                  <div className="flex items-center gap-2">
                    <span className="text-[10px] text-muted-foreground">{unslothModels.length ? t('inst.unslothModelsHint') : t('inst.unslothModelsLoading')}</span>
                    <Button variant="ghost" size="sm" className="h-5 px-1.5" title={t('inst.unslothRefreshTip')}
                      onClick={() => {
                        setUnslothRefreshing(true);
                        fetch(getApiUrl('/api/installer/unsloth-models?refresh=1'))
                          .then((r) => r.json())
                          .then((d) => { if (d?.success && Array.isArray(d.models)) setUnslothModels(d.models); })
                          .catch(() => {})
                          .finally(() => setUnslothRefreshing(false));
                      }}>
                      <RefreshCw className={`h-3 w-3 ${unslothRefreshing ? 'animate-spin' : ''}`} />
                    </Button>
                  </div>
                </div>
                <div className="flex items-center gap-2 flex-wrap">
                  <ModelPicker
                    entries={unslothModels.map((m) => {
                      const rec = (m.recommended || m.files?.[0]?.file || '').replace(/^UD-/, '').replace(/\/\*$/, '');
                      const nq = m.files?.length || 0;
                      return { key: m.repo, name: m.name, tag: m.tier, meta: `${fmtBytes(m.size)} · ${rec ? `${rec} rec` : ''}${nq ? `${rec ? ' · ' : ''}${nq} quants` : ''}`, downloaded: m.downloaded, pct: m.download_pct };
                    })}
                    value={unslothModel}
                    onOpenEmpty={() => refreshModelCatalog('unsloth')}
                    onChange={(v) => {
                      setUnslothModel(v);
                      const mm = unslothModels.find((x) => x.repo === v);
                      setUnslothQuant(mm?.recommended || mm?.files?.[0]?.file || '');
                    }}
                    width="flex-1 min-w-[240px]"
                  />
                  {(() => {
                    const m = unslothModels.find((x) => x.repo === unslothModel);
                    if (!m) return null;
                    if (!m.files.length) return <span className="text-[11px] text-muted-foreground">{t('inst.unslothNoQuants')}</span>;
                    return (
                      <CustomSelect
                        value={unslothQuant || m.recommended || m.files[0].file}
                        onChange={setUnslothQuant}
                        className="min-w-[180px]"
                        triggerClassName="h-6 border border-input bg-transparent px-2 text-[11px]"
                        items={m.files.map((f) => ({ value: f.file, label: `${f.quant || f.file.split('/').pop()} · ${fmtBytes(f.size)}` }))}
                      />
                    );
                  })()}
                  {unslothModels.find((m) => m.repo === unslothModel)?.downloaded ? (
                    <Button
                      variant="destructive" size="sm"
                      className="h-6 gap-1 px-2 text-[11px]"
                      onClick={() => deleteDownloadedModel('unsloth', unslothModels.find((m) => m.repo === unslothModel)?.slug || unslothModel, unslothModels.find((m) => m.repo === unslothModel)?.name || unslothModel, setUnslothModelDeleting)}
                      disabled={unslothModelDeleting || !unslothModel}
                    >
                      <Trash2 className="h-3 w-3 mr-1" />
                      {unslothModelDeleting ? t('inst.deleting') : t('inst.delete')}
                    </Button>
                  ) : (
                    <Button
                      size="sm"
                      className="h-6 gap-1 px-2 text-[11px]"
                      onClick={startUnslothModel}
                      disabled={!unslothModel || unslothModelDownloading || !!(unslothModels.find((m) => m.repo === unslothModel) && !unslothModels.find((m) => m.repo === unslothModel)!.files.length)}
                    >
                      <Download className="h-3 w-3 mr-1" />
                      {unslothModelDownloading ? t('inst.downloading') : t('inst.download')}
                    </Button>
                  )}
                </div>
                {ggufDests.length > 1 && (
                  <div className="flex items-center gap-2 pt-0.5">
                    <label className="text-[11px] text-muted-foreground shrink-0">{t('inst.gDestLabel')}</label>
                    <CustomSelect
                      value={ggufDest}
                      onChange={(v) => setGgufDest(v)}
                      className="flex-1 min-w-[200px]"
                      triggerClassName="h-6 w-full border border-input bg-transparent px-2 text-[11px]"
                      items={ggufDests.map((r) => ({ value: r, label: r }))}
                    />
                  </div>
                )}
                {unslothModel && <ModelSourceLink url={`https://huggingface.co/${unslothModel}`} name={unslothModel} />}
              </div>
            )}
          </CollapsibleCard>
        )}


        {/* LLaMA-Factory card (second Training Center engine) */}
        {group.has('llamafactory') && openCards.has('llamafactory') && (
          <CollapsibleCard
            icon={<SlidersHorizontal className="h-4 w-4 text-primary" />}
            title={t('inst.lfTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/hiyouga/LLaMA-Factory')}
            </div>
          }
            statusBadges={
              lf?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {lf.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('llamafactory')}
          >
            <CardDescription>{t('inst.lfDesc')}</CardDescription>
            <div className="flex flex-wrap items-center gap-2">
              {lf?.installed_at && (
                <Badge variant="outline">installed {new Date(lf.installed_at).toLocaleDateString()}</Badge>
              )}
              {lf?.dir && (
                <span className="text-xs text-muted-foreground font-mono truncate">{lf.dir}</span>
              )}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              {lf?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('llamafactory')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3" />
                  {uninstalling === 'llamafactory' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('llamafactory')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3" />
                  {installing === 'llamafactory' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              {lf?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('llamafactory')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 ${updating === 'llamafactory' ? 'animate-spin' : ''}`} />
                  {updating === 'llamafactory' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              <InstallerLogsButton kind="llamafactory" label="LLaMA-Factory" t={t} />
              {updatedLine('llamafactory')}
            </div>
          </CollapsibleCard>
        )}

        {/* ComfyUI card */}
        {group.has('comfyui') && openCards.has('comfyui') && (
          <CollapsibleCard
            icon={<ImageIcon className="h-4 w-4 text-primary" />}
            title={t('inst.comfyuiTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/comfyanonymous/ComfyUI')}
            </div>
          }
            statusBadges={
              comfyui?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {comfyui.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('comfyui')}
          >
            <CardDescription>{t('inst.comfyuiDesc')}</CardDescription>
            <VendorChips gpus={comfyui?.gpus} active={comfyui?.active} />
            <div className="flex flex-wrap items-center gap-2">
              {comfyui?.installed_at && (
                <Badge variant="outline">installed {new Date(comfyui.installed_at).toLocaleDateString()}</Badge>
              )}
              {comfyui?.detail && (
                <span className="text-xs text-muted-foreground font-mono truncate">{comfyui.detail}</span>
              )}
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              {comfyui?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('comfyui')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'comfyui' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('comfyui')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'comfyui' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="comfyui" label="ComfyUI" t={t} />
              {comfyui?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('comfyui')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'comfyui' ? 'animate-spin' : ''}`} />
                  {updating === 'comfyui' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              {updatedLine('comfyui')}
              {comfyui?.installed && (
                <span className="text-xs text-muted-foreground font-mono truncate">{comfyui.dir}</span>
              )}
            </div>
            {comfyui?.installed && (
              <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                <input
                  type="checkbox"
                  checked={removeCheckout}
                  onChange={(e) => setRemoveCheckout(e.target.checked)}
                  className="h-3 w-3 rounded border-input"
                />
                {t('inst.comfyuiRemoveCheckout')}
              </label>
            )}

            {/* Model downloader (ComfyUI) — same picker/badges/delete flow as
                the Radiance + Strata cards. */}
            <div className="space-y-1.5">
              <label className="text-xs font-medium text-muted-foreground">Model</label>
              <div className="flex items-center gap-2 flex-wrap">
                <ModelPicker
                  entries={comfyuiModels.map((m) => ({
                    key: m.slug,
                    name: m.name,
                    family: m.family,
                    tag: m.kind,
                    meta: m.size,
                    note: m.note,
                    downloaded: m.downloaded,
                  }))}
                  value={comfyuiModel}
                  onOpenEmpty={() => refreshModelCatalog('comfyui')}
                  onChange={setComfyuiModel}
                  width="flex-1 min-w-[240px]"
                  disabled={comfyuiModels.length === 0}
                  chips={useChips(t, ['photo', 'video', 'audio'])}
                />
                {comfyuiModels.find((m) => m.slug === comfyuiModel)?.downloaded ? (
                  <Button
                    variant="destructive"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => deleteDownloadedModel('comfyui', comfyuiModel, comfyuiModels.find((m) => m.slug === comfyuiModel)?.name || comfyuiModel, setComfyuiDeleting)}
                    disabled={comfyuiDeleting || comfyuiDownloading || installing !== null || uninstalling !== null || !comfyuiModel}
                  >
                    <Trash2 className="h-3 w-3 mr-1" />
                    {t('inst.delete')}
                  </Button>
                ) : (
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={startComfyuiDownload}
                    disabled={comfyuiDownloading || installing !== null || uninstalling !== null || !comfyuiModel}
                  >
                    <Download className={`h-3 w-3 mr-1 ${comfyuiDownloading ? 'animate-pulse' : ''}`} />
                    {comfyuiDownloading ? 'Downloading…' : 'Download'}
                  </Button>
                )}
              </div>
            </div>
            <ModelSourceLink url={comfyuiModels.find((m) => m.slug === comfyuiModel)?.url} name={comfyuiModels.find((m) => m.slug === comfyuiModel)?.name} />
          </CollapsibleCard>
        )}

        {/* Media backends (InvokeAI / WanGP / Fugue / LocalAI / ACE-Step /
            DiffRhythm / MusicGPT) — one generic card per open slug, formatted
            exactly like the ComfyUI card: install/update/uninstall, logs,
            and the model downloader at the bottom. */}
        {MEDIA_SLUGS.filter((s) => group.has(s) && (GATEWAY_KEYS.has(s) ? !!gwRow : openCards.has(s))).map((s) => {
          const b = mediaBackends.find((x) => x.slug === s);
          if (!b) return null;
          const models = mediaModels[s] || [];
          const sel = models.find((m) => m.slug === mediaModelSel[s]);
          // 0.5.557: the gateway renders as a SECTION of the Network card, so
          // its open/closed state is the section's own (persisted), not the
          // picker-driven openCards set — nothing opens it through a dropdown
          // any more. It keeps the card-level chrome on purpose: the installed
          // version and the Running :4000 chip stay visible while collapsed,
          // which is the status that matters when the body is parked. The title
          // stays the backend row's own name ('LiteLLM Gateway'); the old header
          // picker appended '(gateway)' to it, which read as 'LiteLLM Gateway
          // (gateway)' the moment it became a section header.
          const gwSection = GATEWAY_KEYS.has(s);
          return (
            <CollapsibleCard
              key={s}
              icon={<Palette className="h-4 w-4 text-primary" />}
              title={b.name}
              headerRight={<div className="flex items-center gap-2">{siteLink(b.url)}</div>}
              statusBadges={<>
                {b.installed ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')} {b.version}
                  </Badge>
                ) : (
                  <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                )}
                {/* The gateway card doubles as the gateway's runtime card, so
                    it wears a Running chip while the proxy holds :4000. */}
                {s === 'litellm' && b.running && (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    {t('cu.running')} :{b.port}
                  </Badge>
                )}
              </>
              }
              expanded={gwSection ? gwOpen : true}
              bare
              onToggle={gwSection ? () => setGwOpen(v => !v) : () => closeCard(s)}
            >
              <CardDescription>{b.note}</CardDescription>

              <VendorChips gpus={b.gpus} active={b.active} />

              <div className="flex items-center gap-2 flex-wrap">
                {/* Gateway runtime (0.5.553): LiteLLM's Start/Stop/Open UI —
                    it is not a media generator, so it left the Media
                    Generation card and lives here, next to its installer. */}
                {s === 'litellm' && b.installed && (b.running ? (
                  <>
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-6 w-[65px] gap-1 px-2 text-[11px] border-destructive/40 text-destructive hover:bg-destructive/10"
                      onClick={() => gwToggle('stop')}
                      disabled={gwToggling !== null}
                    >
                      <PowerOff className="h-3 w-3" />
                      {gwToggling === 'stop' ? t('cu.stopping') : t('cu.stop')}
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-6 gap-1 px-2 text-[11px]"
                      onClick={() => openWebUI(`http://127.0.0.1:${b.port}/`, b.name)}
                    >
                      <ExternalLink className="h-3 w-3" />
                      {t('cu.openUi')}
                    </Button>
                  </>
                ) : (
                  <Button
                    size="sm"
                    className="h-6 w-[65px] gap-1 px-2 text-[11px]"
                    onClick={() => gwToggle('start')}
                    disabled={gwToggling !== null || mediaUninstalling !== null || uninstalling !== null || updating !== null || mediaUpdating !== null}
                  >
                    <Play className={`h-3 w-3 ${gwToggling === 'start' ? 'animate-pulse' : ''}`} />
                    {gwToggling === 'start' ? t('cu.starting') : t('cu.start')}
                  </Button>
                ))}
                {b.installed ? (
                  <Button
                    variant="destructive"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => mediaUninstall(s)}
                    disabled={mediaUninstalling !== null || installing !== null || updating !== null || mediaInstalling !== null}
                  >
                    <Trash2 className={`h-3 w-3 ${mediaUninstalling === s ? 'animate-pulse' : ''}`} />
                    {mediaUninstalling === s ? t('inst.uninstalling') : t('inst.uninstall')}
                  </Button>
                ) : winKinds && b.win_installable === false ? (
                  // Windows: this engine has no installer here. The row used to
                  // carry a normal Install button and the refusal only arrived
                  // on click; the chip states it, and tapping it spells out the
                  // reason (phones have no hover, so it cannot be a tooltip).
                  <button
                    type="button"
                    onClick={() => setMediaWhy(mediaWhy === s ? null : s)}
                    className="h-6 shrink-0 rounded-md border border-border/60 px-2 text-[11px] text-muted-foreground hover:bg-muted/40"
                  >
                    {t('inst.mediaNotWin')}
                  </button>
                ) : (
                  <Button
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => mediaInstall(s)}
                    disabled={mediaInstalling !== null || installing !== null || uninstalling !== null || updating !== null}
                  >
                    <Download className={`h-3 w-3 ${mediaInstalling === s ? 'animate-pulse' : ''}`} />
                    {mediaInstalling === s ? t('inst.installing') : t('inst.install')}
                  </Button>
                )}
                {winKinds && b.win_installable === false && mediaWhy === s && b.win_note && (
                  <span className="w-full text-[10px] leading-snug text-muted-foreground">
                    {b.win_note}
                  </span>
                )}
                <InstallerLogsButton kind={s} label={b.name} t={t} />
                {b.installed && (
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => mediaUpdate(s)}
                    disabled={mediaUpdating !== null || mediaUninstalling !== null || mediaInstalling !== null || updating !== null || uninstalling !== null}
                  >
                    <RefreshCw className={`h-3 w-3 ${mediaUpdating === s ? 'animate-pulse' : ''}`} />
                    {mediaUpdating === s ? t('inst.update') : t('inst.update')}
                  </Button>
                )}
                {updatedLine(s)}
                {b.installed && (
                  <span className="text-xs text-muted-foreground font-mono truncate">{b.dir}</span>
                )}
              </div>

              {models.length > 0 && (
                <div className="space-y-1.5">
                  <label className="text-xs font-medium text-muted-foreground">Model</label>
                  <div className="flex items-center gap-2 flex-wrap">
                    <ModelPicker
                      entries={models.map((m) => ({ key: m.slug, name: m.name, family: m.family, tag: m.kind, meta: m.size, note: m.note, downloaded: m.downloaded }))}
                      value={mediaModelSel[s] || ''}
                      onChange={(v) => setMediaModelSel((cur) => ({ ...cur, [s]: v }))}
                      width="flex-1 min-w-[240px]"
                      chips={useChips(t, ['llm', 'photo', 'video', 'audio'].filter((u) => models.some((m) => useOf(m.kind) === u)))}
                    />
                    {sel?.downloaded ? (
                      <Button
                        variant="destructive"
                        size="sm"
                        className="h-6 shrink-0 gap-1 px-2 text-[11px]"
                        onClick={() => mediaDelete(s, sel.name)}
                        disabled={mediaDeleting === s || mediaDownloading !== null}
                      >
                        <Trash2 className={`h-3 w-3 ${mediaDeleting === s ? 'animate-pulse' : ''}`} />
                        {t('inst.delete')}
                      </Button>
                    ) : sel && sel.managed !== false ? (
                      sel.elsewhere && sel.elsewhere.length > 0 ? (
                        <div className="flex items-center gap-2 shrink-0">
                          <span className="text-[11px] text-amber-500 max-w-[260px]" title={t('inst.foundElsewhere', { backends: sel.elsewhere.join(', ') })}>
                            {t('inst.foundElsewhere', { backends: sel.elsewhere.join(', ') })}
                          </span>
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-6 gap-1 px-2 text-[11px]"
                            onClick={() => mediaAdopt(s)}
                            disabled={mediaAdopting !== null || mediaDownloading !== null || installing !== null || uninstalling !== null}
                          >
                            <Link2 className={`h-3 w-3 ${mediaAdopting === s ? 'animate-pulse' : ''}`} />
                            {t('inst.useExisting')}
                          </Button>
                        </div>
                      ) : (
                      <Button
                        variant="outline"
                        size="sm"
                        className="h-6 shrink-0 gap-1 px-2 text-[11px]"
                        onClick={() => mediaDownload(s)}
                        disabled={mediaDownloading !== null || installing !== null || uninstalling !== null || !sel}
                      >
                        <Download className={`h-3 w-3 mr-1 ${mediaDownloading === s ? 'animate-pulse' : ''}`} />
                        {mediaDownloading === s ? 'Downloading…' : 'Download'}
                      </Button>
                      )
                    ) : null}
                  </div>
                  {/* Catalog entries the installer only lists (their own install
                      flow downloads them) — the note explains why no button. */}
                  {sel?.managed === false && (
                    <p className="text-[11px] text-muted-foreground">{sel.note}</p>
                  )}
                </div>
              )}
              <ModelSourceLink url={sel?.url} name={sel?.name} />
              {s === 'basalt' && b.installed && sel?.downloaded && (
                <BasaltTuning
                  model={sel.slug}
                  onJob={(job) => { setLogJobType('install'); setLogJob(job); setLogText(''); setLogStatus('running'); }}
                />
              )}
            </CollapsibleCard>
          );
        })}

        {/* Hermes profiles Each service card owns a
        profile; a fresh install wipes the card list without touching
        the profiles, so this finds + removes the ones left behind. */}
        {group.has('hermesProfiles') && openCards.has('hermesProfiles') && (
          <CollapsibleCard
            icon={<Bot className="h-4 w-4 text-primary" />}
            title={t('inst.hpTitle')}
            headerRight={null}
            statusBadges={
              hpData ? (
                <span className="flex items-center gap-1.5">
                  <Badge variant="outline">{hpData.profiles.length} {t('inst.hpProfiles')}</Badge>
                  {hpData.orphan_count > 0 ? (
                    <Badge className="bg-amber-500/15 text-amber-600 dark:text-amber-400">
                      <AlertCircle className="mr-1 h-3 w-3" />
                      {hpData.orphan_count} {t('inst.hpOrphaned')}
                    </Badge>
                  ) : (
                    <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                      <CheckCircle2 className="mr-1 h-3 w-3" />
                      {t('inst.hpClean')}
                    </Badge>
                  )}
                </span>
              ) : (
                <Badge variant="outline">{t('inst.hpUnscanned')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('hermesProfiles')}
          >
            <CardDescription>{t('inst.hpDesc')}</CardDescription>

            <div className="flex flex-wrap items-center gap-2 mt-3">
              <Button size="sm" onClick={checkProfiles} disabled={hpChecking || hpRemoving !== ''} className="h-6 gap-1 px-2 text-[11px]">
                <RefreshCw className={`mr-1.5 h-3 w-3 ${hpChecking ? 'animate-spin' : ''}`} />
                {t('inst.hpCheck')}
              </Button>
              {hpData && hpData.orphan_count > 0 && (
                <Button
                  size="sm"
                  onClick={removeAllOrphans}
                  disabled={hpRemoving !== ''}
                  variant="destructive"
                  className={`h-6 gap-1 px-2 text-[11px] ${hpConfirm ? 'ring-2 ring-red-500/60' : ''}`}
                >
                  <Trash2 className="mr-1.5 h-3 w-3" />
                  {hpConfirm ? t('inst.hpConfirm') : `${t('inst.hpRemoveAll')} (${hpData.orphan_count})`}
                </Button>
              )}
            </div>

            {hpData && hpData.vcc && (
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <Button
                  size="sm"
                  onClick={applyVccAll}
                  disabled={vccAllBusy}
                  variant={hpData.vcc.policy === 'vcc' ? 'outline' : 'secondary'}
                  className="h-6 gap-1 px-2 text-[11px]"
                >
                  <RefreshCw className={`h-3 w-3 ${vccAllBusy ? 'animate-spin' : ''}`} />
                  {hpData.vcc.policy === 'vcc' ? t('inst.hpVccAllOff') : t('inst.hpVccAll')}
                </Button>
                <span className="text-[11px] text-muted-foreground">
                  {t('inst.hpVccState', {
                    on: hpData.vcc.on,
                    total: hpData.live_count,
                    auto: hpData.vcc.policy === 'vcc' ? t('inst.hpVccYes') : t('inst.hpVccNo'),
                  })}
                </span>
              </div>
            )}

            {hpData && hpData.profiles.length > 0 && (
              <p className="mt-3 text-xs text-muted-foreground">
                {hpData.live_count} {t('inst.hpLive')} · {hpData.orphan_count} {t('inst.hpOrphaned')}
              </p>
            )}

            {hpData && hpData.orphan_count > 0 && (
              <ul className="mt-2 space-y-1">
                {hpData.profiles.filter((p) => !p.live).map((p) => (
                  <li key={p.id} className="flex items-center justify-between gap-2 rounded-md border border-amber-500/20 bg-amber-500/5 px-2 py-1.5 text-xs">
                    <div className="flex min-w-0 flex-1 items-baseline gap-2">
                      <span className="min-w-0 truncate font-mono">{p.id}</span>
                      <span className="shrink-0 whitespace-nowrap text-muted-foreground">
                        {fmtHpSize(p.size)} · {p.sessions} {t('inst.hpSessions')}
                      </span>
                    </div>
                    <Button
                      size="sm"
                      onClick={() => removeHermesProfile(p.id)}
                      disabled={hpRemoving !== ''}
                      variant="ghost"
                      className="h-6 w-7 shrink-0 gap-1 px-0 text-[11px] text-red-400 hover:bg-red-500/10 hover:text-red-500"
                    >
                      {hpRemoving === p.id ? <RefreshCw className="h-3 w-3 animate-spin" /> : <Trash2 className="h-3 w-3" />}
                    </Button>
                  </li>
                ))}
              </ul>
            )}
          </CollapsibleCard>
        )}

        {/* ── Model map: curated catalog of downloadable models (Hugging Face /
        local dirs, resolved to files on the drive) — self-contained card, own persistence. */}
        {group.has('modelmap') && openCards.has('modelmap') && (
          <ModelMapCard />
        )}

        {/* GuideLLM — benchmark engine (powers the Benchmark buttons on service cards) */}
        {group.has('guidellm') && openCards.has('guidellm') && (
          <CollapsibleCard
            icon={<Gauge className="h-4 w-4 text-primary" />}
            title={t('inst.glTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/vllm-project/guidellm')}
            </div>
          }
            statusBadges={
              gl?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {gl.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('guidellm')}
          >
            <CardDescription>{t('inst.glDesc')}</CardDescription>
            <div className="flex items-center gap-2 flex-wrap">
              {!gl?.installed ? (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('guidellm')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'guidellm' ? t('inst.installing') : t('inst.install')}
                </Button>
              ) : (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('guidellm')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${installing === 'guidellm' ? 'animate-spin' : ''}`} />
                  {installing === 'guidellm' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              <InstallerLogsButton kind="guidellm" label="GuidLLM" t={t} />
              {updatedLine('guidellm')}
              {gl?.installed && (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('guidellm')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'guidellm' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              )}
              {gl?.installed && (
                <span className="text-xs text-muted-foreground font-mono truncate">{gl.venv}</span>
              )}
            </div>
            <p className="text-xs text-muted-foreground">{t('inst.glHint')}</p>
          </CollapsibleCard>
        )}

        {/* Intelligence benchmarks (lm-eval-harness + deterministic tool-call
            suite) — powers the Brains/Tools benchmark suites on service cards. */}
        {group.has('intel') && openCards.has('intel') && (
          <CollapsibleCard
            icon={<Brain className="h-4 w-4 text-primary" />}
            title={t('inst.intelTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/EleutherAI/lm-evaluation-harness')}
            </div>
          }
            statusBadges={
              iv?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {iv.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('intel')}
          >
            <CardDescription>{t('inst.intelDesc')}</CardDescription>
            <div className="flex items-center gap-2 flex-wrap">
              {!iv?.installed ? (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('intel')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'intel' ? t('inst.installing') : t('inst.install')}
                </Button>
              ) : (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('intel')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${installing === 'intel' ? 'animate-spin' : ''}`} />
                  {installing === 'intel' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              <InstallerLogsButton kind="intel" label="Brains & Tools" t={t} />
              {updatedLine('intel')}
              {iv?.installed && (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('intel')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'intel' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              )}
              {iv?.installed && (
                <span className="text-xs text-muted-foreground font-mono truncate">{iv.venv}</span>
              )}
            </div>
            <p className="text-xs text-muted-foreground">{t('inst.intelHint')}</p>
          </CollapsibleCard>
        )}

        {/* Model tools: client-side tooling for the models (future model tools live under this header) — hidden for now, see SHOW_MODEL_TOOLS */}
        {SHOW_MODEL_TOOLS && (group.has('qwen') && openCards.has('qwen') || group.has('codex') && openCards.has('codex') || group.has('aider') && openCards.has('aider')) && (
          <div className="pt-2">
            <div className="mb-3 flex flex-wrap items-baseline gap-x-2">
              <h3 className="text-xs font-display font-semibold text-muted-foreground uppercase tracking-wide">{t('inst.toolsHeader')}</h3>
              <span className="text-[11px] text-muted-foreground/70">{t('inst.toolsHeaderNote')}</span>
            </div>
            {group.has('qwen') && openCards.has('qwen') && (
            <CollapsibleCard
              icon={<Bot className="h-4 w-4 text-primary" />}
              title={t('inst.qwenToolsTitle')}
              headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/QwenLM/Qwen-Agent')}
            </div>
          }
              statusBadges={
                <span className="flex items-center gap-1.5">
                  <Badge variant="outline" className="border-amber-500/30 bg-amber-500/15 text-amber-600 dark:text-amber-400">{t('inst.experimental')}</Badge>
                  {qwenToolsStatus?.installed ? (
                    <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                      <CheckCircle2 className="mr-1 h-3 w-3" />
                      {t('inst.installed')}
                    </Badge>
                  ) : (
                    <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                  )}
                </span>
              }
              expanded
              bare
              onToggle={() => closeCard('qwen')}
            >
              <CardDescription>{t('inst.qwenToolsDesc')}</CardDescription>
              {connectBlock('qwen', !!qwenToolsStatus?.installed, qwenToolsStatus?.connected_to ?? null)}
              <div className="flex flex-wrap items-center gap-2">
                {qwenToolsStatus?.agent && (
                  <Badge className="bg-sky-500/15 text-sky-600 dark:text-sky-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.qwenAgentBadge')}{qwenToolsStatus.version ? ` ${qwenToolsStatus.version}` : ''}
                  </Badge>
                )}
                {qwenToolsStatus?.code && (
                  <Badge className="bg-sky-500/15 text-sky-600 dark:text-sky-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.qwenCodeBadge')}
                  </Badge>
                )}
                {qwenToolsStatus?.installed_at && (
                  <Badge variant="outline">installed {new Date(qwenToolsStatus.installed_at).toLocaleDateString()}</Badge>
                )}
              </div>
              <div className="space-y-1.5">
                <label className="text-xs font-medium text-muted-foreground">{t('inst.venvLabel')}</label>
                <input
                  value={qwenVenv}
                  onChange={(e) => setQwenVenv(e.target.value)}
                  className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs font-mono"
                  placeholder="~/qwen-tools-venv"
                />
              </div>
              <div className="flex items-center gap-2 flex-wrap">
                {qwenToolsStatus?.installed ? (
                  <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('qwen')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                    <Trash2 className="h-3 w-3 mr-1" />
                    {uninstalling === 'qwen' ? t('inst.uninstalling') : t('inst.uninstall')}
                  </Button>
                ) : (
                  <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('qwen')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                    <Download className="h-3 w-3 mr-1" />
                    {installing === 'qwen' ? t('inst.installing') : t('inst.install')}
                  </Button>
                )}
                <InstallerLogsButton kind="qwen" label="Qwen tools" t={t} />
                {qwenToolsStatus?.installed && (
                  <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('qwen')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                    <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'qwen' ? 'animate-spin' : ''}`} />
                    {updating === 'qwen' ? t('inst.updating') : t('inst.update')}
                  </Button>
                )}
                {updatedLine('qwen')}
              </div>
            </CollapsibleCard>
            )}
            {group.has('codex') && openCards.has('codex') && (
            <CollapsibleCard
              icon={<Bot className="h-4 w-4 text-primary" />}
              title={t('inst.codexTitle')}
              headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/openai/codex')}
            </div>
          }
              statusBadges={
                <span className="flex items-center gap-1.5">
                  <Badge variant="outline" className="border-amber-500/30 bg-amber-500/15 text-amber-600 dark:text-amber-400">{t('inst.experimental')}</Badge>
                  {codexStatus?.installed ? (
                    <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                      <CheckCircle2 className="mr-1 h-3 w-3" />
                      {t('inst.installed')}{codexStatus.version ? ` ${codexStatus.version}` : ''}
                    </Badge>
                  ) : (
                    <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                  )}
                </span>
              }
              expanded
              bare
              onToggle={() => closeCard('codex')}
            >
              <CardDescription>{t('inst.codexDesc')}</CardDescription>
              {connectBlock('codex', !!codexStatus?.installed, codexStatus?.connected_to ?? null)}
              <div className="flex items-center gap-2 flex-wrap">
                {codexStatus?.installed ? (
                  <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('codex')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                    <Trash2 className="h-3 w-3 mr-1" />
                    {uninstalling === 'codex' ? t('inst.uninstalling') : t('inst.uninstall')}
                  </Button>
                ) : (
                  <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('codex')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                    <Download className="h-3 w-3 mr-1" />
                    {installing === 'codex' ? t('inst.installing') : t('inst.install')}
                  </Button>
                )}
                <InstallerLogsButton kind="codex" label="Codex" t={t} />
                {codexStatus?.installed && (
                  <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('codex')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                    <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'codex' ? 'animate-spin' : ''}`} />
                    {updating === 'codex' ? t('inst.updating') : t('inst.update')}
                  </Button>
                )}
                {updatedLine('codex')}
              </div>
                        <CompactionControls compact defaultTargets={['codex']} />
          </CollapsibleCard>
            )}
            {group.has('aider') && openCards.has('aider') && (
            <CollapsibleCard
              icon={<Sparkles className="h-4 w-4 text-primary" />}
              title={t('inst.aiderTitle')}
              headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/Aider-AI/aider')}
            </div>
          }
              statusBadges={
                <span className="flex items-center gap-1.5">
                  <Badge variant="outline" className="border-amber-500/30 bg-amber-500/15 text-amber-600 dark:text-amber-400">{t('inst.experimental')}</Badge>
                  {aiderStatus?.installed ? (
                    <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                      <CheckCircle2 className="mr-1 h-3 w-3" />
                      {t('inst.installed')}{aiderStatus.version ? ` ${aiderStatus.version}` : ''}
                    </Badge>
                  ) : (
                    <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                  )}
                </span>
              }
              expanded
              bare
              onToggle={() => closeCard('aider')}
            >
              <CardDescription>{t('inst.aiderDesc')}</CardDescription>
              {connectBlock('aider', !!aiderStatus?.installed, aiderStatus?.connected_to ?? null)}
              <div className="flex items-center gap-2 flex-wrap">
                {aiderStatus?.installed ? (
                  <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('aider')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                    <Trash2 className="h-3 w-3 mr-1" />
                    {uninstalling === 'aider' ? t('inst.uninstalling') : t('inst.uninstall')}
                  </Button>
                ) : (
                  <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('aider')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                    <Download className="h-3 w-3 mr-1" />
                    {installing === 'aider' ? t('inst.installing') : t('inst.install')}
                  </Button>
                )}
                <InstallerLogsButton kind="aider" label="Aider" t={t} />
                {aiderStatus?.installed && (
                  <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('aider')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                    <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'aider' ? 'animate-spin' : ''}`} />
                    {updating === 'aider' ? t('inst.updating') : t('inst.update')}
                  </Button>
                )}
                {updatedLine('aider')}
              </div>
                        <CompactionControls compact defaultTargets={['aider']} />
          </CollapsibleCard>
            )}
          </div>
        )}

        {/* Hermes webapp card (compact) */}
        {group.has('hermes') && openCards.has('hermes') && (
          <CollapsibleCard
            icon={<Bot className="h-4 w-4 text-primary" />}
            title={t('inst.hermesTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://hermes-agent.nousresearch.com')}
            </div>
          }
            statusBadges={
              hermes?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {hermes.version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('hermes')}
          >
            <div className="flex flex-wrap items-center gap-2">
              {hermes && (
                <>
                  {hermes.webapp_enabled === true && <Badge variant="secondary">{t('inst.webappEnabled')}</Badge>}
                  {hermes.webapp_reachable && (
                    <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">{t('inst.webappUp')}</Badge>
                  )}
                  {hermes.installed_at && (
                    <Badge variant="outline">installed {new Date(hermes.installed_at).toLocaleDateString()}</Badge>
                  )}
                </>
              )}
            </div>

            <p className="text-xs text-muted-foreground">{t('inst.hermesDesc')}</p>

            <div className="flex items-center gap-2 flex-wrap">
              {/* Install only when absent; when Hermes is present the button
                  swaps to Update/Uninstall like every other card. The
                  uninstall is scoped on purpose (see uninstall_hermes.sh):
                  removing the Hermes Agent would remove the process serving
                  this manager, so Uninstall reverses the webapp enable and
                  the confirm text says so. */}
              {(!hermes?.installed || hermes?.webapp_enabled === false) && (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('hermes')} disabled={installing !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'hermes' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="hermes" label="Hermes" t={t} />
              {hermes?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('hermes')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'hermes' ? 'animate-spin' : ''}`} />
                  {updating === 'hermes' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              {updatedLine('hermes')}
              {hermes?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={restartGateway} disabled={restartingGateway}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${restartingGateway ? 'animate-spin' : ''}`} />
                  {t('inst.restartGateway')}
                </Button>
              )}
              {hermes?.installed && hermes.webapp_enabled === true && (
                <Button variant="outline" onClick={() => startUninstall('hermes')} size="sm" className="h-6 gap-1 px-2 text-[11px]" disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <XCircle className="h-3 w-3 mr-1" />
                  {uninstalling === 'hermes' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              )}
              {hermes?.webapp_reachable && (
                <Button variant="ghost" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={openWebUi}>
                  <ExternalLink className="h-3 w-3 mr-1" />
                  {t('inst.openWebUi')}
                </Button>
              )}
            </div>
            {hermes?.installed && (
              <HermesDesktopRow
                onJob={(job) => { setLogJobType('install'); setLogJob(job); setLogText(''); setLogStatus('running'); }}
                jobRunning={!!status?.jobs?.some(j => j.kind === 'hermes-desktop' && j.status === 'running')}
              />
            )}
                      <CompactionControls compact defaultTargets={['hermes']} />
          </CollapsibleCard>
        )}

        {/* Experimental chat harnesses (Web-UI agents that attach to a service's
            model; Hermes stays the recommended default). Same npm-card shape as
            Codex: install/update in place, uninstall leaves config+history. */}
        {group.has('opencode') && openCards.has('opencode') && (
          <CollapsibleCard
            icon={<Terminal className="h-4 w-4 text-primary" />}
            title={t('inst.opencodeTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://opencode.ai')}
            </div>
          }
            statusBadges={
              <span className="flex items-center gap-1.5">
                <Badge variant="outline" className="border-amber-500/30 bg-amber-500/15 text-amber-600 dark:text-amber-400">{t('inst.experimental')}</Badge>
                {opencodeStatus?.installed ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')}{opencodeStatus.version ? ` ${opencodeStatus.version}` : ''}
                  </Badge>
                ) : (
                  <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                )}
              </span>
            }
            expanded
            bare
            onToggle={() => closeCard('opencode')}
          >
            <CardDescription>{t('inst.opencodeDesc')}</CardDescription>
            <div className="flex items-center gap-2 flex-wrap">
              {opencodeStatus?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('opencode')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'opencode' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('opencode')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'opencode' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="opencode" label="OpenCode" t={t} />
              {opencodeStatus?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('opencode')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'opencode' ? 'animate-spin' : ''}`} />
                  {updating === 'opencode' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              {updatedLine('opencode')}
            </div>
                      <CompactionControls compact defaultTargets={['opencode']} />
          </CollapsibleCard>
        )}
        {group.has('openclaw') && openCards.has('openclaw') && (
          <CollapsibleCard
            icon={<Zap className="h-4 w-4 text-primary" />}
            title={t('inst.openclawTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://docs.openclaw.ai')}
            </div>
          }
            statusBadges={
              <span className="flex items-center gap-1.5">
                <Badge variant="outline" className="border-amber-500/30 bg-amber-500/15 text-amber-600 dark:text-amber-400">{t('inst.experimental')}</Badge>
                {openclawStatus?.installed ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')}{openclawStatus.version ? ` ${openclawStatus.version}` : ''}
                  </Badge>
                ) : (
                  <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                )}
              </span>
            }
            expanded
            bare
            onToggle={() => closeCard('openclaw')}
          >
            <CardDescription>{t('inst.openclawDesc')}</CardDescription>
            <div className="flex items-center gap-2 flex-wrap">
              {openclawStatus?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('openclaw')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'openclaw' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('openclaw')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'openclaw' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="openclaw" label="OpenClaw" t={t} />
              {openclawStatus?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('openclaw')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'openclaw' ? 'animate-spin' : ''}`} />
                  {updating === 'openclaw' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              {updatedLine('openclaw')}
            </div>
                      <CompactionControls compact defaultTargets={['openclaw']} />
          </CollapsibleCard>
        )}
        {group.has('openhands') && openCards.has('openhands') && (
          <CollapsibleCard
            icon={<Boxes className="h-4 w-4 text-primary" />}
            title={t('inst.openhandsTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/OpenHands/agent-canvas')}
            </div>
          }
            statusBadges={
              <span className="flex items-center gap-1.5">
                <Badge variant="outline" className="border-amber-500/30 bg-amber-500/15 text-amber-600 dark:text-amber-400">{t('inst.experimental')}</Badge>
                {openhandsStatus?.installed ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')}{openhandsStatus.version ? ` ${openhandsStatus.version}` : ''}
                  </Badge>
                ) : (
                  <Badge variant="outline">{t('inst.notInstalled')}</Badge>
                )}
              </span>
            }
            expanded
            bare
            onToggle={() => closeCard('openhands')}
          >
            <CardDescription>{t('inst.openhandsDesc')}</CardDescription>
            <div className="flex items-center gap-2 flex-wrap">
              {openhandsStatus?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('openhands')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'openhands' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('openhands')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'openhands' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="openhands" label="OpenHands" t={t} />
              {openhandsStatus?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('openhands')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'openhands' ? 'animate-spin' : ''}`} />
                  {updating === 'openhands' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              {updatedLine('openhands')}
            </div>
                      <CompactionControls compact defaultTargets={['openhands']} />
          </CollapsibleCard>
        )}

        {/* OpenViking — Hermes long-term memory (compact) */}
        {group.has('openviking') && openCards.has('openviking') && (
          <CollapsibleCard
            icon={<Brain className="h-4 w-4 text-primary" />}
            title={t('inst.ovTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/volcengine/OpenViking')}
            </div>
          }
            statusBadges={
              ov?.installed ? (
                <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  {t('inst.installed')} {ov.server_version}
                </Badge>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('openviking')}
          >
            <CardDescription>{t('inst.ovDesc')}</CardDescription>
            <div className="flex flex-wrap items-center gap-2">
              {ov && (
                <>
                  {ov.server && (
                    <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                      {t('inst.ovServer')} {ov.server_version || ''}
                    </Badge>
                  )}
                  {ov.embed && <Badge variant="secondary">{t('inst.ovEmbed')}</Badge>}
                  {ov.plugin ? (
                    <Badge variant="secondary">{t('inst.ovPlugin')}</Badge>
                  ) : (
                    <Badge variant="outline">{t('inst.ovPluginMissing')}</Badge>
                  )}
                  {ov.hermes_configured ? (
                    <Badge className="bg-violet-500/15 text-violet-600 dark:text-violet-400">{t('inst.ovHermes')}</Badge>
                  ) : (
                    <Badge variant="outline">{t('inst.ovHermesMissing')}</Badge>
                  )}
                  {ov.installed_at && (
                    <Badge variant="outline">installed {new Date(ov.installed_at).toLocaleDateString()}</Badge>
                  )}
                  {ov.installed && !ov.server && (
                    <Badge variant="outline" className="text-amber-600 dark:text-amber-400">{t('inst.ovStopped')}</Badge>
                  )}
                </>
              )}
            </div>
            {ov?.installed && !ov.server && (
              <div className="text-[11px] text-amber-600 dark:text-amber-400">{t('inst.ovStoppedNote')}</div>
            )}

            <div className="flex flex-wrap items-center gap-2 mt-3">
              <label className="text-xs text-muted-foreground">{t('inst.vccProfile')}</label>
              {ov?.profiles && ov.profiles.length > 0 ? (
                <CustomSelect
                  value={ovProfile}
                  onChange={(v) => setOvProfile(v)}
                  className="w-96"
                  triggerClassName="h-8 w-full border border-input bg-transparent px-2 py-1 text-xs shadow-sm"
                  items={ov.profiles.map((p) => ({
                    value: p.id,
                    label: <>{p.id}{p.is_default ? ` (${t('inst.vccHermesDefault')})` : ''}{p.plugin && p.configured ? ' ✓' : ''}</>,
                  }))}
                />
              ) : (
                <input
                  value={ovProfile}
                  onChange={(e) => setOvProfile(e.target.value)}
                  placeholder={t('inst.vccProfilePh')}
                  className="h-7 w-64 rounded-md border border-input bg-background px-2 text-xs"
                />
              )}
              {ov?.profile && ov.plugin && ov.hermes_configured && (
                <Badge variant="outline" className="text-emerald-600 dark:text-emerald-400">profile: {ov.profile} ✓</Badge>
              )}
            </div>

            {winKinds && (
              <div className="mt-2">
                <div className="flex flex-wrap items-center gap-2">
                  <label className="text-xs text-muted-foreground">{t('inst.ovEmbedLabel')}</label>
                  <input
                    value={ovEmbed}
                    onChange={(e) => setOvEmbed(e.target.value)}
                    placeholder={t('inst.ovEmbedPh')}
                    className="h-7 w-72 rounded-md border border-input bg-background px-2 text-xs"
                  />
                  <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                    <input
                      type="checkbox"
                      checked={ovLocalEmbed}
                      onChange={(e) => setOvLocalEmbed(e.target.checked)}
                      className="h-3 w-3 rounded border-input"
                    />
                    {t('inst.ovEmbedLocal')}
                  </label>
                </div>
                <div className="text-[11px] text-muted-foreground mt-1">{t('inst.ovEmbedNote')}</div>
              </div>
            )}

            <div className="flex items-center gap-2 flex-wrap">
              {ov?.installed && (
                <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                  onClick={() => toggleOpenviking(ov.server ? 'stop' : 'start')}
                  disabled={ovToggling || installing !== null || uninstalling !== null || updating !== null}>
                  <RefreshCw className={`h-3 w-3 ${ovToggling ? 'animate-spin' : ''}`} />
                  {ov.server ? t('inst.ovStop') : t('inst.ovStart')}
                </Button>
              )}
              {ov?.installed && typeof ov.autostart === 'boolean' && (
                <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                  onClick={() => setAutostartOpenviking(!ov.autostart)}
                  disabled={ovAutostartBusy || ovToggling || installing !== null || uninstalling !== null || updating !== null}>
                  <RefreshCw className={`h-3 w-3 ${ovAutostartBusy ? 'animate-spin' : ''}`} />
                  {ov.autostart ? t('inst.ovAutostartOn') : t('inst.ovAutostartOff')}
                </Button>
              )}
              {ov?.installed && ov.autostart === null && ov.mode === 'service' && (
                <span title={t('inst.ovAutostartUnknownHint')}
                  className="text-[11px] text-muted-foreground">
                  {t('inst.ovAutostartUnknown')}
                </span>
              )}
              {/* One owner, named. 'both' is the case that must not be quiet: a
                  systemd server and a leftover Manager child on the same port,
                  where whichever took the lock first is the one answering. */}
              {ov?.installed && ov.owner === 'both' && (
                <span className="text-[11px] text-destructive">
                  {t('inst.ovOwnerBoth')}
                </span>
              )}
              {ov?.installed && (ov.owner === 'manager' || ov.owner === 'service') && (
                <span title={ov.mode === 'manager' ? t('inst.ovModeHintManager') : t('inst.ovModeHintService')}
                  className="text-[11px] text-muted-foreground">
                  {ov.owner === 'manager' ? t('inst.ovOwnerManager') : t('inst.ovOwnerSystemd')}
                </span>
              )}
              {/* 'run by the Manager' above says who answers now; this says what
                  happens to the next boot. In manager mode the answer belongs to the
                  Manager's own start-at-login, which is why the Viking autostart
                  switch below is not shown there. */}
              {ov?.installed && ov.reboot && ov.reboot !== 'unknown' && (
                <span className="text-[11px] text-muted-foreground">
                  {ov.reboot === 'service' ? t('inst.ovRebootService')
                    : ov.reboot === 'manager' ? t('inst.ovRebootManager')
                    : ov.reboot === 'mixed' ? t('inst.ovRebootMixed')
                    : t('inst.ovRebootOff')}
                </span>
              )}
              {ov?.installed && (ov.mode === 'manager' ? ov.service_available : true) && (
                <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                  onClick={() => setOvMode(ov.mode === 'manager' ? 'service' : 'manager')}
                  disabled={ovModeBusy || ovToggling || ovAutostartBusy || installing !== null ||
                    uninstalling !== null || updating !== null}>
                  <RefreshCw className={`h-3 w-3 ${ovModeBusy ? 'animate-spin' : ''}`} />
                  {ov.mode === 'manager' ? t('inst.ovModeService') : t('inst.ovModeManager')}
                </Button>
              )}
              {ov?.installed ? (
                <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('openviking')} disabled={uninstalling !== null || installing !== null || updating !== null}>
                  <Trash2 className="h-3 w-3 mr-1" />
                  {uninstalling === 'openviking' ? t('inst.uninstalling') : t('inst.uninstall')}
                </Button>
              ) : (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('openviking')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'openviking' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="openviking" label="OpenViking" t={t} />
              {ov?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUpdate('openviking')} disabled={updating !== null || installing !== null || uninstalling !== null}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${updating === 'openviking' ? 'animate-spin' : ''}`} />
                  {updating === 'openviking' ? t('inst.updating') : t('inst.update')}
                </Button>
              )}
              {updatedLine('openviking')}
              {ov?.installed && (
                <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={restartGateway} disabled={restartingGateway}>
                  <RefreshCw className={`h-3 w-3 mr-1 ${restartingGateway ? 'animate-spin' : ''}`} />
                  {t('inst.restartGateway')}
                </Button>
              )}
            </div>
            {ov?.installed && (
              <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                <input
                  type="checkbox"
                  checked={removeWorkspace}
                  onChange={(e) => setRemoveWorkspace(e.target.checked)}
                  className="h-3 w-3 rounded border-input"
                />
                {t('inst.ovRemoveWorkspace')}
              </label>
            )}
          </CollapsibleCard>
        )}

        {/* SearXNG — self-hosted metasearch container (Docker). Sits with the
        agent tools: its JSON API on :8899 is what research agents (Local
        Research Agents) and search MCP servers query instead of scraping
        DuckDuckGo. Not updatable in place beyond image pull, so no Update
        button — the Install button re-pulls the latest image. */}
        {group.has('searxng') && openCards.has('searxng') && (
          <CollapsibleCard
            icon={<Search className="h-4 w-4 text-primary" />}
            title={t('inst.sxTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://docs.searxng.org')}
            </div>
          }
            statusBadges={
              sx?.installed ? (
                sx.running ? (
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.sxRunning')}
                  </Badge>
                ) : (
                  <Badge variant="secondary">{t('inst.sxStopped')}</Badge>
                )
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('searxng')}
          >
            <CardDescription>{t('inst.sxDesc')}</CardDescription>
            <div className="flex flex-wrap items-center gap-2">
              {sx?.installed && (
                <>
                  <Badge variant="secondary">:{sx.port}</Badge>
                  {sx.running && !sx.api_ok && (
                    <Badge className="bg-amber-500/15 text-amber-600 dark:text-amber-400">{t('inst.sxStarting')}</Badge>
                  )}
                  <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => toggleSearxng(sx.running ? 'stop' : 'start')}
                    disabled={sxToggling || installing !== null || uninstalling !== null}>
                    <RefreshCw className={`h-3 w-3 ${sxToggling ? 'animate-spin' : ''}`} />
                    {sx.running ? t('inst.sxStop') : t('inst.sxStart')}
                  </Button>
                  <Button size="sm" variant="outline" className="h-6 gap-1 px-2 text-[11px]"
                    onClick={() => { const next = !sxEngOpen; setSxEngOpen(next); if (next) loadSxEngines(); }}
                    disabled={installing !== null || uninstalling !== null}>
                    <SlidersHorizontal className="h-3 w-3" />
                    {t('inst.sxEngBtn')}
                  </Button>
                  <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('searxng')} disabled={uninstalling !== null || installing !== null}>
                    <Trash2 className="h-3 w-3" />
                    {uninstalling === 'searxng' ? t('inst.uninstalling') : t('inst.uninstall')}
                  </Button>
                </>
              )}
              {!sx?.installed && (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('searxng')} disabled={installing !== null || uninstalling !== null}>
                  <Download className="h-3 w-3" />
                  {installing === 'searxng' ? t('inst.installing') : t('inst.install')}
                </Button>
              )}
              <InstallerLogsButton kind="searxng" label="SearXNG" t={t} />
            </div>
            {/* Engine picker panel — checkboxes stage locally; Apply writes
                settings.yml once and restarts the container (only if running). */}
            {sxEngOpen && sx?.installed && (
              <div className="mt-1 rounded-md border border-border/60 p-2">
                <div className="mb-1 flex flex-wrap items-center gap-2">
                  <input value={sxEngFilter} onChange={(e) => setSxEngFilter(e.target.value)}
                    placeholder={t('inst.sxEngFilter')}
                    className="h-6 w-40 rounded-md border border-input bg-transparent px-2 text-[11px] outline-none focus-visible:border-ring" />
                  <span className="text-[11px] text-muted-foreground">
                    {t('inst.sxEngCount', { n: (sxEngines || []).filter((e) => !(e.name in sxEngDraft ? sxEngDraft[e.name] : e.disabled)).length })}
                  </span>
                  {Object.keys(sxEngDraft).length > 0 && (
                    <>
                      <Button size="sm" className="h-6 px-2 text-[11px]" onClick={applySxEngines} disabled={sxEngBusy}>{t('inst.sxEngApply')}</Button>
                      <Button size="sm" variant="ghost" className="h-6 px-2 text-[11px]" onClick={() => setSxEngDraft({})}>{t('inst.sxEngRevert')}</Button>
                    </>
                  )}
                  {sxEngBusy && <RefreshCw className="h-3 w-3 animate-spin text-muted-foreground" />}
                </div>
                {sxEngines === null && (
                  <div className="text-[11px] text-muted-foreground">{t('inst.sxEngLoading')}</div>
                )}
                {sxEngines !== null && (
                  <div className="max-h-52 overflow-y-auto pr-1">
                    {sxEngines
                      .filter((e) => { const q = sxEngFilter.trim().toLowerCase(); return !q || e.name.toLowerCase().includes(q); })
                      .map((e) => {
                        const off = e.name in sxEngDraft ? sxEngDraft[e.name] : e.disabled;
                        return (
                          <label key={e.name} className="flex cursor-pointer items-center gap-2 py-0.5 text-[11px] hover:bg-muted/40">
                            <input type="checkbox" checked={!off} onChange={() => setSxEngDraft((d) => ({ ...d, [e.name]: !off }))} />
                            <span className={off ? 'text-muted-foreground' : ''}>{e.name}</span>
                            {e.categories.length > 0 && <span className="text-[10px] text-muted-foreground/60">{e.categories.slice(0, 2).join(', ')}</span>}
                          </label>
                        );
                      })}
                  </div>
                )}
                {sxEngNote && <div className="mt-1 text-[11px] text-amber-600 dark:text-amber-400">{sxEngNote}</div>}
                <div className="mt-1 text-[10px] text-muted-foreground">{t('inst.sxEngNote')}</div>
              </div>
            )}
            {sx && !sx.docker && (
              <div className="text-[11px] text-amber-600 dark:text-amber-400">{t('inst.sxDockerNeeded')}</div>
            )}
            {sx?.installed && (
              <div className="text-[11px] text-muted-foreground">{t('inst.sxSurvives')}</div>
            )}
          </CollapsibleCard>
        )}

        {/* Hermes VCC — instant context compaction (deterministic, zero extra
        model calls). Sits under the OpenViking card: same family —
        Hermes engine upgrades, not model services. */}
        {group.has('vcc') && openCards.has('vcc') && (
          <CollapsibleCard
            icon={<Zap className="h-4 w-4 text-primary" />}
            title={t('inst.vccTitle')}
            headerRight={
            <div className="flex items-center gap-2">
              {siteLink('https://github.com/danbiocchi/hermes-vcc-engine')}
            </div>
          }
            statusBadges={
              vcc?.installed ? (
                <span className="flex items-center gap-1.5">
                  <Badge className="bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="mr-1 h-3 w-3" />
                    {t('inst.installed')} {vcc.version || ''}
                  </Badge>
                  {vcc.engine === 'vcc' ? (
                    <Badge className="bg-violet-500/15 text-violet-600 dark:text-violet-400">
                      <Zap className="mr-1 h-3 w-3" />
                      {t('inst.vccActive')}
                    </Badge>
                  ) : (
                    <Badge variant="outline">{t('inst.vccStandard')}</Badge>
                  )}
                </span>
              ) : (
                <Badge variant="outline">{t('inst.notInstalled')}</Badge>
              )
            }
            expanded
            bare
            onToggle={() => closeCard('vcc')}
          >
            <CardDescription>{t('inst.vccDesc')}</CardDescription>

            <div className="flex flex-wrap items-center gap-2 mt-3">
              <label className="text-xs text-muted-foreground">{t('inst.vccProfile')}</label>
              {vcc?.profiles && vcc.profiles.length > 0 ? (
                <CustomSelect
                  value={vccProfile}
                  onChange={(v) => setVccProfile(v)}
                  className="w-96"
                  triggerClassName="h-8 w-full border border-input bg-transparent px-2 py-1 text-xs shadow-sm"
                  items={vcc.profiles.map((p) => ({
                    value: p.id,
                    label: <>{p.id}{p.is_default ? ` (${t('inst.vccHermesDefault')})` : ''}{p.installed ? ' ✓' : ''}</>,
                  }))}
                />
              ) : (
                <input
                  value={vccProfile}
                  onChange={(e) => setVccProfile(e.target.value)}
                  placeholder={t('inst.vccProfilePh')}
                  className="h-7 w-64 rounded-md border border-input bg-background px-2 text-xs"
                />
              )}
              {vcc && <Badge variant="outline">profile: {vcc.profile || 'default'}</Badge>}
              {vcc?.engine && (
                <Badge variant={vcc.engine === 'vcc' ? 'secondary' : 'outline'}>
                  {t('inst.vccEngine')}: {vcc.engine}
                </Badge>
              )}
              {vcc && !vcc.hermes && (
                <Badge variant="outline" className="text-amber-600 dark:text-amber-400">{t('inst.vccNoHermes')}</Badge>
              )}
            </div>

            <div className="flex items-center gap-2 flex-wrap mt-3">
              {!vcc?.installed ? (
                <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startInstall('vcc')} disabled={installing !== null || uninstalling !== null || updating !== null}>
                  <Download className="h-3 w-3 mr-1" />
                  {installing === 'vcc' ? t('inst.installing') : t('inst.install')}
                </Button>
              ) : (
                <>
                  <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={restartGateway} disabled={restartingGateway}>
                    <RefreshCw className={`h-3 w-3 mr-1 ${restartingGateway ? 'animate-spin' : ''}`} />
                    {t('inst.restartGateway')}
                  </Button>
                  {vcc.engine === 'vcc' ? (
                    <Button variant="outline" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => setVccEngine('compressor')} disabled={vccToggling !== null}>
                      <RefreshCw className={`h-3 w-3 mr-1 ${vccToggling === 'compressor' ? 'animate-spin' : ''}`} />
                      {t('inst.vccRevert')}
                    </Button>
                  ) : (
                    <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => setVccEngine('vcc')} disabled={vccToggling !== null}>
                      {vccToggling === 'vcc' ? <RefreshCw className="h-3 w-3 mr-1 animate-spin" /> : <Zap className="h-3 w-3 mr-1" />}
                      {t('inst.vccEnable')}
                    </Button>
                  )}
                  <Button variant="destructive" size="sm" className="h-6 gap-1 px-2 text-[11px]" onClick={() => startUninstall('vcc')} disabled={uninstalling !== null || installing !== null || vccToggling !== null}>
                    <Trash2 className="h-3 w-3 mr-1" />
                    {uninstalling === 'vcc' ? t('inst.uninstalling') : t('inst.uninstall')}
                  </Button>
                </>
              )}
              <InstallerLogsButton kind="vcc" label="VCC" t={t} />
              {updatedLine('vcc')}
            </div>

            {vcc?.installed && (
              <div className="mt-3 rounded-md border border-violet-500/25 bg-violet-500/5 p-3 text-xs text-muted-foreground leading-relaxed">
                <div className="mb-1 flex items-center gap-1.5 font-medium text-violet-600 dark:text-violet-400">
                  <Zap className="h-3 w-3" />
                  {t('inst.vccNextTitle')}
                </div>
                {t('inst.vccAfterInstall')}
              </div>
            )}
                      <CompactionControls compact defaultTargets={['vcc']} />
          </CollapsibleCard>
        )}
    </>
  );

  // Installed marker for the three group pickers: hand it the backend's flag
  // (plus the version, which the row shows as its meta) and the picker draws an
  // "Installed" chip in the list and a green check in the closed field. Not
  // installed → no chip at all, which is itself the answer.
  const inst = (installed?: boolean, version?: string | null) => ({
    ...(installed ? { installed: t('inst.installed') } : {}),
    ...(version ? { meta: version } : {}),
  });

  // Orderable left-column units: the page owns the saved order; the picker
  // card IS the unit (its expanded installer rides inside it via loadedCard)
  // so shuffling pickers keeps the expanded state attached to its card.
  const LEFT_IDS = ['comfy', 'cloud', 'backend', 'frontend', 'training', 'network', 'system', 'media'];
  const backendPickerCard = (
        <div className="rounded-xl border bg-card shadow-sm">
          <div className="flex min-h-[89px] items-center gap-3 pl-1 pr-4 py-3">
          <button
            type="button"
            onClick={(e) => openKeyFor(BACKEND_KEYS) ? collapseGroup(BACKEND_KEYS) : expandGroup('backend', BACKEND_KEYS, e.currentTarget)}
            className="flex shrink-0 cursor-pointer items-center gap-3 rounded-md transition-opacity hover:opacity-75"
          >
            <Download className="h-5 w-5 shrink-0 text-primary" />
            <span className="min-w-[10.5em] whitespace-nowrap shrink-0 font-display font-bold text-foreground">{t('inst.backendTitle')}</span>
          </button>
          <div className="min-w-0 flex-1">
            <ModelPicker
              entries={[
                // Grouped by kind: all LLM engines first, then video, then
                // image, then audio backends. Anything that serves MULTIPLE
                // kinds (Paiton, Radiance, KoboldCpp, WanGP…) sits at the end
                // of its FIRST kind's group, so the list reads
                // LLM → video → image → audio. Groups come straight from
                // b.kind — keep it accurate in MEDIA_BACKENDS.
                { key: 'vllm', name: 'vLLM (llm)', ...inst(status?.vllm?.installed) },
                { key: 'lmstudio', name: 'LM Studio (llm)', ...inst(status?.lmstudio?.installed) },
                { key: 'llamacpp', name: 'llama.cpp (llm)', ...inst(status?.llamacpp?.installed) },
                { key: 'ollama', name: 'Ollama (llm)', ...inst(status?.ollama?.installed) },
                { key: 'strata', name: 'Strata (llm)', ...inst(status?.strata?.installed) },
                { key: 'unsloth', name: 'Unsloth Studio (llm/train)', ...inst(status?.unsloth?.installed) },
                ...mediaBackends.filter((b) => b.slug !== 'litellm' && b.kind === 'llm').map((b) => ({ key: b.slug, name: `${b.name} (${b.kind})`, ...inst(b.installed) })),
                { key: 'paiton', name: 'Paiton (llm/image/video/audio)', ...inst(status?.paiton_docker?.installed || status?.paiton?.installed) },
                { key: 'radiance', name: 'Radiance (llm/image/video/audio)', ...inst(status?.radiance?.installed) },
                ...mediaBackends.filter((b) => b.slug !== 'litellm' && b.kind !== 'llm' && b.kind.includes('llm')).map((b) => ({ key: b.slug, name: `${b.name} (${b.kind})`, ...inst(b.installed) })),
                // video group (WanGP, and Fugue which also does image+audio)
                ...mediaBackends.filter((b) => b.slug !== 'litellm' && !b.kind.includes('llm') && b.kind.split('/')[0] === 'video').map((b) => ({ key: b.slug, name: `${b.name} (${b.kind})`, ...inst(b.installed) })),
                // image group (ComfyUI leads it, then InvokeAI)
                { key: 'comfyui', name: 'ComfyUI (image/video/audio)', ...inst(status?.comfyui?.installed) },
                ...mediaBackends.filter((b) => !b.kind.includes('llm') && ['image', 'photo'].includes(b.kind.split('/')[0])).map((b) => ({ key: b.slug, name: `${b.name} (${b.kind})`, ...inst(b.installed) })),
                // audio group last
                ...mediaBackends.filter((b) => !b.kind.includes('llm') && b.kind.split('/')[0] === 'audio').map((b) => ({ key: b.slug, name: `${b.name} (${b.kind})`, ...inst(b.installed) })),
                // Not a model engine: the container runtime several of them run on.
                // It sits last because the picker is read LLM -> media -> plumbing.
                { key: 'docker', name: 'Docker (container engine)', ...inst(status?.docker?.installed, status?.docker?.detail) },
                // safety valve: any future kind not covered above still shows
                ...mediaBackends.filter((b) => !b.kind.includes('llm') && !['video', 'image', 'photo', 'audio'].includes(b.kind.split('/')[0])).map((b) => ({ key: b.slug, name: `${b.name} (${b.kind})`, ...inst(b.installed) })),
              ].filter((e) => allowedKey(e.key))}
              value={openKeyFor(BACKEND_KEYS) || lastKeyFor('backend')}
              onChange={pickInstaller}
              width="w-full"
              placeholder={t('inst.pickInstaller')}
              showFamilyHeader={false}
            />
          </div>
          <PickerChevron
            open={!!openKeyFor(BACKEND_KEYS)}
            onCollapse={() => collapseGroup(BACKEND_KEYS)}
            onExpandFrom={e => expandGroup('backend', BACKEND_KEYS, e.currentTarget)}
          />
          </div>
          {openKeyFor(BACKEND_KEYS) && (
            <div className="pb-4">{loadedCard(BACKEND_KEYS)}</div>
          )}
        </div>
  );
  const frontendPickerCard = (
        <div className="rounded-xl border bg-card shadow-sm">
          <div className="flex min-h-[89px] items-center gap-3 pl-1 pr-4 py-3">
          <button
            type="button"
            onClick={(e) => openKeyFor(FRONTEND_KEYS) ? collapseGroup(FRONTEND_KEYS) : expandGroup('frontend', FRONTEND_KEYS, e.currentTarget)}
            className="flex shrink-0 cursor-pointer items-center gap-3 rounded-md transition-opacity hover:opacity-75"
          >
            <Bot className="h-5 w-5 shrink-0 text-primary" />
            <span className="min-w-[10.5em] whitespace-nowrap shrink-0 font-display font-bold text-foreground">{t('inst.frontendTitle')}</span>
          </button>
          <div className="min-w-0 flex-1">
            <ModelPicker
              entries={[
                { key: 'hermes', name: 'Hermes Agent + Web UI', desc: t('inst.chatAgentNote'), ...inst(status?.hermes?.installed) },
                { key: 'vcc', name: 'Hermes VCC', indent: true, ...inst(status?.vcc?.installed) },
                { key: 'openviking', name: 'OpenViking', desc: t('inst.ovPickerDesc'), ...inst(status?.openviking?.installed) },
                { key: 'searxng', name: 'SearXNG', desc: t('inst.sxPickerDesc'), ...inst(status?.searxng?.installed) },
                { key: 'opencode', name: 'OpenCode', desc: t('inst.chatAgentNote'), ...inst(status?.opencode?.installed) },
                { key: 'openclaw', name: 'OpenClaw', desc: t('inst.chatAgentNote'), ...inst(status?.openclaw?.installed) },
                { key: 'openhands', name: 'OpenHands Agent Canvas', desc: t('inst.chatAgentNote'), ...inst(status?.openhands?.installed) },
                { key: 'guidellm', name: 'Speed (GuideLLM)', header: t('inst.benchGroup'), ...inst(status?.guidellm?.installed) },
                { key: 'intel', name: 'Brains & Tools (lm-eval)', ...inst(status?.intel?.installed) },
              ].filter((e) => allowedKey(e.key))}
              value={openKeyFor(FRONTEND_KEYS) || lastKeyFor('frontend')}
              onChange={pickInstaller}
              width="w-full"
              placeholder={t('inst.pickInstaller')}
              showFamilyHeader={false}
            />
          </div>
          <PickerChevron
            open={!!openKeyFor(FRONTEND_KEYS)}
            onCollapse={() => collapseGroup(FRONTEND_KEYS)}
            onExpandFrom={e => expandGroup('frontend', FRONTEND_KEYS, e.currentTarget)}
          />
          </div>
          {openKeyFor(FRONTEND_KEYS) && (
            <div className="pb-4">{loadedCard(FRONTEND_KEYS)}</div>
          )}
        </div>
  );
  const systemPickerCard = (
        <div className="rounded-xl border bg-card shadow-sm">
          <div className="flex min-h-[89px] items-center gap-3 pl-1 pr-4 py-3">
          <button
            type="button"
            onClick={(e) => openKeyFor(SYSTEM_KEYS) ? collapseGroup(SYSTEM_KEYS) : expandGroup('system', SYSTEM_KEYS, e.currentTarget)}
            className="flex shrink-0 cursor-pointer items-center gap-3 rounded-md transition-opacity hover:opacity-75"
          >
            <Boxes className="h-5 w-5 shrink-0 text-primary" />
            <span className="min-w-[10.5em] whitespace-nowrap shrink-0 font-display font-bold text-foreground">{t('inst.systemTitle')}</span>
          </button>
          <div className="min-w-0 flex-1">
            <ModelPicker
              entries={[
                // Hermes Profiles and Model Map are configuration tools rather
                // than installs, so there is nothing "installed" to mark there.
                { key: 'hermesProfiles', name: 'Hermes Profiles' },
                { key: 'modelmap', name: 'Model Map' },
                ...(SHOW_MODEL_TOOLS ? [{ key: 'qwen', name: 'Qwen tools', ...inst(qwenToolsStatus?.installed, qwenToolsStatus?.version) }, { key: 'codex', name: 'Codex', ...inst(status?.codex?.installed, status?.codex?.version) }, { key: 'aider', name: 'Aider', ...inst(status?.aider?.installed, status?.aider?.version) }] : [])
              ].filter((e) => allowedKey(e.key))}
              value={openKeyFor(SYSTEM_KEYS) || lastKeyFor('system')}
              onChange={pickInstaller}
              width="w-full"
              placeholder={t('inst.pickInstaller')}
              showFamilyHeader={false}
            />
          </div>
          <PickerChevron
            open={!!openKeyFor(SYSTEM_KEYS)}
            onCollapse={() => collapseGroup(SYSTEM_KEYS)}
            onExpandFrom={e => expandGroup('system', SYSTEM_KEYS, e.currentTarget)}
          />
          </div>
          {openKeyFor(SYSTEM_KEYS) && (
            <div className="pb-4">{loadedCard(SYSTEM_KEYS)}</div>
          )}
        </div>
  );
  const networkPickerCard = (
    // 0.5.557: no header dropdown here any more. The gateway installer is the
    // first SECTION of the card body (openKeyFor no longer gates it — see the
    // media renderer, where GATEWAY_KEYS slugs follow the section's persisted
    // state), so the card header is back to title + paired badge + help chip.
    <NetworkCard
      gateway={gwRow ? loadedCard(GATEWAY_KEYS) : null}
    />
  );
  const leftCard = (id: string) =>
    id === 'comfy' ? <ComfyUIStats onViewLogs={onViewComfyuiLogs} pollSeconds={pollSeconds} />
    : id === 'cloud' ? <CloudCard />
    : id === 'backend' ? backendPickerCard
    : id === 'frontend' ? frontendPickerCard
    : id === 'system' ? systemPickerCard
    : id === 'media' ? <MediaCurationCard />
    : id === 'training' ? <TrainingCard />
    : id === 'network' ? networkPickerCard
    : null;
  const leftSeq = (() => {
    // 'comfy' is pinned first (no reorder handle) — same rule as the service
    // card above it. The rest render in the saved order.
    const saved = (orderLeft || []).filter((id) => LEFT_IDS.includes(id) && id !== 'comfy');
    const seq = ['comfy', ...saved, ...LEFT_IDS.filter((id) => id !== 'comfy' && !saved.includes(id))];
    // Windows has no installer for any Frontend entry, so that card goes. The
    // Training Center card goes by the same DERIVED rule: both of its engines
    // (unsloth, llamafactory) sit outside windows_kinds — the tuple that gates
    // install jobs — so on Windows the card could only ever offer an Install
    // button the backend refuses and a train form whose engine is absent.
    // Derive it from that list rather than naming Windows twice: port an engine,
    // add it to WIN_INSTALLER_KINDS, and this section comes back by itself.
    if (!winKinds) return seq;
    const TRAIN_ENGINES = ['unsloth', 'llamafactory'];
    return seq.filter((id) => id !== 'frontend' &&
      !(id === 'training' && !TRAIN_ENGINES.some((k) => winKinds.has(k))));
  })();

  return (
    <section>
      {/* ── Installer groups (Backend / Frontend / System — model-picker-style
          search dropdowns). Selecting an option expands THAT group's header with
          the installer card attached below it (full card, one unit, no gap); a
          card's title row closes it. The ComfyUI Start card above is the
          width/alignment anchor. ── */}
      <div className="flex flex-col gap-3">
        {/* Cards render in the page-saved order, each with the ↑ handle */}
        {leftSeq.map((id, idx) => (
          <Orderable key={id} id={id} canMoveUp={idx > 0 && id !== 'comfy'} onMoveUp={onMoveUpCard}>
            {leftCard(id)}
          </Orderable>
        ))}

      </div>

      {/* Live install log */}
      <Dialog open={logJob !== null} onOpenChange={(open) => { if (!open) { setLogJob(null); setInstalling(null); setUninstalling(null); } }}>
        <DialogContent className="max-w-4xl max-h-[80vh] bg-background/95 backdrop-blur-xl border-border shadow-2xl">
          <DialogHeader>
            <DialogTitle className="font-display flex items-center gap-2">
              {logStatus === 'running' ? (
                <RefreshCw className="h-4 w-4 text-primary animate-spin" />
              ) : logStatus === 'done' ? (
                <CheckCircle2 className="h-4 w-4 text-emerald-500" />
              ) : (
                <AlertCircle className="h-4 w-4 text-destructive" />
              )}
              {t('inst.logTitle')}
            </DialogTitle>
          </DialogHeader>
          <div ref={scrollRef} className="mt-4 min-w-0 overflow-x-auto bg-black/50 rounded-lg p-4 max-h-[60vh] overflow-y-auto border border-border/50 custom-scrollbar">
            <pre className="min-w-0 text-xs font-mono text-foreground whitespace-pre-wrap [overflow-wrap:anywhere]">{logText || t('inst.logWaiting')}</pre>
          </div>
        </DialogContent>
      </Dialog>
    </section>
  );
}
