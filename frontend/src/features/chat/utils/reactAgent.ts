import { createParser } from "eventsource-parser";
import type {
  AttachmentInputWire, ConfirmationBusinessKindWire, ConfirmationStatusWire, DiscardReasonWire,
  PreparedPlanProposalWire, ProfileProposalWire, ReActContent, ReActEvent, ReActStopReason,
  RunStatusWire, RunStopReasonWire, SessionRunWire, SteeringReceiveStatusWire, SteeringStatus,
  SteeringStatusWire, WorkoutProposalWire,
} from "@/lib/contract";
import {
  UUID_PATTERN, isObject, parsePlanBusinessError, preparedPlanAdjustmentProposal,
  preparedPlanImportProposal, preparedPlanProposal, preparedProfileProposal, preparedWorkoutProposal,
} from "@/lib/business";
import { attachmentInputs, fromAttachmentDraft, type AttachmentDraft } from "./attachments";

interface CommittedNode { entry_id: string; parent_id: string | null; }
export interface HiddenNode { parent_id: string | null; run_id: string; }

export function registerHiddenNode(hidden: Record<string, HiddenNode> | undefined, node: { entry_id: string } & HiddenNode): Record<string, HiddenNode> {
  const existing = hidden?.[node.entry_id];
  if (existing !== undefined) {
    if (existing.parent_id !== node.parent_id || existing.run_id !== node.run_id) throw new Error("资料节点身份冲突。");
    return hidden as Record<string, HiddenNode>;
  }
  return { ...(hidden ?? {}), [node.entry_id]: { parent_id: node.parent_id, run_id: node.run_id } };
}

type SteeringState = { status: "pending"; entry_id: null; reason: null } | SteeringStatus;
export interface LiveTurnMetric {
  turn_id: string;
  turn_index?: number | null;
  started_at?: number | null;
  duration_ms?: number | null;
  status: "running" | "completed" | "failed" | "cancelled";
  stop_reason?: string | null;
}

export type ReActEntry =
  | { kind: "user"; id: string; request?: string; attachments?: AttachmentDraft[]; steering?: SteeringState; operation_id?: string; steering_id?: string | null; entry_id?: string }
  | ({ kind: "assistant"; id: string; content: ReActContent[]; stop_reason?: ReActStopReason } & Partial<CommittedNode>)
  | ({
    kind: "tool";
    id: string;
    name: string;
    arguments: Record<string, unknown>;
    status: "running" | "completed" | "failed" | "cancelled";
    content?: string;
    error?: string;
    profile?: ProfileProposalWire;
    workout?: WorkoutProposalWire;
    plan?: PreparedPlanProposalWire;
  } & Partial<CommittedNode>);

export interface PendingOperation {
  operation_id: string; session_id: string; kind: "send" | "edit" | "regenerate" | "steering";
  run_id: string | null; request: string; attachments: AttachmentDraft[]; legacy_edit?: true;
  created_at: number; request_entry_id?: string | null; steering_id?: string | null; target_entry_id?: string | null;
}
interface ChatDraft { session_id: string; pending_title: string | null; }
export interface ConfirmationDisplay {
  business_kind: ConfirmationBusinessKindWire; proposal_id: string;
  status: ConfirmationStatusWire; text: string; detail?: string;
}
interface ChatStore { selected_session_id: string | null; draft: ChatDraft | null; ledgers: Record<string, PendingOperation[]>; }
export interface ReActRound {
  id: string; run_id?: string; request_entry_id?: string; started_at?: number; finished_at?: number | null;
  entries: ReActEntry[]; error?: string;
  status: "running" | "completed" | "failed" | "cancelled" | "interrupted" | "unknown";
  compaction_id?: string; pending?: PendingOperation[]; confirmation?: ConfirmationDisplay;
  hidden?: Record<string, HiddenNode>;
  live_turns?: LiveTurnMetric[];
  compaction_count?: number;
  thinking_started_at?: number;
  thinking_duration_ms?: number;
}

const hasThinkingContent = (content: ReActContent[]) =>
  content.some((b) => b.type === "thinking" && b.thinking.length > 0);
const hasTextContent = (content: ReActContent[]) =>
  content.some((b) => b.type === "text" && b.text.length > 0);
const freezeThinkingTiming = (round: Pick<ReActRound, "thinking_started_at" | "thinking_duration_ms">, now = Date.now()) =>
  round.thinking_started_at !== undefined && round.thinking_duration_ms === undefined
    ? { thinking_duration_ms: Math.max(0, now - round.thinking_started_at) }
    : {};

