'use client';

import { useState, type ReactNode } from 'react';
import { FileText } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useLang } from '@/lib/i18n';
import { LogsViewer } from '@/components/dashboard/logs-viewer';

// English-only by design (like the Radiance installer description): this is
// documentation-style content, not UI chrome, so it is not localized. The one
// exception is the Logs button at the bottom — that IS chrome, so its labels
// come from i18n (gs.logs*).
//
// Rendered inside the "Getting Started" pop-out box in the sidebar (next to
// the LLM Manager title). No card chrome here: the pop-out provides the frame.
//
// Structure (user-directed): Hardware Support chips at the very top, then an
// eight-step quickstart, then a details section (backend cheat sheet +
// feature tour). Model-hub names in step 3 are real links.

const HARDWARE: { label: string; cls: string }[] = [
  { label: 'Nvidia GPU', cls: 'text-green-400 border-green-400/30 bg-green-400/10' },
  { label: 'AMD GPU', cls: 'text-red-400 border-red-400/30 bg-red-400/10' },
  { label: 'Intel GPU', cls: 'text-blue-400 border-blue-400/30 bg-blue-400/10' },
  { label: 'CPU', cls: 'text-muted-foreground border-border' },
];

const STEPS: { title: string; body: ReactNode }[] = [
  {
    title: 'Install the chat frontends',
    body: 'Hermes (chat + agents), OpenViking (long-term memory), Hermes VCC (speeds up context compaction a lot). One click each on the installer cards below. More frontends coming.',
  },
  {
    title: 'Install a backend for your hardware',
    body: 'Pick the runner that matches your GPU (see Hardware Support) and your model files — cheat sheet below.',
  },
  {
    title: 'Download an AI model',
    body: <>Use a model download listed on a backend, or grab one from{' '}
      <ModelLinks />. Match the file format to the backend: .gguf for LM Studio, safetensors for vLLM, Paiton and Radiance.</>,
  },
  {
    title: 'Create a service card',
    body: '“+ Add service” picks the model, the backend it runs on, and the port you will talk to it over. GPUs, %VRAM and context are tuned on the card.',
  },
  {
    title: 'Click Start',
    body: 'On the service card. The model loads onto the GPUs the card selected.',
  },
  {
    title: 'Click the chat button',
    body: 'Under Model Chats on the left. A new browser tab opens with Hermes chatting to your model.',
  },
  {
    title: 'They are fully agentic',
    body: 'Hermes can do nearly everything you can do on this computer and the internet (within reason). Keep that in mind.',
  },
  {
    title: 'Learn all the things you can do with AI',
    body: 'Don’t be evil.',
  },
];

function ModelLinks() {
  const links = MODEL_SOURCES;
  return (
    <span className="text-foreground">
      {links.map(([name, url], i) => (
        <span key={url}>
          {i > 0 && ', '}
          <a href={url} target="_blank" rel="noreferrer"
             className="text-primary font-medium underline decoration-primary/40 underline-offset-2 hover:decoration-primary">
            {name}
          </a>
        </span>
      ))}
    </span>
  );
}

import { MODEL_SOURCES } from '@/components/dashboard/models-menu';

const MODEL_ROUTES: { backend: string; note: string; file: string }[] = [
  {
    backend: 'LM Studio',
    note: 'the easiest way to run quantized chat models — the GGUF loader',
    file: '.gguf quantized (Q4_K_M, Q4_0, IQ4_XS, Q8_0, …)',
  },
  {
    backend: 'vLLM',
    note: 'full-precision and quantized HuggingFace checkpoints on CUDA or ROCm; the most general-purpose runner (GGUF works experimentally)',
    file: 'safetensors checkpoints (BF16, AWQ, INT4, FP8, NVFP4)',
  },
  {
    backend: 'Paiton',
    note: 'the release-model runner for large 20B+ class models',
    file: 'Paiton release models (W3A4 / MXFP4 packs)',
  },
  {
    backend: 'Radiance',
    note: 'tensor-parallel across multiple AMD GPUs for models bigger than one card',
    file: 'native safetensors (big models on AMD cards)',
  },
  {
    backend: 'ComfyUI',
    note: 'image / video generation, not chat',
    file: 'ComfyUI checkpoints + LoRAs',
  },
];

