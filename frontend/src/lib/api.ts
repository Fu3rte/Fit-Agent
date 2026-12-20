import type {
  AgentStreamHeaders, AttachmentContentWire, ClientAttemptBody, ClientAttemptReceiptWire,
  CurrentPlanWire, DiscardReasonWire, EditRunBody, HistoryEntryWire, HistoryRunWire,
  HistorySteeringWire, OperationQueryWire, PlanListWire, PlanRecordWire, ProfileResponseWire,
  ProviderStatusWire, ProviderTestWire, ProviderWriteBody, PublicAssistantContent, PublicMessageWire,
  ReActEvent, ReActRunBody, RegenerateRunBody, RunSteeringItemWire, RunSteeringListWire,
  SaveConfirmationOperationWire, SaveConfirmationRequestWire, SendRunRepeatWire, SessionCreateBody,
  SessionDeleteWire, SessionHistoryWire, SessionListWire, SessionRunListWire, SessionRunWire,
  SessionWire, SteeringBody, SteeringInputWire, SteeringReceiveWire, SteeringStatusWire,
  SteeringWithdrawBody, SteeringWithdrawWire, WorkoutListWire, WorkoutRecordWire,
} from "@/lib/contract";
import {
  exactKeys, isObject, nullableMillis, nullableString, nullableUuid, parseAttachmentContent,
  parseAttachmentWireList, parseCurrentPlan, parsePendingProposalReference, parsePlanList,
  parsePlanRecord, parseProfileResponse, parseProviderStatus, parseProviderTest,
  parseSaveConfirmationOperation, parseWorkoutList, parseWorkoutRecord, requireArray,
  requireBoolean, requireEnum, requireMillis, requireString, requireText, requireUuid,
} from "@/lib/business";
import { ReActHttpError, ReActStreamError, createReActParser, validMessageInput } from "@/features/chat/utils/reactAgent";

const RUN_STATUSES = ["running", "completed", "failed", "cancelled", "interrupted"] as const;
const RUN_STOP_REASONS = ["model_timeout", "tool_timeout", "run_timeout", "cancelled", "slow_consumer", "output_too_large"] as const;
const STEERING_STATUSES = ["pending", "consumed", "withdrawn", "discarded"] as const;
const STEERING_RECEIVE_STATUSES = ["accepted", ...STEERING_STATUSES] as const;
export const DISCARD_REASONS = ["completed", "failed", "cancelled", "interrupted"] as const;
export const STOP_REASONS = ["stop", "length", "toolUse", "error", "aborted"] as const;
const OPERATION_KINDS = ["send", "edit", "regenerate", "steering"] as const;
const HISTORY_ENTRY_KEYS = ["type", "entry_id", "parent_id", "run_id", "created_at"] as const;
const enc = encodeURIComponent;
function fail(msg: string): never { throw new Error(msg); }
const assertObj = (v: unknown, msg: string): Record<string, unknown> => (isObject(v) ? v : fail(msg));
const requireTimestamp = (v: unknown): number => typeof v === "number" && Number.isFinite(v) ? v : fail("timestamp 无效。");

function retryAfterSeconds(response: Response): number | null {
  const raw = response.headers.get("Retry-After");
  if (raw === null || !/^[0-9]+$/.test(raw)) return null;
  const value = Number(raw);
  return Number.isSafeInteger(value) ? value : null;
}

async function contractError(response: Response): Promise<ReActHttpError> {
  const body: unknown = await response.json().catch(() => null);
  const detail = isObject(body) && isObject(body.detail) ? body.detail : null;
  if (detail === null || typeof detail.code !== "string" || typeof detail.message !== "string")
    throw new Error(`响应错误结构无效（${response.status}）。`);
  return new ReActHttpError(
    detail.message, detail.code, response.status,
    typeof detail.reason === "string" ? detail.reason : null, retryAfterSeconds(response),
  );
}

