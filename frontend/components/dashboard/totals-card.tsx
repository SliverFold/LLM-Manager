'use client';

import { useEffect, useState } from 'react';
import { getApiUrl } from '@/lib/api-config';
import { getSettings } from '@/lib/dashboard-settings';
import { Sigma, CalendarDays, Zap, RotateCcw, ChevronDown, Trash2, Palette, Globe2 } from 'lucide-react';
import {
  CLOUD_TIERS,
  CLOUD_PRICING_AS_OF,
  type CloudTier,
  tierById,
  quoteCloud,
  fmtUsd,
} from '@/lib/cloud-pricing';
import { Skeleton } from '@/components/ui/skeleton';
import { CustomSelect } from '@/components/ui/custom-select';
import { useLang } from '@/lib/i18n';
import { currencySymbol } from '@/lib/currency';
import { useCurrency } from '@/lib/use-currency';
import { pollMs } from '@/hooks/use-dashboard-data';

interface TotalsData {
  success?: boolean;
  install_date?: string | null;
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
  cached_tokens?: number;
  cache_hit_pct?: number | null;
  watt_hours?: number;
  avg_tokens_per_day?: number;
  avg_tokens_per_week?: number;
  avg_input_per_day?: number;
  avg_output_per_day?: number;
  avg_input_per_week?: number;
  avg_output_per_week?: number;
  active_seconds?: number;
  avg_input_per_month?: number;
  avg_output_per_month?: number;
  comfyui_images?: number;
  comfyui_videos?: number;
  comfyui_audio?: number;
  days?: number;
  archives?: {
    start?: string | null;
    end?: string | null;
    input?: number;
    output?: number;
    total?: number;
    wh?: number;
    ci?: number;
    cv?: number;
    ca?: number;
    aw?: number;
  }[];
}

// Big numbers use compact notation (1.24M); small ones keep plain separators.
// The full exact value is always available in the title tooltip.
function fmtTokens(n: number): string {
  if (!n) return '0';
  if (n < 10_000) return n.toLocaleString();
  return new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 3 }).format(n);
}