export function GettingStartedContent() {
  const { t } = useLang();
  const [logsOpen, setLogsOpen] = useState(false);
  const [logUnit, setLogUnit] = useState<'backend' | 'frontend'>('backend');
  return (
    <div className="space-y-4 text-sm">
      {/* ---------- hardware support ---------- */}
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-xs font-semibold text-foreground">Hardware Support:</span>
        {HARDWARE.map((h) => (
          <span key={h.label} className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${h.cls}`}>
            {h.label}
          </span>
        ))}
      </div>

      {/* ---------- quickstart ---------- */}
      <div className="space-y-2.5">
        {STEPS.map((s, i) => (
          <div key={i} className="flex gap-2.5">
            <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-md bg-secondary text-[11px] font-semibold text-foreground">
              {i + 1}
            </span>
            <p className="text-xs leading-relaxed">
              <span className="font-semibold text-foreground">{s.title}</span>
              <span className="text-muted-foreground"> — {s.body}</span>
            </p>
          </div>
        ))}
      </div>

      {/* ---------- details ---------- */}
      <div className="border-t border-border pt-3 space-y-3">
        <div className="space-y-1.5">
          <p className="text-xs font-semibold text-foreground">Backend cheat sheet</p>
          <div className="space-y-1.5 pl-1">
            {MODEL_ROUTES.map((r) => (
              <div key={r.backend}>
                <p className="text-xs leading-relaxed">
                  <span className="font-medium text-foreground">{r.backend}</span>
                  <span className="text-muted-foreground"> — {r.note}</span>
                </p>
                <p className="font-mono text-[11px] text-muted-foreground break-words pl-3">{r.file}</p>
              </div>
            ))}
          </div>
        </div>

        <div className="space-y-1.5">
          <p className="text-xs font-semibold text-foreground">What else is in here</p>
          <ul className="list-disc space-y-1 pl-4 text-xs leading-relaxed text-muted-foreground">
            <li>
              <span className="font-medium text-foreground">Model Map</span> — every model
              file on disk grouped by home directory with sizes, models that live outside
              the usual folders, and a system-data section (Docker images, venvs, Hermes
              memory, chat files). Also shows which backends are already ready here.
            </li>
            <li>
              <span className="font-medium text-foreground">Performance benchmarks</span> —
              the Benchmark button on every service card runs a load test: per-user speed,
              combined throughput, first-word and inter-token latency (avg + p95), and
              where the GPU saturates. Quick (~1–2 min) or a full 1→8 user sweep.
            </li>
            <li>
              <span className="font-medium text-foreground">Intelligence benchmarks</span> —
              the same card offers Brains (IFEval, GSM8K, MMLU-Pro), Tools (function
              calling) and LiveBench (contamination-free exam, 2026-06-25 release). The
              Benchmarks card below the throughput chart lines your models up against
              published cloud scores.
            </li>
            <li>
              <span className="font-medium text-foreground">Throughput & power</span> — the
              Generation Throughput card meters live tokens/s and the wattage of the
              service's GPUs; the Total Generation card keeps the lifetime token ledger
              with per-day/week averages and cost-per-hour, in your currency.
            </li>
            <li>
              <span className="font-medium text-foreground">ComfyUI</span> — start/stop
              image & video generation from its card and watch live stats and logs;
              chat with any model here to write or fix a workflow, or queue one from a
              script through the ComfyUI API.
            </li>
            <li>
              <span className="font-medium text-foreground">Make it yours</span> — nine
              languages, light/dark, and two visual themes (Manager / Hermes style) from
              the header; the Manager Update button installs new manager versions from
              GitHub.
            </li>
          </ul>
        </div>
      </div>

      {/* ---------- the manager's own log (chrome, so localized) ---------- */}
      <div className="border-t border-border pt-3 flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" onClick={() => setLogsOpen(true)}>
          <FileText className="size-3.5" />
          {t('gs.logs')}
        </Button>
        <span className="text-[11px] leading-relaxed text-muted-foreground">{t('gs.logsHint')}</span>
      </div>

      <LogsViewer
        logUrl={`/api/manager/logs?unit=${logUnit}&lines=400`}
        serviceName={t(logUnit === 'backend' ? 'gs.logsBackend' : 'gs.logsFrontend')}
        isOpen={logsOpen}
        onClose={() => setLogsOpen(false)}
        pollSeconds={5}
        actions={
          <>
            <Button variant={logUnit === 'backend' ? 'secondary' : 'ghost'} size="sm"
                    onClick={() => setLogUnit('backend')}>{t('gs.logsBackend')}</Button>
            <Button variant={logUnit === 'frontend' ? 'secondary' : 'ghost'} size="sm"
                    onClick={() => setLogUnit('frontend')}>{t('gs.logsFrontend')}</Button>
          </>
        }
      />
    </div>
  );
}
