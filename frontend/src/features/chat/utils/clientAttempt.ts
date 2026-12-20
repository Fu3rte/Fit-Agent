import type { ClientAttemptBody, ClientTerminalKindWire, ReActEvent } from "@/lib/contract";
import { ReActHttpError, ReActStreamError, failureOutcome } from "./reactAgent";

export interface ClientAttempt {
  client_attempt_id: string; session_id: string; operation_id: string; run_id: string | null;
  started_at: number; first_text_ms: number | null; duration_ms: number | null;
  terminal_kind: ClientTerminalKindWire | null; reporting: boolean; pending_report: boolean;
}

export const startClientAttempt = (session_id: string, operation_id: string, started_at: number): ClientAttempt => ({
  client_attempt_id: crypto.randomUUID(), session_id, operation_id, run_id: null, started_at,
  first_text_ms: null, duration_ms: null, terminal_kind: null, reporting: false, pending_report: false,
});

export function observeFirstText(attempt: ClientAttempt, event: ReActEvent, now: number): void {
  if (attempt.first_text_ms !== null) return;
  if (event.event !== "message_start" && event.event !== "message_update" && event.event !== "message_end") return;
  if (event.data.content.some((b) => b.type === "text" && b.text.trim() !== "")) attempt.first_text_ms = now - attempt.started_at;
}

export function settleClientAttempt(attempt: ClientAttempt, kind: ClientTerminalKindWire, now: number, measureDuration = true): boolean {
  if (attempt.terminal_kind !== null) return false;
  attempt.terminal_kind = kind;
  attempt.duration_ms = measureDuration ? now - attempt.started_at : null;
  return true;
}

export function clientAttemptBody(attempt: ClientAttempt): ClientAttemptBody | null {
  if (attempt.terminal_kind === null) return null;
  return {
    session_id: attempt.session_id, operation_id: attempt.operation_id, run_id: attempt.run_id,
    client_attempt_id: attempt.client_attempt_id, attempt_kind: "send", client_terminal_kind: attempt.terminal_kind,
    ...(attempt.duration_ms !== null ? { client_duration_ms: attempt.duration_ms } : {}),
    ...(attempt.first_text_ms !== null ? { client_first_text_ms: attempt.first_text_ms } : {}),
  };
}

export function streamFailureAction(failure: unknown): { report: boolean; kind: ClientTerminalKindWire | null } {
  if (failure instanceof ReActStreamError) return { report: true, kind: failure.kind === "ended" ? "disconnected" : "unknown" };
  if (failure instanceof DOMException && failure.name === "AbortError") return { report: false, kind: null };
  if (failure instanceof ReActHttpError) return failureOutcome(failure) === "rejected" ? { report: false, kind: null } : { report: true, kind: "disconnected" };
  return { report: true, kind: failure instanceof TypeError ? "disconnected" : "unknown" };
}

export const isPermanentAttemptRejection = (f: unknown): boolean =>
  f instanceof ReActHttpError && f.http_status !== null && f.http_status >= 400 && f.http_status < 500 && f.code !== "run_not_terminal";