function fail(msg: string): never { throw new Error(msg); }
const isUuid = (v: unknown): v is string => typeof v === "string" && UUID_PATTERN.test(v);
const isOptUuid = (v: unknown): boolean => v === undefined || v === null || isUuid(v);
const settledSteering = (s: SteeringState | undefined): boolean => s !== undefined && s.status !== "pending";
const createDraft = (): ChatDraft => ({ session_id: crypto.randomUUID(), pending_title: null });

export function finishReActRound(round: ReActRound, status: "failed" | "cancelled" | "interrupted", error?: string, toolId?: string | null): ReActRound {
  if (round.status !== "running") return round;
  return {
    ...round, status, error, compaction_id: undefined, ...freezeThinkingTiming(round),
    entries: round.entries.map((entry) => {
      if (entry.kind !== "tool" || entry.status !== "running") return entry;
      const failed = status === "failed" && (toolId == null || entry.id === toolId);
      return { ...entry, status: failed ? "failed" : "cancelled", ...(failed ? { error } : {}) };
    }),
  };
}

interface SteeringSnapshot { run_id: string; steering_id: string; status: SteeringReceiveStatusWire; entry_id: string | null; reason: DiscardReasonWire | null; operation_id?: string; }

export function applySteeringStatus(round: ReActRound, received: SteeringSnapshot, request?: string, attachments?: AttachmentDraft[]): ReActRound {
  if (round.run_id !== received.run_id) fail("Steering 运行身份不匹配。");
  const index = round.entries.findIndex((e) => e.id === received.steering_id);
  const found = round.entries[index];
  if (found !== undefined && found.kind !== "user") throw new Error("Steering 标识冲突。");
  if (found !== undefined && found.request !== undefined && request !== undefined && found.request !== request) fail("重复 Steering 接受记录。");
  const next = received.status === "accepted" ? steeringStatus("pending", null, null) : steeringStatus(received.status, received.entry_id, received.reason);
  const state: SteeringState = found !== undefined && settledSteering(found.steering) ? found.steering! : next;
  const nodeEntry = state.status === "consumed" ? { entry_id: state.entry_id } : {};
  const displayed = attachmentDisplay(attachments ?? found?.attachments);
  if (found === undefined) {
    return { ...round, entries: [...round.entries, { kind: "user", id: received.steering_id, request, ...displayed, steering: state, ...nodeEntry, operation_id: received.operation_id, steering_id: received.steering_id }] };
  }
  return {
    ...round,
    entries: round.entries.map((item, at) => at !== index ? item : { ...found, request: request ?? found.request, ...displayed, steering: state, ...nodeEntry, operation_id: received.operation_id ?? found.operation_id, steering_id: received.steering_id }),
  };
}

export const attachmentDisplay = (drafts: AttachmentDraft[] | undefined) =>
  drafts === undefined || drafts.length === 0 ? {} : { attachments: drafts };

const CHAT_CLIENT_KEY = "fit-agent:chat-client";
const ADMISSION_ERROR_CODES = new Set(["rate_limited", "capacity_exceeded", "service_unavailable"]);

export function failureOutcome(failure: unknown): "rejected" | "unknown" {
  if (!(failure instanceof ReActHttpError) || failure.http_status === null) return "unknown";
  if (failure.http_status >= 400 && failure.http_status < 500) return "rejected";
  if (failure.http_status === 503 && failure.code !== null && ADMISSION_ERROR_CODES.has(failure.code)) return "rejected";
  return "unknown";
}

export function failureMessage(failure: unknown, fallback: string): string {
  if (!(failure instanceof Error)) return fallback;
  if (failure instanceof ReActHttpError && failure.code === "rate_limited" && failure.retry_after !== null)
    return `${failure.message}（${failure.retry_after} 秒后可重试）`;
  return failure.message;
}

const STOP_REASON_MESSAGES: Record<RunStopReasonWire, string> = {
  model_timeout: "模型响应超时，请重新发起请求。",
  tool_timeout: "工具执行超时，已结束本次运行。",
  run_timeout: "本次运行已超时结束。",
  cancelled: "执行已取消。",
  slow_consumer: "客户端读取过慢，已结束本次运行。",
  output_too_large: "输出内容超过单事件上限，已结束本次运行。",
};

