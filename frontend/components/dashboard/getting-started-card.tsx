'use client';

import { useState } from 'react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Lightbulb, ChevronDown } from 'lucide-react';

// English-only by design (like the Radiance installer description): this is
// documentation-style content, not UI chrome, so it is not localized.

const MODEL_ROUTES: { file: string; backend: string; note: string }[] = [
  {
    file: '.gguf quantized (Q4_K_M, Q4_0, IQ4_XS, Q8_0, …)',
    backend: 'LM Studio',
    note: 'GGUF loader — the easiest way to run quantized chat models',
  },
  {
    file: 'safetensors checkpoints (BF16, AWQ, INT4, FP8, NVFP4)',
    backend: 'vLLM',
    note: 'full-precision and quantized HF checkpoints, CUDA or ROCm (GGUF works experimentally)',
  },
  {
    file: 'Paiton release models (W3A4 / MXFP4 packs)',
    backend: 'Paiton',
    note: 'the release-model runner (big-brain class models)',
  },
  {
    file: 'native safetensors (big models on AMD cards)',
    backend: 'Radiance',
    note: 'tensor-parallel across multiple AMD GPUs',
  },
  {
    file: 'ComfyUI checkpoints + LoRAs',
    backend: 'ComfyUI',
    note: 'image / video generation, not chat',
  },
];

export function GettingStartedCard() {
  // Collapsible like the installer cards (header click + chevron). Collapsed
  // by default so a refresh keeps the right column compact — expand for the
  // model→backend routing info.
  const [expanded, setExpanded] = useState(false);
  return (
    <Card className="bg-card border border-border/50">
      <CardHeader className="cursor-pointer select-none" onClick={() => setExpanded(!expanded)}>
        <CardTitle className="flex items-center gap-2 justify-between">
          <span className="flex items-center gap-2">
            <Lightbulb className="h-4 w-4 text-primary" />
            Getting started
          </span>
          <ChevronDown className={`h-4 w-4 text-muted-foreground transition-transform ${expanded ? 'rotate-180' : ''}`} />
        </CardTitle>
      </CardHeader>
      {expanded && (
      <CardContent className="space-y-4 text-sm">
        <div className="space-y-2">
          <p className="font-medium text-foreground">Where does a HuggingFace download go?</p>
          <p className="text-xs text-muted-foreground">
            The file format decides the backend. Browse models with the HuggingFace button
            above the service list, then pick the matching backend in “Add service”.
          </p>
          {/* Stacked rows, not a 2-column table: the monospace format strings
              are long and a nowrap first column overflows the card on normal
              display widths (measured: 501px content in a 427px card). */}
          <div className="space-y-2">
            {MODEL_ROUTES.map((r) => (
              <div key={r.backend}>
                <p className="font-mono text-xs text-foreground break-words">{r.file}</p>
                <p className="text-xs pl-4">
                  <span className="text-muted-foreground">→ </span>
                  <span className="font-semibold text-foreground">{r.backend}</span>
                  <span className="text-muted-foreground"> — {r.note}</span>
                </p>
              </div>
            ))}
          </div>
          <p className="text-xs text-muted-foreground">
            Format picks the loader, VRAM decides which card the model fits on. Once added,
            the service card is the single source of truth — cards, TP, %VRAM and context are
            all tuned there, and <span className="font-medium text-foreground">Start</span> launches
            exactly what the card saved. The installer cards below show which backends are ready
            on this machine.
          </p>
        </div>

        <div className="space-y-2">
          <p className="font-medium text-foreground">ComfyUI + your LLMs</p>
          <ul className="list-disc space-y-1 pl-4 text-xs text-muted-foreground">
            <li>
              Chat with any model here to write or fix a ComfyUI workflow — paste the
              workflow JSON (or a screenshot) into the chat and ask for changes.
            </li>
            <li>
              Start/stop ComfyUI from its card (next to the service detail) and watch its
              live stats and logs there.
            </li>
            <li>
              Script it: queue workflows from a script through the ComfyUI API, then
              stitch several video outputs into one with ffmpeg or a post-process script.
            </li>
          </ul>
        </div>
      </CardContent>
      )}
    </Card>
  );
}