const parseSession = (body: unknown): SessionWire => {
  const r = assertObj(body, "会话响应无效。");
  return {
    session_id: requireUuid(r.session_id, "session_id"), title: requireString(r.title, "title"),
    active_leaf_id: nullableUuid(r.active_leaf_id, "active_leaf_id"),
    created_at: requireMillis(r.created_at, "created_at"), updated_at: requireMillis(r.updated_at, "updated_at"),
  };
};

const parseRun = (body: unknown): SessionRunWire => {
  const r = assertObj(body, "运行响应无效。");
  return {
    session_id: requireUuid(r.session_id, "session_id"), run_id: requireUuid(r.run_id, "run_id"),
    request_entry_id: requireUuid(r.request_entry_id, "request_entry_id"),
    last_entry_id: nullableUuid(r.last_entry_id, "last_entry_id"),
    status: requireEnum(r.status, RUN_STATUSES, "status"), started_at: requireMillis(r.started_at, "started_at"),
    finished_at: nullableMillis(r.finished_at, "finished_at"),
    error_code: nullableString(r.error_code, "error_code"), error_message: nullableString(r.error_message, "error_message"),
    stop_reason: r.stop_reason === null ? null : requireEnum(r.stop_reason, RUN_STOP_REASONS, "stop_reason"),
  };
};

function requireSteeringShape(status: SteeringStatusWire, entryId: string | null, reason: DiscardReasonWire | null): void {
  if (status === "consumed") { if (entryId === null || reason !== null) fail("Steering 消费状态无效。"); return; }
  if (status === "discarded") { if (entryId !== null || reason === null) fail("Steering 丢弃状态无效。"); return; }
  if (entryId !== null || reason !== null) fail("Steering 状态无效。");
}

function parseSteeringIdentity(body: unknown): Omit<SteeringInputWire, "attachments"> {
  const r = assertObj(body, "输入响应无效。");
  const status = requireEnum(r.status, STEERING_STATUSES, "status");
  const entry_id = nullableUuid(r.entry_id, "entry_id");
  const reason = r.reason === null ? null : requireEnum(r.reason, DISCARD_REASONS, "reason");
  requireSteeringShape(status, entry_id, reason);
  return {
    session_id: requireUuid(r.session_id, "session_id"), run_id: requireUuid(r.run_id, "run_id"),
    steering_id: requireUuid(r.steering_id, "steering_id"), status, entry_id, reason,
    created_at: requireMillis(r.created_at, "created_at"), updated_at: requireMillis(r.updated_at, "updated_at"),
  };
}

const parseSteeringInput = (body: unknown): SteeringInputWire => ({
  ...parseSteeringIdentity(body),
  attachments: parseAttachmentWireList(assertObj(body, "输入响应无效。").attachments, "attachments"),
});

const parseSendRunRepeat = (body: unknown): SendRunRepeatWire => {
  const r = assertObj(body, "重复受理响应无效。");
  return {
    operation_id: requireUuid(r.operation_id, "operation_id"), session_id: requireUuid(r.session_id, "session_id"),
    run_id: requireUuid(r.run_id, "run_id"), request_entry_id: requireUuid(r.request_entry_id, "request_entry_id"),
    status: requireEnum(r.status, RUN_STATUSES, "status"),
  };
};

function parseSteeringReceive(body: unknown, runId: string, sessionId: string): SteeringReceiveWire {
  const r = assertObj(body, "Steering 接受响应无效。");
  const received: SteeringReceiveWire = {
    operation_id: requireUuid(r.operation_id, "operation_id"), session_id: requireUuid(r.session_id, "session_id"),
    run_id: requireUuid(r.run_id, "run_id"), steering_id: requireUuid(r.steering_id, "steering_id"),
    created: requireBoolean(r.created, "created"), status: requireEnum(r.status, STEERING_RECEIVE_STATUSES, "status"),
    entry_id: nullableUuid(r.entry_id, "entry_id"),
    reason: r.reason === null ? null : requireEnum(r.reason, DISCARD_REASONS, "reason"),
  };
  if (received.run_id !== runId || received.session_id !== sessionId) fail("Steering 接受响应身份不匹配。");
  if (received.status === "accepted") {
    if (!received.created || received.entry_id !== null || received.reason !== null) fail("Steering 首次受理响应无效。");
  } else {
    if (received.created) fail("Steering 重复受理响应无效。");
    requireSteeringShape(received.status, received.entry_id, received.reason);
  }
  return received;
}