export function runErrorMessage(run: Pick<SessionRunWire, "status"> & { error_message?: string | null; stop_reason?: RunStopReasonWire | null }): string | undefined {
  if (run.error_message != null) return run.error_message;
  return run.status === "failed" && run.stop_reason != null ? STOP_REASON_MESSAGES[run.stop_reason] : undefined;
}

export const withPending = (round: ReActRound, op: PendingOperation): ReActRound => {
  const cur = round.pending ?? [];
  return { ...round, pending: cur.some((x) => x.operation_id === op.operation_id) ? cur : [...cur, op] };
};
export const resolveReActPending = (round: ReActRound, opId: string): ReActRound => {
  const pending = (round.pending ?? []).filter((x) => x.operation_id !== opId);
  return { ...round, pending: pending.length > 0 ? pending : undefined };
};
export const resumeReActRound = (round: ReActRound): ReActRound => ({ ...round, status: "running", error: undefined, pending: undefined });

export function concludeReActRound(round: ReActRound, status: RunStatusWire, message?: string): ReActRound {
  if ((round.status !== "running" && round.status !== "unknown") || status === "running") return round;
  if (status === "completed") return { ...round, status: "completed" };
  return finishReActRound(
    { ...round, status: "running" },
    status === "interrupted" ? "interrupted" : status === "cancelled" ? "cancelled" : "failed",
    status === "interrupted" ? (message ?? "运行已中断。") : message,
  );
}

function steeringStatus(status: SteeringStatusWire, entryId: string | null, reason: DiscardReasonWire | null): SteeringState {
  if (status === "consumed") return entryId !== null && reason === null ? { status, entry_id: entryId, reason: null } : fail("Steering 消费状态无效。");
  if (status === "discarded") return entryId === null && reason !== null ? { status, entry_id: null, reason } : fail("Steering 丢弃状态无效。");
  if (entryId !== null || reason !== null) fail(status === "pending" ? "Steering 待确认状态无效。" : "Steering 撤回状态无效。");
  return { status, entry_id: null, reason: null };
}

function parsePendingOperation(v: unknown): PendingOperation {
  if (!isObject(v) || !isUuid(v.operation_id) || !isUuid(v.session_id)) fail("操作账本身份无效。");
  if (v.kind !== "send" && v.kind !== "edit" && v.kind !== "regenerate" && v.kind !== "steering") fail("操作账本类型无效。");
  if (!(v.run_id === null || isUuid(v.run_id))) fail("操作账本运行身份无效。");
  if (!isOptUuid(v.request_entry_id)) fail("操作账本请求节点无效。");
  if (!isOptUuid(v.steering_id)) fail("操作账本输入身份无效。");
  if (!isOptUuid(v.target_entry_id)) fail("操作账本目标节点无效。");
  if (typeof v.request !== "string" || !Number.isSafeInteger(v.created_at)) fail("操作账本正文无效。");
  const legacy = !Object.hasOwn(v, "attachments");
  if (legacy && v.request.trim() === "") fail("操作账本正文无效。");
  const attachments = legacy ? [] : v.attachments;
  if (!Array.isArray(attachments)) fail("操作账本附件无效。");
  if (v.legacy_edit !== undefined && (v.legacy_edit !== true || v.kind !== "edit" || attachments.length !== 0)) fail("操作账本编辑版本无效。");
  return {
    operation_id: v.operation_id, session_id: v.session_id, kind: v.kind, run_id: v.run_id as string | null,
    request: v.request, attachments: attachments.map(fromAttachmentDraft),
    ...((legacy && v.kind === "edit") || v.legacy_edit === true ? { legacy_edit: true as const } : {}),
    created_at: v.created_at as number,
    request_entry_id: (v.request_entry_id ?? null) as string | null,
    steering_id: (v.steering_id ?? null) as string | null,
    target_entry_id: (v.target_entry_id ?? null) as string | null,
  };
}

function parseChatStore(v: unknown): ChatStore {
  if (!isObject(v) || !(v.selected_session_id === null || isUuid(v.selected_session_id))) fail("会话状态无效。");
  const draft = v.draft === null ? null : isObject(v.draft) && isUuid(v.draft.session_id) && (v.draft.pending_title === null || typeof v.draft.pending_title === "string")
    ? { session_id: v.draft.session_id, pending_title: v.draft.pending_title as string | null } : fail("本地草稿无效。");
  if (!isObject(v.ledgers)) fail("会话账本无效。");
  const ledgers: Record<string, PendingOperation[]> = {};
  for (const [sid, list] of Object.entries(v.ledgers)) {
    if (!isUuid(sid) || !Array.isArray(list)) fail("会话账本无效。");
    ledgers[sid] = list.map(parsePendingOperation);
  }
  return { selected_session_id: v.selected_session_id as string | null, draft, ledgers };
}

