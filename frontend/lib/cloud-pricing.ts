// Cloud model price list for the Totals card "Cloud comparison".
// Lets the user see what the period's actual token usage would have cost
// if bought from a cloud provider instead of running locally.
//
// Prices: USD. `in`/`out` are per 1M tokens (API, standard tier, short
// context); `monthly` is a flat subscription in USD/month (such tiers are
// capped plans, not per-token billing). Sources: provider pricing pages,
// retrieved Dec 2026 (see `AS_OF`). Batch / cache-hit / off-peak discounts
// are NOT included — list prices only.
//
// Flat-plan caps: no vendor publishes a fixed token/message count — caps
// are metered (5-hr window + weekly, or compute-based). `limitOutPerMonth`
// is therefore an ESTIMATE of the plan's monthly OUTPUT-token budget,
// derived from the vendors' published per-5-hour message estimates at a
// neutral ~300–500 tokens/reply, with the weekly cap binding for heavy
// workloads. Order-of-magnitude numbers — used only for the "X% of the
// plan's monthly cap" readout, never for billing math.

export const CLOUD_PRICING_AS_OF = 'Dec 2026';

export interface CloudTier {
  id: string;
  vendor: string;      // optgroup label in the dropdown
  label: string;       // option text
  monthly?: number;    // flat subscription, USD/month
  in?: number;         // USD per 1M input tokens
  out?: number;        // USD per 1M output tokens
  limitOutPerMonth?: number; // flat plans only: est. monthly OUTPUT tokens
  limitNote?: string;  // flat plans only: vendor's cap structure (tooltip)
}

export const CLOUD_TIERS: CloudTier[] = [
  // --- OpenAI ---
  { id: 'gpt62-sol', vendor: 'OpenAI', label: 'GPT-6.2 Sol', in: 2, out: 10 },
  { id: 'gpt61-terra', vendor: 'OpenAI', label: 'GPT-6.1 Terra', in: 1, out: 5 },
  { id: 'gpt5', vendor: 'OpenAI', label: 'GPT-5', in: 1.25, out: 10 },
  { id: 'gpt5-mini', vendor: 'OpenAI', label: 'GPT-5 Mini', in: 0.25, out: 2 },
  {
    id: 'chatgpt-plus', vendor: 'OpenAI', label: 'ChatGPT Plus (flat)', monthly: 20,
    limitOutPerMonth: 5_000_000,
    limitNote: '5-hr window + weekly limit (est. 17–180 GPT-6.2 Sol msgs / 5 h)',
  },
  {
    id: 'chatgpt-pro', vendor: 'OpenAI', label: 'ChatGPT Pro 200 (flat)', monthly: 200,
    limitOutPerMonth: 50_000_000,
    limitNote: 'no 5-hr limit; weekly allowance + $200 API credits / mo',
  },
  // --- Anthropic ---
  { id: 'claude-fable52', vendor: 'Anthropic', label: 'Claude Fable 5.2', in: 8, out: 40 },
  { id: 'claude-opus55', vendor: 'Anthropic', label: 'Claude Opus 5.5', in: 4, out: 20 },
  { id: 'claude-sonnet55', vendor: 'Anthropic', label: 'Claude Sonnet 5.5', in: 2, out: 10 },
  { id: 'claude-haiku55', vendor: 'Anthropic', label: 'Claude Haiku 5.5', in: 0.1, out: 0.5 },
  {
    id: 'claude-pro', vendor: 'Anthropic', label: 'Claude Pro (flat)', monthly: 20,
    limitOutPerMonth: 2_500_000,
    limitNote: '5-hr + weekly limit (est. ~45 short msgs / 5 h)',
  },
  {
    id: 'claude-max', vendor: 'Anthropic', label: 'Claude Max (flat)', monthly: 100,
    limitOutPerMonth: 12_500_000,
    limitNote: '5x Pro usage every 5 h and weekly',
  },
  // --- Google Gemini ---
  { id: 'gemini4-carbon', vendor: 'Google Gemini', label: 'Gemini 4 Carbon', in: 4, out: 20 },
  { id: 'gemini31-pro', vendor: 'Google Gemini', label: 'Gemini 3.1 Pro', in: 2, out: 12 },
  { id: 'gemini38-flash', vendor: 'Google Gemini', label: 'Gemini 3.8 Flash', in: 0.75, out: 3.75 },
  { id: 'gemini35-flashlite', vendor: 'Google Gemini', label: 'Gemini 3.5 Flash-Lite', in: 0.3, out: 2.5 },
  {
    id: 'google-one-ai', vendor: 'Google Gemini', label: 'Google AI Plus (flat)', monthly: 19.99,
    limitOutPerMonth: 5_000_000,
    limitNote: 'compute-based, 2x standard, 5-hr window + weekly limit',
  },
  // --- Qwen (Alibaba) ---
  { id: 'qwen4-max', vendor: 'Qwen (Alibaba)', label: 'Qwen4 Max', in: 1.5, out: 4.5 },
  { id: 'qwen38-max', vendor: 'Qwen (Alibaba)', label: 'Qwen3.8 Max', in: 2, out: 6 },
  { id: 'qwen38-flash', vendor: 'Qwen (Alibaba)', label: 'Qwen3.8 Flash', in: 0.15, out: 0.47 },
  { id: 'qwen-plus', vendor: 'Qwen (Alibaba)', label: 'Qwen Plus', in: 0.4, out: 1.2 },
  { id: 'qwen-turbo', vendor: 'Qwen (Alibaba)', label: 'Qwen Turbo', in: 0.05, out: 0.2 },
  // --- DeepSeek ---
  { id: 'ds-v4-pro', vendor: 'DeepSeek', label: 'DeepSeek V4 Pro', in: 1.32, out: 3.96 },
  { id: 'ds-r1', vendor: 'DeepSeek', label: 'DeepSeek R1', in: 0.55, out: 2.19 },
  { id: 'ds-v3', vendor: 'DeepSeek', label: 'DeepSeek V3', in: 0.27, out: 1.1 },
  // --- xAI ---
  { id: 'grok47', vendor: 'xAI', label: 'Grok 4.7', in: 2, out: 6 },
  { id: 'grok43', vendor: 'xAI', label: 'Grok 4.3', in: 1.25, out: 2.5 },
  { id: 'grok3-mini', vendor: 'xAI', label: 'Grok 3 Mini', in: 0.3, out: 0.5 },
];

