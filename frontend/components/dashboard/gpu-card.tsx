'use client';

import { Card, CardContent } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Microchip, Thermometer, Zap, Activity, MemoryStick } from 'lucide-react';
import type { GPUInfo, MetricPoint } from '@/lib/types';
import { AreaChart, Area, XAxis, YAxis, ResponsiveContainer } from 'recharts';
import { useState, useEffect } from 'react';

interface GPUCardProps {
  gpu: GPUInfo;
  index: number;
}

export function GPUCard({ gpu, index }: GPUCardProps) {
  const [history, setHistory] = useState<MetricPoint[]>([]);
  const maxHistoryPoints = 20;

  useEffect(() => {
    const now = new Date();
    const timeStr = `${now.getMinutes()}:${now.getSeconds().toString().padStart(2, '0')}`;

    setHistory(prev => {
      const newHistory = [...prev, { timestamp: timeStr, value: gpu.utilization }];
      if (newHistory.length > maxHistoryPoints) {
        return newHistory.slice(newHistory.length - maxHistoryPoints);
      }
      return newHistory;
    });
  }, [gpu]);

  const memoryPercent = gpu.memory_total > 0 ? (gpu.memory_used / gpu.memory_total) * 100 : 0;

  // NVIDIA's exposed GPU temp is the edge sensor (junction/hotspot is not
  // exposed — hidden entirely on the RTX 50 series); AMD reports the junction.
  const tempLabel = gpu.vendor === 'nvidia' ? 'Edge' : 'Hotspot';

  const getTempColor = (temp: number) => {
    if (temp > 80) return 'text-destructive';
    if (temp > 70) return 'text-chart-3';
    return 'text-chart-2';
  };

  return (
    <Card className="overflow-hidden border border-border/50 shadow-md hover:shadow-xl transition-all duration-300 bg-card">
      <CardContent className="p-5">
        {/* Two lines instead of one squeezed row: the GPU name gets the full
            card width on its own top line (smaller display text, so long names
            read without truncating), and the Hotspot / VRAM temperature badges
            plus the power draw share the line below. They used to be stacked in
            a column beside the name, which is what forced the name into a
            120px truncate. */}
        <div className="mb-4 flex flex-col gap-2">
          <div className="flex min-w-0 items-center gap-2.5">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-primary/20 bg-primary/10">
              <Microchip className="h-4 w-4 text-primary" />
            </div>
            <p className="min-w-0 truncate font-display text-xs font-bold tracking-wide" title={gpu.name}>
              {gpu.name.replace('NVIDIA ', '').replace('GeForce ', '')}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge variant="outline" className={`font-mono text-xs ${getTempColor(gpu.temperature)} border-border/50`}>
              <Thermometer className="h-3 w-3 mr-1" />
              {tempLabel} {gpu.temperature}°C
            </Badge>
            {/* NVIDIA cards have no separate VRAM temp sensor (backend reports 0) — show a dash */}
            <Badge variant="outline" className={`font-mono text-xs ${gpu.memory_temperature > 0 ? getTempColor(gpu.memory_temperature) : ''} border-border/50`}>
              <MemoryStick className="h-3 w-3 mr-1" />
              VRAM {gpu.memory_temperature > 0 ? `${gpu.memory_temperature}°C` : '—'}
            </Badge>
            <div className="flex items-center text-xs text-muted-foreground font-mono">
              <Zap className="h-3 w-3 mr-1" />
              {gpu.power_draw.toFixed(0)}W
            </div>
          </div>
        </div>

        <div className="h-20 w-full -mx-1 mb-4">
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart data={history}>
              <defs>
                <linearGradient id={`colorUtil-${index}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="5%" stopColor="var(--primary)" stopOpacity={0.4} />
                  <stop offset="95%" stopColor="var(--primary)" stopOpacity={0} />
                </linearGradient>
              </defs>
              <XAxis dataKey="timestamp" hide />
              <YAxis hide domain={[0, 100]} />
              <Area
                type="monotone"
                dataKey="value"
                stroke="var(--primary)"
                strokeWidth={2}
                fillOpacity={1}
                fill={`url(#colorUtil-${index})`}
                isAnimationActive={false}
              />
            </AreaChart>
          </ResponsiveContainer>
        </div>

        <div className="grid grid-cols-2 gap-4 border-t border-border pt-4">
          <div className="space-y-1">
            <span className="text-xs text-muted-foreground flex items-center gap-1">
              <Activity className="h-3 w-3" /> Utilization
            </span>
            <div className="text-xl font-mono font-bold text-foreground">
              {gpu.utilization.toFixed(1)}%
            </div>
          </div>
          <div className="space-y-1">
            <span className="text-xs text-muted-foreground">VRAM</span>
            <div className="text-sm font-mono font-bold text-foreground pt-1">
              {gpu.memory_used.toFixed(0)}
              <span className="text-muted-foreground font-normal text-xs"> / {gpu.memory_total.toFixed(0)} MB</span>
            </div>
            <div className="h-1.5 w-full bg-muted rounded-full overflow-hidden mt-1">
              <div
                className="h-full bg-chart-4 transition-all duration-500"
                style={{ width: `${memoryPercent}%` }}
              />
            </div>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
