'use client';

// Header "Remove service" (user, 2026-12-11): the destructive Remove used
// to sit in every card's action row, right beside Start/Stop — one stray
// click away from an accident. It now lives once, next to Add Service:
// pick which installed card to remove, then Remove asks the same
// window.confirm the old button did. Same backend call the card used:
// POST /api/service/<key>/remove (stops the service if running, deletes
// the card + generated scripts; model files on disk are untouched).

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { CustomSelect } from '@/components/ui/custom-select';
import { Loader2, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { toast } from 'sonner';
import { getApiUrl, readJson } from '@/lib/api-config';
import { useLang } from '@/lib/i18n';
import type { ServiceInfo } from '@/lib/types';

interface RemoveServiceDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  services: Record<string, ServiceInfo> | null;
  onRemoved: (serviceKey: string) => void;
}

export function RemoveServiceDialog({ open, onOpenChange, services, onRemoved }: RemoveServiceDialogProps) {
  const { t } = useLang();
  const [target, setTarget] = useState('');
  const [busy, setBusy] = useState(false);

  // Every installed card is removable — running ones included (the
  // backend stops them first, which is what the confirm text says).
  const items = Object.entries(services || {}).map(([key, s]) => ({
    value: key,
    label: s.status === 'running'
      ? `${s.name} · :${s.port} · ${t('rs.running')}`
      : `${s.name} · :${s.port}`,
  }));

  const close = () => {
    setTarget('');
    onOpenChange(false);
  };

  const handleRemove = async () => {
    const name = services?.[target]?.name || target;
    // Same guard the card button used — the select makes the target
    // explicit, the confirm makes it deliberate.
    if (!window.confirm(t('sd.removeConfirm', { name }))) return;
    setBusy(true);
    try {
      const response = await fetch(getApiUrl(`/api/service/${target}/remove`), { method: 'POST' });
      const result = await readJson<{ success: boolean; message?: string }>(response);
      if (result.success) {
        toast.success(t('sd.removeSuccess'));
        onRemoved(target);
        close();
      } else {
        toast.error(t('sd.removeFailed', { msg: result.message || t('page.unknownError') }));
      }
    } catch (error) {
      toast.error(t('sd.removeFailed', { msg: error instanceof Error ? error.message : t('page.unknownError') }));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(o) => (o ? onOpenChange(true) : close())}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-base">
            <Trash2 className="h-4 w-4 text-destructive" />
            {t('rs.title')}
          </DialogTitle>
          <DialogDescription className="text-xs">{t('rs.hint')}</DialogDescription>
        </DialogHeader>
        {items.length === 0 ? (
          <p className="text-xs text-muted-foreground">{t('rs.none')}</p>
        ) : (
          <div className="space-y-1.5">
            <div className="text-xs text-muted-foreground">{t('rs.pick')}</div>
            <CustomSelect
              items={items}
              value={target}
              onChange={setTarget}
              placeholder={t('rs.pickPlaceholder')}
              className="w-full"
              triggerClassName="h-8 w-full border border-border bg-background text-xs"
              menuClassName="max-h-64"
            />
          </div>
        )}
        <DialogFooter>
          <Button variant="outline" size="sm" onClick={close} disabled={busy}>
            {t('asd.cancel')}
          </Button>
          <Button
            variant="destructive"
            size="sm"
            onClick={handleRemove}
            disabled={!target || busy || items.length === 0}
          >
            {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <Trash2 className="h-3 w-3" />}
            {t('sd.removeService')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