const writeChatStore = (store: ChatStore): void => {
  if (typeof localStorage !== "undefined") localStorage.setItem(CHAT_CLIENT_KEY, JSON.stringify(store));
};
const mutateStore = (fn: (s: ChatStore) => ChatStore): ChatStore => {
  const next = fn(loadChatStore());
  writeChatStore(next);
  return next;
};

export function loadChatStore(): ChatStore {
  if (typeof localStorage === "undefined") return { selected_session_id: null, draft: createDraft(), ledgers: {} };
  const raw = localStorage.getItem(CHAT_CLIENT_KEY);
  const store = raw === null ? { selected_session_id: null, draft: createDraft(), ledgers: {} } : parseChatStore(JSON.parse(raw));
  writeChatStore(store);
  return store;
}

export const readLedger = (sessionId: string): PendingOperation[] => loadChatStore().ledgers[sessionId] ?? [];
export function updateLedger(sessionId: string, change: (ops: PendingOperation[]) => PendingOperation[]): PendingOperation[] {
  const store = loadChatStore();
  const next = change(store.ledgers[sessionId] ?? []);
  const ledgers = { ...store.ledgers };
  if (next.length === 0) delete ledgers[sessionId]; else ledgers[sessionId] = next;
  writeChatStore({ ...store, ledgers });
  return next;
}
export const rememberOperation = (sid: string, op: PendingOperation) =>
  updateLedger(sid, (ops) => ops.some((x) => x.operation_id === op.operation_id) ? ops : [...ops, op]);
export const forgetOperation = (sid: string, opId: string) =>
  updateLedger(sid, (ops) => ops.filter((x) => x.operation_id !== opId));
export const forgetRunOperations = (sid: string, runId: string) =>
  updateLedger(sid, (ops) => ops.filter((x) => x.run_id !== runId));
export const attachOperationRun = (sid: string, opId: string, runId: string, reqEntryId?: string | null) =>
  updateLedger(sid, (ops) => ops.map((x) => x.operation_id === opId ? { ...x, run_id: runId, request_entry_id: reqEntryId ?? x.request_entry_id ?? null } : x));

export const validMessageInput = (text: string, attachments: readonly unknown[]): boolean =>
  Array.from(text).length <= 32000 && (!!text.trim() || attachments.length > 0);
const messageInputKey = (text: string, attachments: readonly AttachmentInputWire[]): string =>
  JSON.stringify([text, attachments.map((x) => [x.kind, x.attachment_id])]);
export const unknownSteeringKeys = (ops: PendingOperation[]): string[] =>
  ops.filter((x) => x.kind === "steering").map((x) => messageInputKey(x.request, attachmentInputs(x.attachments)));
export const pendingExecOperation = (ops: PendingOperation[]): PendingOperation | undefined => ops.find((x) => x.kind !== "steering");

export const selectSession = (sessionId: string): void => { mutateStore((s) => ({ ...s, selected_session_id: sessionId })); };
export const SESSION_DELETED_EVENT = "session-deleted";
export function forgetSession(sessionId: string): void {
  window.dispatchEvent(new CustomEvent(SESSION_DELETED_EVENT, { detail: sessionId }));
  mutateStore((s) => {
    const ledgers = { ...s.ledgers };
    delete ledgers[sessionId];
    return { ...s, ledgers, selected_session_id: s.selected_session_id === sessionId ? null : s.selected_session_id };
  });
}
export const startNewSession = (): ChatStore => mutateStore((s) => ({ ...s, selected_session_id: null, draft: createDraft() }));
export const ensureDraft = (): ChatStore => {
  const s = loadChatStore();
  return s.draft !== null ? s : mutateStore((cur) => ({ ...cur, draft: createDraft() }));
};
export const retainDraftTitle = (sid: string, title: string): ChatStore => {
  const s = loadChatStore();
  if (s.draft === null || s.draft.session_id !== sid || s.draft.pending_title !== null) return s;
  return mutateStore((cur) => ({ ...cur, draft: cur.draft ? { ...cur.draft, pending_title: title } : null }));
};
export const confirmDraftCreated = (sid: string): ChatStore => {
  const s = loadChatStore();
  if (s.draft === null || s.draft.session_id !== sid) return s;
  return mutateStore((cur) => ({ ...cur, draft: null, selected_session_id: cur.selected_session_id ?? sid }));
};

