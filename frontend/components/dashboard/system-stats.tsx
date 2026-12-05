'use client';

import { Database, HardDrive, Cpu } from 'lucide-react';
import type { SystemInfo } from '@/lib/types';
import { Skeleton } from '@/components/ui/skeleton';
import { useLang } from '@/lib/i18n';

interface SystemStatsProps {
  info?: SystemInfo;
  loading?: boolean;
}

export function SystemStats({ info, loading }: SystemStatsProps) {
  const { t } = useLang();
  if (loading || !info) {
    return (
      <div className="space-y-1 flex flex-col items-center">
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-9 w-full" />
      </div>
    );
  }

  // "AMD Ryzen 7 5800X3D 8-Core Processor" -> "Ryzen 7 5800X3D 8-Core"
  const shortCpuName = (info.cpu_name || '')
    .replace(/^AMD /, '')
    .replace(/ \d+-Core Processor$/, '')
    .replace(/ Processor$/, '');

  const stats = [
    {
      key: 'cpu',
      label: t('stat.cpu'),
      value: info.cpu_percent,
      detail: info.cpu_name || info.cpu_mhz
        ? `${Math.round(info.cpu_mhz || 0)} MHz · ${Math.round(info.cpu_temp_c || 0)}°C · ${shortCpuName}`
        : undefined,
      dim: false,
      icon: Cpu,
      color: 'text-chart-1',
      bgColor: 'bg-chart-1',
    },
    {
      key: 'memory',
      label: t('stat.memory'),
      value: info.memory_percent,
      detail: `${info.memory_used_gb.toFixed(0)}/${info.memory_total_gb.toFixed(0)} GB${info.ram_temp_c != null ? ` · ${Math.round(info.ram_temp_c)}°C` : ''}`,
      dim: false,
      icon: Database,
      color: 'text-chart-2',
      bgColor: 'bg-chart-2',
    },
    // One row per physical drive (model + capacity, usage when mounted).
    // Falls back to the single root-disk row for backends that predate the
    // 'disks' list. Unmounted drives show a dim, empty bar so the hardware
    // is still visible — the whole point of the multi-drive view.
    ...(info.disks && info.disks.length
      ? info.disks.map((d, i) => ({
          key: d.device,
          label: t('stat.disk'),
          value: d.percent ?? 0,
          detail: `${d.label} · ${d.mount ? `${d.mount} · ${d.used_gb?.toFixed(0)}/${d.total_gb?.toFixed(0)} GB` : t('stat.diskUnmounted')}`,
          dim: d.percent == null,
          icon: HardDrive,
          color: i === 0 ? 'text-chart-3' : 'text-muted-foreground',
          bgColor: i === 0 ? 'bg-chart-3' : 'bg-muted-foreground/50',
        }))
      : [
          {
            key: 'disk',
            label: t('stat.disk'),
            value: info.disk_percent,
            detail: t('stat.gbUsed', { n: info.disk_used_gb.toFixed(0) }),
            dim: false,
            icon: HardDrive,
            color: 'text-chart-3',
            bgColor: 'bg-chart-3',
          },
        ]),
  ];

  return (
    <div className="w-full space-y-1">
      {stats.map((stat) => (
        // Two lines per row now: the detail (clock / temp / model name) used to
        // print under the bar, which made every card three lines tall. It rides
        // on the label line instead, truncating to fit with the full text kept
        // in the tooltip.
        <div key={stat.key} className={`bg-sidebar-accent/50 px-2 py-1 rounded-lg border border-sidebar-border/50${stat.dim ? ' opacity-60' : ''}`}>
          <div className="flex items-center gap-1.5">
            <stat.icon className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
            <span className="shrink-0 text-xs font-medium text-muted-foreground">{stat.label}</span>
            {stat.detail && (
              <span className="min-w-0 flex-1 truncate text-[10px] font-mono text-muted-foreground" title={stat.detail}>
                {stat.detail}
              </span>
            )}
            {!stat.dim && (
              <span className={`ml-auto shrink-0 font-mono text-xs font-bold ${stat.color}`}>{stat.value.toFixed(0)}%</span>
            )}
          </div>
          <div className="mt-0.5 h-1 w-full bg-sidebar-border rounded-full overflow-hidden">
            <div
              className={`h-full ${stat.bgColor} transition-all duration-500`}
              style={{ width: `${stat.value}%` }}
            />
          </div>
        </div>
      ))}
    </div>
  );
}
