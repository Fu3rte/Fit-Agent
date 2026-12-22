import { isObject } from "@/lib/business";
import type {
  QrPollResult,
  QrStartResult,
  SleepSummaryResponse,
  WearableConfigWriteBody,
  WearableStatus,
} from "@/lib/healthContract";

const nonEmptyStr = (v: unknown): string | undefined =>
  typeof v === "string" && v.trim() !== "" ? v : undefined;

async function parseError(response: Response): Promise<Error> {
  let message = `请求失败（HTTP ${response.status}）`;
  try {
    const body: unknown = await response.json();
    if (isObject(body)) {
      const detail = body.detail;
      const error = body.error;
      if (isObject(detail)) {
        message = nonEmptyStr(detail.message) ?? message;
      } else if (nonEmptyStr(detail)) {
        message = detail as string;
      } else if (isObject(error)) {
        message = nonEmptyStr(error.message) ?? message;
      } else {
        message = nonEmptyStr(body.message) ?? message;
      }
    }
  } catch {
    // Non-JSON error body keeps default HTTP status message.
  }
  return new Error(message);
}

async function requestJson<T>(url: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch(url, { ...init, cache: "no-store", headers });
  if (!response.ok) throw await parseError(response);
  return (await response.json()) as T;
}

export const getWearableStatus = (signal?: AbortSignal): Promise<WearableStatus> =>
  requestJson<WearableStatus>("/api/health-sync/status", { method: "GET", signal });

export const updateWearableConfig = (body: WearableConfigWriteBody): Promise<WearableStatus> =>
  requestJson<WearableStatus>("/api/health-sync/config", {
    method: "PUT",
    body: JSON.stringify(body),
  });

export const startWearableQr = (): Promise<QrStartResult> =>
  requestJson<QrStartResult>("/api/health-sync/qr/start", { method: "POST" });

export const pollWearableQr = (token: string, signal?: AbortSignal): Promise<QrPollResult> =>
  requestJson<QrPollResult>(
    `/api/health-sync/qr/poll?token=${encodeURIComponent(token)}`,
    { method: "GET", signal },
  );

export const disconnectWearable = (): Promise<WearableStatus> =>
  requestJson<WearableStatus>("/api/health-sync/disconnect", { method: "POST" });

export const getSleepSummary = (
  days = 14,
  refresh = false,
  signal?: AbortSignal,
): Promise<SleepSummaryResponse> =>
  requestJson<SleepSummaryResponse>(
    `/api/health-sync/sleep?days=${days}&refresh=${refresh ? "true" : "false"}`,
    { method: "GET", signal },
  );

export const syncSleepNow = (days = 14): Promise<SleepSummaryResponse> =>
  requestJson<SleepSummaryResponse>(`/api/health-sync/sync?days=${days}`, { method: "POST" });
