'use client';

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { Loader2, Plus } from 'lucide-react';
import { useState, useEffect, useMemo } from 'react';
import { useLoaders, useModels } from '@/hooks/use-dashboard-data';
import { toast } from 'sonner';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import type { ModelInfo } from '@/lib/types';

interface AddServiceDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onGenerated: (key: string) => void;
}

const normTokens = (s: string): Set<string> =>
  new Set(s.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean));

// The same model can arrive several ways: a disk-scan entry (name =
// filename, carries path + size), a store entry (lms ls / ollama list —
// the name the loader actually loads, no path), and a "(Loader)"-suffixed
// entry while it is being served. Collapse each model to ONE option:
// keep the store name (loadable) + disk size/path, mark in-use models.
function dedupeModelOptions(ms: ModelInfo[], t: (k: string) => string): ModelInfo[] {
  const out: ModelInfo[] = [];
  const byBase = new Map<string, ModelInfo>();
  for (const m of ms) {
    if (m.source === 'service') continue;
    const c = { ...m };
    const b = m.name.toLowerCase();
    if (!byBase.has(b)) byBase.set(b, c);
    out.push(c);
  }
  // 1) Service entries: "X (Loader)" → mark the base entry as in use.
  for (const m of ms) {
    if (m.source !== 'service') continue;
    const name = m.name;
    if (name.endsWith(')')) {
      const inner = name.slice(0, -1);
      const i = inner.lastIndexOf(' (');
      if (i > 0) {
        const hit = byBase.get(inner.slice(0, i).toLowerCase());
        if (hit) {
          hit.detail = [hit.detail, t('asd.inUse')].filter(Boolean).join(' · ');
          continue;
        }
      }
    }
    out.push({ ...m });
  }
  // 2) Disk <-> store: merge on token subset, 1:1 greedy best-score first.
  const disk = out.filter((m) => m.path && !/mmproj|projector/i.test(m.name));
  const store = out.filter((m) => !m.path);
  const pairs: { s: ModelInfo; d: ModelInfo; score: number }[] = [];
  for (const s of store) {
    // Drop any org prefix ("qwen/qwen3.5-9b@q4_k_m" → "qwen3.5-9b@q4_k_m")
    // — the org isn't part of the filename the disk entry carries.
    const st = normTokens(s.name.split('/').pop() || s.name);
    if (st.size < 2) continue;
    for (const d of disk) {
      const dt = normTokens(d.name);
      const overlap = [...st].filter((tk) => dt.has(tk)).length;
      if (overlap === st.size) pairs.push({ s, d, score: overlap });
    }
  }
  pairs.sort((a, b) => b.score - a.score || (b.d.size_gb || 0) - (a.d.size_gb || 0));
  const usedS = new Set<ModelInfo>();
  const usedD = new Set<ModelInfo>();
  for (const p of pairs) {
    if (usedS.has(p.s) || usedD.has(p.d)) continue;
    usedS.add(p.s);
    usedD.add(p.d);
  }
  const merged: ModelInfo[] = [];
  for (const m of out) {
    if (usedS.has(m)) {
      const p = pairs.find((q) => q.s === m && usedD.has(q.d))!;
      merged.push({ ...p.d, name: m.name, source: m.source, detail: m.detail || p.d.detail });
    } else if (usedD.has(m)) {
      continue; // collapsed into its store entry
    } else {
      merged.push(m);
    }
  }
  // 3) Remaining exact-name duplicates (two sources, same name).
  const seen = new Set<string>();
  return merged.filter((m) => {
    const k = m.name.toLowerCase();
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  });
}

