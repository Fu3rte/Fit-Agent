import { isObject } from "@/lib/business";
import {
  HealthApiError, type HealthConfigStatus, type HealthConfigTestBody, type HealthConfigWriteBody,
  type HealthConnectionTestResult, type HealthDashboardResponse, type HealthPerfSnapshot,
  type HealthSyncRequestBody, type HealthTrendData, type HealthTrendGranularity,
  type HealthTrendMetric, type HealthTrendPoint, type HealthTrendResponse,
} from "@/lib/healthContract";

const nonEmptyStr = (v: unknown) => (typeof v === "string" && v.trim() !== "" ? v : undefined);

async function parseErrorResponse(response: Response): Promise<HealthApiError> {
  let code = `http_${response.status}`;
  let message = `请求失败（HTTP ${response.status}）`;
  try {
    const body: unknown = await response.json();
    if (isObject(body)) {
      const detail = body.detail;
      if (isObject(detail)) {
        code = nonEmptyStr(detail.code) ?? code;
        message = nonEmptyStr(detail.message) ?? message;
      } else {
        message = nonEmptyStr(detail) ?? nonEmptyStr(body.message) ?? message;
      }
    }
  } catch { /* Non-JSON error body keeps default HTTP status message. */ }
  return new HealthApiError(message, code, response.status);
}

async function requestJson<T>(input: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body !== undefined && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const response = await fetch(input, { ...init, headers });
  if (!response.ok) throw await parseErrorResponse(response);
  return (await response.json()) as T;
}

const jsonInit = (method: string, body: unknown): RequestInit => ({ method, body: JSON.stringify(body) });
const queryStr = (entries: Record<string, string | number | undefined>) => {
  const search = new URLSearchParams();
  for (const [k, v] of Object.entries(entries)) if (v !== undefined && v !== "") search.set(k, String(v));
  return search.toString();
};

export interface FetchDashboardParams { date?: string; days?: number; trend_metric?: HealthTrendMetric; }
export interface FetchTrendsParams { metric: HealthTrendMetric; start?: string; end?: string; granularity?: HealthTrendGranularity; }

export const fetchHealthConfig = (signal?: AbortSignal) => requestJson<HealthConfigStatus>("/api/health-sync/config", { signal });
export const saveHealthConfig = (body: HealthConfigWriteBody) => requestJson<HealthConfigStatus>("/api/health-sync/config", jsonInit("PUT", body));
export const clearHealthConfig = () => requestJson<HealthConfigStatus>("/api/health-sync/config", { method: "DELETE" });
export const testHealthConfig = (body: HealthConfigTestBody) => requestJson<HealthConnectionTestResult>("/api/health-sync/config/test", jsonInit("POST", body));
export const fetchHealthPerf = (signal?: AbortSignal) => requestJson<HealthPerfSnapshot>("/api/health-sync/perf", { signal });

export function fetchHealthDashboard(params: FetchDashboardParams = {}, signal?: AbortSignal): Promise<HealthDashboardResponse> {
  const qs = queryStr({ date: params.date, days: params.days, trend_metric: params.trend_metric });
  return requestJson<HealthDashboardResponse>(`/api/health-sync/dashboard${qs ? `?${qs}` : ""}`, { signal });
}

export function fetchHealthTrends(params: FetchTrendsParams, signal?: AbortSignal): Promise<HealthTrendResponse> {
  const qs = queryStr({ metric: params.metric, start: params.start, end: params.end, granularity: params.granularity ?? "day" });
  return requestJson<HealthTrendResponse>(`/api/health-sync/trends?${qs}`, { signal });
}

export function triggerHealthSync(body: Partial<HealthSyncRequestBody> = {}): Promise<Record<string, unknown>> {
  const payload: HealthSyncRequestBody = {
    mode: body.mode ?? "incremental",
    ...(body.data_types !== undefined ? { data_types: body.data_types } : {}),
    ...(body.start_date !== undefined ? { start_date: body.start_date } : {}),
    ...(body.end_date !== undefined ? { end_date: body.end_date } : {}),
  };
  return requestJson<Record<string, unknown>>("/api/health-sync/sync", jsonInit("POST", payload));
}

function normalizeTrendPoint(raw: unknown): HealthTrendPoint | null {
  if (!isObject(raw)) return null;
  const bucket = typeof raw.bucket === "string" ? raw.bucket : typeof raw.date === "string" ? raw.date : "";
  const label = nonEmptyStr(raw.label) ?? bucket;
  if (!bucket && !label) return null;
  const value = typeof raw.value === "number" && Number.isFinite(raw.value) ? raw.value : null;
  return { bucket: bucket || label, label, value };
}

export function normalizeTrendResponse(
  payload: HealthTrendResponse | Record<string, unknown> | null | undefined,
  fallbackMetric: string,
): HealthTrendData {
  if (!payload || !isObject(payload)) {
    return { metric: fallbackMetric, granularity: "day", points: [], summary: null, start: null, end: null };
  }
  const inner = isObject(payload.data) ? payload.data : payload;
  const rawPoints = Array.isArray(inner.points) ? inner.points : [];
  const points = rawPoints.map(normalizeTrendPoint).filter((p): p is HealthTrendPoint => p !== null);
  return {
    metric: nonEmptyStr(inner.metric) ?? fallbackMetric,
    granularity: nonEmptyStr(inner.granularity) ?? "day",
    points,
    summary: isObject(inner.summary) ? inner.summary : null,
    start: typeof inner.start === "string" ? inner.start : null,
    end: typeof inner.end === "string" ? inner.end : null,
  };
}
