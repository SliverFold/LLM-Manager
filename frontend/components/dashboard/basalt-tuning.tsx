'use client';

import { CustomSelect } from '@/components/ui/custom-select';

// Basalt card extras: per-model engine options (saved in basalt_models.json,
// used at the next Start and benchmark), basalt-bench runs and their results
// side by side, and "Use" to copy a run's options back into the form.
import { useCallback, useEffect, useState } from 'react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { getApiUrl } from '@/lib/api-config';
import { Gauge, Save, Check } from 'lucide-react';

interface OptionSpec { key: string; type: 'int' | 'select'; options?: string[]; min?: number; max?: number; help?: string }
interface BenchRow {
  id: string; model: string; suite: string; status: string; started: number; seconds?: number;
  options: Record<string, string | number>; error?: string;
  summary?: { decode_tps: number | null; tests: Record<string, number>; accept_pct: Record<string, number> };
}

const TESTS = ['tg conv', 'tg struct', 'tg prose', 'pp16384', 'pp65536'];

export function BasaltTuning({ model, onJob }: { model: string; onJob: (job: string) => void }) {
  const [schema, setSchema] = useState<OptionSpec[]>([]);
  const [file, setFile] = useState('');
  const [form, setForm] = useState<Record<string, string>>({});
  const [saved, setSaved] = useState<Record<string, string>>({});
  const [results, setResults] = useState<BenchRow[]>([]);
  const [suite, setSuite] = useState('quick');
  const [busy, setBusy] = useState(false);
  const [openCodeSupported, setOpenCodeSupported] = useState(false);
  const [registering, setRegistering] = useState(false);

  const asForm = (o: Record<string, string | number>) =>
    Object.fromEntries(Object.entries(o || {}).map(([k, v]) => [k, String(v)]));

  const loadOptions = useCallback(async () => {
    try {
      const r = await fetch(getApiUrl(`/api/basalt/options?model=${encodeURIComponent(model)}`));
      const d = await r.json();
      if (d.success) {
        setSchema(d.schema); setFile(d.model_file);
        setOpenCodeSupported(d.opencode_supported === true);
        setForm(asForm(d.options)); setSaved(asForm(d.options));
      }
    } catch { /* backend restarting: next render retries */ }
  }, [model]);
  const loadResults = useCallback(async () => {
    try {
      const r = await fetch(getApiUrl('/api/basalt/bench/results'));
      const d = await r.json();
      if (d.success) setResults(d.results);
    } catch { /* keep the last list */ }
  }, []);
  useEffect(() => { loadOptions(); }, [loadOptions]);
  useEffect(() => {
    loadResults();
    const id = setInterval(loadResults, 15000);
    return () => clearInterval(id);
  }, [loadResults]);

  const dirty = JSON.stringify(form) !== JSON.stringify(saved);
  const save = async (opts: Record<string, string>) => {
    const r = await fetch(getApiUrl('/api/basalt/options'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, options: opts }),
    });
    const d = await r.json();
    if (d.success) { toast.success(d.message); setForm(asForm(d.options)); setSaved(asForm(d.options)); return true; }
    toast.error(d.message || 'Save failed');
    return false;
  };
  const runBench = async () => {
    if (dirty && !(await save(form))) return;
    setBusy(true);
    try {
      const r = await fetch(getApiUrl('/api/basalt/bench'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model, suite, gpu: 0 }),
      });
      const d = await r.json();
      if (d.success) { onJob(d.job); setTimeout(loadResults, 5000); }
      else toast.error(d.message || 'Benchmark did not start');
    } finally { setBusy(false); }
  };
  const registerOpenCode = async () => {
    setRegistering(true);
    try {
      const r = await fetch(getApiUrl('/api/basalt/opencode'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model }),
      });
      const d = await r.json();
      if (r.ok && d.success) toast.success(d.message);
      else toast.error(d.message || 'OpenCode registration failed');
    } catch {
      toast.error('OpenCode registration failed');
    } finally {
      setRegistering(false);
    }
  };
  const useRun = async (row: BenchRow) => {
    const r = await fetch(getApiUrl('/api/basalt/bench/apply'), {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: row.id }),
    });
    const d = await r.json();
    if (d.success) { toast.success(d.message); setForm(asForm(d.options)); setSaved(asForm(d.options)); }
    else toast.error(d.message || 'Could not apply');
  };

  const mine = results.filter((r) => r.model === file);
  const best = Math.max(0, ...mine.map((r) => r.summary?.decode_tps || 0));
  const optText = (o: Record<string, string | number>) =>
    Object.entries(o || {}).map(([k, v]) => `${k} ${v}`).join(', ') || 'defaults';

  if (!schema.length) return null;
  return (
    <div className="space-y-3 rounded-md border border-border/60 p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium text-muted-foreground">Engine settings · {file}</span>
        <Button size="sm" className="h-6 gap-1 px-2 text-[11px]" disabled={!dirty} onClick={() => save(form)}>
          <Save className="h-3 w-3" /> Save
        </Button>
      </div>
      <div className="grid grid-cols-2 gap-x-3 gap-y-1.5 sm:grid-cols-3">
        {schema.map((o) => (
          <label key={o.key} className="flex flex-col gap-0.5 text-[11px]" title={o.help}>
            <span className="text-muted-foreground">{o.key}</span>
            {o.type === 'select' ? (
              <CustomSelect
                triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
                value={form[o.key] ?? ''}
                onChange={(v) => setForm((f) => ({ ...f, [o.key]: v }))}
                items={[{ value: '', label: 'default' }, ...(o.options || []).map((v: string) => ({ value: v, label: v }))]}
              />
            ) : (
              <input
                type="number" min={o.min} max={o.max} placeholder="default"
                className="h-7 rounded-md border border-border bg-background px-1.5 text-xs"
                value={form[o.key] ?? ''}
                onChange={(e) => setForm((f) => ({ ...f, [o.key]: e.target.value }))}
              />
            )}
          </label>
        ))}
      </div>
      <p className="text-[11px] text-muted-foreground">Used at the next Start and benchmark. Empty = Basalt&apos;s default.</p>

      <div className="flex flex-wrap items-center gap-2 border-t border-border/60 pt-3">
        <span className="text-xs font-medium text-muted-foreground">Benchmark (basalt-bench)</span>
        <CustomSelect triggerClassName="h-7 border border-input bg-background px-1.5 text-xs"
                value={suite} onChange={setSuite}
                items={[{ value: 'quick', label: 'Quick: 3 texts + 16k prompt' },
                        { value: 'full', label: 'Full: + 64k prompt, 2 runs' }]} />
        <Button size="sm" variant="outline" className="h-7 gap-1 px-2 text-[11px]" disabled={busy} onClick={runBench}>
          <Gauge className="h-3 w-3" /> Run with these settings
        </Button>
      </div>
      <p className="text-[11px] text-muted-foreground">
        The benchmark starts its own engine on GPU 0: stop every Basalt first. max-context is sized by the benchmark.
      </p>
      {openCodeSupported && (
        <div className="flex flex-wrap items-center gap-2 border-t border-border/60 pt-3">
          <Button size="sm" variant="outline" className="h-7 px-2 text-[11px]" disabled={registering} onClick={registerOpenCode}>
            Add model to OpenCode
          </Button>
          <span className="text-[11px] text-muted-foreground">Backs up and updates your OpenCode configuration.</span>
        </div>
      )}
      {mine.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-[11px]">
            <thead className="text-muted-foreground">
              <tr className="text-left">
                <th className="py-1 pr-2 font-normal">When</th>
                <th className="pr-2 font-normal">Decode tok/s</th>
                {TESTS.map((t) => <th key={t} className="pr-2 font-normal">{t}</th>)}
                <th className="pr-2 font-normal">Settings</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {mine.map((r) => {
                const top = r.summary?.decode_tps && r.summary.decode_tps === best;
                return (
                  <tr key={r.id} className={`border-t border-border/40 ${top ? 'text-emerald-500' : ''}`}>
                    <td className="py-1 pr-2 whitespace-nowrap">{new Date(r.started * 1000).toLocaleString()} · {r.suite}</td>
                    <td className="pr-2 font-mono">{r.status === 'done' ? (r.summary?.decode_tps ?? '–') : (r.error || r.status)}</td>
                    {TESTS.map((t) => <td key={t} className="pr-2 font-mono">{r.summary?.tests?.[t] ?? '–'}</td>)}
                    <td className="pr-2 max-w-[280px] truncate" title={optText(r.options)}>{optText(r.options)}</td>
                    <td>
                      {r.status === 'done' && (
                        <Button size="sm" variant="ghost" className="h-6 gap-1 px-1.5 text-[11px]" onClick={() => useRun(r)}>
                          <Check className="h-3 w-3" /> Use
                        </Button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