function parseSteeringWithdraw(body: unknown): SteeringWithdrawWire {
  const r = assertObj(body, "撤回响应无效。");
  const result: SteeringWithdrawWire = {
    session_id: requireUuid(r.session_id, "session_id"), run_id: requireUuid(r.run_id, "run_id"),
    steering_id: requireUuid(r.steering_id, "steering_id"),
    status: requireEnum(r.status, ["withdrawn", "discarded"] as const, "status"),
    entry_id: nullableUuid(r.entry_id, "entry_id"),
    reason: r.reason === null ? null : requireEnum(r.reason, DISCARD_REASONS, "reason"),
  };
  requireSteeringShape(result.status, result.entry_id, result.reason);
  return result;
}

function parseOperationQuery(body: unknown): OperationQueryWire {
  const r = assertObj(body, "操作查询响应无效。");
  const operation_id = requireUuid(r.operation_id, "operation_id");
  const session_id = requireUuid(r.session_id, "session_id");
  if (!requireBoolean(r.accepted, "accepted")) {
    if (r.kind !== null || r.run !== null || r.steering !== null) fail("未受理操作响应字段无效。");
    return { operation_id, session_id, accepted: false, kind: null, run: null, steering: null };
  }
  const kind = requireEnum(r.kind, OPERATION_KINDS, "kind");
  if (r.run === null) fail("已受理操作缺少运行对象。");
  const run = parseRun(r.run);
  const steering = kind === "steering" ? parseSteeringInput(r.steering) : null;
  if (kind !== "steering" && r.steering !== null) fail("操作查询响应 steering 字段无效。");
  if (run.session_id !== session_id) fail("操作查询会话身份不匹配。");
  if (steering !== null && (steering.session_id !== session_id || steering.run_id !== run.run_id)) fail("操作查询输入归属无效。");
  return { operation_id, session_id, accepted: true, kind, run, steering };
}

function parseAgentStreamHeaders(response: Response, body: { session_id: string; operation_id: string }): AgentStreamHeaders {
  const h: AgentStreamHeaders = {
    session_id: requireUuid(response.headers.get("X-Session-ID"), "X-Session-ID"),
    operation_id: requireUuid(response.headers.get("X-Operation-ID"), "X-Operation-ID"),
    run_id: requireUuid(response.headers.get("X-Run-ID"), "X-Run-ID"),
    request_entry_id: requireUuid(response.headers.get("X-Request-Entry-ID"), "X-Request-Entry-ID"),
  };
  if (h.session_id !== body.session_id || h.operation_id !== body.operation_id) fail("SSE 响应头与请求身份不一致。");
  return h;
}

async function sessionRequest<T>(path: string, init: RequestInit, parse: (body: unknown) => T): Promise<T> {
  const response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...init });
  if (!response.ok) throw await contractError(response);
  return parse(await response.json());
}

export const createSession = (body: SessionCreateBody, signal?: AbortSignal) =>
  sessionRequest<SessionWire>("/api/sessions", { method: "POST", body: JSON.stringify(body), signal }, parseSession);

