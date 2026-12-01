// Currency for cost readouts. One entry per language's local currency
// (deduped: fr/es/de/pt all use EUR). The saved rate (cost_per_kwh) is
// ALWAYS denominated in the selected currency — electricity rates are
// local, so switching currency does NOT convert the stored rate.
export const CURRENCIES = [
  // Language defaults first (the six per-language local currencies)…
  { code: 'USD', symbol: '$' },
  { code: 'CNY', symbol: '¥' },
  { code: 'EUR', symbol: '€' },
  { code: 'JPY', symbol: '¥' },
  { code: 'KRW', symbol: '₩' },
  { code: 'RUB', symbol: '₽' },
  // …then the common extras: languages spoken in many countries (Spanish →
  // MXN, Portuguese → BRL, English → GBP/CAD/AUD).
  { code: 'BRL', symbol: 'R$' },
  { code: 'MXN', symbol: 'Mex$' },
  { code: 'GBP', symbol: '£' },
  { code: 'CAD', symbol: 'C$' },
  { code: 'AUD', symbol: 'A$' },
] as const;

export const CURRENCY_CODES = CURRENCIES.map(c => c.code);

// Local currency for each supported UI language.
const LANG_DEFAULT: Record<string, string> = {
  en: 'USD', zh: 'CNY', fr: 'EUR', es: 'EUR', de: 'EUR', pt: 'EUR',
  ja: 'JPY', ko: 'KRW', ru: 'RUB',
};

export function defaultCurrencyFor(lang: string): string {
  return LANG_DEFAULT[lang] || 'USD';
}

export function currencySymbol(code?: string | null): string {
  const c = CURRENCIES.find(x => x.code === code);
  return c ? c.symbol : '$';
}

// Lenient decimal parse for the rate field: en/zh/ja/ko type `1.50`,
// fr/de/es/pt/ru type `1,50`. The field is a text input (a number input
// would reject the comma before we ever saw it). Rules:
//   "1,50"        -> 1.50   (comma = decimal)
//   "1.50"        -> 1.50
//   "1.234,56"    -> 1234.56 (last separator wins = decimal)
//   "1,234.56"    -> 1234.56
export function parseDecimal(raw: string): number {
  const v = raw.trim();
  if (!v) return NaN;
  let s = v;
  if (s.includes(',') && s.includes('.')) {
    if (s.lastIndexOf(',') > s.lastIndexOf('.')) {
      s = s.replace(/\./g, '').replace(',', '.');
    } else {
      s = s.replace(/,/g, '');
    }
  } else if (s.includes(',')) {
    s = s.replace(',', '.');
  }
  const n = parseFloat(s);
  return isNaN(n) || !isFinite(n) ? NaN : n;
}
