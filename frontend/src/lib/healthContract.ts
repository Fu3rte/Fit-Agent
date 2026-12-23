export type SleepStageName = "deep" | "light" | "rem" | "unstaged" | "nap" | "awake";

export interface SleepDailySummary {
  date: string;
  total_asleep_minutes: number;
  deep_minutes: number;
  light_minutes: number;
  rem_minutes: number;
  unstaged_minutes: number;
  awake_minutes: number;
  nap_minutes: number;
  sleep_efficiency: number | null;
  sleep_score: number | null;
  bedtime: string | null;
  wake_time: string | null;
  sessions_count: number;
}

interface SleepPeriodStats {
  days_requested: number;
  nights_with_data: number;
  nights_with_stages: number;
  avg_asleep_minutes: number | null;
  avg_deep_minutes: number | null;
  avg_light_minutes: number | null;
  avg_rem_minutes: number | null;
  avg_awake_minutes: number | null;
  avg_sleep_efficiency: number | null;
  avg_sleep_score: number | null;
  short_sleep_nights: number;
  latest_night: SleepDailySummary | null;
}

interface SleepMeta {
  data_as_of: string | null;
  last_synced_at: string | null;
  stale: boolean;
  source: string;
}

type SleepStatus = "ok" | "disabled" | "unpaired" | "auth_expired" | "unavailable";

export interface SleepSummaryResponse {
  status: SleepStatus;
  meta: SleepMeta;
  summary: SleepPeriodStats;
  nights: SleepDailySummary[];
  warnings: string[];
}

export interface WearableStatus {
  enabled: boolean;
  paired: boolean;
  connected: boolean;
  region: string;
  user_id_masked: string | null;
  last_synced_at: string | null;
  last_error: string | null;
}

export interface WearableConfigWriteBody {
  enabled: boolean;
  region?: string;
}

export interface QrStartResult {
  token: string;
  qr_data_url: string;
  expires_in: number;
}

type QrPollStatus = "waiting" | "confirmed" | "expired" | "error";

export interface QrPollResult {
  status: QrPollStatus;
  user_id_masked: string | null;
  error: string | null;
}

export function formatSleepMinutes(minutes: number | null): string {
  if (minutes === null || !Number.isFinite(minutes) || minutes < 0) return "--";
  const total = Math.round(minutes);
  const hours = Math.floor(total / 60);
  const mins = total % 60;
  if (hours === 0) return `${mins}m`;
  if (mins === 0) return `${hours}h`;
  return `${hours}h ${mins}m`;
}

export function formatSleepScore(score: number | null): string {
  if (score === null || !Number.isFinite(score)) return "--";
  return String(Math.round(score));
}

export function formatSleepEfficiency(efficiency: number | null): string {
  if (efficiency === null || !Number.isFinite(efficiency) || efficiency < 0) return "--";
  const rounded = Math.round(efficiency * 10) / 10;
  return Number.isInteger(rounded) ? `${rounded}%` : `${rounded.toFixed(1)}%`;
}
