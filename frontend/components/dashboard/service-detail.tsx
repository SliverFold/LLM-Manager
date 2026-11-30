'use client';

import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Play, Square, FileText, HardDrive, Trash2 } from 'lucide-react';
import type { ServiceInfo, GPUInfo, StartConfig, ParamSchemaField } from '@/lib/types';
import { useState, useEffect, useRef } from 'react';
import { useLoaders } from '@/hooks/use-dashboard-data';
import { toast } from 'sonner';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';

interface ServiceDetailProps {
  serviceKey: string;
  service: ServiceInfo;
  availableGpus: GPUInfo[];
  onViewLogs: (serviceKey: string, serviceName: string) => void;
  onRemoved?: (serviceKey: string) => void;
}

const formatUptime = (secs: number) => {
  const d = Math.floor(secs / 86400);
  const h = Math.floor((secs % 86400) / 3600);
  const m = Math.floor((secs % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
};

// Render a single param field based on its param_schema type.
function ParamField({ field, value, onChange }: {
  field: ParamSchemaField;
  value: number | string;
  onChange: (v: number | string) => void;
}) {
  if (field.type === 'select') {
    return (
      <div className="space-y-2">
        <label className="text-sm font-medium">{field.label}</label>
        <select
          value={String(value)}
          onChange={(e) => onChange(e.target.value)}
          className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm"
        >
          {(field.options || []).map((o) => (
            <option key={o} value={o} className="bg-background">{o}</option>
          ))}
        </select>
      </div>
    );
  }
  if (field.type === 'float') {
    return (
      <div className="space-y-2">
        <div className="flex justify-between">
          <label className="text-sm font-medium">{field.label}</label>
          <span className="text-sm text-muted-foreground">
            {field.percent ? `${Math.round(Number(value) * 100)}%` : value}
          </span>
        </div>
        <input
          type="range"
          min={field.min}
          max={field.max}
          step={field.step || 0.05}
          value={Number(value)}
          onChange={(e) => onChange(parseFloat(e.target.value))}
          className="w-full h-2 bg-secondary rounded-lg cursor-pointer"
        />
      </div>
    );
  }
  // int
  return (
    <div className="space-y-2">
      <label className="text-sm font-medium">{field.label}</label>
      <input
        type="number"
        min={field.min}
        max={field.max}
        value={Number(value)}
        onChange={(e) => onChange(parseInt(e.target.value) || 0)}
        className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm"
      />
    </div>
  );
}

export function ServiceDetail({ serviceKey, service, availableGpus = [], onViewLogs, onRemoved }: ServiceDetailProps) {
  const { data: loaders } = useLoaders();
  const { t } = useLang();
  const [isLoading, setIsLoading] = useState(false);
  const [showConfig, setShowConfig] = useState(false);
  const [config, setConfig] = useState<StartConfig | null>(null);
  const [hermesContext, setHermesContext] = useState<number | null>(null);
  const [hermesCtxLoading, setHermesCtxLoading] = useState(false);
  const [contextLength, setContextLength] = useState<number | null>(null);
  const [contextLoading, setContextLoading] = useState(false);
  const [maxModelLen, setMaxModelLen] = useState<number | null>(null);
  const [maxModelLenLoading, setMaxModelLenLoading] = useState(false);
  const [estimatedMaxCtx, setEstimatedMaxCtx] = useState<number | null>(null);
  // KV cache quantization (8-bit fp8 / 4-bit fp4) — a per-service setting,
  // shown for every backend that supports it (vLLM, Paiton, LM Studio).
  // It's persisted per loader vocabulary (fp4 -> kv4 for Paiton, q4_0 for
  // LM Studio) via POST /api/service/<key>/kv-cache.
  const kvQuantSupported = ['vllm', 'paiton', 'lmstudio'].includes(service.loader || 'vllm');
  const [kvQuant, setKvQuant] = useState<'fp8' | 'fp4'>(() => {
    const dp = service.default_params;
    const kv = (dp && (dp.kv_cache || dp.kv_cache_quant)) || '';
    return (kv === 'fp4' || kv === 'kv4' || kv === 'q4_0') ? 'fp4' : 'fp8';
  });
  const handleKvQuant = async (q: 'fp8' | 'fp4') => {
    setKvQuant(q);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/kv-cache`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kv_cache: q }),
      });
      const data = await res.json();
      if (!data.success) {
        toast.error(data.message || 'Failed to set KV cache quantization');
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : 'Failed to set KV cache quantization');
    }
  };
  // The component doesn't remount when the selected service changes, so the
  // useState initializer above only runs once. Re-sync the toggle from the new
  // service's persisted params on every service switch. Keyed on serviceKey
  // only (not the params reference) so periodic re-renders don't clobber a
  // fresh click before the next poll reflects the POST.
  useEffect(() => {
    const dp = service.default_params;
    const kv = (dp && (dp.kv_cache || dp.kv_cache_quant)) || '';
    setKvQuant((kv === 'fp4' || kv === 'kv4' || kv === 'q4_0') ? 'fp4' : 'fp8');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serviceKey]);
  // The estimate's inputs, used to tie the %VRAM and context sliders together.
  const [estimateInfo, setEstimateInfo] = useState<{
    total_vram_gb: number; model_size_gb: number; kv_per_token_bytes: number; overhead_gb: number;
    rope_scaling?: { type: string; factor: number; max_position_embeddings: number | null; effective_max_window: number | null } | null;
  } | null>(null);
  const isRunning = service.status === 'running';

  // Context slider bounds, clamped so the range input is never invalid
  // (min <= value <= max), regardless of what the estimate endpoint returns.
  const ctxMin = estimatedMaxCtx && estimatedMaxCtx < 64000 ? estimatedMaxCtx : 64000;
  const ctxMax = Math.max(ctxMin, estimatedMaxCtx ?? 262144);
  const ctxValue = Math.min(Math.max(maxModelLen ?? (estimatedMaxCtx ?? 102400), ctxMin), ctxMax);

  // The service's loader (default to vllm for legacy services without the field)
  const loaderKey = service.loader || 'vllm';
  const loader = loaders?.[loaderKey];

  // Load the service's current config on mount: VRAM % for vLLM/Paiton,
  // context length for LM Studio (the two card-level sliders).
  useEffect(() => {
    (async () => {
      try {
        const res = await fetch(getApiUrl(`/api/service/${serviceKey}/config`));
        const data: { success: boolean; config?: { gpu_memory_utilization?: number; context_length?: number; max_model_len?: number } } = await res.json();
        if (data.success && data.config) {
          if (loaderKey === 'lmstudio') {
            // Only set if the config has a value (don't reset to 60000 on re-mount)
            if (data.config.context_length != null) {
              setContextLength(data.config.context_length);
            }
          } else {
            if (data.config.gpu_memory_utilization != null) {
              setHermesContext(Math.round(data.config.gpu_memory_utilization * 100));
            }
            // Only set if the config has a value (don't reset to 102400 on re-mount)
            if (data.config.max_model_len != null) {
              setMaxModelLen(data.config.max_model_len);
            }
          }
        }
      } catch (e) {
        console.error('Failed to load service config', e);
      }
    })();
  }, []);

  // Estimate the max context for vLLM/Paiton/LM Studio services based on the
  // model's architecture, the GPU's VRAM, and the KV cache quantization.
  // Works for any machine: VRAM comes from the selected GPU, model size +
  // architecture from the model itself.
  // Tracks the previous KV quant so we can tell when the estimate re-runs
  // because the user switched 8-bit/4-bit (in which case the context slider
  // jumps to the new max that fits) vs. a model/GPU change (where the user's
  // current context setting is kept).
  const prevKvQuantRef = useRef(kvQuant);
  // The last serviceKey for which we synced the %VRAM slider from the service's
  // configured gpu_mem_util. Used to show the configured value on initial load
  // WITHOUT clobbering the user's manual slider movement on every 2s status poll.
  const initialVramRef = useRef<string | null>(null);
  useEffect(() => {
    const kvChanged = kvQuant !== prevKvQuantRef.current;
    prevKvQuantRef.current = kvQuant;
    if (loaderKey !== 'vllm' && loaderKey !== 'paiton' && loaderKey !== 'lmstudio') return;
    const model = service.model;
    if (!model) return;
    const gpus = (service.default_params?.gpus || [0]) as number[];
    const gpuIndex = gpus[0] || 0;
    const gmu = (service.default_params?.gpu_memory_utilization ?? 0.9) as number;
    fetch(getApiUrl('/api/vllm/estimate-max-context'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, gpu_index: gpuIndex, gpu_memory_utilization: gmu, kv_cache_dtype: kvQuant, service_key: serviceKey }),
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
            rope_scaling: data.rope_scaling ?? null,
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
        }
      })
      .catch(() => setEstimatedMaxCtx(null));
  }, [loaderKey, service.model, service.default_params?.gpus?.[0], service.default_params?.gpu_memory_utilization, kvQuant, serviceKey]);

  const handleSetHermesContext = async () => {
    // Default 90 when the service has no saved gpu_memory_utilization
    const vramPct = hermesContext ?? 90;
    setHermesCtxLoading(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/vram`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ vram_pct: vramPct }),
      });
      const data: { success: boolean; message?: string; vram_pct?: number } = await res.json();
      if (data.success) {
        toast.success(data.message || 'VRAM utilization updated');
        setHermesContext(data.vram_pct ?? hermesContext);
      } else {
        toast.error(data.message || 'Failed to set VRAM utilization');
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : 'Failed to set VRAM utilization');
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
        toast.success(data.message || 'Context length updated');
        setContextLength(data.context_length ?? contextLength);
      } else {
        toast.error(data.message || 'Failed to set context length');
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : 'Failed to set context length');
    } finally {
      setContextLoading(false);
    }
  };

  const handleSetMaxModelLen = async () => {
    if (maxModelLen === null) return;
    setMaxModelLenLoading(true);
    try {
      const res = await fetch(getApiUrl(`/api/service/${serviceKey}/max-model-len`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ max_model_len: maxModelLen }),
      });
      const data: { success: boolean; message?: string; max_model_len?: number } = await res.json();
      if (data.success) {
        toast.success(data.message || 'Max model length updated');
        setMaxModelLen(data.max_model_len ?? maxModelLen);
      } else {
        toast.error(data.message || 'Failed to set max model length');
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : 'Failed to set max model length');
    } finally {
      setMaxModelLenLoading(false);
    }
  };

  // param_schema fields to render, skipping selects with no options (e.g. vllm's 'image')
  const schema = (loader?.param_schema || []).filter(
    (f) => !(f.type === 'select' && (!f.options || f.options.length === 0))
  );

  const buildConfig = (): StartConfig => {
    const dp = (service.default_params || {}) as Record<string, unknown>;
    const params: Record<string, number | string> = {};
    for (const field of schema) {
      params[field.name] = (dp[field.name] as number | string) ?? field.default;
    }
    return {
      gpus: (dp.gpus as number[]) || service.gpus || (availableGpus.length > 0 ? [availableGpus[0].index] : []),
      port: (dp.port as number) || service.port,
      saveAsDefault: false,
      params,
      parallelMode: (dp.parallel_mode as string) || 'tp',
    };
  };

  const handleStartClick = () => {
    setConfig(buildConfig());
    setShowConfig(true);
  };

  const handleConfirmStart = async () => {
    if (!config) return;
    if (config.gpus.length === 0) {
      toast.error(t('sd.selectGpu'));
      return;
    }
    setShowConfig(false);
    setIsLoading(true);
    try {
      const body: Record<string, unknown> = {
        gpus: config.gpus,
        port: config.port,
        saveAsDefault: config.saveAsDefault,
        ...config.params, // top-level snake_case fields the backend reads
      };
      if (loaderKey === 'vllm' && config.parallelMode) {
        body.parallelMode = config.parallelMode;
      }
      const response = await fetch(getApiUrl(`/api/service/${serviceKey}/start`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const result = await response.json();
      if (result.success) toast.success(t('sd.startSuccess'));
      else toast.error(t('sd.startFailed', { msg: result.message }));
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
      const result = await response.json();
      if (result.success) toast.success(t('sd.stopSuccess'));
      else toast.error(t('sd.stopFailed', { msg: result.message }));
    } catch (error) {
      toast.error(t('sd.stopFailed', { msg: error instanceof Error ? error.message : t('page.unknownError') }));
    } finally {
      setIsLoading(false);
    }
  };

  const handleRemove = async () => {
    if (!window.confirm(
      t('sd.removeConfirm', { name: service.name })
    )) {
      return;
    }
    setIsLoading(true);
    try {
      const response = await fetch(getApiUrl(`/api/service/${serviceKey}/remove`), { method: 'POST' });
      const result = await response.json();
      if (result.success) {
        toast.success(t('sd.removeSuccess'));
        onRemoved?.(serviceKey);
      } else {
        toast.error(t('sd.removeFailed', { msg: result.message }));
      }
    } catch (error) {
      toast.error(t('sd.removeFailed', { msg: error instanceof Error ? error.message : t('page.unknownError') }));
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

  return (
    <Card className="bg-card border border-border/50">
      <CardHeader>
        <CardTitle className="flex items-center justify-between">
          <span className="text-base font-bold font-display tracking-tight">{service.name}</span>
          <Badge
            variant={isRunning ? 'default' : 'secondary'}
            className={isRunning ? 'bg-secondary text-secondary-foreground' : 'bg-muted text-muted-foreground'}
          >
            {isRunning ? t('sd.running') : t('sd.stopped')}
          </Badge>
        </CardTitle>
      </CardHeader>

      <CardContent className="space-y-4">
        <div className="grid grid-cols-2 gap-2 text-xs">
          <div className="flex items-center gap-1 text-muted-foreground">
            <span>{t('sd.port')}</span>
            <span className="font-mono text-foreground">{service.port}</span>
          </div>
          <div className="flex items-center gap-1 text-muted-foreground">
            <HardDrive className="h-3 w-3" />
            <span>{t('sd.gpu')}</span>
            <span className="font-mono text-foreground">{service.gpus.join(', ')}</span>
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
          {isRunning && (
            <>
              <div className="flex items-center gap-1 text-muted-foreground">
                <span>{t('sd.pid')}</span>
                <span className="font-mono text-foreground">{service.pid}</span>
              </div>
              <div className="flex items-center gap-1 text-muted-foreground col-span-2 text-[10px]">
                <span>{t('sd.started')}</span>
                <span className="font-mono">{service.uptime}</span>
                {service.uptime_seconds !== undefined && (
                  <span className="font-mono text-foreground">
                    ({formatUptime(service.uptime_seconds)})
                  </span>
                )}
              </div>
            </>
          )}
        </div>

        <div className="flex gap-2 pt-2">
          <Button
            size="sm"
            variant="default"
            className="flex-1 font-semibold"
            onClick={handleStartClick}
            disabled={isRunning || isLoading}
          >
            <Play className="h-3 w-3 mr-1" />
            {t('sd.start')}
          </Button>
          <Button
            size="sm"
            variant="destructive"
            className="flex-1"
            onClick={handleStop}
            disabled={!isRunning || isLoading}
          >
            <Square className="h-3 w-3 mr-1" />
            {t('sd.stop')}
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="flex-1"
            onClick={() => onViewLogs(serviceKey, service.name)}
          >
            <FileText className="h-3 w-3 mr-1" />
            {t('sd.logs')}
          </Button>
        </div>
        <div className="pt-1">
          <Button
            size="sm"
            variant="ghost"
            className="text-destructive hover:text-destructive hover:bg-destructive/10"
            onClick={handleRemove}
            disabled={isLoading}
          >
            <Trash2 className="h-3 w-3 mr-1" />
            {t('sd.removeService')}
          </Button>
        </div>

        <div className="pt-2 border-t border-border/50">
          {/* KV cache quantization — every backend that supports it */}
          {kvQuantSupported && (
            <div className="flex items-center gap-2 pb-2">
              <label className="text-sm font-medium">KV cache</label>
              <div className="flex gap-1">
                {(['fp8', 'fp4'] as const).map((q) => (
                  <Button
                    key={q}
                    size="sm"
                    variant={kvQuant === q ? 'default' : 'outline'}
                    onClick={() => handleKvQuant(q)}
                  >
                    {q === 'fp8' ? '8-bit' : '4-bit'}
                  </Button>
                ))}
              </div>
            </div>
          )}
          {loaderKey === 'lmstudio' ? (
            // Context length slider (LM Studio)
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <label className="text-sm font-medium">Context Length (tokens)</label>
                <span className="text-sm font-mono text-muted-foreground">
                  {(contextLength ?? 60000) / 1000}K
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
              <p className="text-xs text-muted-foreground">
                Sets the LM Studio model's context length (30K–260K, 5K increments).
              </p>
              <p className="text-xs text-muted-foreground">
                {t('sd.hermesCtxMin')}
              </p>
              {estimatedMaxCtx && (
                <p className="text-xs text-muted-foreground">
                  Max context at current VRAM: {(estimatedMaxCtx / 1000).toFixed(0)}K tokens
                </p>
              )}
              {estimateInfo && (
                <p className="text-xs text-muted-foreground">
                  {estimateInfo.rope_scaling?.effective_max_window
                    ? `Supports context extension (${estimateInfo.rope_scaling.type}, ×${estimateInfo.rope_scaling.factor}) → up to ${(estimateInfo.rope_scaling.effective_max_window / 1000).toFixed(0)}K tokens`
                    : 'No RoPE scaling — capped at the native window'}
                </p>
              )}
            </div>
          ) : loaderKey === 'radiance' ? (
            // Radiance sizes its context from the model container + VRAM headroom
            <div className="space-y-1">
              <p className="text-sm font-medium">Context</p>
              <p className="text-xs text-muted-foreground">
                Radiance sizes its context automatically from the model container and the VRAM headroom
                (gpu-headroom-mib: 160 in radiance.yaml) — there is no max_model_len to set here.
              </p>
            </div>
          ) : (
            // VRAM % slider (vLLM / Paiton)
            <div className="space-y-2">
              <div className="flex items-center gap-2">
                <label className="text-sm font-medium">% of total VRAM to use for Model + Context</label>
                <input
                  type="number"
                  min={0}
                  max={100}
                  value={hermesContext ?? 90}
                  onChange={(e) => {
                    const pct = parseInt(e.target.value) || 0;
                    setHermesContext(pct);
                    // Sync the context slider: exact mapping (model size +
                    // overhead are fixed offsets, so pct -> context is not linear)
                    if (estimateInfo) {
                      const kvGb = (pct / 100) * estimateInfo.total_vram_gb - estimateInfo.model_size_gb - estimateInfo.overhead_gb;
                      const ctx = Math.floor(kvGb * 1024**3 / estimateInfo.kv_per_token_bytes / 1024) * 1024;
                      setMaxModelLen(Math.max(2048, Math.min(ctxMax, Math.max(0, ctx))));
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
                  {hermesCtxLoading ? 'Setting…' : 'Set'}
                </Button>
              </div>
              <p className="text-xs text-muted-foreground">
                Sets the service's GPU VRAM utilization. Capped at 97% to leave room for OS/driver overhead.
              </p>
              {/* Max model length slider (vLLM / Paiton) */}
              <div className="space-y-1 pt-2">
                <div className="flex items-center justify-between">
                  <label className="text-sm font-medium">Context Window (tokens)</label>
                  <span className="text-sm font-mono text-muted-foreground">
                    {(ctxValue / 1000).toFixed(0)}K
                  </span>
                </div>
                <div className="flex items-center gap-2">
                  <input
                    type="range"
                    min={ctxMin}
                    max={ctxMax}
                    step={1024}
                    value={ctxValue}
                    onChange={(e) => {
                      const ctx = parseInt(e.target.value);
                      setMaxModelLen(ctx);
                      // Sync the VRAM % slider: exact mapping
                      if (estimateInfo) {
                        const vramNeeded = estimateInfo.model_size_gb + estimateInfo.overhead_gb + ctx * estimateInfo.kv_per_token_bytes / 1024**3;
                        setHermesContext(Math.max(0, Math.min(100, Math.round(vramNeeded / estimateInfo.total_vram_gb * 100))));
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
                    {maxModelLenLoading ? 'Setting…' : 'Set'}
                  </Button>
                </div>
                <p className="text-xs text-muted-foreground">
                  {estimatedMaxCtx
                    ? `Max context at current VRAM: ${(estimatedMaxCtx / 1000).toFixed(0)}K tokens`
                    : 'Sets the context window (64K–262K, 1K increments)'}
                </p>
                <p className="text-xs text-muted-foreground">
                  {t('sd.hermesCtxMin')}
                </p>
                {estimateInfo && (
                  <p className="text-xs text-muted-foreground">
                    {estimateInfo.rope_scaling?.effective_max_window
                      ? `Supports context extension (${estimateInfo.rope_scaling.type}, ×${estimateInfo.rope_scaling.factor}) → up to ${(estimateInfo.rope_scaling.effective_max_window / 1000).toFixed(0)}K tokens`
                      : 'No RoPE scaling — capped at the native window'}
                  </p>
                )}
              </div>
            </div>
          )}
        </div>
      </CardContent>

      <Dialog open={showConfig} onOpenChange={setShowConfig}>
        <DialogContent className="sm:max-w-[500px]">
          <DialogHeader>
            <DialogTitle>{t('sd.startConfigTitle', { name: service.name })}</DialogTitle>
            <DialogDescription>
              {t('sd.startConfigDesc')}{loader ? ` (${loader.name})` : ''}
            </DialogDescription>
          </DialogHeader>

          <div className="grid gap-4 py-4">
            {config && (
              <>
                <div className="space-y-2">
                  <label className="text-sm font-medium">{t('sd.gpuSelection')}</label>
                  <div className="grid grid-cols-2 gap-2 p-3 border rounded-md max-h-40 overflow-y-auto">
                    {availableGpus.map((gpu) => (
                      <div key={gpu.index} className="flex items-center space-x-2">
                        <input
                          type="checkbox"
                          id={`gpu-${serviceKey}-${gpu.index}`}
                          checked={config.gpus.includes(gpu.index)}
                          onChange={(e) =>
                            setConfig((prev) =>
                              prev
                                ? {
                                    ...prev,
                                    gpus: e.target.checked
                                      ? [...prev.gpus, gpu.index].sort((a, b) => a - b)
                                      : prev.gpus.filter((g) => g !== gpu.index),
                                  }
                                : prev
                            )
                          }
                          className="h-4 w-4 rounded border-primary"
                        />
                        <label htmlFor={`gpu-${serviceKey}-${gpu.index}`} className="text-xs cursor-pointer">
                          [{gpu.index}] {gpu.name}
                        </label>
                      </div>
                    ))}
                    {availableGpus.length === 0 && (
                      <span className="text-sm text-muted-foreground">{t('sd.noGpus')}</span>
                    )}
                  </div>
                </div>

                <div className="space-y-2">
                  <label className="text-sm font-medium">{t('sd.portLabel')}</label>
                  <input
                    type="number"
                    value={config.port}
                    onChange={(e) =>
                      setConfig((prev) =>
                        prev ? { ...prev, port: parseInt(e.target.value) || 0 } : prev
                      )
                    }
                    className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm"
                  />
                </div>

                {schema.length > 0 && (
                  <div className="grid grid-cols-2 gap-4">
                    {schema.map((field) => (
                      <div key={field.name} className={field.type === 'float' ? 'col-span-2' : ''}>
                        <ParamField
                          field={field}
                          value={config.params[field.name] ?? field.default}
                          onChange={(v) =>
                            setConfig((prev) =>
                              prev
                                ? { ...prev, params: { ...prev.params, [field.name]: v } }
                                : prev
                            )
                          }
                        />
                      </div>
                    ))}
                  </div>
                )}

                {loaderKey === 'vllm' && (
                  <div className="space-y-2">
                    <label className="text-sm font-medium">{t('sd.parallelMode')}</label>
                    <select
                      value={config.parallelMode}
                      onChange={(e) =>
                        setConfig((prev) =>
                          prev ? { ...prev, parallelMode: e.target.value } : prev
                        )
                      }
                      className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm"
                    >
                      <option value="tp" className="bg-background">{t('sd.tp')}</option>
                      <option value="pp" className="bg-background">{t('sd.pp')}</option>
                    </select>
                  </div>
                )}

                <div className="flex items-center space-x-2 pt-2">
                  <input
                    type="checkbox"
                    id={`save-default-${serviceKey}`}
                    checked={config.saveAsDefault}
                    onChange={(e) =>
                      setConfig((prev) =>
                        prev ? { ...prev, saveAsDefault: e.target.checked } : prev
                      )
                    }
                    className="h-4 w-4 rounded border-primary"
                  />
                  <label htmlFor={`save-default-${serviceKey}`} className="text-sm font-medium">
                    {t('sd.saveAsDefault')}
                  </label>
                </div>
              </>
            )}
          </div>

          <DialogFooter>
            <Button variant="outline" onClick={() => setShowConfig(false)}>{t('sd.cancel')}</Button>
            <Button onClick={handleConfirmStart} disabled={isLoading}>
              {isLoading ? t('sd.starting') : t('sd.confirmStart')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
