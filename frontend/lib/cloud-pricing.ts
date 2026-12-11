// Cloud model price list for the Totals card "Cloud comparison".
// Lets the user see what the period's actual token usage would have cost
// if bought from a cloud provider instead of running locally.
//
// Prices: USD. `in`/`out` are per 1M tokens (API, standard tier, short
// context); `inCache` is the vendor's cached-input (prompt-cache READ)
// price per 1M where one is published (Dec-2026 pricing pages/docs).
// `monthly` is a flat subscription in USD/month (such tiers are capped
// plans, not per-token billing). Batch / off-peak discounts are NOT
// included — list prices otherwise.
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
  // USD per 1M CACHE-HIT input tokens (where the vendor publishes one).
  // quoteCloud blends it with `in` using this host's measured average
  // cache-hit rate; tiers without it stay priced at list input.
  inCache?: number;
  limitOutPerMonth?: number; // flat plans only: est. monthly OUTPUT tokens
  limitNote?: string;  // flat plans only: vendor's cap structure (tooltip)
}

export const CLOUD_TIERS: CloudTier[] = [
  // --- OpenAI --- (cached input: GPT-6.x 5% of list, GPT-5 gen 10%)
  { id: 'gpt62-sol', vendor: 'OpenAI', label: 'GPT-6.2 Sol', in: 2, out: 10, inCache: 0.1 },
  { id: 'gpt61-terra', vendor: 'OpenAI', label: 'GPT-6.1 Terra', in: 1, out: 5, inCache: 0.05 },
  { id: 'gpt5', vendor: 'OpenAI', label: 'GPT-5', in: 1.25, out: 10, inCache: 0.125 },
  { id: 'gpt5-mini', vendor: 'OpenAI', label: 'GPT-5 Mini', in: 0.25, out: 2, inCache: 0.025 },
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
  // --- Anthropic --- (cache read prices straight from the docs table)
  { id: 'claude-fable52', vendor: 'Anthropic', label: 'Claude Fable 5.2', in: 8, out: 40, inCache: 0.2 },
  { id: 'claude-opus55', vendor: 'Anthropic', label: 'Claude Opus 5.5', in: 4, out: 20, inCache: 0.2 },
  { id: 'claude-sonnet55', vendor: 'Anthropic', label: 'Claude Sonnet 5.5', in: 2, out: 10, inCache: 0.1 },
  { id: 'claude-haiku55', vendor: 'Anthropic', label: 'Claude Haiku 5.5', in: 0.1, out: 0.5, inCache: 0.01 },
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
  // --- Google Gemini --- (implicit caching: Gemini 4 95% off list, 3.x 90%)
  { id: 'gemini4-carbon', vendor: 'Google Gemini', label: 'Gemini 4 Carbon', in: 4, out: 20, inCache: 0.2 },
  { id: 'gemini31-pro', vendor: 'Google Gemini', label: 'Gemini 3.1 Pro', in: 2, out: 12, inCache: 0.2 },
  { id: 'gemini38-flash', vendor: 'Google Gemini', label: 'Gemini 3.8 Flash', in: 0.75, out: 3.75, inCache: 0.075 },
  { id: 'gemini35-flashlite', vendor: 'Google Gemini', label: 'Gemini 3.5 Flash-Lite', in: 0.3, out: 2.5, inCache: 0.03 },
  {
    id: 'google-one-ai', vendor: 'Google Gemini', label: 'Google AI Plus (flat)', monthly: 19.99,
    limitOutPerMonth: 5_000_000,
    limitNote: 'compute-based, 2x standard, 5-hr window + weekly limit',
  },
  // --- Qwen (Alibaba) --- (cached_token = 20% of input except the 3.8/4
  // flagships, whose exact rate is not published — those stay at list price)
  { id: 'qwen4-max', vendor: 'Qwen (Alibaba)', label: 'Qwen4 Max', in: 1.5, out: 4.5 },
  { id: 'qwen38-max', vendor: 'Qwen (Alibaba)', label: 'Qwen3.8 Max', in: 2, out: 6 },
  { id: 'qwen38-flash', vendor: 'Qwen (Alibaba)', label: 'Qwen3.8 Flash', in: 0.15, out: 0.47 },
  { id: 'qwen-plus', vendor: 'Qwen (Alibaba)', label: 'Qwen Plus', in: 0.4, out: 1.2, inCache: 0.08 },
  { id: 'qwen-turbo', vendor: 'Qwen (Alibaba)', label: 'Qwen Turbo', in: 0.05, out: 0.2, inCache: 0.01 },
  // --- DeepSeek --- (V4 cache hits 0.033x of list input; V3 ~10%)
  { id: 'ds-v4-pro', vendor: 'DeepSeek', label: 'DeepSeek V4 Pro', in: 1.32, out: 3.96, inCache: 0.044 },
  { id: 'ds-r1', vendor: 'DeepSeek', label: 'DeepSeek R1', in: 0.55, out: 2.19, inCache: 0.011 },
  { id: 'ds-v3', vendor: 'DeepSeek', label: 'DeepSeek V3', in: 0.27, out: 1.1, inCache: 0.028 },
  // --- xAI --- (published cached-input rows: Grok 4.7 $0.50, 4.3 $0.20)
  { id: 'grok47', vendor: 'xAI', label: 'Grok 4.7', in: 2, out: 6, inCache: 0.5 },
  { id: 'grok43', vendor: 'xAI', label: 'Grok 4.3', in: 1.25, out: 2.5, inCache: 0.2 },
  { id: 'grok3-mini', vendor: 'xAI', label: 'Grok 3 Mini', in: 0.3, out: 0.5 },
];