// Cumulative generation since the manager's first run on this host: total /
// input / output tokens, per-day/week/month averages over the calendar span
// since that "Since" date (the whole period, idle time included — the same
// basis as the "· N days" readout), plus energy and total cost (cost uses the
// same $/kWh setting as the power section of the throughput card). The
// backend accumulates deltas via its 5 s background poller — see /api/totals
// in app.py.
export function TotalsCard({ pollSeconds }: { pollSeconds?: number }) {
  const { t } = useLang();
  const { currency } = useCurrency();
  const [data, setData] = useState<TotalsData | null>(null);
  const [costPerKwh, setCostPerKwh] = useState<string>(() =>
    typeof window !== 'undefined' ? (localStorage.getItem('dashboard.costPerKwh') ?? '') : ''
  );
  const [resetting, setResetting] = useState(false);
  // Collapse: title row + total readout stay, everything below hides.
  const [expanded, setExpanded] = useState<boolean>(() => {
    try { return (localStorage.getItem('dashboard.totalsOpen') ?? '1') === '1'; } catch { return true; }
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.totalsOpen', expanded ? '1' : '0'); } catch {}
  }, [expanded]);
  const [archivesOpen, setArchivesOpen] = useState(() => { try { return localStorage.getItem('dashboard.totalsArchives') === '1'; } catch { return false; } });
  useEffect(() => { try { localStorage.setItem('dashboard.totalsArchives', archivesOpen ? '1' : '0'); } catch {} }, [archivesOpen]);

  // Wipe the ledger (backend) and re-pull the fresh state immediately —
  // the 10 s poll would pick it up anyway, but this makes the reset feel
  // instant.
  const onReset = async () => {
    if (!window.confirm(t('tot.resetConfirm'))) return;
    setResetting(true);
    try {
      await fetch(getApiUrl('/api/totals/reset'), { method: 'POST' });
      const res = await fetch(getApiUrl('/api/totals'));
      const d: TotalsData = await res.json();
      if (d.success) setData(d);
    } catch {
      // Backend may be mid-restart; the next poll recovers.
    } finally {
      setResetting(false);
    }
  };

  // Re-pull the ledger after an archive mutation (the 10 s poll would pick
  // it up too, but this keeps the drop-down feeling instant).
  const refreshArchives = async () => {
    try {
      const res = await fetch(getApiUrl('/api/totals'));
      const d: TotalsData = await res.json();
      if (d.success) setData(d);
    } catch {
      // Backend may be mid-restart; the next poll recovers.
    }
  };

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
    const id = setInterval(poll, pollMs(pollSeconds, 5));
    return () => { cancelled = true; clearInterval(id); };
  }, [pollSeconds]);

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

  // Cloud comparison: which offering the user picked to price the period's
  // actual token usage against. localStorage only — the backend settings
  // schema is fixed (welcome_shown / cost_per_kwh).
  const [cloudTierId, setCloudTierId] = useState<string>(() => {
    try {
      return localStorage.getItem('dashboard.cloudCompare') ?? '';
    } catch {
      return '';
    }
  });
  useEffect(() => {
    try {
      if (cloudTierId) localStorage.setItem('dashboard.cloudCompare', cloudTierId);
      else localStorage.removeItem('dashboard.cloudCompare');
    } catch {}
  }, [cloudTierId]);
  // Collapsible like the Archives row. Open by default while an offering is
  // selected; the user's toggle persists independently.
  const [cloudOpen, setCloudOpen] = useState<boolean>(() => {
    try {
      const s = localStorage.getItem('dashboard.cloudCompareOpen');
      if (s !== null) return s === '1';
      const sel = localStorage.getItem('dashboard.cloudCompare');
      return sel !== null && sel !== '';
    } catch {
      return false;
    }
  });
  useEffect(() => {
    try {
      localStorage.setItem('dashboard.cloudCompareOpen', cloudOpen ? '1' : '0');
    } catch {}
  }, [cloudOpen]);
  // Cloud-comparison window: which RATE gets priced (Day/Week/Month).
  // Default month — cloud pricing is quoted monthly, and flat-plan
  // comparisons only line up at that window. Persisted like the tier.
  const [cloudPeriod, setCloudPeriod] = useState<'day' | 'week' | 'month'>(() => {
    try {
      const s = localStorage.getItem('dashboard.cloudComparePeriod');
      return s === 'day' || s === 'week' ? s : 'month';
    } catch {
      return 'month';
    }
  });
  useEffect(() => {
    try { localStorage.setItem('dashboard.cloudComparePeriod', cloudPeriod); } catch {}
  }, [cloudPeriod]);

  if (!data) {
    return (
      <div className="bg-card border border-border/50 rounded-xl pl-1 pr-4 py-2">
        <Skeleton className="h-4 w-40 mb-3" />
        <Skeleton className="h-8 w-32 mb-3" />
        <Skeleton className="h-16 w-full" />
      </div>
    );
  }

  const rate = parseFloat(costPerKwh);
  const hasRate = !isNaN(rate) && rate > 0;
  const cost = hasRate ? ((data.watt_hours ?? 0) / 1000) * rate : null;
  // Avg cost per HOUR IN USE (work-gated: requests in flight or tokens
  // completing), not the whole install span — idle nights and idle-running
  // models must not dilute the $/h figure. Falls back to the install span
  // (days x 24) if the backend predates active_seconds. One-hour floor:
  // fresh installs must not divide by ~0.
  const hoursEff = data.active_seconds != null
    ? Math.max(data.active_seconds / 3600, 1)
    : Math.max((data.days ?? 0) * 24, 1);
  const avgCostPerHour = cost !== null ? cost / hoursEff : null;
  // Cloud comparison: what the selected window's token RATE would cost at
  // the chosen cloud list prices (USD). The window is the Day/Week/Month
  // toggle; its sizes are the card's own Since-Date averages, and the local
  // energy cost is scaled to the same window, so flat-plan fees, cap
  // percentages and the "x local" ratio compare like with like (a raw
  // 7.6-day period against a $20/mo plan would not). The "x local" ratio
  // only makes sense in USD — the local cost is in the card's currency.
  const cloudTier = tierById(cloudTierId);
  const periodDays = cloudPeriod === 'day' ? 1 : cloudPeriod === 'week' ? 7 : 30;
  const periodIn =
    ((cloudPeriod === 'day'
      ? data?.avg_input_per_day
      : cloudPeriod === 'week'
        ? data?.avg_input_per_week
        : data?.avg_input_per_month) ?? 0);
  const periodOut =
    ((cloudPeriod === 'day'
      ? data?.avg_output_per_day
      : cloudPeriod === 'week'
        ? data?.avg_output_per_week
        : data?.avg_output_per_month) ?? 0);
  // Same-window local cost: card cost / floored install span x window —
  // exactly the scaling the token averages use.
  const localCostWindow =
    currency === 'USD' && cost !== null
      ? (cost / Math.max(data?.days ?? 0, 1)) * periodDays
      : null;
  const cloudQuote =
    cloudTier && data
      ? quoteCloud(
          cloudTier,
          periodIn,
          periodOut,
          periodDays,
          localCostWindow,
          data.cache_hit_pct,
        )
      : null;
  // Collapse the flat price list into dropdown vendor groups (in order).
  const cloudVendors = CLOUD_TIERS.reduce<{ vendor: string; tiers: CloudTier[] }[]>(
    (acc, tier) => {
      const last = acc[acc.length - 1];
      if (last && last.vendor === tier.vendor) last.tiers.push(tier);
      else acc.push({ vendor: tier.vendor, tiers: [tier] });
      return acc;
    },
    [],
  );
  const fmtDay = (s?: string | null) =>
    s
      ? new Date(s).toLocaleDateString(undefined, {
          month: 'short', day: 'numeric', year: 'numeric',
        })
      : '—';
  const installDate = fmtDay(data.install_date);
  // Generation time for the header readout: s (1 decimal) below 1m,
  // m (1 decimal) below 1h, h below 48h, d beyond.
  const fmtActive = (s?: number) => {
    if (!s || s <= 0) return null;
    if (s < 60) return `${s.toFixed(1)}s`;
    const h = s / 3600;
    if (h < 1) return `${(s / 60).toFixed(1)}m`;
    if (h < 48) return `${h.toFixed(1)}h`;
    return `${(h / 24).toFixed(1)}d`;
  };

  return (
    <div className="bg-card border border-border/50 rounded-xl pl-1 pr-4 py-2 flex flex-col">
      {/* Title and the right-hand date readout share one line: the title row
          and the first date row are both a fixed 20px tall, so "Total
          Generation" sits level with "Since <date>" instead of floating in the
          middle of the stacked date / in-use / reset column. The Total Tokens
          number then moved up into this left column — it used to begin below
          that three-row column, which left a blank band under the title and
          made the card taller than its content. Everything below it moved up
          with it. */}
      <div
        className="flex cursor-pointer select-none items-start gap-2"
        onClick={() => setExpanded((v) => !v)}
      >
        <span className="flex flex-col">
          <span className="flex h-5 items-center gap-2">
            <Sigma className="h-4 w-4 text-primary" />
            <h3 className="text-sm font-semibold text-foreground">{t('tot.title')}</h3>
          </span>
          <div className="text-[11px] uppercase tracking-wide text-muted-foreground mt-1">
            {t('tot.total')}
          </div>
          {/* text-xl, not text-2xl: the number is a readout next to the card
              title, and at 2xl it dominated the card's first row. */}
          <div
            className="font-mono text-xl font-semibold text-foreground mt-0.5"
            title={(data.total_tokens ?? 0).toLocaleString()}
          >
            {fmtTokens(data.total_tokens ?? 0)}
          </div>
        </span>
        <span className="ml-auto flex flex-col items-end gap-1">
          <span className="flex h-5 items-center gap-1 text-xs text-muted-foreground">
            <CalendarDays className="h-3 w-3" />
            {t('tot.since', { date: installDate })}
            {data.days ? (
              <span className="font-mono">
                · {data.days < 1
                  ? t('tot.hours', { n: ((data.days ?? 0) * 24).toFixed(1) })
                  : t('tot.days', { n: data.days.toFixed(1) })}
              </span>
            ) : null}
          </span>
          {/* Generation time for reference (work-gated timer, not uptime).
              The day/week/month averages divide by the full Since Date span,
              NOT by this — it is here to show how much of that span was
              actually spent generating. */}
          {data.active_seconds ? (
            <span className="flex items-center gap-1 text-xs text-muted-foreground">
              <span className="font-mono">
                {fmtActive(data.active_seconds)} {t('tot.inUse')}
              </span>
            </span>
          ) : null}
          <button
            onClick={(e) => { e.stopPropagation(); onReset(); }}
            disabled={resetting}
            title={t('tot.resetConfirm')}
            className="flex items-center gap-1 px-1.5 py-0.5 text-[10px] rounded-md border border-border/50 text-muted-foreground hover:text-foreground hover:bg-accent transition-colors disabled:opacity-50"
          >
            <RotateCcw className={`h-2.5 w-2.5 ${resetting ? 'animate-spin' : ''}`} />
            {t('tot.reset')}
          </button>
        </span>
        <span
          title={expanded ? t('ui.collapseCard') : t('ui.expandCard')}
          className="self-center shrink-0 p-1 text-muted-foreground"
        >
          <ChevronDown className={`h-4 w-4 transition-transform ${expanded ? 'rotate-180' : ''}`} />
        </span>
      </div>

      {expanded && (
      <>
      <div className="grid grid-cols-2 gap-x-4 gap-y-2 mt-2 text-xs">
        <div className="group flex flex-col gap-1">
          <div className="relative">
            <div className="flex items-baseline justify-between gap-2">
              <span className="text-muted-foreground group-hover:text-foreground transition-colors">
                {t('tot.input')}
              </span>
              <span className="font-mono text-foreground">
                {fmtTokens(data.input_tokens ?? 0)}
              </span>
            </div>
            {/* Hover pop-out: the exact count (previously a native title on the
                number) plus what this column actually counts. */}
            <div className="absolute left-0 top-full z-30 mt-1 hidden w-72 rounded-md border border-border bg-popover p-2.5 shadow-md group-hover:block">
              <div className="font-mono text-xs text-popover-foreground">
                {(data.input_tokens ?? 0).toLocaleString()}
              </div>
              {/* Exact averages live here now, so hovering anywhere in the
                  column - the total or any day/week/month row - is enough to
                  read them, and the rows dropped their own tooltips. */}
              <div className="mt-1 space-y-0.5 font-mono text-[11px] text-popover-foreground/70">
                <div>{t('tot.avgPerDay')} {(data.avg_input_per_day ?? 0).toLocaleString()}</div>
                <div>{t('tot.avgPerWeek')} {(data.avg_input_per_week ?? 0).toLocaleString()}</div>
                <div>{t('tot.avgPerMonth')} {(data.avg_input_per_month ?? 0).toLocaleString()}</div>
              </div>
              <div className="mt-1 text-[11px] leading-snug text-popover-foreground/70">
                {t('tot.inputHint')}
              </div>
            </div>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground transition-colors group-hover:text-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerDay')}
            </span>
            <span className="font-mono text-foreground">
              {fmtTokens(data.avg_input_per_day ?? 0)}
            </span>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground transition-colors group-hover:text-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerWeek')}
            </span>
            <span className="font-mono text-foreground">
              {fmtTokens(data.avg_input_per_week ?? 0)}
            </span>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground transition-colors group-hover:text-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerMonth')}
            </span>
            <span className="font-mono text-foreground">
              {fmtTokens(data.avg_input_per_month ?? 0)}
            </span>
          </div>
        </div>
        <div className="group flex flex-col gap-1">
          <div className="relative">
            <div className="flex items-baseline justify-between gap-2">
              <span className="text-muted-foreground group-hover:text-foreground transition-colors">
                {t('tot.output')}
              </span>
              <span className="font-mono text-foreground">
                {fmtTokens(data.output_tokens ?? 0)}
              </span>
            </div>
            {/* Hover pop-out (right-anchored so it stays inside the card on
                the right-hand column). */}
            <div className="absolute right-0 top-full z-30 mt-1 hidden w-72 rounded-md border border-border bg-popover p-2.5 shadow-md group-hover:block">
              <div className="font-mono text-xs text-popover-foreground">
                {(data.output_tokens ?? 0).toLocaleString()}
              </div>
              {/* Exact averages live here now, so hovering anywhere in the
                  column - the total or any day/week/month row - is enough to
                  read them, and the rows dropped their own tooltips. */}
              <div className="mt-1 space-y-0.5 font-mono text-[11px] text-popover-foreground/70">
                <div>{t('tot.avgPerDay')} {(data.avg_output_per_day ?? 0).toLocaleString()}</div>
                <div>{t('tot.avgPerWeek')} {(data.avg_output_per_week ?? 0).toLocaleString()}</div>
                <div>{t('tot.avgPerMonth')} {(data.avg_output_per_month ?? 0).toLocaleString()}</div>
              </div>
              <div className="mt-1 text-[11px] leading-snug text-popover-foreground/70">
                {t('tot.outputHint')}
              </div>
            </div>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground transition-colors group-hover:text-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerDay')}
            </span>
            <span className="font-mono text-foreground">
              {fmtTokens(data.avg_output_per_day ?? 0)}
            </span>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground transition-colors group-hover:text-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerWeek')}
            </span>
            <span className="font-mono text-foreground">
              {fmtTokens(data.avg_output_per_week ?? 0)}
            </span>
          </div>
          <div className="flex items-baseline justify-between gap-2 pl-3">
            <span className="text-muted-foreground transition-colors group-hover:text-foreground">
              <span className="mr-1.5 text-muted-foreground/40">•</span>
              {t('tot.avgPerMonth')}
            </span>
            <span className="font-mono text-foreground">
              {fmtTokens(data.avg_output_per_month ?? 0)}
            </span>
          </div>
        </div>
      </div>

      {/* Media generation totals (ComfyUI + every installed media backend —
          same counters the media card engines show): cumulative files saved. */}
      <div className="mt-2 pt-2 border-t border-border/40 text-xs">
        <div className="flex items-center gap-2">
          <Palette className="h-3.5 w-3.5 text-primary shrink-0" />
          <span className="text-muted-foreground shrink-0">{t('tot.media')}</span>
          <span className="font-mono text-foreground">
            {data.comfyui_images ?? 0} {t('cu.images')} · {data.comfyui_videos ?? 0} {t('cu.videos')} · {data.comfyui_audio ?? 0} {t('cu.audio')}
          </span>
          {/* Period-average prefix-cache hit rate (cumulative cached input /
              all billed input, engines with a cached counter). Right side of
              the row; feeds the Cloud comparison below. */}
          <span className="ml-auto flex items-center gap-1.5 shrink-0"
                title={t('tot.cacheAvgHint')}>
            <span className="text-muted-foreground">{t('tot.cacheAvg')}</span>
            <span className="font-mono text-foreground">
              {data.cache_hit_pct != null ? `${data.cache_hit_pct.toFixed(1)}%` : '—'}
            </span>
          </span>
        </div>
      </div>

      <div className="mt-2 pt-2 border-t border-border/40 text-xs">
        <div className="flex items-center gap-2">
          {/* Three-part row: the avg cost/h group is pinned between two
              flex-1 side groups, so it sits in the exact center of the row. */}
          <span className="flex items-center gap-2 flex-1">
            <Zap className="h-3.5 w-3.5 text-yellow-500 shrink-0" />
            <span className="text-muted-foreground">{t('tot.energy')}</span>
            <span className="font-mono text-foreground">
              {((data.watt_hours ?? 0) / 1000).toFixed(2)} kWh
            </span>
          </span>
          {avgCostPerHour !== null ? (
            <span className="flex items-center gap-1.5 shrink-0">
              <span className="text-muted-foreground">{t('tot.avgCostPerHour')}</span>
              <span className="font-mono text-foreground">
                {currencySymbol(currency)}{avgCostPerHour.toFixed(avgCostPerHour < 0.01 ? 5 : 4)}/h
              </span>
            </span>
          ) : null}
          <span className="flex items-center gap-1.5 flex-1 justify-end">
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

      {/* Cloud comparison: the selected Day/Week/Month token RATE priced at
          the chosen cloud provider's list prices (USD, Dec 2026), with flat
          fees/caps and the local energy cost prorated to the same window.
          Collapsible like the Archives row; open by default while an
          offering is picked. */}
      <div className="mt-2 pt-2 border-t border-border/40 text-xs">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setCloudOpen((o) => !o)}
            className="flex items-center gap-2 shrink-0"
          >
            <Globe2 className="h-3.5 w-3.5 text-primary" />
            <span className="text-muted-foreground">{t('tot.cloudCompare')}</span>
            <ChevronDown
              className={`h-3 w-3 text-muted-foreground transition-transform ${cloudOpen ? 'rotate-180' : ''}`}
            />
          </button>
          {/* Window toggle: price the daily / weekly / monthly RATE (the
              card's Since-Date averages), not the raw ledger totals. */}
          <span className="ml-auto flex items-center gap-0.5 shrink-0">
            {(['day', 'week', 'month'] as const).map((p) => (
              <button
                key={p}
                type="button"
                title={t('tot.cloudCompare')}
                onClick={() => setCloudPeriod(p)}
                className={`px-1.5 py-0.5 text-[10px] rounded-md border transition-colors ${
                  cloudPeriod === p
                    ? 'border-primary/60 bg-accent text-foreground'
                    : 'border-border/50 text-muted-foreground hover:text-foreground'
                }`}
              >
                {t(p === 'day' ? 'tot.periodDay' : p === 'week' ? 'tot.periodWeek' : 'tot.periodMonth')}
              </button>
            ))}
          </span>
          <CustomSelect
            value={cloudTierId}
            onChange={(v) => setCloudTierId(v)}
            title={t('tot.cloudNote', { asOf: CLOUD_PRICING_AS_OF })}
            className="max-w-[240px]"
            triggerClassName="w-full border border-border bg-background px-1.5 py-0.5 font-mono text-[11px]"
            // The optgroup captions became disabled header rows — as close as
            // a div listbox gets.
            items={[
              { value: '', label: t('tot.cloudChoose') },
              ...cloudVendors.flatMap((v) => [
                { value: `__group:${v.vendor}`, label: v.vendor, disabled: true },
                ...v.tiers.map((tier) => ({
                  value: tier.id,
                  title: tier.inCache != null
                    ? `${tier.limitNote ? tier.limitNote + ' · ' : ''}cache-hit input $${tier.inCache}/M`
                    : tier.limitNote,
                  label: <>{tier.label}{tier.in != null
                    ? ` ($${tier.in}/M in · $${tier.out}/M out)`
                    : ` ($${tier.monthly}/mo)`}</>,
                })),
              ]),
            ]}
          />
        </div>
        {cloudOpen && cloudTier && cloudQuote ? (
          <div className="mt-1.5 pl-[22px]">
            <div className="flex items-center gap-2">
              <span className="text-muted-foreground" title={cloudTier.limitNote}>
                {cloudTier.label}
              </span>
              <span className="font-mono text-foreground"
                    title={cloudQuote.effIn != null
                      ? t('tot.cloudCacheBlend', {
                          pct: (cloudQuote.cacheHitPct ?? 0).toFixed(1),
                          cached: `$${cloudTier.inCache}/M`,
                          list: `$${cloudTier.in}/M`,
                        })
                      : undefined}>
                {cloudTier.in != null
                  ? cloudQuote.effIn != null
                    ? `$${cloudQuote.effIn.toFixed(cloudQuote.effIn < 0.1 ? 3 : 2)}/M in · $${cloudTier.out}/M out`
                    : `$${cloudTier.in}/M in · $${cloudTier.out}/M out`
                  : `$${cloudTier.monthly}/mo · ${t('tot.cloudFlat')}${
                      cloudTier.limitOutPerMonth
                        ? ` · ≈${fmtTokens(cloudTier.limitOutPerMonth)} out/mo`
                        : ''
                    }`}
              </span>
              {cloudQuote.effIn != null && cloudQuote.cacheHitPct != null ? (
                <span className="text-muted-foreground whitespace-nowrap" title={t('tot.cloudCacheHint')}>
                  {t('tot.cacheAvg')}{' '}
                  <span className="font-mono text-foreground">{cloudQuote.cacheHitPct.toFixed(1)}%</span>
                </span>
              ) : null}
            </div>
            <div className="mt-0.5 flex items-center gap-3">
              <span className="text-muted-foreground">{t('tot.cloudTotal')}</span>
              <span className="font-mono text-foreground">${fmtUsd(cloudQuote.total)}</span>
              <span className="text-muted-foreground">{t('tot.cloudPerHour')}</span>
              <span className="font-mono text-foreground">
                {cloudQuote.perHour !== null
                  ? `$${cloudQuote.perHour < 0.01 ? cloudQuote.perHour.toFixed(5) : cloudQuote.perHour.toFixed(3)}/h`
                  : '—'}
              </span>
              {cloudQuote.vsLocal !== null ? (
                <span className="font-mono text-primary">
                  {cloudQuote.vsLocal >= 100
                    ? Math.round(cloudQuote.vsLocal).toLocaleString()
                    : cloudQuote.vsLocal.toFixed(1)}
                  × {t('tot.cloudVsLocal')}
                </span>
              ) : null}
            </div>
            {cloudQuote.capPct !== null ? (
              <div className="mt-0.5 flex items-center gap-1.5">
                <span
                  className={`font-mono ${cloudQuote.capPct >= 100 ? 'text-destructive' : 'text-foreground'}`}
                >
                  {cloudQuote.capPct < 10
                    ? cloudQuote.capPct.toFixed(1)
                    : Math.round(cloudQuote.capPct).toLocaleString()}
                  %
                </span>
                <span className="text-muted-foreground">{t('tot.cloudCap')}</span>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
      {(data.archives?.length ?? 0) > 0 && (
        <div className="mt-2 pt-2 border-t border-border/40">
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setArchivesOpen((o) => !o)}
              className="flex items-center gap-1.5 text-[11px] uppercase tracking-wide text-muted-foreground hover:text-foreground transition-colors"
            >
              <ChevronDown className={`h-3 w-3 transition-transform ${archivesOpen ? 'rotate-180' : ''}`} />
              {t('tot.archives', { n: data.archives!.length })}
            </button>
            <button
              type="button"
              onClick={() => {
                if (!window.confirm(t('tot.clearArchivesConfirm'))) return;
                fetch(getApiUrl('/api/totals/archives'), { method: 'DELETE' }).then(() => refreshArchives());
              }}
              className="ml-auto text-[11px] text-muted-foreground hover:text-red-400 transition-colors"
              title={t('tot.clearArchivesConfirm')}
            >
              {t('tot.clearArchives')}
            </button>
          </div>
          {archivesOpen && (
            // 5+ archives: cap the list and show a persistent right-side scrollbar
            // (custom-scrollbar forces a visible thumb; overflow-y-auto alone stays
            // invisible in Qt/Chromium until the user is mid-scroll). Below 5 the
            // list sits at natural height with no bar.
            <div className={`mt-1.5 space-y-1 pr-1 ${(data.archives?.length ?? 0) >= 5 ? "max-h-48 overflow-y-auto custom-scrollbar" : ""}`}>
              {data.archives!.map((a, i) => {
                // Cost from the CURRENT $/kWh rate (same convention as the
                // live card), avg cost/hour over the period's own span with
                // the same one-hour floor as the live ledger — a 20-minute
                // period must not divide by 0.33 h and read 3x the rate.
                const aCost = hasRate ? ((a.wh ?? 0) / 1000) * rate : null;
                // Avg cost per hour IN USE when the archive recorded one
                // (a.aw = work-gated seconds), else the period's wall span.
                const wallH = a.start && a.end
                  ? (new Date(a.end).getTime() - new Date(a.start).getTime()) / 3.6e6
                  : 0;
                const aWorkH = (a.aw ?? 0) / 3600;
                const spanH = aWorkH > 0 ? Math.max(aWorkH, 1) : Math.max(wallH, 1);
                const aAvg = aCost !== null && spanH > 0 ? aCost / spanH : null;
                // Media generation made in this period (archived at reset).
                const hasComfy = (a.ci ?? 0) + (a.cv ?? 0) + (a.ca ?? 0) > 0;
                return (
                <div
                  key={i}
                  className="flex flex-col gap-0.5"
                  title={`${t('tot.input')}: ${fmtTokens(a.input ?? 0)} · ${t('tot.output')}: ${fmtTokens(a.output ?? 0)}`}
                >
                  <div className="flex items-center gap-2 text-xs">
                    <span className="font-mono text-muted-foreground">
                      {fmtDay(a.start)} → {fmtDay(a.end)}
                    </span>
                    <span className="ml-auto font-mono text-foreground">
                      {fmtTokens(a.total ?? 0)}
                    </span>
                    <span className="font-mono text-muted-foreground">
                      {(a.wh ?? 0).toFixed(2)} kWh
                    </span>
                    {a.aw ? (
                      <span className="font-mono text-muted-foreground">
                        {fmtActive(a.aw)} {t('tot.inUse')}
                      </span>
                    ) : null}
                    <button
                      type="button"
                      onClick={() => {
                        if (!window.confirm(t('tot.deleteArchive', {
                          range: `${fmtDay(a.start)} → ${fmtDay(a.end)}`,
                        }))) return;
                        fetch(getApiUrl(`/api/totals/archives/${i}`), { method: 'DELETE' }).then(() => refreshArchives());
                      }}
                      className="p-0.5 text-muted-foreground hover:text-red-400 transition-colors"
                      title={t('tot.deleteArchiveTitle')}
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  </div>
                  {(aCost !== null || hasComfy) ? (
                    <div className="flex items-center gap-3 pl-3 text-[10px] text-muted-foreground">
                      {hasComfy ? (
                        <span title={t('tot.media')}>
                          <span className="mr-1.5 text-muted-foreground/40">•</span>
                          {a.ci ?? 0} {t('cu.images')} · {a.cv ?? 0} {t('cu.videos')} · {a.ca ?? 0} {t('cu.audio')}
                        </span>
                      ) : null}
                      {aCost !== null ? (
                        <>
                          <span>
                            <span className="mr-1.5 text-muted-foreground/40">•</span>
                            {t('tot.cost')} {currencySymbol(currency)}{aCost.toFixed(aCost < 1 ? 4 : 2)}
                          </span>
                          {aAvg !== null ? (
                            <span>
                              <span className="mr-1.5 text-muted-foreground/40">•</span>
                              {t('tot.avgCostPerHour')} {currencySymbol(currency)}{aAvg.toFixed(aAvg < 0.01 ? 5 : 4)}/h
                            </span>
                          ) : null}
                        </>
                      ) : null}
                    </div>
                  ) : null}
                </div>
                );
              })}
            </div>
          )}
        </div>
      )}
      </>
      )}
    </div>
  );
}