export function tierById(id: string | null | undefined): CloudTier | null {
  if (!id) return null;
  return CLOUD_TIERS.find((t) => t.id === id) ?? null;
}

export interface CloudQuote {
  total: number;         // monthly fee + token cost, USD
  monthly: number;       // flat part, USD
  tokenCost: number;     // per-token part, USD
  perHour: number | null; // total / wall-clock hours (same denominator as the
                          // card's local "avg cost/hour")
  vsLocal: number | null; // total / local energy cost (null when unknown)
  capPct: number | null;  // flat plans: period output tokens as % of the plan's
                          // est. monthly cap (null for API tiers / unknown cap)
  flat: boolean;          // subscription-only tier (no per-token billing)
}

export function quoteCloud(
  tier: CloudTier,
  inputTokens: number,
  outputTokens: number,
  days: number,
  localCostUsd: number | null,
): CloudQuote {
  const monthly = tier.monthly ?? 0;
  const tokenCost = ((tier.in ?? 0) * inputTokens + (tier.out ?? 0) * outputTokens) / 1e6;
  const total = monthly + tokenCost;
  const hours = Math.max(days, 0) * 24;
  const perHour = hours > 0 ? total / hours : null;
  const vsLocal = localCostUsd !== null && localCostUsd > 0 ? total / localCostUsd : null;
  const capPct =
    tier.limitOutPerMonth && tier.limitOutPerMonth > 0
      ? (outputTokens / tier.limitOutPerMonth) * 100
      : null;
  return { total, monthly, tokenCost, perHour, vsLocal, capPct, flat: monthly > 0 && tokenCost === 0 };
}

// USD money formatting: 4 decimals under $1, 2 above (matches the card's
// local cost formatting).
export function fmtUsd(n: number): string {
  return n < 1 ? n.toFixed(4) : n.toFixed(2);
}