export function tierById(id: string | null | undefined): CloudTier | null {
  if (!id) return null;
  return CLOUD_TIERS.find((t) => t.id === id) ?? null;
}

export interface CloudQuote {
  total: number;         // prorated flat fee + token cost for the window, USD
  monthly: number;       // prorated flat part, USD
  tokenCost: number;     // per-token part, USD
  perHour: number | null; // total / window hours (same rate basis as the
                          // window's token totals)
  vsLocal: number | null; // total / same-window local energy cost (null when
                          // the local cost is unknown)
  capPct: number | null;  // flat plans: window output tokens as % of the
                          // cap prorated to the window (null for API tiers)
  flat: boolean;          // subscription-only tier (no per-token billing)
  // Cache blend actually applied: blended input $/M and the hit % used
  // (both null when the tier has no cached price or no local measurement).
  effIn: number | null;
  cacheHitPct: number | null;
}

// Quote what the RATE for `periodDays` (1 / 7 / 30) would cost at this
// tier: the caller passes window-scaled token totals (the card's per-day/
// week/month averages) and the same-window local energy cost, so flat-plan
// fees and cap percentages line up with the token volumes being compared.
// Flat subscriptions prorate by periodDays/30 (order-of-magnitude plans,
// already flagged as estimates — the chip still shows the full $/mo price).
export function quoteCloud(
  tier: CloudTier,
  inputTokens: number,
  outputTokens: number,
  periodDays: number,
  localCostUsd: number | null,
  cacheHitPct?: number | null,
): CloudQuote {
  const monthly = (tier.monthly ?? 0) * (periodDays / 30);
  // Blend input price with the vendor's cached-input price using this
  // host's measured average hit rate: the period's prompt mix is real
  // data here, and vLLM's prompt counters already include the cached
  // portion — the cloud would bill the same split.
  const h = cacheHitPct != null && tier.inCache != null
    ? Math.min(100, Math.max(0, cacheHitPct)) / 100
    : 0;
  const effIn = h > 0 ? (tier.in ?? 0) * (1 - h) + tier.inCache! * h : null;
  const tokenCost = (((effIn ?? tier.in ?? 0)) * inputTokens + (tier.out ?? 0) * outputTokens) / 1e6;
  const total = monthly + tokenCost;
  const hours = Math.max(periodDays, 0) * 24;
  const perHour = hours > 0 ? total / hours : null;
  const vsLocal = localCostUsd !== null && localCostUsd > 0 ? total / localCostUsd : null;
  const capWindow = tier.limitOutPerMonth
    ? tier.limitOutPerMonth * (periodDays / 30)
    : 0;
  const capPct = capWindow > 0 ? (outputTokens / capWindow) * 100 : null;
  return {
    total, monthly, tokenCost, perHour, vsLocal, capPct,
    flat: monthly > 0 && tokenCost === 0,
    effIn,
    cacheHitPct: h > 0 ? h * 100 : null,
  };
}

// USD money formatting: 4 decimals under $1, 2 above (matches the card's
// local cost formatting).
export function fmtUsd(n: number): string {
  return n < 1 ? n.toFixed(4) : n.toFixed(2);
}
