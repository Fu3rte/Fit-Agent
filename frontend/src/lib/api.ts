import type {
  AgentStreamHeaders, AttachmentContentWire, CacheObservationListWire, ClientAttemptBody,
  ClientAttemptReceiptWire, ContextStreamWire, CurrentPlanWire, EditRunBody, EntryDetailWire, HistoryEntryWire,
  HistoryRunWire, MemoryPreviewResponseWire, OperationQueryWire, PlanListWire, PlanRecordWire, ProfileResponseWire,
  ProviderStatusWire, ProviderTestWire, ProviderWriteBody, ReActEvent, ReActRunBody,
  RegenerateRunBody, RunSteeringListWire, RunTraceWire, SaveConfirmationOperationWire,
  SaveConfirmationRequestWire, SendRunRepeatWire, SessionContextWire, SessionCreateBody,
  SessionDeleteWire, SessionHistoryWire, SessionListWire, SessionRunListWire, SessionRunWire,
  SessionWire, SpanDetailWire, SteeringBody, SteeringReceiveWire, SteeringWithdrawBody, SteeringWithdrawWire,
  WorkoutListWire, WorkoutRecordWire,
} from "@/lib/contract";
import {
  exactKeys, isObject, nullableUuid, parsePendingProposalReference, parsePlanList,
  parseSaveConfirmationOperation, requireArray, requireEnum, requireMillis, requireUuid,
} from "@/lib/business";
import { ReActHttpError, ReActStreamError, createReActParser, validMessageInput } from "@/features/chat/utils/reactAgent";

export const DISCARD_REASONS = ["completed", "failed", "cancelled", "interrupted"] as const;
export const STOP_REASONS = ["stop", "length", "toolUse", "error", "aborted"] as const;
const HISTORY_ENTRY_KEYS = ["type", "entry_id", "parent_id", "run_id", "created_at"] as const;
const enc = encodeURIComponent;
function fail(msg: string): never { throw new Error(msg); }
const assertObj = (v: unknown, msg: string): Record<string, unknown> => (isObject(v) ? v : fail(msg));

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

async function sessionRequest<T>(
  path: string,
  init: RequestInit,
  parse?: (body: unknown) => T,
): Promise<T> {
  const response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...init });
  if (!response.ok) throw await contractError(response);
  const body: unknown = await response.json();
  return parse ? parse(body) : (body as T);
}

export const createSession = (body: SessionCreateBody, signal?: AbortSignal) =>
  sessionRequest<SessionWire>("/api/sessions", { method: "POST", body: JSON.stringify(body), signal });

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
  if (contentType.includes("application/json")) return (await response.json()) as SendRunRepeatWire;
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

export async function postClientAttempt(body: ClientAttemptBody, keepalive = false): Promise<ClientAttemptReceiptWire> {
  const response = await fetch("/api/agent/client-attempts", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), keepalive,
  });
  if (!response.ok) throw await contractError(response);
  return (await response.json()) as ClientAttemptReceiptWire;
}

export async function submitSteering(runId: string, body: SteeringBody, signal: AbortSignal): Promise<SteeringReceiveWire> {
  if (!validMessageInput(body.message, body.attachments ?? []))
    fail("Steering 必须包含非空白文本或至少一个附件，文本最多 32000 个字符。");
  const response = await fetch(`/api/agent/runs/${enc(runId)}/steering`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal,
  });
  if (!response.ok) throw await contractError(response);
  const received = (await response.json()) as SteeringReceiveWire;
  if (received.run_id !== runId || received.session_id !== body.session_id) fail("Steering 接受响应身份不匹配。");
  return received;
}

export const withdrawSteering = (runId: string, steeringId: string, body: SteeringWithdrawBody, signal?: AbortSignal) =>
  sessionRequest<SteeringWithdrawWire>(
    `/api/agent/runs/${enc(runId)}/steering/${enc(steeringId)}/withdraw`,
    { method: "POST", body: JSON.stringify(body), signal },
  ).then((r) => r.session_id === body.session_id && r.run_id === runId && r.steering_id === steeringId ? r : fail("撤回响应身份不匹配。"));

export const getOperation = (sessionId: string, operationId: string, signal?: AbortSignal) =>
  sessionRequest<OperationQueryWire>(
    `/api/sessions/${enc(sessionId)}/operations/${enc(operationId)}`, { method: "GET", signal },
  ).then((r) => r.session_id === sessionId && r.operation_id === operationId ? r : fail("操作查询身份不匹配。"));

