import type { HistoryEntryWire, HistoryRunWire, HistorySteeringWire, SaveConfirmationOperationWire, SessionHistoryWire } from "@/lib/contract";
import { preparedProfileProposal, preparedWorkoutProposal } from "@/lib/business";
import { retainedAttachmentDrafts } from "./attachments";
import { confirmationOperationDisplay } from "./confirmations";
import {
  PREPARE_PROFILE, PREPARE_WORKOUT, assertPlanBusinessError, attachmentDisplay, preparedPlanDisplay,
  registerHiddenNode, runErrorMessage, type HiddenNode, type PendingOperation, type ReActEntry, type ReActRound,
} from "./reactAgent";

const runsWithNodes = (entries: HistoryEntryWire[]) => new Set(entries.map((e) => e.run_id).filter((id): id is string => id !== null));
const pickRequestRun = (runs: HistoryRunWire[], produced: Set<string>): HistoryRunWire | undefined =>
  runs.find((r) => produced.has(r.run_id)) ?? runs.find((r) => r.status === "running") ??
  [...runs].sort((a, b) => a.started_at - b.started_at || a.run_id.localeCompare(b.run_id))[0];

function convertEntry(entry: HistoryEntryWire, consumedByEntry: Map<string, HistorySteeringWire>, toolArgs: Map<string, Record<string, unknown>>): ReActEntry | null {
  if (entry.type !== "message" || entry.message.role === "system") return null;
  const { message } = entry;
  if (message.role === "user") {
    const consumed = consumedByEntry.get(entry.entry_id);
    return {
      kind: "user", id: entry.entry_id, entry_id: entry.entry_id, request: message.text,
      ...attachmentDisplay(retainedAttachmentDrafts(message.attachments)),
      ...(consumed !== undefined ? { steering: { status: "consumed" as const, entry_id: entry.entry_id, reason: null }, steering_id: consumed.steering_id } : {}),
    };
  }
  if (message.role === "assistant") {
    return { kind: "assistant", id: entry.entry_id, content: message.content, stop_reason: message.stop_reason, entry_id: entry.entry_id, parent_id: entry.parent_id };
  }
  if (message.is_error) assertPlanBusinessError(message.tool_name, message.content);
  return {
    kind: "tool", id: message.tool_call_id, name: message.tool_name,
    arguments: toolArgs.get(message.tool_call_id) ?? {}, content: message.content,
    status: message.is_error ? "failed" : "completed", entry_id: entry.entry_id, parent_id: entry.parent_id,
    ...(message.is_error ? {}
      : message.tool_name === PREPARE_PROFILE ? { profile: preparedProfileProposal(message.content) }
      : message.tool_name === PREPARE_WORKOUT ? { workout: preparedWorkoutProposal(message.content) }
      : (preparedPlanDisplay(message.tool_name, message.content) ?? {})),
  };
}

export function historyToRounds(history: SessionHistoryWire): ReActRound[] {
  const { entries, runs, steering } = history;
  const produced = runsWithNodes(entries);
  const confirmations = new Map<string, SaveConfirmationOperationWire>(history.confirmations.map((op) => [op.confirmation_entry_id, op]));
  const consumedByEntry = new Map<string, HistorySteeringWire>();
  for (const s of steering) if (s.status === "consumed" && s.entry_id !== null) consumedByEntry.set(s.entry_id, s);

  const toolArgs = new Map<string, Record<string, unknown>>();
  for (const e of entries) if (e.type === "message" && e.message.role === "assistant")
    for (const b of e.message.content) if (b.type === "tool_call") toolArgs.set(b.tool_call_id, b.arguments);

  const runById = new Map(runs.map((r) => [r.run_id, r]));
  const requestToRuns = new Map<string, HistoryRunWire[]>();
  for (const r of runs) {
    const list = requestToRuns.get(r.request_entry_id) ?? [];
    list.push(r); requestToRuns.set(r.request_entry_id, list);
  }

  const rounds: ReActRound[] = [];
  const roundByRun = new Map<string, ReActRound>();
  const ensureRound = (run: HistoryRunWire): ReActRound => {
    const existing = roundByRun.get(run.run_id);
    if (existing !== undefined) return existing;
    const error = runErrorMessage(run);
    const round: ReActRound = {
      id: run.run_id, run_id: run.run_id, request_entry_id: run.request_entry_id,
      started_at: run.started_at, finished_at: run.finished_at, entries: [], status: run.status,
      ...(error !== undefined ? { error } : {}),
    };
    roundByRun.set(run.run_id, round); rounds.push(round);
    return round;
  };

  for (const entry of entries) {
    if (entry.type === "custom_message") {
      if (entry.run_id === null) throw new Error("资料节点缺少运行归属。");
      const owner = runById.get(entry.run_id);
      if (owner === undefined) throw new Error("资料节点运行归属无效。");
      const round = ensureRound(owner);
      round.hidden = registerHiddenNode(round.hidden, { entry_id: entry.entry_id, parent_id: entry.parent_id, run_id: entry.run_id });
      continue;
    }
    const confirmed = confirmations.get(entry.entry_id);
    if (confirmed !== undefined) {
      const converted = convertEntry(entry, consumedByEntry, toolArgs);
      if (converted !== null) rounds.push({ id: `confirmation:${entry.entry_id}`, entries: [converted], status: "completed", confirmation: confirmationOperationDisplay(confirmed) });
      continue;
    }
    const claimed = entry.type === "message" && entry.message.role === "user" ? (requestToRuns.get(entry.entry_id) ?? []) : [];
    const owner = claimed.length > 0 ? pickRequestRun(claimed, produced) : entry.run_id !== null ? runById.get(entry.run_id) : undefined;
    if (owner === undefined) continue;
    const converted = convertEntry(entry, consumedByEntry, toolArgs);
    if (converted !== null) ensureRound(owner).entries.push(converted);
  }

  for (const run of runs) if (!roundByRun.has(run.run_id)) ensureRound(run);
  for (const s of steering) {
    if (s.status === "consumed") continue;
    const round = roundByRun.get(s.run_id);
    if (round === undefined) continue;
    round.entries.push({
      kind: "user", id: s.steering_id, steering_id: s.steering_id, request: s.text,
      ...attachmentDisplay(retainedAttachmentDrafts(s.attachments)),
      steering: s.status === "pending" ? { status: "pending", entry_id: null, reason: null }
        : s.status === "withdrawn" ? { status: "withdrawn", entry_id: null, reason: null }
        : { status: "discarded", entry_id: null, reason: s.reason as never },
    });
  }
  return rounds;
}