export async function runReActStream(
  body: ReActRunBody | EditRunBody | RegenerateRunBody,
  onEvent: (event: ReActEvent) => void,
  signal: AbortSignal,
  onOpen: (headers: AgentStreamHeaders) => void,
  endpoint = "/api/agent/run",
): Promise<SendRunRepeatWire | null> {
  if ("request" in body && !validMessageInput(body.request, body.attachments ?? []))
    fail("消息必须包含非空白文本或至少一个附件，文本最多 32000 个字符。");
  const response = await fetch(endpoint, {
    method: "POST", headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify(body), signal,
  });
  if (!response.ok) throw await contractError(response);
  const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
  if (contentType.includes("application/json")) return parseSendRunRepeat(await response.json());
  if (!contentType.includes("text/event-stream")) fail("响应 Content-Type 无效。");
  if (response.body === null) throw new Error("响应缺少流。");
  const headers = parseAgentStreamHeaders(response, body);
  const reader = response.body.getReader();
  try {
    const decoder = new TextDecoder("utf-8", { fatal: true });
    const decode = (value?: Uint8Array): string => {
      try { return value === undefined ? decoder.decode() : decoder.decode(value, { stream: true }); }
      catch { throw new ReActStreamError("protocol", "响应流解码失败。"); }
    };
    const parser = createReActParser(onEvent, headers.run_id);
    onOpen(headers);
    while (!parser.terminal) {
      const { done, value } = await reader.read();
      if (done) break;
      parser.feed(decode(value));
    }
    if (!parser.terminal) parser.feed(decode());
    parser.finish();
  } finally {
    try { await reader.cancel(); } finally { reader.releaseLock(); }
  }
  return null;
}

function parseClientAttemptReceipt(body: unknown): ClientAttemptReceiptWire {
  const r = assertObj(body, "客户端观测回执无效。");
  const status = requireEnum(r.status, ["recorded", "duplicate", "skipped"] as const, "status");
  const observation_id = requireString(r.observation_id, "observation_id");
  if (!/^[0-9a-f]{16}$/.test(observation_id)) fail("客户端观测身份无效。");
  if (status === "skipped") {
    if (r.reason !== "cloud_unavailable") fail("客户端观测跳过原因无效。");
    return { status, observation_id, reason: "cloud_unavailable" };
  }
  if (r.reason !== undefined) fail("客户端观测回执字段无效。");
  return { status, observation_id };
}

export async function postClientAttempt(body: ClientAttemptBody, keepalive = false): Promise<ClientAttemptReceiptWire> {
  const response = await fetch("/api/agent/client-attempts", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), keepalive,
  });
  if (!response.ok) throw await contractError(response);
  return parseClientAttemptReceipt(await response.json());
}

export async function submitSteering(runId: string, body: SteeringBody, signal: AbortSignal): Promise<SteeringReceiveWire> {
  if (!validMessageInput(body.message, body.attachments)) fail("Steering 必须包含非空白文本或至少一个附件，文本最多 32000 个字符。");
  const response = await fetch(`/api/agent/runs/${enc(runId)}/steering`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal,
  });
  if (!response.ok) throw await contractError(response);
  return parseSteeringReceive(await response.json(), runId, body.session_id);
}

export const withdrawSteering = (runId: string, steeringId: string, body: SteeringWithdrawBody, signal?: AbortSignal) =>
  sessionRequest<SteeringWithdrawWire>(
    `/api/agent/runs/${enc(runId)}/steering/${enc(steeringId)}/withdraw`,
    { method: "POST", body: JSON.stringify(body), signal }, parseSteeringWithdraw,
  ).then((r) => r.session_id === body.session_id && r.run_id === runId && r.steering_id === steeringId ? r : fail("撤回响应身份不匹配。"));

export const getOperation = (sessionId: string, operationId: string, signal?: AbortSignal) =>
  sessionRequest<OperationQueryWire>(
    `/api/sessions/${enc(sessionId)}/operations/${enc(operationId)}`, { method: "GET", signal }, parseOperationQuery,
  ).then((r) => r.session_id === sessionId && r.operation_id === operationId ? r : fail("操作查询身份不匹配。"));