export const getRun = (sessionId: string, runId: string, signal?: AbortSignal) =>
  sessionRequest<SessionRunWire>(
    `/api/sessions/${enc(sessionId)}/runs/${enc(runId)}`, { method: "GET", signal },
  ).then((r) => r.session_id === sessionId && r.run_id === runId ? r : fail("运行查询身份不匹配。"));

function parseHistoryEntry(v: unknown): HistoryEntryWire {
  const r = assertObj(v, "历史节点无效。");
  const type = requireEnum(r.type, ["message", "compaction", "custom_message"] as const, "type");
  const base = {
    entry_id: requireUuid(r.entry_id, "entry_id"),
    parent_id: nullableUuid(r.parent_id, "parent_id"),
    run_id: nullableUuid(r.run_id, "run_id"),
    created_at: requireMillis(r.created_at, "created_at"),
  };
  if (type === "compaction" || type === "custom_message") {
    exactKeys(r, HISTORY_ENTRY_KEYS, "历史节点");
    return { type, ...base };
  }
  exactKeys(r, [...HISTORY_ENTRY_KEYS, "message"], "历史节点");
  return { type, ...base, message: r.message } as HistoryEntryWire;
}

// Client-side graph/lineage invariant check for session history responses
export function parseSessionHistory(sessionId: string, body: unknown): SessionHistoryWire {
  const r = assertObj(body, "会话历史响应无效。");
  const session = assertObj(r.session, "会话响应无效。") as SessionWire;
  if (session.session_id !== sessionId) fail("会话历史身份不匹配。");
  const entries = requireArray(r.entries, "entries").map(parseHistoryEntry);
  const runs = requireArray(r.runs, "runs") as HistoryRunWire[];
  const steering = requireArray(r.steering, "steering") as SessionHistoryWire["steering"];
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
    if (ref.display_entry_id === null) fail("待确认快照展示节点 无效。");
    const disp = nodeOrder(ref.display_entry_id, "toolResult", "待确认快照展示节点");
    if (!(req < src && src < disp)) fail("待确认快照节点时序无效。");
    if (ref.confirmation_entry_id !== null && disp >= confirmationOrder(ref.confirmation_entry_id)) fail("待确认快照确认时序无效。");
  }
  return { session, entries, runs, steering, confirmations, pending_proposals: proposals };
}

export const listSessions = (signal?: AbortSignal) =>
  sessionRequest<SessionListWire>("/api/sessions", { method: "GET", signal });

export const readSessionHistory = (sessionId: string, signal?: AbortSignal) =>
  sessionRequest<SessionHistoryWire>(`/api/sessions/${enc(sessionId)}/history`, { method: "GET", signal }, (b) => parseSessionHistory(sessionId, b));

