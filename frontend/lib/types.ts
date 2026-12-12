export interface GPUInfo {
  index: number;
  name: string;
  vendor?: string; // 'amd' | 'nvidia' — NVIDIA's temperature is the edge sensor
  temperature: number;
  memory_temperature: number;
  utilization: number;
  memory_used: number;
  memory_total: number;
  power_draw: number;
  clock_mhz?: number;
  mem_clock_mhz?: number;
  power_limit: number;
}

export interface DefaultParams {
  gpus: number[];
  port: number;
  tensor_parallel_size: number;
  gpu_memory_utilization: number;
  max_model_len: number;
  dtype: string;
  kv_cache?: string;
  kv_cache_quant?: string;
  kv_cache_type?: string; // llama.cpp: raw --cache-type-k/v value (f16/q8_0/q5_0/q4_0)
  max_num_seqs?: number;
  tp?: string; // radiance: 'auto' | '1' | '2' (tensor-parallel ranks)
  lmstudio_gpu_strategy?: 'evenly' | 'priorityOrder' | 'tensor'; // LM Studio multi-GPU split (app's hardware-config.json vocabulary)
  lmstudio_gpu_priority?: number[]; // card order when lmstudio_gpu_strategy = 'priorityOrder'
  // Strata (loaders/strata.py reads these when it bakes the container's -e lines;
  // the numbers ride into the container as STRATA_SET "--set name=value" pairs).
  kv?: string; // raw --kv value: int8 (engine default) | q4_0 | k8v4 | fp16
  vision?: string; // on | off | gpu | cpu
  parallel?: number | string; // 'auto' or how many requests to serve at once
  drafting?: string; // 'auto' | 'mtp' | 'dflash2' | 'off'
  tune?: string; // 'auto' | 'quick' | 'thorough' | 'skip'
  ram_budget_gib?: number | null; // --resident-budget-gib (empty/null = Strata decides)
  ram_keep_gib?: number | null; // --ram-keep-gib
  kv_resident_cells?: number | null; // --kv-resident
  pool_workers?: number | null; // --pool-workers
  vram_reserve_mib?: number | null; // --vram-reserve-mib
  // Per-card floors aligned with gpus (up to 4): the loader turns the smallest
  // into the single engine flag and claims the difference per card with the
  // strata_reserve_hold sidecar (AMD). null entry = the base value above.
  vram_reserve_cards?: (number | null)[] | null;
}

export interface ServiceInfo {
  name: string;
  port: number;
  gpus: number[];
  status: 'running' | 'stopped' | 'error';
  model_loading?: boolean;
  gpu_managed_by_lmstudio?: boolean;
  pid?: number;
  cpu_percent?: number;
  memory_mb?: number;
  gpu_memory_mb?: number;
  uptime?: string;
  uptime_seconds?: number;
  message?: string;
  default_params?: DefaultParams;
  loader?: string;
  model?: string;
  full_name?: string;
  // Total context window in tokens. While the service runs the backend asks
  // the engine itself (llama.cpp /props n_ctx, /v1/models max_model_len);
  // stopped, it reports the configured launch value.
  context?: number | null;
  // Strata only: what its container is doing before the API answers (the
  // backend reads it from the container's own log). Absent once it serves, so
  // the card never shows a stale phase. 'tuning' is the once-per-preset pass
  // that loads the model onto the cards, measures it and tries settings again:
  // minutes in which VRAM moves up and down with nothing to chat with yet.
  phase?: {
    kind: 'verifying' | 'files' | 'extra' | 'net' | 'tuning' | 'preparing';
    have_gb?: number;
    total_gb?: number;
    seconds?: number;
    minutes?: number;
  } | null;
}

export interface StartConfig {
  gpus: number[];
  port: number;
  saveAsDefault: boolean;
  // loader-specific params, keyed by param_schema field name (snake_case)
  params: Record<string, number | string>;
  // vLLM only (passed via env to the start script)
  parallelMode?: string;
}

export interface SystemInfo {
  cpu_percent: number;
  cpu_name?: string;
  cpu_mhz?: number;
  cpu_temp_c?: number;
  ram_temp_c?: number | null;
  memory_percent: number;
  memory_used_gb: number;
  memory_total_gb: number;
  disk_percent: number;
  disk_used_gb: number;
  disk_total_gb: number;
  // One entry per physical drive (mounted or not); the three fields above
  // remain the root-disk summary. Backend: app.py _system_disks().
  disks?: {
    label: string;
    device: string;
    size_gb: number;
    mount: string | null;
    fstype: string | null;
    used_gb: number | null;
    total_gb: number | null;
    percent: number | null;
  }[];
  hardware?: HardwareProfile;
}