export const getRun = (sessionId: string, runId: string, signal?: AbortSignal) =>
  sessionRequest<SessionRunWire>(
    `/api/sessions/${enc(sessionId)}/runs/${enc(runId)}`, { method: "GET", signal }, parseRun,
  ).then((r) => r.session_id === sessionId && r.run_id === runId ? r : fail("运行查询身份不匹配。"));

function parseAssistantContent(v: unknown): PublicAssistantContent {
  if (!isObject(v) || !Number.isSafeInteger(v.content_index) || (v.content_index as number) < 0) fail("助手内容块无效。");
  const content_index = v.content_index as number;
  if (v.type === "text" && typeof v.text === "string") return { content_index, type: "text", text: v.text };
  if (v.type === "thinking" && typeof v.thinking === "string") return { content_index, type: "thinking", thinking: v.thinking };
  if (v.type === "tool_call" && typeof v.tool_call_id === "string" && v.tool_call_id !== "" && typeof v.name === "string" && v.name !== "" && isObject(v.arguments))
    return { content_index, type: "tool_call", tool_call_id: v.tool_call_id, name: v.name, arguments: v.arguments };
  return fail("助手内容块字段无效。");
}

function parseAssistantContentList(v: unknown): PublicAssistantContent[] {
  const list = requireArray(v, "content").map(parseAssistantContent);
  let prev = -1;
  for (const b of list) { if (b.content_index <= prev) fail("助手内容块下标无效。"); prev = b.content_index; }
  return list;
}

function parsePublicMessage(v: unknown): PublicMessageWire {
  const r = assertObj(v, "历史消息无效。");
  if (r.role === "system") return { role: "system" };
  if (r.role === "user") return { role: "user", text: requireText(r.text, "text"), timestamp: requireTimestamp(r.timestamp), attachments: parseAttachmentWireList(r.attachments, "attachments") };
  if (r.role === "assistant") return { role: "assistant", content: parseAssistantContentList(r.content), stop_reason: requireEnum(r.stop_reason, STOP_REASONS, "stop_reason"), timestamp: requireTimestamp(r.timestamp) };
  if (r.role === "toolResult") {
    if (typeof r.content !== "string") fail("历史工具结果无效。");
    return { role: "toolResult", tool_call_id: requireString(r.tool_call_id, "tool_call_id"), tool_name: requireString(r.tool_name, "tool_name"), content: r.content, is_error: requireBoolean(r.is_error, "is_error"), timestamp: requireTimestamp(r.timestamp) };
  }
  return fail("历史消息角色无效。");
}

function parseHistoryEntry(v: unknown): HistoryEntryWire {
  const r = assertObj(v, "历史节点无效。");
  const type = requireEnum(r.type, ["message", "compaction", "custom_message"] as const, "type");
  const base = { entry_id: requireUuid(r.entry_id, "entry_id"), parent_id: nullableUuid(r.parent_id, "parent_id"), run_id: nullableUuid(r.run_id, "run_id"), created_at: requireMillis(r.created_at, "created_at") };
  if (type === "compaction" || type === "custom_message") { exactKeys(r, HISTORY_ENTRY_KEYS, "历史节点"); return { type, ...base }; }
  exactKeys(r, [...HISTORY_ENTRY_KEYS, "message"], "历史节点");
  return { type, ...base, message: parsePublicMessage(r.message) };
}

const parseSteeringText = (v: unknown): RunSteeringItemWire => {
  const identity = parseSteeringIdentity(v);
  const r = assertObj(v, "输入响应无效。");
  return { ...identity, text: requireText(r.text, "text"), timestamp: requireTimestamp(r.timestamp) };
};
const parseHistorySteering = (v: unknown): HistorySteeringWire => ({
  ...parseSteeringText(v),
  attachments: parseAttachmentWireList(assertObj(v, "输入响应无效。").attachments, "attachments"),
});

function parseSessionList(body: unknown): SessionListWire {
  const sessions = requireArray(assertObj(body, "会话列表响应无效。").sessions, "sessions").map(parseSession);
  if (new Set(sessions.map((s) => s.session_id)).size !== sessions.length) fail("会话列表身份重复。");
  return { sessions };
}