const isOptNonNegInt = (v: unknown): boolean => v === undefined || v === null || (Number.isSafeInteger(v) && (v as number) >= 0);
const isOptNonNegNum = (v: unknown): boolean => v === undefined || v === null || (typeof v === "number" && Number.isFinite(v) && v >= 0);
const isOptStr = (v: unknown): boolean => v === undefined || v === null || typeof v === "string";

export function applyReActEvent(round: ReActRound, event: ReActEvent): ReActRound {
  if (round.status !== "running") fail("终止后收到事件。");
  if (round.run_id !== event.data.run_id) fail("运行身份不匹配。");
  const entries = [...round.entries];
  const findEntry = (id: string) => { const idx = entries.findIndex((e) => e.id === id); return [idx, entries[idx]] as const; };
  switch (event.event) {
    case "turn_start": {
      const turns = [...(round.live_turns ?? [])];
      const existingIdx = turns.findIndex((t) => t.turn_id === event.data.turn_id);
      const next: LiveTurnMetric = {
        turn_id: event.data.turn_id,
        turn_index: event.data.turn_index ?? (existingIdx >= 0 ? turns[existingIdx].turn_index : turns.length),
        started_at: event.data.timestamp ?? (existingIdx >= 0 ? turns[existingIdx].started_at : null),
        duration_ms: null,
        status: "running",
        stop_reason: null,
      };
      if (existingIdx >= 0) turns[existingIdx] = next;
      else turns.push(next);
      return { ...round, live_turns: turns };
    }
    case "turn_end": {
      const turns = [...(round.live_turns ?? [])];
      const existingIdx = turns.findIndex((t) => t.turn_id === event.data.turn_id);
      const prev = existingIdx >= 0 ? turns[existingIdx] : undefined;
      const next: LiveTurnMetric = {
        turn_id: event.data.turn_id,
        turn_index: prev?.turn_index ?? turns.length,
        started_at: prev?.started_at ?? null,
        duration_ms: event.data.duration_ms ?? prev?.duration_ms ?? null,
        status: event.data.status,
        stop_reason: event.data.stop_reason ?? prev?.stop_reason ?? null,
      };
      if (existingIdx >= 0) turns[existingIdx] = next;
      else turns.push(next);
      return { ...round, live_turns: turns };
    }
    case "message_start":
      if (entries.some((e) => e.id === event.data.message_id || (e.kind === "assistant" && !e.stop_reason))) fail("重复或重叠的助手消息。");
      entries.push({ kind: "assistant", id: event.data.message_id, content: event.data.content });
      break;
    case "message_update":
    case "message_end": {
      const [index, entry] = findEntry(event.data.message_id);
      if (!entry || entry.kind !== "assistant" || entry.stop_reason) fail("助手消息生命周期无效。");
      if (event.event === "message_update") {
        const { content_index, update_type, content } = event.data;
        const kind = update_type.split("_")[0];
        const block = content.find((b) => b.content_index === content_index);
        if (!block || block.type !== (kind === "toolcall" ? "tool_call" : kind)) fail("内容块类型不匹配。");
        for (const old of entry.content) {
          const next = content.find((b) => b.content_index === old.content_index);
          if (!next || next.type !== old.type || (old.type === "tool_call" && next.type === "tool_call" && next.tool_call_id !== old.tool_call_id)) fail("内容块身份变化。");
        }
      } else if (event.data.stop_reason === "aborted" && event.data.content.some((b) => b.type === "tool_call")) {
        fail("取消消息包含工具调用。");
      }
      entries[index] = {
        ...entry, content: event.data.content,
        ...(event.event === "message_end" ? { stop_reason: event.data.stop_reason, entry_id: event.data.entry_id, parent_id: event.data.parent_id } : {}),
      };
      const now = Date.now();
      const thinkingStartedAt = round.thinking_started_at ??
        ((event.event === "message_update" && event.data.update_type === "thinking_start") || hasThinkingContent(event.data.content)
          ? now
          : undefined);
      const thinkingDurationMs = round.thinking_duration_ms ??
        (thinkingStartedAt !== undefined && hasTextContent(event.data.content)
          ? Math.max(0, now - thinkingStartedAt)
          : undefined);
      return {
        ...round, entries, run_id: event.data.run_id,
        ...(thinkingStartedAt !== undefined ? { thinking_started_at: thinkingStartedAt } : {}),
        ...(thinkingDurationMs !== undefined ? { thinking_duration_ms: thinkingDurationMs } : {}),
      };
    }
    case "tool_start": {
      const { tool_call_id, name, arguments: args } = event.data;
      if (entries.some((e) => e.id === tool_call_id)) fail("重复工具执行。");
      const assistant = entries.filter((e) => e.kind === "assistant").at(-1);
      if (assistant?.kind !== "assistant" || assistant.stop_reason !== "toolUse" || !assistant.content.some((b) => b.type === "tool_call" && b.tool_call_id === tool_call_id && b.name === name))
        fail("工具执行缺少最终模型调用。");
      entries.push({ kind: "tool", id: tool_call_id, name, arguments: args, status: "running" });
      break;
    }
    case "tool_execution_update":
    case "tool_execution_end": {
      const [index, entry] = findEntry(event.data.tool_call_id);
      if (!entry || entry.kind !== "tool" || entry.status !== "running" || entry.name !== event.data.tool_name) {
        if (event.event === "tool_execution_update") break;
        fail("工具执行完成缺少调用或重复返回。");
      }
      entries[index] = event.event === "tool_execution_update"
        ? { ...entry, content: event.data.content }
        : { ...entry, content: event.data.content, status: event.data.is_error ? "failed" : "completed" };
      break;
    }
    case "tool_result": {
      const [index, entry] = findEntry(event.data.tool_call_id);
      if (!entry || entry.kind !== "tool" || entry.entry_id !== undefined) fail("工具结果缺少调用或重复返回。");
      if (event.data.is_error) assertPlanBusinessError(entry.name, event.data.content);
      const displayed = event.data.is_error ? {}
        : entry.name === PREPARE_PROFILE ? { profile: preparedProfileProposal(event.data.content) }
        : entry.name === PREPARE_WORKOUT ? { workout: preparedWorkoutProposal(event.data.content) }
        : (preparedPlanDisplay(entry.name, event.data.content) ?? {});
      entries[index] = {
        ...entry, content: event.data.content, status: event.data.is_error ? "failed" : "completed",
        entry_id: event.data.entry_id, parent_id: event.data.parent_id, ...displayed,
      };
      break;
    }
    case "compaction_start":
      if (round.compaction_id !== undefined) fail("重复的压缩开始事件。");
      return { ...round, compaction_id: event.data.compaction_id };
    case "compaction_end":
      if (round.compaction_id !== event.data.compaction_id) fail("压缩完成事件与进行中的阶段不匹配。");
      return { ...round, compaction_id: undefined, compaction_count: (round.compaction_count ?? 0) + 1 };
    case "steering_status": {
      const existing = entries.find((e) => e.id === event.data.steering_id);
      if (existing !== undefined && existing.kind !== "user") fail("Steering 标识冲突。");
      return applySteeringStatus(round, event.data);
    }
    case "custom_message":
      return { ...round, hidden: registerHiddenNode(round.hidden, { entry_id: event.data.entry_id, parent_id: event.data.parent_id, run_id: event.data.run_id }) };
    case "done": {
      if (round.compaction_id !== undefined) fail("压缩阶段未结束时收到完成事件。");
      const assistants = entries.filter((e) => e.kind === "assistant");
      if (!assistants.length || assistants.some((e) => !e.stop_reason) || assistants.at(-1)?.stop_reason !== event.data.stop_reason ||
        entries.some((e) => e.kind === "tool" && e.entry_id === undefined) ||
        entries.some((e) => e.kind === "user" && e.steering !== undefined && !settledSteering(e.steering))) fail("运行未完成。");
      return { ...round, status: "completed", ...freezeThinkingTiming(round) };
    }
    case "error":
      if (event.data.tool_call_id !== null && !entries.some((e) => e.kind === "tool" && e.id === event.data.tool_call_id && e.entry_id === undefined)) fail("错误关联工具无效。");
      return finishReActRound(round, event.data.status, event.data.message, event.data.tool_call_id);
  }
  return { ...round, entries, run_id: event.data.run_id };
}

