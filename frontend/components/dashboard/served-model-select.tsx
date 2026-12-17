'use client';

// ServedModelSelect (0.5.537): a select over the models the LiteLLM gateway
// actually serves. Gateway model ids are 'svc-<service key>' (the same naming
// the gateway config uses), and labels are the human service names from
// /api/services. Any UI that references models (pairing defaults, future key
// scoping) should share this list — one source of truth, not free-text typing.

import { useLang } from '@/lib/i18n';

export interface ModelOption {
  id: string;     // gateway model id the client will type ('svc-...')
  label: string;  // human name from the services registry
}

export function ServedModelSelect({ options, selected, onSelect, anyLabel }: {
  options: ModelOption[];
  selected: string;
  onSelect: (id: string) => void;
  anyLabel?: string;
}) {
  const { t } = useLang();
  return (
    <select value={selected} aria-label={t('ma.models')}
            onChange={e => onSelect(e.target.value)}
            className="h-7 min-w-0 max-w-[16rem] flex-1 truncate rounded-md border border-border bg-background px-1.5 text-[11px]">
      <option value="">{anyLabel ?? t('model.any')}</option>
      {options.map(o => (
        <option key={o.id} value={o.id}>{o.label || o.id}</option>
      ))}
    </select>
  );
}
