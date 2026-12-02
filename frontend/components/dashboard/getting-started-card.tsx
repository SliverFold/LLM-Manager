'use client';

// English-only by design (like the Radiance installer description): this is
// documentation-style content, not UI chrome, so it is not localized.
//
// Rendered inside the "Getting Started" pop-out box in the sidebar (next to
// the LLM Manager title) — it used to be a collapsible card in the right
// column. No card chrome here: the pop-out provides the frame.
//
// Flow (user-directed order): 1) Hermes  2) OpenViking  3) Hermes VCC
// 4) the right model backend (with the options compared)  →  download the
// model  →  add a service card  →  feature tour. The Model Map is only
// mentioned in the feature tour, never inside a step.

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
    note: 'the release-model runner for big-brain class models',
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
  return (
    <div className="space-y-4 text-sm">
      {/* ---------- the four installs ---------- */}
      <div className="space-y-2">
        <p className="font-medium text-foreground">Set it up in four steps</p>
        <p className="text-xs text-muted-foreground">
          One click each, from the installer cards further down the page: the chat layer,
          its memory, instant compaction — then the backend that runs your model files.
        </p>
        <div className="space-y-2">
          <div>
            <p className="text-xs">
              <span className="font-semibold text-foreground">1. Hermes</span>
              <span className="text-muted-foreground"> — the chat + agent layer. It powers
              the web chat in the sidebar: each service card you add gets its own Hermes
              profile, and the chat bubble on its row opens it. Install it first — the
              other two build on it.</span>
            </p>
          </div>
          <div>
            <p className="text-xs">
              <span className="font-semibold text-foreground">2. OpenViking</span>
              <span className="text-muted-foreground"> — memory. Automatically captures
              what the chat learns and recalls it in later sessions with semantic search,
              so the model doesn't start from zero every time.</span>
            </p>
          </div>
          <div>
            <p className="text-xs">
              <span className="font-semibold text-foreground">3. Hermes VCC</span>
              <span className="text-muted-foreground"> — makes long-chat summaries instant.
              When the context fills up, it compacts the conversation deterministically
              instead of spending an LLM call on the summary: no model call, ~0.05 s, and
              every compressed line stays recallable by reference. Pick a profile in its
              card (it shows which profiles already have it), install, then restart the
              gateway when the card tells you to.</span>
            </p>
          </div>
          <div className="space-y-2">
            <p className="text-xs">
              <span className="font-semibold text-foreground">4. The right model backend</span>
              <span className="text-muted-foreground"> — the runner for your model files.
              Each one suits a different format and workload; pick the one matching your
              files:</span>
            </p>
            {/* Stacked rows, not a 2-column table: the monospace format strings
                are long and a nowrap first column overflows the card on normal
                display widths (measured: 501px content in a 427px card). */}
            <div className="space-y-2 pl-3">
              {MODEL_ROUTES.map((r) => (
                <div key={r.backend}>
                  <p className="text-xs">
                    <span className="font-semibold text-foreground">{r.backend}</span>
                    <span className="text-muted-foreground"> — {r.note}</span>
                  </p>
                  <p className="font-mono text-xs text-foreground break-words pl-3">{r.file}</p>
                </div>
              ))}
            </div>
            <p className="text-xs text-muted-foreground">
              The installer cards further down handle the install itself — Install, Update
              and Uninstall on each.
            </p>
          </div>
        </div>
      </div>

      {/* ---------- download the model ---------- */}
      <div className="space-y-2">
        <p className="font-medium text-foreground">Download the model</p>
        <p className="text-xs text-muted-foreground">
          No files yet? The <span className="font-medium text-foreground">HuggingFace</span>{' '}
          button above the service list opens the model hub in a new tab. Pick a model and
          a file format that matches the backend you installed (step 4 — .gguf for LM
          Studio, safetensors for vLLM, Paiton and Radiance), then download it. The manager
          scans your usual model folders, so a file you drop in there shows up in the Add
          service list automatically — and if yours lives somewhere else, the dialog's
          Browse button finds it by hand.
        </p>
      </div>

      {/* ---------- add a service card ---------- */}
      <div className="space-y-2">
        <p className="font-medium text-foreground">Then add it as a service card</p>
        <p className="text-xs text-muted-foreground">
          The <span className="font-medium text-foreground">“+ Add service”</span> button
          next to the Model Services heading. Pick the model and its backend, tune GPUs,
          %VRAM and context on the card, then <span className="font-medium text-foreground">Start</span>{' '}
          launches the model. Once added, the service card is the single source of truth —
          cards, TP, %VRAM and context are all tuned there, and Start launches exactly what
          the card saved. When the model is up, click the chat bubble on its row in the
          left sidebar under <span className="font-medium text-foreground">Model chats</span>{' '}
          — that opens the model in its own Hermes chat.
        </p>
      </div>

      {/* ---------- feature tour ---------- */}
      <div className="space-y-2">
        <p className="font-medium text-foreground">What else is in here</p>
        <ul className="list-disc space-y-1 pl-4 text-xs text-muted-foreground">
          <li>
            <span className="font-medium text-foreground">Model Map</span> — every model
            file on disk grouped by home directory with sizes, models that live outside
            the usual folders, and a system-data section (Docker images, venvs, Hermes
            memory, chat files). It also shows which backends are already ready on this
            machine.
          </li>
          <li>
            <span className="font-medium text-foreground">Benchmarks</span> — the
            Benchmark button on every service card runs a load test and reads the results
            in plain language: per-user speed, combined throughput, first-word and
            inter-token latency (avg + p95), token totals, and where the GPU saturates.
            Quick (~1–2 min) or a full 1→8 user sweep (~5–10 min); past runs stay listed
            under Recent runs.
          </li>
          <li>
            <span className="font-medium text-foreground">Throughput & power</span> — the
            Generation Throughput card meters live tokens/s and the wattage of the
            service's GPUs; the Total Generation card keeps the lifetime token ledger
            with per-day/per-week averages and cost-per-hour, in your currency.
          </li>
          <li>
            <span className="font-medium text-foreground">Model tools (experimental)</span>{' '}
            — aim Codex, Aider or the Qwen CLI tools at a manager service from their
            installer cards so the chat can use them as specialized agents.
          </li>
          <li>
            <span className="font-medium text-foreground">ComfyUI</span> — start/stop
            image & video generation from its card and watch its live stats and logs;
            chat with any model here to write or fix a ComfyUI workflow (paste the JSON
            or a screenshot and ask for changes), or queue workflows from a script
            through the ComfyUI API and stitch outputs with ffmpeg.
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
  );
}