export const PREPARE_PROFILE = "prepare_profile_update";
export const PREPARE_WORKOUT = "prepare_workout";
const PREPARE_PLAN = "prepare_plan";
const PREPARE_PLAN_IMPORT = "prepare_plan_import";
const PREPARE_PLAN_ADJUSTMENT = "prepare_plan_adjustment";
const PLAN_BUSINESS_TOOLS = ["get_current_plan", "get_plan", "list_plans", PREPARE_PLAN, PREPARE_PLAN_IMPORT, PREPARE_PLAN_ADJUSTMENT, "get_plan_save_status"];

export function preparedPlanDisplay(name: string, content: string): { plan: PreparedPlanProposalWire } | null {
  if (name === PREPARE_PLAN) return { plan: preparedPlanProposal(content) };
  if (name === PREPARE_PLAN_IMPORT) return { plan: preparedPlanImportProposal(content) };
  if (name === PREPARE_PLAN_ADJUSTMENT) return { plan: preparedPlanAdjustmentProposal(content) };
  return null;
}

export function assertPlanBusinessError(name: string, content: string): void {
  if (!PLAN_BUSINESS_TOOLS.includes(name)) return;
  let value: unknown;
  try { value = JSON.parse(content) as unknown; } catch { return; }
  if (isObject(value)) parsePlanBusinessError(value);
}

