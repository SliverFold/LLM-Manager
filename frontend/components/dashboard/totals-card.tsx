'use client';

import { useEffect, useState } from 'react';
import { getApiUrl } from '@/lib/api-config';
import { getSettings } from '@/lib/dashboard-settings';
import { Sigma, CalendarDays, Zap } from 'lucide-react';
import { Skeleton } from '@/components/ui/skeleton';
import { useLang } from '@/lib/i18n';
import { currencySymbol } from '@/lib/currency';
import { useCurrency } from '@/lib/use-currency';

interface TotalsData {
  success?: boolean;
  install_date?: string | null;
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
  watt_hours?: number;
  avg_tokens_per_day?: number;
  avg_tokens_per_week?: number;
  avg_input_per_day?: number;
  avg_output_per_day?: number;
  avg_input_per_week?: number;
  avg_output_per_week?: number;
  days?: number;
}

// Big numbers use compact notation (1.24M); small ones keep plain separators.
// The full exact value is always available in the title tooltip.
function fmtTokens(n: number): string {
  if (!n) return '0';
  if (n < 10_000) return n.toLocaleString();
  return new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 3 }).format(n);
}

// Cumulative generation since the manager's first run on this host: total /
// input / output tokens, per-day and per-week averages, plus energy and total
// cost (cost uses the same $/kWh setting as the power section of the
// throughput card). The backend accumulates deltas each time the throughput
// cards poll their metrics — see /api/totals in app.py.
export function TotalsCard() {
  const { t } = useLang();
  const { currency } = useCurrency();
  const [data, setData] = useState<TotalsData | null>(null);
  const [costPerKwh, setCostPerKwh] = useState<string>(() =>
    typeof window !== 'undefined' ? (localStorage.getItem('dashboard.costPerKwh') ?? '') : ''
  );

  useEffect(() => {
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await fetch(getApiUrl('/api/totals'));
        const d: TotalsData = await res.json();
        if (!cancelled && d.success) setData(d);
      } catch {
        // Backend may be mid-restart: keep the last known values.
      }
    };
    poll();
    const id = setInterval(poll, 10_000);
    return () => { cancelled = true; clearInterval(id); };
  }, []);

  // The $/kWh rate's durable home is the backend (dashboard settings);
  // localStorage can be wiped between launches by some browsers.
  useEffect(() => {
    getSettings().then(s => {
      if (s && typeof s.cost_per_kwh === 'number') {
        setCostPerKwh(String(s.cost_per_kwh));
        try { localStorage.setItem('dashboard.costPerKwh', String(s.cost_per_kwh)); } catch {}
      }
    });
  }, []);

  if (!data) {
    return (
      <div className="bg-card border border-border/50 rounded-xl p-4">
        <Skeleton className="h-4 w-40 mb-3" />
        <Skeleton className="h-8 w-32 mb-3" />
        <Skeleton className="h-16 w-full" />
      </div>
    );
  }

  const rate = parseFloat(costPerKwh);
  const hasRate = !isNaN(rate) && rate > 0;
  const cost = hasRate ? ((data.watt_hours ?? 0) / 1000) * rate : null;
  // Total cost spread over the whole install span (days x 24h) — the
  // "avg per hour" next to the energy line.
  const hours = (data.days ?? 0) * 24;
  const avgCostPerHour = cost !== null && hours > 0 ? cost / hours : null;
  const installDate = data.install_date
    ? new Date(data.install_date).toLocaleDateString(undefined, {
        month: 'short', day: 'numeric', year: 'numeric',
      })
    : '—';

  return (
    <div className="bg-card border border-border/50 rounded-xl p-4 flex flex-col">
      <div className="flex items-center gap-2 mb-3">
        <Sigma className="h-4 w-4 text-primary" />
        <h3 className="text-sm font-semibold text-foreground">{t('tot.title')}</h3>
        <span className="ml-auto flex items-center gap-1 text-xs text-muted-foreground">
          <CalendarDays className="h-3 w-3" />
          {t('tot.since', { date: installDate })}
          {data.days ? (
            <span className="font-mono">· {t('tot.days', { n: data.days })}</span>
          ) : null}
        </span>
      </div>

      <div>
        <div className="text-[11px] uppercase tracking-wide text-muted-foreground">
          {t('tot.total')}
        </div>
        <div
          className="font-mono text-2xl font-semibold text-foreground mt-0.5"
          title={(data.total_tokens ?? 0).toLocaleString()}
        >
          {fmtTokens(data.total_tokens ?? 0)}
        </div>
      </div>

      <div className="grid grid-cols-2 gap-x-4 gap-y-2 mt-3 text-xs">
        <div className="flex flex-col gap-1">
          <div className="flex items-baseline justify-between gap-2">
            <span className="text-muted-foreground">{t('tot.input')}</span>
            <span
              className="font-mono text-foreground"
              title={(data.input_tokens ?? 0).toLocaleString()}
            >
              {fmtTokens(data.input_tokens ?? 0)}
            </span>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerDay')}
            </span>
            <span
              className="font-mono text-foreground"
              title={(data.avg_input_per_day ?? 0).toLocaleString()}
            >
              {fmtTokens(data.avg_input_per_day ?? 0)}
            </span>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerWeek')}
            </span>
            <span
              className="font-mono text-foreground"
              title={(data.avg_input_per_week ?? 0).toLocaleString()}
            >
              {fmtTokens(data.avg_input_per_week ?? 0)}
            </span>
          </div>
        </div>
        <div className="flex flex-col gap-1">
          <div className="flex items-baseline justify-between gap-2">
            <span className="text-muted-foreground">{t('tot.output')}</span>
            <span
              className="font-mono text-foreground"
              title={(data.output_tokens ?? 0).toLocaleString()}
            >
              {fmtTokens(data.output_tokens ?? 0)}
            </span>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerDay')}
            </span>
            <span
              className="font-mono text-foreground"
              title={(data.avg_output_per_day ?? 0).toLocaleString()}
            >
              {fmtTokens(data.avg_output_per_day ?? 0)}
            </span>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerWeek')}
            </span>
            <span
              className="font-mono text-foreground"
              title={(data.avg_output_per_week ?? 0).toLocaleString()}
            >
              {fmtTokens(data.avg_output_per_week ?? 0)}
            </span>
          </div>
        </div>
      </div>

      <div className="mt-3 pt-3 border-t border-border/40 text-xs">
        <div className="flex items-center gap-2">
          <Zap className="h-3.5 w-3.5 text-yellow-500 shrink-0" />
          <span className="text-muted-foreground">{t('tot.energy')}</span>
          <span className="font-mono text-foreground">
            {((data.watt_hours ?? 0) / 1000).toFixed(2)} kWh
          </span>
          {avgCostPerHour !== null ? (
            <span className="flex items-center gap-1.5">
              <span className="text-muted-foreground">{t('tot.avgCostPerHour')}</span>
              <span className="font-mono text-foreground">
                {currencySymbol(currency)}{avgCostPerHour.toFixed(avgCostPerHour < 0.01 ? 5 : 4)}/h
              </span>
            </span>
          ) : null}
          <span className="ml-auto flex items-center gap-1.5">
            <span className="text-muted-foreground">{t('tot.cost')}</span>
            <span className="font-mono text-foreground">
              {cost !== null ? `${currencySymbol(currency)}${cost.toFixed(cost < 1 ? 4 : 2)}` : '—'}
            </span>
            {hasRate ? (
              <span className="text-muted-foreground text-[10px]">
                {t('tot.rate', { rate: `${currencySymbol(currency)}${costPerKwh}` })}
              </span>
            ) : null}
          </span>
        </div>
      </div>
    </div>
  );
}
