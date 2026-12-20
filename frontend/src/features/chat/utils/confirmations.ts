import type { ConfirmationBusinessKindWire, PendingProposalReferenceWire, SaveConfirmationOperationWire, SaveConfirmationRequestWire } from "@/lib/contract";
import { exactKeys, isObject, parseSaveConfirmationRequest } from "@/lib/business";
import { SESSION_DELETED_EVENT, type ConfirmationDisplay } from "./reactAgent";

const CONFIRMATION_LEDGER_KEY = "fit-agent:save-confirmations";
export interface ConfirmationLedger { session_id: string; request: SaveConfirmationRequestWire; }
type ConfirmationPhase = "pending" | "processing" | "saved" | "failed";
export interface ConfirmationAttempt extends ConfirmationLedger { phase: ConfirmationPhase; operation: SaveConfirmationOperationWire | null; notice?: string; }
type ConfirmationButtonState = "available" | "busy" | "unavailable";

export const CONFIRMATION_LABELS: Record<ConfirmationBusinessKindWire, string> = {
  profile: "确认保存画像", plan: "确认保存计划", workout: "确认保存训练记录",
};

function parseLedger(value: unknown): ConfirmationLedger {
  if (!isObject(value)) throw new Error("确认账本条目无效。");
  exactKeys(value, ["session_id", "request"], "确认账本条目");
  if (typeof value.session_id !== "string") throw new Error("确认账本会话身份无效。");
  return { session_id: value.session_id, request: parseSaveConfirmationRequest(value.request) };
}

function readLedgers(): Record<string, ConfirmationLedger[]> {
  if (typeof localStorage === "undefined") return {};
  const raw = localStorage.getItem(CONFIRMATION_LEDGER_KEY);
  if (raw === null) return {};
  const value: unknown = JSON.parse(raw);
  if (!isObject(value)) throw new Error("确认账本无效。");
  const ledgers: Record<string, ConfirmationLedger[]> = {};
  for (const [sid, list] of Object.entries(value)) {
    if (!Array.isArray(list)) throw new Error("会话确认账本无效。");
    ledgers[sid] = list.map(parseLedger);
  }
  return ledgers;
}

const writeLedgers = (ledgers: Record<string, ConfirmationLedger[]>): void => {
  if (typeof localStorage !== "undefined") localStorage.setItem(CONFIRMATION_LEDGER_KEY, JSON.stringify(ledgers));
};

export const readConfirmationLedger = (sessionId: string): ConfirmationLedger[] => readLedgers()[sessionId] ?? [];
export function updateConfirmationLedger(sessionId: string, change: (list: ConfirmationLedger[]) => ConfirmationLedger[]): ConfirmationLedger[] {
  const ledgers = readLedgers();
  const next = change(ledgers[sessionId] ?? []);
  if (next.length === 0) delete ledgers[sessionId]; else ledgers[sessionId] = next;
  writeLedgers(ledgers);
  return next;
}
export function forgetConfirmationLedger(sessionId: string): void {
  const ledgers = readLedgers();
  if (!(sessionId in ledgers)) return;
  delete ledgers[sessionId]; writeLedgers(ledgers);
}

export const newConfirmationRequest = (business_kind: ConfirmationBusinessKindWire, proposal_id: string, display_entry_id: string): SaveConfirmationRequestWire =>
  ({ operation_id: crypto.randomUUID(), business_kind, proposal_id, display_entry_id });
export const attemptFromLedger = (ledger: ConfirmationLedger): ConfirmationAttempt =>
  ({ ...ledger, phase: "pending", operation: null, notice: "确认结果未知，正在核实原操作。" });
export const confirmationOccupying = (list: ConfirmationAttempt[]): boolean =>
  list.some((item) => item.phase === "pending" || item.phase === "processing");
export function upsertConfirmationAttempt(list: ConfirmationAttempt[], attempt: ConfirmationAttempt): ConfirmationAttempt[] {
  const idx = list.findIndex((item) => item.request.operation_id === attempt.request.operation_id);
  return idx === -1 ? [...list, attempt] : list.map((item, at) => (at === idx ? attempt : item));
}
export const applyConfirmationOperation = (list: ConfirmationAttempt[], op: SaveConfirmationOperationWire): ConfirmationAttempt[] =>
  list.map((item) => item.request.operation_id === op.operation_id ? { ...item, phase: op.status, operation: op, notice: undefined } : item);
export const removeConfirmationAttempt = (list: ConfirmationAttempt[], operationId: string): ConfirmationAttempt[] =>
  list.filter((item) => item.request.operation_id !== operationId);

export function confirmationButtonState(
  kind: ConfirmationBusinessKindWire, proposalId: string, displayEntryId: string,
  proposals: PendingProposalReferenceWire[], attempts: ConfirmationAttempt[], open: boolean,
): ConfirmationButtonState {
  const ref = proposals.find((p) => p.business_kind === kind && p.proposal_id === proposalId && p.display_entry_id === displayEntryId);
  if (ref === undefined || ref.status !== "pending") return "unavailable";
  const same = attempts.some((a) => a.request.business_kind === kind && a.request.proposal_id === proposalId);
  return same || confirmationOccupying(attempts) || !open ? "busy" : "available";
}

export function confirmationOperationDisplay(op: SaveConfirmationOperationWire): ConfirmationDisplay {
  const base = { business_kind: op.business_kind, proposal_id: op.proposal_id, status: op.status };
  if (op.status === "saved") return { ...base, text: "已保存" };
  if (op.status === "processing") return { ...base, text: "确认处理中" };
  const err = op.error;
  if (err === null) throw new Error("失败确认操作缺少错误对象。");
  return {
    ...base, text: "保存失败",
    detail: !err.errors?.length ? err.message : `${err.message}：${err.errors.map((e) => e.message).join("；")}`,
  };
}

export const confirmationAttemptDisplay = (attempt: ConfirmationAttempt): ConfirmationDisplay =>
  attempt.operation !== null
    ? confirmationOperationDisplay(attempt.operation)
    : { business_kind: attempt.request.business_kind, proposal_id: attempt.request.proposal_id, status: "processing", text: "确认结果未知", detail: attempt.notice };

if (typeof window !== "undefined") {
  window.addEventListener(SESSION_DELETED_EVENT, (e) => forgetConfirmationLedger((e as CustomEvent<string>).detail));
}
