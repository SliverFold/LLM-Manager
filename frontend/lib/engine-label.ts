// Loader key -> engine display name, spelled the way the installer section
// spells it. ONE map for the whole dashboard: sidebar chat rows, the service
// picker, and the AppImage window's tab titles (openWebUI's title argument)
// all read engines from here, so a tab is always named exactly like the row
// that opened it.
export const LOADER_LABELS: Record<string, string> = {
  vllm: 'vLLM',
  paiton: 'Paiton',
  radiance: 'Radiance',
  strata: 'Strata',
  lmstudio: 'LM Studio',
  llama_cpp: 'llama.cpp',
  ollama: 'Ollama',
  unsloth: 'Unsloth Studio',
};

// Display name for a service's engine: mapped label, else the loader key
// humanized, else the service's own name. '' when nothing is known.
export function engineLabel(s?: { loader?: string; name?: string } | null): string {
  const l = s?.loader || '';
  return LOADER_LABELS[l] || l.replace(/_/g, ' ') || s?.name || '';
}