export function operationRound(op: PendingOperation): ReActRound {
  const base = {
    id: op.operation_id,
    ...(op.run_id !== null ? { run_id: op.run_id } : {}),
    ...(op.request_entry_id != null ? { request_entry_id: op.request_entry_id } : {}),
  };
  if (op.kind === "regenerate") return { ...base, entries: [], status: "unknown", pending: [op] };
  const entry: ReActEntry = op.kind === "steering"
    ? { kind: "user", id: op.steering_id ?? op.operation_id, steering_id: op.steering_id ?? op.operation_id, request: op.request, ...attachmentDisplay(op.attachments), steering: { status: "pending", entry_id: null, reason: null }, operation_id: op.operation_id }
    : { kind: "user", id: op.operation_id, request: op.request, ...attachmentDisplay(op.attachments) };
  return { ...base, entries: [entry], status: "unknown", pending: [op] };
}

export function pruneFrom(rounds: ReActRound[], targetEntryId: string): { kept: ReActRound[]; target?: ReActEntry } {
  const kept: ReActRound[] = [];
  for (const round of rounds) {
    const index = round.entries.findIndex((e) => e.kind === "user" && (e.entry_id ?? e.id) === targetEntryId);
    if (index === -1) { kept.push(round); continue; }
    const remaining = round.entries.slice(0, index);
    if (remaining.length > 0) kept.push({ ...round, entries: remaining });
    return { kept, target: round.entries[index] };
  }
  return { kept, target: undefined };
}

interface LedgerRecovery {
  rounds: ReActRound[];
  watch: { roundId: string; runId: string }[];
  query: { roundId: string; operation: PendingOperation }[];
  accepted: string[];
}

export function reconcileLedger(history: SessionHistoryWire | null, operations: PendingOperation[]): LedgerRecovery {
  const rounds = history === null ? [] : historyToRounds(history);
  const roundByRun = new Map(rounds.filter((r) => r.run_id !== undefined).map((r) => [r.run_id!, r]));
  const steeringHistory = new Map((history?.steering ?? []).map((s) => [s.steering_id, s]));
  const watchByRun = new Map<string, { roundId: string; runId: string }>();
  const query: LedgerRecovery["query"] = [];
  const accepted: string[] = [];

  for (const r of rounds) if (r.status === "running" && r.run_id !== undefined) watchByRun.set(r.run_id, { roundId: r.id, runId: r.run_id });
  for (const op of operations) {
    if (op.kind !== "steering") {
      const committed = op.run_id !== null ? roundByRun.get(op.run_id) : undefined;
      if (committed !== undefined) { if (committed.status !== "running") accepted.push(op.operation_id); continue; }
      const round = operationRound(op); rounds.push(round);
      if (op.run_id !== null) { roundByRun.set(op.run_id, round); watchByRun.set(op.run_id, { roundId: round.id, runId: op.run_id }); }
      else query.push({ roundId: round.id, operation: op });
      continue;
    }
    const rec = op.steering_id != null ? steeringHistory.get(op.steering_id) : undefined;
    if (rec !== undefined) {
      if (rec.status !== "pending") { accepted.push(op.operation_id); continue; }
      const entry = roundByRun.get(rec.run_id)?.entries.find((e) => e.kind === "user" && e.id === rec.steering_id);
      if (entry?.kind === "user") entry.operation_id = op.operation_id;
      continue;
    }
    const runRound = op.run_id !== null ? roundByRun.get(op.run_id) : undefined;
    if (runRound !== undefined) { runRound.entries.push(operationRound(op).entries[0]); query.push({ roundId: runRound.id, operation: op }); }
    else { const round = operationRound(op); rounds.push(round); query.push({ roundId: round.id, operation: op }); }
  }
  return { rounds, watch: [...watchByRun.values()], query, accepted };
}