const STOP_REASONS = ["stop", "toolUse", "length", "error", "aborted"];
const DISCARD_REASONS: readonly DiscardReasonWire[] = ["completed", "failed", "cancelled", "interrupted"];
const UPDATE_TYPES = ["text_start", "text_delta", "text_end", "thinking_start", "thinking_delta", "thinking_end", "toolcall_start", "toolcall_delta", "toolcall_end"];
const FAILED_ERROR_CODES = new Set([
  "execution_failed", "credential_detected", "compaction_failed", "context_budget_exceeded",
  "context_overflow", "model_request_limit_exceeded", "model_output_limit_exceeded", "provider_quota_exceeded",
  "model_timeout", "tool_timeout", "run_timeout", "output_too_large",
]);

function validateContent(value: unknown): void {
  if (!Array.isArray(value)) fail("消息内容无效。");
  let previous = -1;
  for (const b of value) {
    if (!isObject(b) || !Number.isSafeInteger(b.content_index) || (b.content_index as number) <= previous) fail("内容块索引无效。");
    previous = b.content_index as number;
    const keys = ["content_index", "type"];
    if (b.type === "text" && typeof b.text === "string") keys.push("text");
    else if (b.type === "thinking" && typeof b.thinking === "string") keys.push("thinking");
    else if (b.type === "tool_call" && typeof b.tool_call_id === "string" && b.tool_call_id && typeof b.name === "string" && b.name && isObject(b.arguments))
      keys.push("tool_call_id", "name", "arguments");
    else fail("内容块字段无效。");
    if (Object.keys(b).some((k) => !keys.includes(k))) fail("未知内容块字段。");
  }
}

export class ReActStreamError extends Error {
  constructor(readonly kind: "ended" | "protocol", message: string) { super(message); this.name = "ReActStreamError"; }
}