// The dialog asks only for what the service card can't own: backend, model,
// and port. Cards, TP, %VRAM, context and KV quantization are all tuned on
// the service card after creation — the card picker is the single source of
// truth for GPUs. The backend defaults new services' gpus (vLLM/Radiance: all
// cards; single-card backends: the first card).
export function AddServiceDialog({ open, onOpenChange, onGenerated }: AddServiceDialogProps) {
  const { data: loaders } = useLoaders();
  const { data: models } = useModels();
  const { t } = useLang();

  const [loaderKey, setLoaderKey] = useState('');
  const [model, setModel] = useState('');
  const [manualPath, setManualPath] = useState('');
  const [port, setPort] = useState<number>(8000);
  const [saving, setSaving] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [browseDir, setBrowseDir] = useState('');
  const [browseFiles, setBrowseFiles] = useState<{ name: string; path: string; size_gb: number }[]>([]);
  const [browseDirs, setBrowseDirs] = useState<{ name: string; path: string }[]>([]);
  const [browseParent, setBrowseParent] = useState<string | null>(null);
  const [browseError, setBrowseError] = useState('');

  const loader = loaders?.[loaderKey];
  const installedLoaders = loaders
    ? Object.entries(loaders).filter(([, l]) => l.installed)
    : [];
  // Models for the selected loader (only shown if the loader requires a
  // model), collapsed so each model appears once.
  const loaderModels = useMemo(() => {
    const list = dedupeModelOptions(
      // Only what's actually installed — catalog entries with no local
      // weight (0 GB) don't show. Ollama store entries stay even when the
      // size could not be read (the server being down is not a reason to
      // hide a model that is on disk).
      (models || []).filter((m) => m.loader === loaderKey && ((m.size_gb || 0) > 0 || loaderKey === 'ollama')),
      t,
    );
    // Strata's list is the engine's catalog rather than a folder scan, so the
    // order carries meaning: what's on disk first, then everything this machine
    // could run by size, with the packs bigger than RAM + VRAM pushed last.
    return loaderKey === 'strata'
      ? [...list].sort(
          (a, b) =>
            Number(!a.downloaded) - Number(!b.downloaded) ||
            Number(!!a.too_big) - Number(!!b.too_big) ||
            (a.size_gb || 0) - (b.size_gb || 0),
        )
      : list;
  }, [models, loaderKey, t]);
  // Strata is the one loader whose list is a catalog: the packs not downloaded
  // yet are still selectable (the container fetches them on first start), and
  // the line under the selector points at the other way to get one.
  const strataUndownloaded =
    loaderKey === 'strata'
      ? (models || []).filter((m) => m.loader === 'strata' && m.downloaded === false).length
      : 0;

  // When the loader changes, the port follows the backend: fixed-port loaders
  // pin theirs (ollama 11434, LM Studio 45987); everything else resets to that
  // loader's default_port. Without the reset, picking Ollama once left 11434
  // in the field for every later loader, and services got created on it.
  useEffect(() => {
    setPort(loader?.fixed_port || loader?.default_port || 8000);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loaderKey]);

  // Fetch the contents of a directory for the manual model picker.
  const loadBrowse = async (dir: string) => {
    setBrowsing(true);
    setBrowseError('');
    try {
      const res = await fetch(getApiUrl(`/api/models/browse?dir=${encodeURIComponent(dir)}`));
      const data = await res.json();
      if (!data.success) {
        setBrowseError(data.message || 'unknown error');
        return;
      }
      setBrowseDir(data.dir);
      setBrowseFiles(data.files || []);
      setBrowseDirs(data.dirs || []);
      setBrowseParent(data.parent || null);
    } catch (e: any) {
      setBrowseError(e?.message || String(e));
    } finally {
      setBrowsing(false);
    }
  };

  const handleGenerate = async () => {
    if (!loaderKey) {
      toast.error(t('asd.selectLoader'));
      return;
    }
    const chosenModel = manualPath || model;
    if (loader?.requires_model && !chosenModel) {
      toast.error(t('asd.selectModelToast'));
      return;
    }
    setSaving(true);
    try {
      const body: Record<string, unknown> = {
        loader: loaderKey,
        model: chosenModel || undefined,
        // gpus are omitted on purpose: the backend defaults them (vLLM/Radiance
        // all cards, single-card backends the first card) and the card picker
        // on the service card is where cards get tuned.
        port: loader?.fixed_port ? undefined : port,
      };
      const response = await fetch(getApiUrl('/api/services/generate'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const result = await response.json();
      if (!result.success) {
        toast.error(t('asd.generateFailed', { msg: result.message }));
        return;
      }
      toast.success(t('asd.created', { key: result.key }));
      // The new service only activates after a backend restart (config-reload gotcha).
      // Fire the restart (it returns before the backend is back), then poll until it is.
      await fetch(getApiUrl('/api/manager/restart'), { method: 'POST' }).catch(() => {});
      for (let i = 0; i < 15; i++) {
        await new Promise((r) => setTimeout(r, 2000));
        try {
          const res = await fetch(getApiUrl('/api/system'));
          if (res.ok) break;
        } catch {
          // backend still restarting
        }
      }
      onGenerated(result.key);
      onOpenChange(false);
      toast.success(t('asd.backendRestarted'));
    } catch (error) {
      toast.error(t('asd.generateFailed', { msg: error instanceof Error ? error.message : t('page.unknownError') }));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-[520px]">
        <DialogHeader>
          <DialogTitle>{t('asd.title')}</DialogTitle>
          <DialogDescription>
            {t('asd.desc')}
          </DialogDescription>
        </DialogHeader>

        <div className="grid gap-4 py-4 max-h-[60vh] overflow-y-auto">
          {/* Loader selection */}
          <div className="space-y-2">
            <label className="text-sm font-medium">{t('asd.backend')}</label>
            <select
              value={loaderKey}
              onChange={(e) => setLoaderKey(e.target.value)}
              className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm"
            >
              <option value="" className="bg-background">{t('asd.selectBackend')}</option>
              {installedLoaders.map(([key, l]) => (
                <option key={key} value={key} className="bg-background">
                  {l.name}{l.version ? ` (${l.version})` : ''}
                </option>
              ))}
            </select>
            {loader && (
              <p className="text-xs text-muted-foreground">{loader.detail}</p>
            )}
          </div>

          {/* Model selection (if the loader requires one; Ollama's is
              optional — the service is the server, the model is pulled on
              first Start) */}
          {(loader?.requires_model || loaderKey === 'ollama') && (
            <div className="space-y-2">
              <label className="text-sm font-medium">{t('asd.model')}</label>
              <select
                value={model}
                onChange={(e) => { setModel(e.target.value); setManualPath(''); }}
                className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm"
              >
                <option value="">
                  {t('asd.selectModel')}{loaderModels.length === 0 ? t('asd.noneFound') : ''}
                </option>
                {loaderModels.map((m) => (
                  <option key={m.name} value={m.name} className="bg-background">
                    {loaderKey === 'strata' ? (
                      // A catalog entry is not the same kind of choice as a
                      // scanned weight, so name the kind: ready on disk, fetched
                      // when the container first starts, or bigger than this
                      // machine could ever hold.
                      `${m.name} — ${
                        m.downloaded
                          ? t('asd.strataOnDisk', { gb: m.size_gb })
                          : t('asd.strataAtStart', { gb: m.size_gb })
                      }${m.too_big && m.capacity_gb ? ` · ${t('asd.strataTooBig', { cap: m.capacity_gb })}` : ''}`
                    ) : (
                      <>
                        {m.name}
                        {m.detail ? ` (${m.detail})` : ''}
                        {m.size_gb ? ` (${m.size_gb} GB)` : ''}
                        {m.source ? ` [${m.source.replace('_', ' ')}]` : ''}
                        {m.format && m.format !== 'service' ? ` · ${m.format}` : ''}
                      </>
                    )}
                  </option>
                ))}
              </select>

              {loaderKey === 'ollama' && (
                <p className="text-xs text-muted-foreground">{t('asd.ollamaModelHint')}</p>
              )}

              {/* The size labels above are only as good as the check behind
                  them, so quote what was measured on this machine — including
                  the case where nothing could be measured, which is why no
                  pack is marked too big. */}
              {loaderKey === 'strata' && (
                <p className="text-xs text-muted-foreground">
                  {loader?.capacity?.checked
                    ? t('asd.strataCapacity', {
                        ram: loader.capacity.ram_gb,
                        vram: loader.capacity.vram_gb,
                        cap: loader.capacity.capacity_gb,
                      })
                    : t('asd.strataCapacityUnknown')}
                </p>
              )}

              {strataUndownloaded > 0 && (
                <p className="text-xs text-muted-foreground">
                  {t('asd.strataMoreModels', { count: strataUndownloaded })}
                </p>
              )}

              {/* Manual path / browse — for models the scan didn't find */}
              <div className="space-y-1">
                <label className="text-sm font-medium">{t('asd.manualPath')}</label>
                <div className="flex gap-2">
                  <input
                    type="text"
                    value={manualPath}
                    onChange={(e) => setManualPath(e.target.value)}
                    placeholder={t('asd.manualPathHint')}
                    className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm"
                  />
                  <Button variant="outline" onClick={() => loadBrowse(manualPath || '~')} disabled={browsing}>
                    {browsing ? <Loader2 className="h-4 w-4 mr-1 animate-spin" /> : null}
                    {t('asd.browse')}
                  </Button>
                </div>

                {(browseDir || browsing) && (
                  <div className="mt-2 max-h-[240px] overflow-y-auto border rounded-md p-2 space-y-2">
                    <div className="flex items-center justify-between text-xs text-muted-foreground">
                      <span className="truncate">{browseDir}</span>
                      {browseParent && (
                        <Button variant="ghost" className="h-6 px-2 text-xs" onClick={() => loadBrowse(browseParent!)}>
                          {t('asd.browseUp')}
                        </Button>
                      )}
                    </div>
                    {browseError && <p className="text-xs text-red-500">{browseError}</p>}
                    {browseFiles.length > 0 && (
                      <div className="space-y-1">
                        <p className="text-xs font-medium text-muted-foreground">{t('asd.browseFiles')}</p>
                        {browseFiles.map((f) => (
                          <button
                            key={f.path}
                            onClick={() => { setManualPath(f.path); setModel(''); }}
                            className={`w-full text-left text-sm px-2 py-1 rounded hover:bg-accent ${manualPath === f.path ? 'bg-accent' : ''}`}
                          >
                            {f.name}
                            {f.size_gb ? ` (${f.size_gb} GB)` : ''}
                            {manualPath === f.path ? ` — ${t('asd.browseSelected')}` : ''}
                          </button>
                        ))}
                      </div>
                    )}
                    {browseDirs.length > 0 && (
                      <div className="space-y-1">
                        <p className="text-xs font-medium text-muted-foreground">{t('asd.browseDirs')}</p>
                        {browseDirs.map((d) => (
                          <button
                            key={d.path}
                            onClick={() => loadBrowse(d.path)}
                            className="w-full text-left text-sm px-2 py-1 rounded hover:bg-accent"
                          >
                            📁 {d.name}
                          </button>
                        ))}
                      </div>
                    )}
                    {browseFiles.length === 0 && browseDirs.length === 0 && !browseError && !browsing && (
                      <p className="text-xs text-muted-foreground">{t('asd.browseEmpty')}</p>
                    )}
                  </div>
                )}
              </div>
            </div>
          )}

          {/* Port (hidden for fixed-port loaders like ollama / lmstudio) */}
          {!loader?.fixed_port && (
            <div className="space-y-2">
              <label className="text-sm font-medium">{t('asd.port')}</label>
              <input
                type="number"
                value={port}
                onChange={(e) => setPort(parseInt(e.target.value) || 0)}
                className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm"
              />
              <p className="text-xs text-muted-foreground">
                The service's address — change it by recreating the card. Cards and settings
                (TP, %VRAM, context) are tuned on the service card after adding.
              </p>
            </div>
          )}
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={saving}>
            {t('asd.cancel')}
          </Button>
          <Button onClick={handleGenerate} disabled={saving}>
            {saving ? (
              <Loader2 className="h-4 w-4 mr-1 animate-spin" />
            ) : (
              <Plus className="h-4 w-4 mr-1" />
            )}
            {saving ? t('asd.generating') : t('asd.generate')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