// One measured look at the machine the manager is installed on, from the
// backend's loaders/hardware.py (cached there). 'checked' is false when RAM or
// a card's memory could not be read, which means "measured nothing" — anything
// that labels a model or a setting against capacity has to require it.
export interface HardwareProfile {
  checked: boolean;
  ram_gb: number;
  vram_gb: number;
  capacity_gb: number;
  cards: { index: number; vendor: string; name: string; vram_gb: number }[];
  method: string;
  cpu: { threads: number; model: string; avx2: boolean | null };
  render_gid: number | null;
  errors: string[];
}

export interface VllmMetrics {
  prompt_tokens: number;
  generation_tokens: number;
  live_tokens_per_sec: number | null;
  live_max: number | null;
  live_min: number | null;
  prefill_avg: number | null;
  live_prefill: number | null;
  prefill_max: number | null;
  prefill_min: number | null;
  avg_tokens_per_sec: number | null;
  ttft_avg_s: number | null;
  ttft_min_s: number | null;
  ttft_max_s: number | null;
  cache_hit_pct: number | null;
  // Period-average cache hit for this service (ledger since last reset);
  // present on vLLM-family/Strata metrics once folded samples exist.
  cache_hit_avg_pct?: number | null;
  requests_running: number;
  requests_waiting: number;
}

export interface ServicesMap {
  [key: string]: ServiceInfo;
}

export interface MetricPoint {
  timestamp: string;
  value: number;
}

// --- Loader registry (from GET /api/loaders) ---
export interface ParamSchemaField {
  name: string;
  label: string;
  type: 'int' | 'float' | 'select';
  default: number | string;
  min?: number;
  max?: number;
  step?: number;
  options?: string[];
  percent?: boolean;
}

export interface LoaderInfo {
  name: string;
  installed: boolean;
  version: string | null;
  detail: string | null;
  param_schema: ParamSchemaField[];
  requires_model: boolean;
  fixed_port: number | null;
  // Port the dialog pre-fills when fixed_port is null (vLLM 8000, Strata
  // 8080...). Reset on backend switch so a fixed-port loader (Ollama 11434)
  // can't leave its port baked into the next loader's new service.
  default_port?: number | null;
  // Strata only: the loader's check of this machine, quoted in the Add Service
  // dialog next to the size labels. checked=false means it could not read the
  // card memory, so nothing on this machine gets labelled too big.
  capacity?: {
    checked: boolean;
    ram_gb: number;
    vram_gb: number;
    capacity_gb: number;
    cards: number;
    method: string;
  };
}

export interface LoadersMap {
  [key: string]: LoaderInfo;
}

// --- Models (from GET /api/models) ---
export interface ModelInfo {
  loader: string;
  name: string;
  path: string | null;
  size_gb: number;
  format: string;
  source: string;
  detail?: string;
  // Strata only: the catalog lists every pack the engine supports, so an entry
  // can be a download offer rather than a weight on this machine. `too_big`
  // means it holds more bytes than this box's RAM plus every card's VRAM.
  downloaded?: boolean;
  nvidia_only?: boolean;
  too_big?: boolean;
  capacity_gb?: number;
}

// --- Unified live metrics (from GET /api/service/<key>/metrics) ---
export interface LoadedModel {
  name: string;
  size_gb?: number;
  vram_gb?: number;
}

export interface ServiceMetrics {
  success: boolean;
  loader: string;
  message?: string;
  // vllm (rich throughput):
  prompt_tokens?: number;
  generation_tokens?: number;
  live_tokens_per_sec?: number | null;
  live_max?: number | null;
  live_min?: number | null;
  prefill_avg?: number | null;
  live_prefill?: number | null;
  prefill_max?: number | null;
  prefill_min?: number | null;
  avg_tokens_per_sec?: number | null;
  ttft_avg_s?: number | null;
  ttft_min_s?: number | null;
  ttft_max_s?: number | null;
  cache_hit_pct?: number | null;
  // False when the backend never names a cache bucket: the card shows
  // "not reported" and the value is excluded from every average.
  cache_reported?: boolean;
  // Cache-hit rate the backend ASSUMES for prefill math when the engine
  // reports nothing (LM Studio). Shown next to "not reported" so the
  // assumption behind the prefill numbers is visible.
  cache_assumption_pct?: number | null;
  shim_on?: boolean;
  shim_hint?: string;
  sources?: Record<string, string>;
  // Period-average cache hit for this service (ledger since last reset);
  // present on vLLM-family/Strata metrics once folded samples exist.
  cache_hit_avg_pct?: number | null;
  requests_running?: number;
  requests_waiting?: number;
  // ollama / lmstudio / llama_cpp:
  loaded_models?: LoadedModel[];
  version?: string;
  detail?: string;
}
