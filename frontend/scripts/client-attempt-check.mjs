import assert from "node:assert/strict";
import { frame, loadSrc, u } from "./_harness.mjs";

const [ca, ra, { sessionRuns }] = await loadSrc([
  "/src/features/chat/utils/clientAttempt.ts",
  "/src/features/chat/utils/reactAgent.ts",
  "/src/features/chat/utils/sessionRunManager.ts",
]);
const { startClientAttempt, observeFirstText, settleClientAttempt, clientAttemptBody, streamFailureAction, isPermanentAttemptRejection } = ca;
const { createReActParser, applyReActEvent, ReActHttpError, ReActStreamError } = ra;

const [RUN, SESSION, OPERATION, MESSAGE] = [1, 2, 3, 4].map((n) => u(n * 0x11111111));
const UUID4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const parse = (eventName, data) => {
  const events = [];
  createReActParser((item) => events.push(item), RUN).feed(frame(eventName, { run_id: RUN, ...data }));
  assert.equal(events.length, 1);
  return events[0];
};
const roundWith = (text) => {
  const round = { id: OPERATION, run_id: RUN, status: "running", entries: [] };
  const start = parse("message_start", { message_id: MESSAGE, content: [{ content_index: 0, type: "text", text }] });
  const end = parse("message_end", { message_id: MESSAGE, content: [{ content_index: 0, type: "text", text }], stop_reason: "stop", entry_id: MESSAGE, parent_id: null });
  return { round: applyReActEvent(applyReActEvent(round, start), end), start };
};
const catchErr = (fn, msg) => { try { fn(); } catch (e) { return e; } assert.fail(msg); };

const attempt = startClientAttempt(SESSION, OPERATION, 1000);
assert.match(attempt.client_attempt_id, UUID4);
assert.equal(attempt.run_id, null);
assert.equal(attempt.first_text_ms, null);
assert.equal(clientAttemptBody(attempt), null);

const { round, start } = roundWith("你好");
observeFirstText(attempt, start, 1250);
assert.equal(attempt.first_text_ms, 250);
observeFirstText(attempt, start, 1300);
assert.equal(attempt.first_text_ms, 250);

const thinking = startClientAttempt(SESSION, OPERATION, 0);
for (const [ev, data] of [
  ["message_start", { message_id: MESSAGE, content: [{ content_index: 0, type: "thinking", thinking: "内部思考" }] }],
  ["message_start", { message_id: MESSAGE, content: [{ content_index: 0, type: "text", text: "   " }] }],
  ["tool_execution_update", { tool_call_id: "call-1", tool_name: "read_file", content: "工具输出", is_error: false }],
]) {
  observeFirstText(thinking, parse(ev, data), 10);
  assert.equal(thinking.first_text_ms, null);
}

assert.equal(applyReActEvent(round, parse("done", { status: "completed", stop_reason: "stop" })).status, "completed");
assert.equal(settleClientAttempt(attempt, "completed", 1450), true);
assert.deepEqual(clientAttemptBody(attempt), {
  session_id: SESSION, operation_id: OPERATION, run_id: null, client_attempt_id: attempt.client_attempt_id,
  attempt_kind: "send", client_terminal_kind: "completed", client_duration_ms: 450, client_first_text_ms: 250,
});

const failed = startClientAttempt(SESSION, OPERATION, 100);
const errorEvent = parse("error", { status: "failed", code: "execution_failed", message: "运行失败。", tool_call_id: null });
assert.equal(applyReActEvent({ id: OPERATION, run_id: RUN, status: "running", entries: [] }, errorEvent).status, "failed");
assert.equal(settleClientAttempt(failed, errorEvent.data.status, 400), true);
assert.equal(failed.terminal_kind, "failed");

const stopped = startClientAttempt(SESSION, OPERATION, 2000);
assert.equal(settleClientAttempt(stopped, "cancelled", 2250), true);
assert.equal(settleClientAttempt(stopped, "disconnected", 9999), false);
assert.equal(settleClientAttempt(stopped, "unknown", 9999, false), false);
assert.equal(stopped.terminal_kind, "cancelled");
assert.equal(stopped.duration_ms, 250);

