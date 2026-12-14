'use client';

import { useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { BarChart3, ExternalLink } from 'lucide-react';
import { useLang } from '@/lib/i18n';
import { getApiUrl } from '@/lib/api-config';
import { CollapsibleCard } from './collapsible-card';
import { HoverNote } from './hover-note';
import { companyColor } from './benchmark-scores-card';

// LiveBench 2.0 public leaderboard (livebench.ai) — the cloud reference the
// local models compare against. Backend (GET /api/benchmarks/livebench) pulls
// the site's static release files, computes Overall with the site's own suite
// weights and cost-per-successful-task from the per-suite cost rows, and marks
// rows whose model this box actually serves (local:true) so they get
// highlighted. Committed snapshot in config/livebench2.json keeps the card
// alive offline; the backend refreshes it once a day.
interface LBRow {
  model: string;
  overall: number | null;
  cost: number | null;
  cats: Record<string, number>;
  local?: boolean;
}
interface LBData {
  success?: boolean;
  release?: string;
  license?: string;
  source?: string;
  fetched?: number;
  models?: LBRow[];
  error?: string;
}

// Column order mirrors the site's table.
const SUITES: Array<[string, string]> = [
  ['long_agentic', 'lb.agentic'],
  ['design', 'lb.design'],
  ['coding', 'lb.coding'],
  ['browser', 'lb.browser'],
  ['data_analysis', 'lb.data'],
  ['research', 'lb.research'],
  ['reasoning', 'lb.reasoning'],
];

function pretty(slug: string): string {
  return slug
    .split('-')
    .map((w) => (/^[0-9.]/.test(w) ? w : w.charAt(0).toUpperCase() + w.slice(1)))
    .join(' ');
}

function releaseLabel(release?: string): string {
  // '20261106' -> 'Nov 2026'
  if (!release || release.length !== 8) return release ?? '';
  const mo = new Date(
    Number(release.slice(0, 4)),
    Number(release.slice(4, 6)) - 1,
    1
  ).toLocaleString('en', { month: 'short' });
  return `${mo} ${release.slice(0, 4)}`;
}

function valOf(r: LBRow, key: string): number {
  // Missing cells sort to the bottom regardless of direction.
  const v = key === 'overall' ? r.overall : key === 'cost' ? r.cost : r.cats[key] ?? null;
  return v === null || v === undefined ? -1e9 : v;
}

export function LiveBenchCard() {
  const { t } = useLang();
  const [data, setData] = useState<LBData | null>(null);
  const [sortKey, setSortKey] = useState<string>(() => { try { return localStorage.getItem('dashboard.lbSortKey') || 'overall'; } catch { return 'overall'; } });
  const [sortDir, setSortDir] = useState<-1 | 1>(() => { try { return localStorage.getItem('dashboard.lbSortDir') === '1' ? 1 : -1; } catch { return -1; } });
  useEffect(() => { try { localStorage.setItem('dashboard.lbSortKey', sortKey); localStorage.setItem('dashboard.lbSortDir', String(sortDir)); } catch {} }, [sortKey, sortDir]);
  const [expanded, setExpanded] = useState(() => {
    try { return (localStorage.getItem('dashboard.livebenchOpen') ?? '1') === '1'; } catch { return true; }
  });
  const toggle = () => setExpanded((e) => {
    try { localStorage.setItem('dashboard.livebenchOpen', e ? '0' : '1'); } catch {}
    return !e;
  });

  useEffect(() => {
    let c = false;
    fetch(getApiUrl('/api/benchmarks/livebench'))
      .then((r) => r.json())
      .then((d: LBData) => { if (!c) setData(d); })
      .catch(() => {});
    return () => { c = true; };
  }, []);

  const rows = useMemo(() => {
    const ms = data?.models ?? [];
    return [...ms].sort((a, b) => sortDir * (valOf(a, sortKey) - valOf(b, sortKey)));
  }, [data, sortKey, sortDir]);

  const clickSort = (key: string) => {
    if (key === sortKey) setSortDir((d) => (d === -1 ? 1 : -1));
    else { setSortKey(key); setSortDir(-1); }
  };

  const th = (key: string, label: ReactNode, cls = 'text-right') => (
    <th
      className={`${cls} cursor-pointer select-none whitespace-nowrap px-1 py-1 font-medium text-muted-foreground hover:text-foreground`}
      onClick={() => clickSort(key)}
    >
      {label}{sortKey === key ? (sortDir === -1 ? ' ▾' : ' ▴') : ''}
    </th>
  );

  return (
    <CollapsibleCard
      icon={<BarChart3 className="h-4 w-4 text-muted-foreground" />}
      title={t('lb.title')}
      statusBadges={
        <span className="text-xs text-muted-foreground">
          {data?.models ? t('lb.models', { n: data.models.length }) : '—'} · {releaseLabel(data?.release)}
        </span>
      }
      headerRight={
        <a
          href={data?.source ?? 'https://livebench.ai/#/'}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex items-center gap-1 text-xs text-primary underline"
          onClick={(e) => e.stopPropagation()}
        >
          <ExternalLink className="h-3 w-3" /> livebench.ai
        </a>
      }
      expanded={expanded}
      onToggle={toggle}
    >
      <p className="text-xs leading-snug text-muted-foreground">{t('lb.note')}</p>
      {data && !data.success ? (
        <p className="text-xs text-amber-500">{data.error || t('lb.loadFailed')}</p>
      ) : (
        <div className="max-h-[420px] overflow-y-auto">
          <table className="w-full border-collapse text-xs tabular-nums">
            <thead className="sticky top-0 z-10 bg-card">
              <tr className="border-b border-border">
                <th className="px-1 py-1 font-medium text-muted-foreground">#</th>
                <th className="px-1 py-1 text-left font-medium text-muted-foreground">{t('lb.model')}</th>
                {th('overall', t('lb.overall'))}
                {SUITES.map(([key, k]) => th(key, t(k)))}
                <th className="px-1 py-1 text-right cursor-pointer select-none hover:text-foreground" onClick={() => clickSort('cost')}>
                  <HoverNote label={<span className="text-muted-foreground cursor-help decoration-dotted underline-offset-4 group-hover:underline font-medium">{t('lb.cost')}{sortKey === 'cost' ? (sortDir === -1 ? ' ▾' : ' ▴') : ''}</span>} text={t('lb.costNote')} className="" />
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr key={r.model} className={`border-b border-border/40 ${r.local ? 'bg-emerald-500/10' : ''}`}>
                  <td className="px-1 py-[3px] text-muted-foreground">{i + 1}</td>
                  <td className="px-1 py-[3px] whitespace-nowrap">
                    <span
                      className="mr-1.5 inline-block h-2 w-2 rounded-full align-middle"
                      style={{ background: companyColor(r.model) }}
                    />
                    <span style={{ color: companyColor(r.model) }}>{pretty(r.model)}</span>
                    {r.local ? (
                      <span className="ml-1.5 rounded bg-emerald-500/15 px-1 py-px text-[10px] text-emerald-500">
                        {t('lb.onThisBox')}
                      </span>
                    ) : null}
                  </td>
                  <td className="px-1 py-[3px] text-right font-semibold">{r.overall ?? '—'}</td>
                  {SUITES.map(([key]) => (
                    <td key={key} className="px-1 py-[3px] text-right text-muted-foreground">
                      {r.cats[key] ?? '—'}
                    </td>
                  ))}
                  <td className="px-1 py-[3px] text-right">
                    {r.cost === null ? '—' : `$${r.cost < 1 ? r.cost.toFixed(2) : r.cost.toFixed(2)}`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </CollapsibleCard>
  );
}
