'use client';

// English-only by design (like the Radiance installer description): this is
// documentation-style content, not UI chrome, so it is not localized.
//
// Rendered inside the "Getting Started" pop-out box in the sidebar (next to
// the LLM Manager title) — it used to be a collapsible card in the right
// column. No card chrome here: the pop-out provides the frame.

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

export function GettingStartedContent() {
  return (
    <div className="space-y-4 text-sm">
      <div className="space-y-2">
        <p className="font-medium text-foreground">Get a model chatting — then make it stick</p>
        <p className="text-xs text-muted-foreground">
          Two clicks take you from model file to chat; three optional installs make the chat
          remember and stay fast.
        </p>
        <div className="space-y-2">
          <div>
            <p className="text-xs">
              <span className="font-semibold text-foreground">1. Add a service card</span>
              <span className="text-muted-foreground"> — the “+ Add service” button next to the
              Model Services heading. Pick the model and its backend (the format table below
              says which fits), tune GPUs, %VRAM and context on the card, then
              <span className="font-medium text-foreground"> Start</span> launches the model.</span>
            </p>
          </div>
          <div>
            <p className="text-xs">
              <span className="font-semibold text-foreground">2. Open the chat</span>
              <span className="text-muted-foreground"> — in the left sidebar under
              <span className="font-medium text-foreground"> Model chats</span>, click the chat
              bubble on the service's row. That loads the model into a Hermes web chat — each
              service card gets its own Hermes profile.</span>
            </p>
          </div>
        </div>
        <p className="font-medium text-foreground">The three installs that make it better</p>
        <div className="space-y-2">
          <div>
            <p className="text-xs">
              <span className="font-semibold text-foreground">Hermes</span>
              <span className="text-muted-foreground"> — the chat + agent layer behind the web
              chat in step 2. Install from the Hermes installer card further down.</span>
            </p>
          </div>
          <div>
            <p className="text-xs">
              <span className="font-semibold text-foreground">OpenViking</span>
              <span className="text-muted-foreground"> — memory management. Automatically captures what the chat
              learns and recalls it in later sessions with semantic search, so the model doesn't
              start from zero every time.</span>
            </p>
          </div>
          <div>
            <p className="text-xs">
              <span className="font-semibold text-foreground">Hermes VCC</span>
              <span className="text-muted-foreground"> — makes chat summaries instant. When the context fills up,
              it compacts the conversation deterministically instead of spending an LLM call on the
              summary: no model call, ~0.05s, and every compressed line stays recallable by reference.
              Pick a profile, install, then restart the gateway.</span>
            </p>
          </div>
        </div>
        <p className="text-xs text-muted-foreground">
          All three have installer cards further down the page — Hermes, OpenViking and Hermes VCC.
        </p>
      </div>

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
          exactly what the card saved. The installer cards further down the page show which
          backends are ready on this machine.
        </p>
      </div>

      <div className="space-y-2">
        <p className="font-medium text-foreground">ComfyUI + your LLMs</p>
        <ul className="list-disc space-y-1 pl-4 text-xs text-muted-foreground">
          <li>
            Chat with any model here to write or fix a ComfyUI workflow — paste the
            workflow JSON (or a screenshot) into the chat and ask for changes.
            Or, ask your LLM agent to find the install and search through your current
            setup. It can figure it all out for you.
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
    </div>
  );
}