const ended = catchErr(() => createReActParser(() => {}, RUN).finish(), "未收到终止事件应抛出错误");
assert.ok(ended instanceof ReActStreamError);
assert.equal(ended.kind, "ended");
assert.deepEqual(streamFailureAction(ended), { report: true, kind: "disconnected" });

const protocol = catchErr(() => parse("done", { status: "failed", stop_reason: "stop" }), "非法终止事件应抛出错误");
for (const [err, expected] of [
  [protocol, { report: true, kind: "unknown" }],
  [new ReActStreamError("protocol", "响应流解码失败。"), { report: true, kind: "unknown" }],
  [new TypeError("fetch failed"), { report: true, kind: "disconnected" }],
  [new ReActHttpError("请求不合法。", "invalid_request", 422), { report: false, kind: null }],
  [new DOMException("aborted", "AbortError"), { report: false, kind: null }],
])
  assert.deepEqual(streamFailureAction(err), expected);

const recovered = startClientAttempt(SESSION, OPERATION, 3000);
observeFirstText(recovered, start, 3100);
assert.equal(settleClientAttempt(recovered, "unknown", 4000, false), true);
assert.equal(recovered.duration_ms, null);
const recoveredBody = clientAttemptBody(recovered);
assert.equal("client_duration_ms" in recoveredBody, false);
assert.equal(recoveredBody.client_first_text_ms, 100);
assert.equal(recoveredBody.client_terminal_kind, "unknown");

const noMeasures = startClientAttempt(SESSION, OPERATION, 5000);
settleClientAttempt(noMeasures, "unknown", 6000, false);
assert.deepEqual(clientAttemptBody(noMeasures), {
  session_id: SESSION, operation_id: OPERATION, run_id: null,
  client_attempt_id: noMeasures.client_attempt_id, attempt_kind: "send", client_terminal_kind: "unknown",
});
const zeros = startClientAttempt(SESSION, OPERATION, 7000);
observeFirstText(zeros, start, 7000);
settleClientAttempt(zeros, "completed", 7000);
assert.equal(clientAttemptBody(zeros).client_duration_ms, 0);
assert.equal(clientAttemptBody(zeros).client_first_text_ms, 0);

for (const [err, expected] of [
  [new ReActHttpError("内容冲突。", "attempt_conflict", 409), true],
  [new ReActHttpError("运行未结束。", "run_not_terminal", 409), false],
  [new ReActHttpError("观测服务暂不可用。", "observation_unavailable", 503), false],
  [new TypeError("fetch failed"), false],
])
  assert.equal(isPermanentAttemptRejection(err), expected);

const requests = [];
const responses = [];
globalThis.fetch = (_input, init) => {
  requests.push(JSON.parse(String(init?.body)));
  return new Promise((resolve) => responses.push(resolve));
};
const respond = (status, body) =>
  responses.shift()(new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } }));
const settle = async (check, label) => {
  for (let turn = 0; turn < 50; turn += 1) {
    if (check()) return;
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.fail(`等待失败：${label}`);
};

const record = sessionRuns.open(SESSION, true);
const raced = startClientAttempt(SESSION, OPERATION, 1000);
settleClientAttempt(raced, "cancelled", 1250);
record.trackAttempt(raced);
record.reportAttempt(raced);
assert.equal(requests.length, 1);
record.confirmAttempts(RUN, OPERATION);
assert.equal(requests.length, 1);
respond(409, { detail: { code: "run_not_terminal", message: "运行尚未取得终态。" } });
await settle(() => requests.length === 2, "在途失败后补报");
assert.deepEqual(requests[1], {
  session_id: SESSION, operation_id: OPERATION, run_id: RUN,
  client_attempt_id: raced.client_attempt_id, attempt_kind: "send",
  client_terminal_kind: "cancelled", client_duration_ms: 250,
});
respond(202, { status: "recorded", observation_id: "0123456789abcdef" });
await settle(() => record.attempts.has(raced.client_attempt_id) === false, "回执释放");
record.dispose();
delete globalThis.fetch;

console.log("PASS: 发送计时、首正文、五类终态、停止、EOF、解析失败、查询恢复分类与回执补报交错正确");