export const deleteSession = (sessionId: string) =>
  sessionRequest<SessionDeleteWire>(`/api/sessions/${enc(sessionId)}`, { method: "DELETE" }, (b) => {
    const r = assertObj(b, "会话删除响应无效。");
    if (r.deleted !== true) fail("会话删除响应无效。");
    const session_id = requireUuid(r.session_id, "session_id");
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

export const getProfile = (signal?: AbortSignal) =>
  sessionRequest<ProfileResponseWire>("/api/profile", { method: "GET", signal });

export const getMemoryPreview = (limit = 8, signal?: AbortSignal) =>
  sessionRequest<MemoryPreviewResponseWire>(`/api/memory/preview?limit=${limit}`, { method: "GET", cache: "no-store", signal });

interface WorkoutListQuery { date_from?: string; date_to?: string; page?: number; page_size?: number; }
export const listWorkouts = (query: WorkoutListQuery = {}, signal?: AbortSignal) => {
  const params = new URLSearchParams();
  if (query.date_from) params.set("date_from", query.date_from);
  if (query.date_to) params.set("date_to", query.date_to);
  if (query.page !== undefined) params.set("page", String(query.page));
  if (query.page_size !== undefined) params.set("page_size", String(query.page_size));
  const qs = params.toString();
  return sessionRequest<WorkoutListWire>(qs ? `/api/workouts?${qs}` : "/api/workouts", { method: "GET", signal });
};

export const getWorkout = (workoutId: string, signal?: AbortSignal) =>
  sessionRequest<WorkoutRecordWire>(`/api/workouts/${enc(workoutId)}`, { method: "GET", signal });

export const getAttachmentContent = (sessionId: string, attachmentId: string, signal?: AbortSignal) =>
  sessionRequest<AttachmentContentWire>(`/api/sessions/${enc(sessionId)}/attachments/${enc(attachmentId)}`, { method: "GET", signal })
    .then((r) => (r.attachment_id === attachmentId ? r : fail("附件内容身份不匹配。")));

export const listSessionRuns = (sessionId: string, signal?: AbortSignal) =>
  sessionRequest<SessionRunListWire>(`/api/sessions/${enc(sessionId)}/runs`, { method: "GET", signal })
    .then((r) => (r.session_id === sessionId ? r : fail("运行列表会话身份不匹配。")));

export const listRunSteering = (sessionId: string, runId: string, signal?: AbortSignal) =>
  sessionRequest<RunSteeringListWire>(`/api/sessions/${enc(sessionId)}/runs/${enc(runId)}/steering`, { method: "GET", signal })
    .then((r) => (r.session_id === sessionId && r.run_id === runId ? r : fail("输入列表运行身份不匹配。")));

export const getExerciseEquipment = (signal?: AbortSignal) =>
  sessionRequest<Record<string, string>>("/api/exercises/equipment", { method: "GET", signal });

export const getCurrentPlan = (signal?: AbortSignal) =>
  sessionRequest<CurrentPlanWire>("/api/plans/current", { method: "GET", signal });

// Retain parsePlanList for scripts/plan-adjustment-check.mjs regression test
export const listPlans = (signal?: AbortSignal) =>
  sessionRequest<PlanListWire>("/api/plans", { method: "GET", signal }, parsePlanList);

export const getPlan = (planId: string, signal?: AbortSignal) =>
  sessionRequest<PlanRecordWire>(`/api/plans/${enc(planId)}`, { method: "GET", signal });

export const getProvider = (signal?: AbortSignal) =>
  sessionRequest<ProviderStatusWire>("/api/provider", { method: "GET", cache: "no-store", signal });

export const putProvider = (body: ProviderWriteBody) =>
  sessionRequest<ProviderStatusWire>("/api/provider", { method: "PUT", cache: "no-store", body: JSON.stringify(body) });

export const deleteProvider = () =>
  sessionRequest<ProviderStatusWire>("/api/provider", { method: "DELETE", cache: "no-store" });

export const testProvider = (body: ProviderWriteBody) =>
  sessionRequest<ProviderTestWire>("/api/provider/test", { method: "POST", cache: "no-store", body: JSON.stringify(body) });

// Agent Harness observability read-only APIs
export const getSessionContext = (sessionId: string, signal?: AbortSignal) =>
  sessionRequest<SessionContextWire>(`/api/sessions/${enc(sessionId)}/context`, { method: "GET", cache: "no-store", signal })
    .then((r) => (r.session_id === sessionId ? r : fail("上下文快照身份不匹配。")));

export const listCacheObservations = (sessionId: string, runId?: string, signal?: AbortSignal) => {
  const qs = runId ? `?run_id=${enc(runId)}` : "";
  return sessionRequest<CacheObservationListWire>(`/api/sessions/${enc(sessionId)}/cache-observations${qs}`, { method: "GET", cache: "no-store", signal })
    .then((r) => (r.session_id === sessionId ? r : fail("缓存观测会话身份不匹配。")));
};

export const getRunTrace = (sessionId: string, runId: string, signal?: AbortSignal) =>
  sessionRequest<RunTraceWire>(`/api/sessions/${enc(sessionId)}/runs/${enc(runId)}/trace`, { method: "GET", cache: "no-store", signal })
    .then((r) => (r.run.session_id === sessionId && r.run.run_id === runId ? r : fail("运行追踪身份不匹配。")));

export const getEntryDetail = (sessionId: string, entryId: string, signal?: AbortSignal) =>
  sessionRequest<EntryDetailWire>(`/api/sessions/${enc(sessionId)}/entries/${enc(entryId)}/detail`, { method: "GET", cache: "no-store", signal })
    .then((r) => (r.entry_id === entryId ? r : fail("节点详情身份不匹配。")));

export const getContextStream = (sessionId: string, signal?: AbortSignal) =>
  sessionRequest<ContextStreamWire>(`/api/sessions/${enc(sessionId)}/context-stream`, { method: "GET", cache: "no-store", signal })
    .then((r) => (r.session_id === sessionId ? r : fail("上下文流会话身份不匹配。")));

export const getSpanDetail = (sessionId: string, runId: string, spanId: number, signal?: AbortSignal) =>
  sessionRequest<SpanDetailWire>(`/api/sessions/${enc(sessionId)}/runs/${enc(runId)}/spans/${enc(String(spanId))}/detail`, { method: "GET", cache: "no-store", signal })
    .then((r) => (r.session_id === sessionId && r.run_id === runId && r.span_id === spanId ? r : fail("Span 详情身份不匹配。")));
