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
import { useState, useEffect } from 'react';
import { useLoaders, useModels } from '@/hooks/use-dashboard-data';
import { toast } from 'sonner';
import { getApiUrl } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';

interface AddServiceDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onGenerated: (key: string) => void;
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
  // models for the selected loader (only shown if the loader requires a model)
  const loaderModels = (models || []).filter((m) => m.loader === loaderKey);

  // When the loader changes, pin the port for fixed-port loaders (ollama, LM Studio)
  useEffect(() => {
    if (loader?.fixed_port) setPort(loader.fixed_port);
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

          {/* Model selection (only if the loader requires one) */}
          {loader?.requires_model && (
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
                    {m.name}
                    {m.detail ? ` (${m.detail})` : ''}
                    {m.size_gb ? ` (${m.size_gb} GB)` : ''}
                    {m.source ? ` [${m.source.replace('_', ' ')}]` : ''}
                    {m.format && m.format !== 'service' ? ` · ${m.format}` : ''}
                  </option>
                ))}
              </select>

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