export function parseSessionHistory(sessionId: string, body: unknown): SessionHistoryWire {
  const r = assertObj(body, "会话历史响应无效。");
  const session = parseSession(r.session);
  if (session.session_id !== sessionId) fail("会话历史身份不匹配。");
  const entries = requireArray(r.entries, "entries").map(parseHistoryEntry);
  const runs = requireArray(r.runs, "runs").map(parseRun);
  const steering = requireArray(r.steering, "steering").map(parseHistorySteering);
  const confirmations = requireArray(r.confirmations, "confirmations").map(parseSaveConfirmationOperation);
  const proposals = requireArray(r.pending_proposals, "pending_proposals").map(parsePendingProposalReference);

  const nodes = new Map<string, HistoryEntryWire>();
  const order = new Map<string, number>();
  entries.forEach((e, i) => {
    if (nodes.has(e.entry_id)) fail("历史节点身份重复。");
    if (e.parent_id !== (i === 0 ? null : entries[i - 1].entry_id)) fail("历史分支链无效。");
    nodes.set(e.entry_id, e); order.set(e.entry_id, i);
  });
  if (session.active_leaf_id === null) {
    if (entries.length || runs.length || steering.length || confirmations.length || proposals.length) fail("空分支历史无效。");
  } else if (entries.at(-1)?.entry_id !== session.active_leaf_id) fail("历史叶节点不匹配。");

  const runsById = new Map<string, HistoryRunWire>();
  for (const run of runs) {
    if (run.session_id !== sessionId || runsById.has(run.run_id)) fail("历史运行归属无效。");
    runsById.set(run.run_id, run);
    const req = nodes.get(run.request_entry_id);
    if (req?.type !== "message" || req.message.role !== "user") fail("历史运行请求节点无效。");
    if (run.last_entry_id !== null && nodes.get(run.last_entry_id)?.run_id !== run.run_id) fail("历史运行末节点无效。");
  }
  for (const e of entries) if (e.run_id !== null && !runsById.has(e.run_id)) fail("历史节点运行归属无效。");

  const steeringIds = new Set<string>();
  for (const s of steering) {
    if (s.session_id !== sessionId || steeringIds.has(s.steering_id)) fail("历史输入归属无效。");
    steeringIds.add(s.steering_id);
    if (!runsById.has(s.run_id)) fail("历史输入目标运行无效。");
    if (s.status === "consumed") {
      const n = nodes.get(s.entry_id as string);
      if (n?.type !== "message" || n.message.role !== "user" || n.run_id !== s.run_id) fail("历史消费节点无效。");
    }
  }

  const nodeOrder = (id: string, role: string, field: string) => {
    const n = nodes.get(id);
    return n?.type === "message" && n.message.role === role ? (order.get(id) as number) : fail(`${field} 无效。`);
  };
  const confirmationOrder = (id: string) => {
    const at = nodeOrder(id, "user", "确认节点");
    return nodes.get(id)?.run_id === null ? at : fail("确认节点 无效。");
  };

  const opIds = new Set<string>();
  for (const op of confirmations) {
    if (op.session_id !== sessionId) fail("确认操作归属无效。");
    if (opIds.has(op.operation_id)) fail("确认操作身份重复。");
    opIds.add(op.operation_id);
    if (nodeOrder(op.display_entry_id, "toolResult", "确认展示节点") >= confirmationOrder(op.confirmation_entry_id))
      fail("确认节点未晚于完整展示。");
  }

  const propIds = new Set<string>();
  for (const ref of proposals) {
    if (propIds.has(ref.proposal_id)) fail("待确认快照标识重复。");
    propIds.add(ref.proposal_id);
    const req = nodeOrder(ref.request_entry_id, "user", "待确认快照请求节点");
    const src = nodeOrder(ref.source_entry_id, "assistant", "待确认快照来源节点");
    const disp = nodeOrder(ref.display_entry_id, "toolResult", "待确认快照展示节点");
    if (!(req < src && src < disp)) fail("待确认快照节点时序无效。");
    if (ref.confirmation_entry_id !== null && disp >= confirmationOrder(ref.confirmation_entry_id)) fail("待确认快照确认时序无效。");
  }
  return { session, entries, runs, steering, confirmations, pending_proposals: proposals };
}

