'use client';

import type { GPUInfo } from '@/lib/types';
import { Skeleton } from '@/components/ui/skeleton';
import { useLang } from '@/lib/i18n';

interface GPUSidebarProps {
  gpus: GPUInfo[] | undefined;
  loading: boolean;
}

// One row per GPU, kept as short as the data allows: name + temperatures share
// the top line, so a card is header line + values line + bar. The name text is
// a step smaller (text-[11px]) and no longer capped at 120px, which is what
// makes the Hotspot / VRAM temps fit on the same line again — with the temps
// pushed right by ml-auto and the name free to truncate (min-w-0) if the card
// column gets narrow. Nothing gets its own line, so the whole card sits as
// high as it can. The VRAM clock line only appears when the backend reports one.
export function GPUSidebar({ gpus, loading }: GPUSidebarProps) {
  const { t } = useLang();
  if (loading || !gpus || gpus.length === 0) {
    return (
      <div className="space-y-1">
        {[...Array(2)].map((_, i) => (
          <Skeleton key={i} className="h-11 w-full rounded-lg" />
        ))}
      </div>
    );
  }

  return (
    <div className="space-y-1">
      {gpus.map((gpu) => {
        return (
          <div key={gpu.index} className="bg-sidebar-accent/50 px-2 py-1 rounded-lg border border-sidebar-border/50">
            <div className="flex min-w-0 items-center gap-1.5">
              <span
                className="shrink-0 font-mono text-[10px] font-bold px-1 py-0 rounded bg-primary/10 border border-primary/30 text-primary"
                title={gpu.name}
              >
                {gpu.index}
              </span>
              <span className="min-w-0 flex-1 truncate text-[11px] font-semibold text-foreground" title={gpu.name}>
                {gpu.name.replace('AMD Radeon ', '').replace('NVIDIA ', '').replace('GeForce ', '')}
              </span>
              {/* Hotspot/edge + VRAM temperature on the name line. NVIDIA's
                  exposed temp is the edge sensor, not the hotspot; NVIDIA cards
                  have no separate VRAM temp sensor (backend reports 0) → dash. */}
              <span className="ml-auto shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground">
                {t(gpu.vendor === 'nvidia' ? 'gpu.edge' : 'gpu.hotspot')}{' '}
                <span className="text-foreground">{gpu.temperature}°C</span>
                {' · '}
                {t('gpu.vram')}{' '}
                <span className="text-foreground">{gpu.memory_temperature > 0 ? `${gpu.memory_temperature}°C` : '—'}</span>
              </span>
            </div>
            <div className="flex items-center justify-between gap-2 mt-0.5">
              <span className="text-xs font-mono font-bold text-foreground">
                {gpu.utilization.toFixed(0)}%{gpu.clock_mhz ? <span className="text-[10px] font-medium text-muted-foreground"> · {Math.round(gpu.clock_mhz)} MHz</span> : null}
              </span>
              <span className="text-[10px] font-mono text-muted-foreground">
                {gpu.power_draw.toFixed(0)}W · {Math.round(gpu.memory_used / 1024)}/{Math.round(gpu.memory_total / 1024)} GB
              </span>
            </div>
            {/* Bar tracks GPU UTILIZATION (the headline % above). VRAM is
                the "X/Y GB" text — vLLM reserves ~half the memory as its
                KV-cache pool, so a busy card legitimately shows 100%
                utilization on a half-full VRAM bar. */}
            <div className="h-1 w-full bg-sidebar-border rounded-full overflow-hidden mt-0.5">
              <div
                className="h-full bg-chart-4 transition-all duration-500"
                style={{ width: `${Math.min(100, Math.max(0, gpu.utilization))}%` }}
              />
            </div>
            {gpu.mem_clock_mhz ? (
              <div className="text-[10px] font-mono text-muted-foreground mt-0">
                {t('gpu.vramClock', { n: Math.round(gpu.mem_clock_mhz) })}
              </div>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}
