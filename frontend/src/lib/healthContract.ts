export type HealthConfigSource = "file" | "env" | "none";
export type HealthSyncMode = "incremental" | "backfill" | "full";
export type HealthTrendMetric = "steps" | "sleep_minutes" | "resting_hr" | "active_kcal" | "spo2" | "stress" | "weight_kg";
export type HealthTrendGranularity = "day" | "week" | "month";

export interface HealthConfigStatus {
  configured: boolean; source: HealthConfigSource; base_url: string | null; enabled: boolean;
  timeout_seconds: number; cache_ttl_seconds: number; has_api_key: boolean; api_key_preview: string | null;
}
export interface HealthConfigWriteBody {
  base_url: string; enabled: boolean; timeout_seconds: number; cache_ttl_seconds: number;
  api_key: string | null; keep_existing_api_key: boolean;
}
export interface HealthConfigTestBody {
  base_url: string; api_key: string | null; timeout_seconds: number; use_saved_api_key: boolean;
}
export interface HealthConnectionTestResult {
  ok: boolean; message: string; latency_ms: number; account_connected: boolean | null;
  coverage_types: Array<Record<string, unknown>>; last_synced_at: string | null;
}
export interface HealthSyncRequestBody {
  data_types?: string[] | null; mode: HealthSyncMode; start_date?: string | null; end_date?: string | null;
}
export interface HealthMeta {
  source: string; timezone: string; data_as_of: string | null; last_synced_at: string | null;
  stale: boolean; cache_hit: boolean; cache_fallback: boolean; cache_stale_served: boolean; fetched_at: string | null;
}
export interface HealthPerfSnapshot {
  cache_entries: number; hits: number; misses: number; stale_hits: number; coalesced: number;
  fallbacks: number; errors: number; evictions: number; hit_rate: number; upstream_calls: number;
  p50_ms: number; p95_ms: number; avg_ms: number; generation: number;
}
export interface HealthTrendPoint { bucket: string; label: string; value: number | null; }
export interface HealthTrendData {
  metric: string; granularity: string; points: HealthTrendPoint[];
  summary: Record<string, unknown> | null; start: string | null; end: string | null;
}
export interface HealthTrendResponse extends Partial<HealthTrendData> {
  status?: string; data?: Partial<HealthTrendData> | null; meta?: Partial<HealthMeta> | null;
}
export interface HealthDashboardResponse {
  date: string; days: number; trend_metric: string; meta: HealthMeta;
  overview: Record<string, unknown> | null; daily: Record<string, unknown> | null;
  sleep: Record<string, unknown> | null; workouts: Record<string, unknown> | null;
  body: Record<string, unknown> | null; trends: Record<string, unknown> | null;
  status: Record<string, unknown> | null; perf: HealthPerfSnapshot | null; warnings: string[];
}
export interface HealthTrendMetricOption { value: HealthTrendMetric; label: string; unit: string; stroke: string; }

export const HEALTH_TREND_METRICS: readonly HealthTrendMetricOption[] = [
  { value: "steps", label: "步数", unit: "步", stroke: "#0d9488" },
  { value: "sleep_minutes", label: "睡眠", unit: "分钟", stroke: "#6366f1" },
  { value: "resting_hr", label: "静息心率", unit: "bpm", stroke: "#e11d48" },
  { value: "active_kcal", label: "活动消耗", unit: "kcal", stroke: "#d97706" },
  { value: "spo2", label: "血氧", unit: "%", stroke: "#0284c7" },
  { value: "stress", label: "压力", unit: "分", stroke: "#9333ea" },
  { value: "weight_kg", label: "体重", unit: "kg", stroke: "#475569" },
] as const;

export const HEALTH_CONFIG_DEFAULTS = {
  base_url: "http://127.0.0.1:8001", enabled: true, timeout_seconds: 8, cache_ttl_seconds: 60,
} as const;

export class HealthApiError extends Error {
  readonly code: string;
  readonly status: number;
  constructor(message: string, code: string, status: number) {
    super(message);
    this.name = "HealthApiError";
    this.code = code;
    this.status = status;
  }
}
