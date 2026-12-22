export type SleepStageName = "deep" | "light" | "rem" | "awake";

export interface SleepStage {
  stage: SleepStageName;
  minutes: number;
}

export interface SleepDailySummary {
  date: string;
  total_asleep_minutes: number;
  total_duration_minutes: number;
  deep_minutes: number;
  light_minutes: number;
  rem_minutes: number;
  awake_minutes: number;
  nap_minutes: number;
  sleep_score: number | null;
  bedtime: string | null;
  wake_time: string | null;
  sessions_count: number;
}

export interface SleepPeriodStats {
  days_requested: number;
  nights_with_data: number;
  avg_asleep_minutes: number | null;
  avg_deep_minutes: number | null;
  avg_rem_minutes: number | null;
  avg_sleep_score: number | null;
  short_sleep_nights: number;
  latest_night: SleepDailySummary | null;
}

export interface SleepMeta {
  data_as_of: string | null;
  last_synced_at: string | null;
  stale: boolean;
  source: string;
}

export type SleepStatus = "ok" | "disabled" | "unpaired" | "auth_expired" | "unavailable";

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

export type QrPollStatus = "waiting" | "confirmed" | "expired" | "error";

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

export function formatShortClock(value: string | null): string {
  if (!value) return "--";
  const hhmm = value.match(/(\d{2}:\d{2})/);
  return hhmm ? hhmm[1] : value;
}