export function createReActParser(onEvent: (event: ReActEvent) => void, runId: string) {
  if (!isUuid(runId)) fail("运行身份无效。");
  let terminal = false;
  const parser = createParser({
    onError(error) { throw error; },
    onEvent(message) {
      if (terminal) fail("终止后收到事件。");
      const data: unknown = JSON.parse(message.data);
      if (!isObject(data) || data.run_id !== runId) fail("事件运行身份无效。");
      const isStr = (k: string) => typeof data[k] === "string";
      switch (message.event) {
        case "turn_start":
          if (!isStr("turn_id") || !data.turn_id || !isOptNonNegInt(data.turn_index) || !isOptNonNegInt(data.timestamp))
            fail("轮次开始事件无效。");
          break;
        case "turn_end":
          if (!isStr("turn_id") || !data.turn_id || !(data.status === "completed" || data.status === "failed" || data.status === "cancelled") || !isOptNonNegNum(data.duration_ms) || !isOptStr(data.stop_reason))
            fail("轮次结束事件无效。");
          break;
        case "message_start":
        case "message_update":
        case "message_end":
          if (!isUuid(data.message_id)) fail("消息身份无效。");
          validateContent(data.content);
          if (message.event === "message_update" && (!Number.isSafeInteger(data.content_index) || !UPDATE_TYPES.includes(data.update_type as string) || !(data.content as ReActContent[]).some((b) => b.content_index === data.content_index)))
            fail("消息更新无效。");
          if (message.event === "message_end" && (!STOP_REASONS.includes(data.stop_reason as string) || !isUuid(data.entry_id) || data.entry_id !== data.message_id || !(data.parent_id === null || isUuid(data.parent_id))))
            fail("消息结束事件无效。");
          break;
        case "tool_start":
          if (!isStr("tool_call_id") || !data.tool_call_id || !isStr("name") || !data.name || !isObject(data.arguments)) fail("工具调用无效。");
          break;
        case "tool_execution_update":
          if (!isStr("tool_call_id") || !data.tool_call_id || !isStr("tool_name") || !data.tool_name || typeof data.content !== "string" || typeof data.is_error !== "boolean")
            fail("工具进度事件无效。");
          break;
        case "tool_execution_end":
          if (!isStr("tool_call_id") || !data.tool_call_id || !isStr("tool_name") || !data.tool_name || typeof data.content !== "string" || typeof data.is_error !== "boolean" || !isOptNonNegNum(data.duration_ms) || !isOptNonNegNum(data.postprocess_ms))
            fail("工具执行完成事件无效。");
          break;
        case "tool_result":
          if (!isStr("tool_call_id") || !isStr("content") || typeof data.is_error !== "boolean" || !isUuid(data.entry_id) || !(data.parent_id === null || isUuid(data.parent_id)) || !isOptNonNegNum(data.duration_ms) || !isOptNonNegNum(data.postprocess_ms))
            fail("工具结果无效。");
          break;
        case "compaction_start":
          if (!isUuid(data.compaction_id) || !(data.reason === "threshold" || data.reason === "overflow")) fail("压缩开始事件无效。");
          break;
        case "compaction_end":
          if (!isUuid(data.compaction_id) || !isUuid(data.entry_id) || data.entry_id !== data.compaction_id || !isUuid(data.parent_id)) fail("压缩完成事件无效。");
          break;
        case "custom_message":
          if (data.type !== "custom_message" || !isUuid(data.entry_id) || !(data.parent_id === null || isUuid(data.parent_id)) || !Number.isSafeInteger(data.created_at) || (data.created_at as number) < 0)
            fail("资料节点事件无效。");
          break;
        case "steering_status":
          if (!isUuid(data.steering_id)) fail("Steering 状态无效。");
          if (data.status === "consumed") { if (!isUuid(data.entry_id) || data.reason !== null) fail("Steering 消费状态无效。"); }
          else if (data.status === "withdrawn") { if (data.entry_id !== null || data.reason !== null) fail("Steering 撤回状态无效。"); }
          else if (data.status === "discarded") { if (data.entry_id !== null || !DISCARD_REASONS.includes(data.reason as DiscardReasonWire)) fail("Steering 丢弃状态无效。"); }
          else fail("Steering 状态无效。");
          break;
        case "done":
          if (data.status !== "completed" || data.stop_reason !== "stop") fail("终止状态无效。");
          terminal = true;
          break;
        case "error":
          if (!isStr("message") || !(data.tool_call_id === null || isStr("tool_call_id")) ||
            !((data.status === "failed" && FAILED_ERROR_CODES.has(data.code as string)) ||
              (data.status === "cancelled" && (data.code === "cancelled" || data.code === "slow_consumer"))))
            fail("错误事件无效。");
          terminal = true;
          break;
        default: fail("未知事件。");
      }
      onEvent({ event: message.event, data } as ReActEvent);
    },
  });
  return {
    feed: (chunk: string) => parser.feed(chunk),
    finish() { if (!terminal) throw new ReActStreamError("ended", "连接中断，未收到终止事件。"); },
    get terminal() { return terminal; },
  };
}

export const canSubmitChatInput = (text: string, attachments: readonly AttachmentDraft[], unknownKeys: string[]): boolean =>
  validMessageInput(text, attachments) && !unknownKeys.includes(messageInputKey(text, attachmentInputs(attachments)));

export class ReActHttpError extends Error {
  constructor(message: string, readonly code: string | null = null, readonly http_status: number | null = null, readonly reason: string | null = null, readonly retry_after: number | null = null) {
    super(message);
  }
}
export const isExpiredOperation = (f: unknown): boolean =>
  f instanceof ReActHttpError && f.code === "operation_conflict" && f.reason === "operation_expired";
export const isConfirmationNotFound = (f: unknown): boolean =>
  f instanceof ReActHttpError && f.http_status === 404 && f.code === "confirmation_not_found";
