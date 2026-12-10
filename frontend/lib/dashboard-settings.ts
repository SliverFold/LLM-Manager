// Server-side dashboard settings (config/dashboard-settings.json via
// /api/settings). The backend is the source of truth for values that must
// outlive a browser session: some browser setups wipe localStorage between
// launches (private windows, per-origin storage on a changing IP), which
// re-triggered the welcome dialog and reset the $/kWh rate. localStorage
// remains a fast initial value and an offline fallback.

export interface DashboardSettings {
  welcome_shown?: boolean;
  cost_per_kwh?: number;
  currency?: string;
  model_map_expanded?: string[];
  child_care_on_stop?: boolean;
}

export async function getSettings(): Promise<DashboardSettings | null> {
  try {
    const r = await fetch('/api/settings');
    if (!r.ok) return null;
    return (await r.json()) as DashboardSettings;
  } catch {
    return null;
  }
}

export async function saveSettings(patch: DashboardSettings): Promise<boolean> {
  try {
    const r = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    return r.ok;
  } catch {
    return false;
  }
}