export const listSessions = (signal?: AbortSignal) => sessionRequest<SessionListWire>("/api/sessions", { method: "GET", signal }, parseSessionList);
export const readSessionHistory = (sessionId: string, signal?: AbortSignal) =>
  sessionRequest<SessionHistoryWire>(`/api/sessions/${enc(sessionId)}/history`, { method: "GET", signal }, (b) => parseSessionHistory(sessionId, b));
export const deleteSession = (sessionId: string) =>
  sessionRequest<SessionDeleteWire>(`/api/sessions/${enc(sessionId)}`, { method: "DELETE" }, (b) => {
    if (!isObject(b) || b.deleted !== true) fail("会话删除响应无效。");
    const session_id = requireUuid(b.session_id, "session_id");
    return session_id === sessionId ? { session_id, deleted: true } : fail("会话删除响应身份不匹配。");
  });

async function fetchConfirmationOp(url: string, init: RequestInit, sessionId: string, opId: string, statuses: readonly number[]): Promise<SaveConfirmationOperationWire> {
  const response = await fetch(url, init);
  if (!response.ok) throw await contractError(response);
  if (!statuses.includes(response.status)) fail(statuses.length === 1 ? "确认状态查询状态码无效。" : "确认响应状态码无效。");
  const op = parseSaveConfirmationOperation(await response.json());
  if (op.session_id !== sessionId || op.operation_id !== opId) fail(statuses.length === 1 ? "确认状态查询响应身份不匹配。" : "确认响应身份不匹配。");
  if (statuses.length > 1) {
    if (response.status === 200 && op.status !== "saved") fail("确认响应状态与 HTTP 200 不匹配。");
    if (response.status === 202 && op.status !== "processing") fail("确认响应状态与 HTTP 202 不匹配。");
  }
  return op;
}

export const postSaveConfirmation = (sessionId: string, body: SaveConfirmationRequestWire, signal?: AbortSignal) =>
  fetchConfirmationOp(`/api/sessions/${enc(sessionId)}/confirmations`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal }, sessionId, body.operation_id, [200, 202]);
export const getSaveConfirmation = (sessionId: string, operationId: string, signal?: AbortSignal) =>
  fetchConfirmationOp(`/api/sessions/${enc(sessionId)}/confirmations/${enc(operationId)}`, { method: "GET", signal }, sessionId, operationId, [200]);

export const getProfile = (signal?: AbortSignal) => sessionRequest<ProfileResponseWire>("/api/profile", { method: "GET", signal }, parseProfileResponse);
export interface WorkoutListQuery { date_from?: string; date_to?: string; page?: number; page_size?: number; }
export const listWorkouts = (query: WorkoutListQuery = {}, signal?: AbortSignal) => {
  const params = new URLSearchParams();
  if (query.date_from) params.set("date_from", query.date_from);
  if (query.date_to) params.set("date_to", query.date_to);
  if (query.page !== undefined) params.set("page", String(query.page));
  if (query.page_size !== undefined) params.set("page_size", String(query.page_size));
  const qs = params.toString();
  return sessionRequest<WorkoutListWire>(qs ? `/api/workouts?${qs}` : "/api/workouts", { method: "GET", signal }, parseWorkoutList);
};
export const getWorkout = (workoutId: string, signal?: AbortSignal) =>
  sessionRequest<WorkoutRecordWire>(`/api/workouts/${enc(workoutId)}`, { method: "GET", signal }, parseWorkoutRecord);
