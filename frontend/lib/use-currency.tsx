'use client';
// Shared currency state for cost readouts. Used by both the throughput card
// (which owns the currency <select>) and the totals card (which must reflect
// the choice live).
//
// Resolution order for the displayed currency:
//   1. explicit selection — localStorage (a click in the dropdown) or the
//      server setting (the durable home, same as cost_per_kwh)
//   2. the local currency of the current UI language — so a user who never
//      picks one automatically sees their language's currency, and it follows
//      them if they switch languages
//
// When another component changes the currency, a window CustomEvent keeps all
// useCurrency() instances in sync without a server round-trip.
import { useCallback, useEffect, useState } from 'react';
import { useLang } from '@/lib/i18n';
import { getSettings, saveSettings } from '@/lib/dashboard-settings';
import { defaultCurrencyFor } from '@/lib/currency';

const LS_KEY = 'dashboard.currency';
const EVENT = 'lm-currency-change';

export function useCurrency() {
  const { lang } = useLang();
  // Initialize from localStorage only (sync, fast). The server value fills in
  // for a fresh browser below. `null` means "never explicitly chosen".
  const [explicit, setExplicit] = useState<string | null>(() =>
    typeof window !== 'undefined' ? (localStorage.getItem(LS_KEY) ?? null) : null
  );

  // Pick up the durable server value if this browser has no local choice yet
  // (e.g. set on another device). Local read already covers the common case.
  useEffect(() => {
    let mounted = true;
    (async () => {
      const s = await getSettings();
      if (!mounted) return;
      setExplicit(prev =>
        prev || (s && typeof s.currency === 'string' && s.currency) || null
      );
    })();
    return () => { mounted = false; };
  }, []);

  // Live-sync when another component changes the currency.
  useEffect(() => {
    const on = (e: Event) => {
      const code = (e as CustomEvent<string>).detail;
      if (code) setExplicit(code);
    };
    window.addEventListener(EVENT, on);
    return () => window.removeEventListener(EVENT, on);
  }, []);

  const currency = explicit ?? defaultCurrencyFor(lang);

  const setCurrency = useCallback((code: string) => {
    setExplicit(code);
    try { localStorage.setItem(LS_KEY, code); } catch {}
    saveSettings({ currency: code });
    window.dispatchEvent(new CustomEvent(EVENT, { detail: code }));
  }, []);

  return { currency, setCurrency };
}
