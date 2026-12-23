import { queryClient } from "@/lib/query";
import type { LiveTurnMetric } from "../utils/reactAgent";

export interface OverviewRoundSummary {
  id: string;
  run_id?: string;
  request_entry_id?: string;
  status: "running" | "completed" | "failed" | "cancelled" | "interrupted" | "unknown";
  started_at?: number;
  finished_at?: number | null;
  error?: string;
  compacting: boolean;
  compaction_count: number;
  tool_count: number;
  live_turns: LiveTurnMetric[];
}

const observabilitySessionPrefix = (sessionId: string) =>
  ["observability", sessionId] as const;

export const observabilityContextKey = (sessionId: string) =>
  ["observability", sessionId, "context"] as const;

export const observabilityRunTraceKey = (sessionId: string, runId: string) =>
  ["observability", sessionId, "run-trace", runId] as const;

export const observabilitySpanDetailKey = (sessionId: string, runId: string, spanId: number) =>
  ["observability", sessionId, "span-detail", runId, spanId] as const;

export function invalidateSessionObservability(sessionId: string): void {
  if (!sessionId) return;
  void queryClient.invalidateQueries({ queryKey: observabilitySessionPrefix(sessionId) });
}

export function formatDurationMs(ms: number | null | undefined): string | null {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return null;
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const seconds = ms / 1000;
  return `${seconds.toFixed(seconds >= 10 ? 1 : 2).replace(/\.?0+$/, "")}s`;
}

export function formatInt(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  return Math.round(value).toLocaleString("en-US");
}