const entryIdentity = (round: ReActRound, entry: ReActEntry): string =>
  entry.kind === "assistant" ? `assistant:${entry.entry_id ?? entry.id}`
    : entry.kind === "tool" ? `tool:${entry.id}`
    : entry.steering !== undefined ? `steering:${entry.steering_id ?? entry.id}`
    : `user:${round.request_entry_id ?? entry.id}`;
const settled = (e: ReActEntry): boolean => e.kind === "user" && e.steering !== undefined && e.steering.status !== "pending";

function mergeEntries(existing: ReActRound, incoming: ReActRound): ReActEntry[] {
  const localByKey = new Map(existing.entries.map((e) => [entryIdentity(existing, e), e]));
  const indexOf = new Map<string, number>();
  const merged: ReActEntry[] = [];
  for (const e of incoming.entries) {
    const key = entryIdentity(incoming, e);
    const local = localByKey.get(key);
    indexOf.set(key, merged.length);
    merged.push(local !== undefined && settled(local) && !settled(e) ? local : e);
  }
  let anchor: string | undefined;
  for (const e of existing.entries) {
    const key = entryIdentity(existing, e);
    if (indexOf.has(key)) { anchor = key; continue; }
    const at = anchor === undefined ? 0 : indexOf.get(anchor)! + 1;
    merged.splice(at, 0, e);
    for (const [placed, idx] of indexOf) if (idx >= at) indexOf.set(placed, idx + 1);
    indexOf.set(key, at); anchor = key;
  }
  return merged;
}

const unconfirmedPending = (pending: PendingOperation[] | undefined, confirmed: ReadonlySet<string>) => {
  if (pending === undefined) return undefined;
  const rem = pending.filter((op) => !confirmed.has(op.operation_id));
  return rem.length === 0 ? undefined : rem;
};
const mergeHidden = (existing: Record<string, HiddenNode> | undefined, incoming: Record<string, HiddenNode> | undefined) => {
  if (incoming === undefined) return existing;
  let merged = existing;
  for (const [entryId, node] of Object.entries(incoming)) merged = registerHiddenNode(merged, { entry_id: entryId, ...node });
  return merged;
};
export const mergeRunTimes = (existing: Pick<ReActRound, "started_at" | "finished_at">, incoming: Pick<ReActRound, "started_at" | "finished_at">) => ({
  started_at: incoming.started_at ?? existing.started_at, finished_at: incoming.finished_at ?? existing.finished_at,
});
const mergeThinkingTimes = (existing: Pick<ReActRound, "thinking_started_at" | "thinking_duration_ms">, incoming: Pick<ReActRound, "thinking_started_at" | "thinking_duration_ms">) => ({
  thinking_started_at: existing.thinking_started_at ?? incoming.thinking_started_at,
  thinking_duration_ms: existing.thinking_duration_ms ?? incoming.thinking_duration_ms,
});

export function mergeHistoryRounds(current: ReActRound[], history: ReActRound[], confirmed: ReadonlySet<string> = new Set()): ReActRound[] {
  const id = (r: ReActRound) => r.run_id ?? r.id;
  const local = new Map(current.map((r) => [id(r), r]));
  const merged = history.map((round) => {
    const existing = local.get(id(round));
    if (existing === undefined) return round;
    if (existing.status === "unknown") return { ...round, ...mergeRunTimes(existing, round), ...mergeThinkingTimes(existing, round) };
    const base = existing.status === "running" && round.status !== "running" && round.status !== "unknown" ? round : existing;
    return { ...base, ...mergeRunTimes(existing, round), ...mergeThinkingTimes(existing, round), entries: mergeEntries(existing, round), hidden: mergeHidden(existing.hidden, round.hidden), pending: unconfirmedPending(existing.pending, confirmed) };
  });
  const covered = new Set(merged.map(id));
  const extras = current.filter((r) => !covered.has(id(r)));
  return extras.length === 0 ? merged : [...merged, ...extras];
}