export const getAttachmentContent = (sessionId: string, attachmentId: string, signal?: AbortSignal) =>
  sessionRequest<AttachmentContentWire>(`/api/sessions/${enc(sessionId)}/attachments/${enc(attachmentId)}`, { method: "GET", signal }, parseAttachmentContent)
    .then((r) => (r.attachment_id === attachmentId ? r : fail("附件内容身份不匹配。")));

export function parseSessionRunList(sessionId: string, body: unknown): SessionRunListWire {
  const r = assertObj(body, "运行列表响应无效。");
  const session_id = requireUuid(r.session_id, "session_id");
  if (session_id !== sessionId) fail("运行列表会话身份不匹配。");
  const runs = requireArray(r.runs, "runs").map(parseRun);
  if (runs.some((x) => x.session_id !== sessionId)) fail("运行列表项会话身份不匹配。");
  return { session_id, runs };
}

export function parseRunSteeringList(sessionId: string, runId: string, body: unknown): RunSteeringListWire {
  const r = assertObj(body, "输入列表响应无效。");
  const session_id = requireUuid(r.session_id, "session_id");
  const run_id = requireUuid(r.run_id, "run_id");
  if (session_id !== sessionId || run_id !== runId) fail("输入列表运行身份不匹配。");
  const steering = requireArray(r.steering, "steering").map(parseSteeringText);
  if (steering.some((x) => x.session_id !== sessionId || x.run_id !== runId)) fail("输入列表项身份不匹配。");
  for (const item of steering) requireMillis(item.timestamp, "timestamp");
  return { session_id, run_id, steering };
}

export const listSessionRuns = (sessionId: string, signal?: AbortSignal) =>
  sessionRequest<SessionRunListWire>(`/api/sessions/${enc(sessionId)}/runs`, { method: "GET", signal }, (b) => parseSessionRunList(sessionId, b));
export const listRunSteering = (sessionId: string, runId: string, signal?: AbortSignal) =>
  sessionRequest<RunSteeringListWire>(`/api/sessions/${enc(sessionId)}/runs/${enc(runId)}/steering`, { method: "GET", signal }, (b) => parseRunSteeringList(sessionId, runId, b));

export const getExerciseEquipment = (signal?: AbortSignal) =>
  sessionRequest("/api/exercises/equipment", { method: "GET", signal }, (body): Record<string, string> => {
    const r = assertObj(body, "动作器械目录无效。");
    return Object.fromEntries(Object.entries(r).map(([id, eq]) => [/^[0-9]{4}$/.test(id) ? id : fail("动作目录 ID 无效。"), requireString(eq, "equipment")]));
  });
export const getCurrentPlan = (signal?: AbortSignal) => sessionRequest<CurrentPlanWire>("/api/plans/current", { method: "GET", signal }, parseCurrentPlan);
export const listPlans = (signal?: AbortSignal) => sessionRequest<PlanListWire>("/api/plans", { method: "GET", signal }, parsePlanList);
export const getPlan = (planId: string, signal?: AbortSignal) => sessionRequest<PlanRecordWire>(`/api/plans/${enc(planId)}`, { method: "GET", signal }, parsePlanRecord);

export const getProvider = (signal?: AbortSignal) => sessionRequest<ProviderStatusWire>("/api/provider", { method: "GET", cache: "no-store", signal }, parseProviderStatus);
export const putProvider = (body: ProviderWriteBody) => sessionRequest<ProviderStatusWire>("/api/provider", { method: "PUT", cache: "no-store", body: JSON.stringify(body) }, parseProviderStatus);
export const deleteProvider = () => sessionRequest<ProviderStatusWire>("/api/provider", { method: "DELETE", cache: "no-store" }, parseProviderStatus);
export const testProvider = (body: ProviderWriteBody) => sessionRequest<ProviderTestWire>("/api/provider/test", { method: "POST", cache: "no-store", body: JSON.stringify(body) }, parseProviderTest);
