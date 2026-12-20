import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import http from "node:http";
import { setTimeout as delay } from "node:timers/promises";
import { PROVIDER_FIXTURE, frame, loadSrc, makeHistory, makeProfile, makeRun, resetTempStorage, textBlock, u } from "./_harness.mjs";

resetTempStorage("../temp/stability-task4");
const [api, reactAgent, sessionHistory, confirmations, manager, { queryClient, PROVIDER_QUERY_KEY }, { renderTranscript, primeEquipment }] =
  await loadSrc([
    "/src/lib/api.ts", "/src/features/chat/utils/reactAgent.ts", "/src/features/chat/utils/sessionHistory.ts",
    "/src/features/chat/utils/confirmations.ts", "/src/features/chat/utils/sessionRunManager.ts",
    "/src/lib/query.ts", "/scripts/confirmation-display-tree.tsx",
  ]);
primeEquipment();
queryClient.setQueryData(PROVIDER_QUERY_KEY, { ...PROVIDER_FIXTURE });

const profilePayload = makeProfile();
const [proposalId, displayEntryId, requestEntryId, sourceEntryId, confirmationEntryId] = [0x801, 0x802, 0x803, 0x804, 0x805].map(u);
const proposal = { proposal_id: proposalId, profile_id: 1, base_profile_version: null, payload: profilePayload };
const profileResult = { proposal_id: proposalId, profile_id: 1, version: 1, content: profilePayload, saved_at: 1_700_000_000_000 };
const runObject = (sessionId, runId, overrides = {}) => makeRun(sessionId, runId, requestEntryId, overrides);
const emptyHistory = (sessionId) => makeHistory(sessionId);
const savedConfirmation = (sessionId, operationId) => ({
  session_id: sessionId, operation_id: operationId, business_kind: "profile", proposal_id: proposalId,
  display_entry_id: displayEntryId, confirmation_entry_id: confirmationEntryId, status: "saved",
  result: profileResult, error: null, created_at: 1_700_000_000_010, updated_at: 1_700_000_000_011,
});
function proposalHistory(sessionId, savedOperation) {
  const completedRunId = u(0x901);
  const entries = [
    { type: "message", entry_id: requestEntryId, parent_id: null, run_id: null, created_at: 1, message: { role: "user", text: "更新我的画像", timestamp: 1, attachments: [] } },
    { type: "message", entry_id: sourceEntryId, parent_id: requestEntryId, run_id: completedRunId, created_at: 2, message: { role: "assistant", content: [{ content_index: 0, type: "tool_call", tool_call_id: u(0x902), name: reactAgent.PREPARE_PROFILE, arguments: {} }], stop_reason: "toolUse", timestamp: 2 } },
    { type: "message", entry_id: displayEntryId, parent_id: sourceEntryId, run_id: completedRunId, created_at: 3, message: { role: "toolResult", tool_call_id: u(0x902), tool_name: reactAgent.PREPARE_PROFILE, content: JSON.stringify(proposal), is_error: false, timestamp: 3 } },
  ];
  if (savedOperation !== null)
    entries.push({ type: "message", entry_id: confirmationEntryId, parent_id: displayEntryId, run_id: null, created_at: 4, message: { role: "user", text: "确认保存画像", timestamp: 4, attachments: [] } });
  return {
    session: { session_id: sessionId, title: "stability", active_leaf_id: savedOperation === null ? displayEntryId : confirmationEntryId, created_at: 1_700_000_000_000, updated_at: 1_700_000_000_001 },
    entries,
    runs: [runObject(sessionId, completedRunId, { status: "completed", request_entry_id: requestEntryId, last_entry_id: displayEntryId, finished_at: 1_700_000_000_999 })],
    steering: [],
    confirmations: savedOperation === null ? [] : [savedOperation],
    pending_proposals: savedOperation === null ? [{ business_kind: "profile", proposal_id: proposalId, status: "pending", request_entry_id: requestEntryId, source_entry_id: sourceEntryId, display_entry_id: displayEntryId, confirmation_entry_id: null }] : [],
  };
}

let current = null;
const server = http.createServer(async (request, response) => {
  const url = new URL(request.url, "http://127.0.0.1");
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  const body = chunks.length > 0 ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : null;
  assert.notEqual(current, null, "请求没有对应的测试场景");
  const rec = { method: request.method, path: url.pathname, headers: request.headers, body };
  current.requests.push(rec);
  try { await current.handle(request, response, url, body, rec); } catch (failure) { response.destroy(failure); }
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const base = `http://127.0.0.1:${server.address().port}`;
const nativeFetch = globalThis.fetch;
globalThis.fetch = (input, init) => nativeFetch(typeof input === "string" || input instanceof URL ? new URL(String(input), base) : input, init);

const json = (response, status, body, headers = {}) => { response.writeHead(status, { "Content-Type": "application/json", ...headers }); response.end(JSON.stringify(body)); };
const detailObj = (code, message, extra = {}) => ({ detail: { code, message, ...extra } });
const sseHeaders = (sessionId, operationId, runId, reqEntry) => ({
  "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
  "X-Session-ID": sessionId, "X-Operation-ID": operationId, "X-Run-ID": runId, "X-Request-Entry-ID": reqEntry,
});
const useScenario = (handle) => (current = { requests: [], handle });
let debugView = null;
const waitFor = async (predicate, label, timeout = 10_000) => {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) { if (predicate()) return; await delay(20); }
  assert.fail(`等待超时：${label}\n请求：${JSON.stringify(current?.requests ?? [])}\n视图：${JSON.stringify(debugView?.() ?? null)}`);
};
const openRecord = (sessionId) => {
  const record = manager.sessionRuns.open(sessionId, false);
  debugView = () => record.snapshot();
  record.mount(false);
  return record;
};
const operationsRoundId = (view) => view.operations.find((item) => item.kind !== "steering")?.operation_id ?? null;
const passed = [];
const verify = (name) => { passed.push(name); console.log(`PASS: ${name}`); };

try {
  // 1. 429 / 503 准入错误与安全展示
  {
    const sessionId = randomUUID();
    let admission = "rate_limited";
    const scenario = useScenario((req, res, url) => {
      if (url.pathname.endsWith("/history")) return json(res, 200, emptyHistory(sessionId));
      if (url.pathname === "/api/agent/run") {
        if (admission === "rate_limited")
          return json(res, 429, { detail: { code: "rate_limited", message: "请求过于频繁，请稍后重试。" }, api_key: "sk-live-secret", upstream: "UPSTREAM_SECRET_BODY" }, { "Retry-After": "7" });
        if (admission === "capacity_exceeded") return json(res, 503, detailObj("capacity_exceeded", "当前已有任务执行中，请稍后重试。"));
        return json(res, 503, detailObj("service_unavailable", "服务正在恢复，暂不接受新运行。"));
      }
      throw new Error(`未安排：${req.method} ${url.pathname}`);
    });
    const record = openRecord(sessionId);
    await waitFor(() => record.snapshot().history === "loaded", "历史加载");
    assert.equal(record.snapshot().ready, true);
    await record.send("第一次", []);
    await waitFor(() => record.snapshot().ready, "429 拒绝后释放占用");
    assert.match(record.snapshot().error, /7 秒后可重试/);
    assert.doesNotMatch(record.snapshot().error, /sk-live-secret|UPSTREAM_SECRET_BODY/);
    assert.equal(record.snapshot().operations.length, 0);
    admission = "capacity_exceeded";
    await record.send("第二次", []);
    await waitFor(() => record.snapshot().ready, "容量拒绝后释放占用");
    assert.equal(record.snapshot().error, "当前已有任务执行中，请稍后重试。");
    assert.equal(record.snapshot().operations.length, 0);
    admission = "service_unavailable";
    await record.send("第三次", []);
    await waitFor(() => record.snapshot().ready, "故障封闭反馈");
    assert.equal(record.snapshot().error, "服务正在恢复，暂不接受新运行。");
    assert.equal(record.snapshot().operations.length, 0);
    assert.equal(scenario.requests.filter((i) => i.path === "/api/agent/run").length, 3);
    manager.sessionRuns.discard(sessionId);
    verify("429 Retry-After、503 capacity_exceeded 与 service_unavailable 安全展示");
  }

  // 2. 取消后保持“正在停止”，查询到终态才结束
  {
    const sessionId = randomUUID(), runId = randomUUID();
    let runPolls = 0;
    const scenario = useScenario((req, res, url, body) => {
      if (url.pathname.endsWith("/history")) return json(res, 200, emptyHistory(sessionId));
      if (url.pathname === "/api/agent/run") { res.writeHead(200, sseHeaders(sessionId, body.operation_id, runId, requestEntryId)); res.write(": keep-alive\n\n"); return; }
      if (url.pathname === `/api/sessions/${sessionId}/runs/${runId}`)
        return json(res, 200, ++runPolls === 1 ? runObject(sessionId, runId) : runObject(sessionId, runId, { status: "cancelled", stop_reason: "cancelled", error_code: "cancelled", error_message: "执行已取消。" }));
      throw new Error(`未安排：${req.method} ${url.pathname}`);
    });
    const record = openRecord(sessionId);
    await waitFor(() => record.snapshot().history === "loaded", "历史加载");
    assert.equal(await record.send("开始执行", []), true);
    await waitFor(() => record.snapshot().operations.some((i) => i.run_id === runId), "运行身份绑定");
    record.stop();
    const stopping = record.snapshot();
    assert.equal(stopping.stoppingRoundId, operationsRoundId(stopping));
    assert.equal(stopping.busy, false);
    assert.equal(stopping.ready, false);
    assert.equal(stopping.rounds.at(-1).status, "running");
    assert.equal(await record.send("停止中的追加", []), false);
    await waitFor(() => runPolls >= 2, "运行查询到终态");
    await waitFor(() => record.snapshot().stoppingRoundId === null && record.snapshot().rounds.at(-1).status === "cancelled", "取消终态结束等待");
    assert.equal(record.snapshot().rounds.at(-1).error, "执行已取消。");
    assert.equal(scenario.requests.filter((i) => i.path === "/api/agent/run").length, 1);
    assert.equal(scenario.requests.filter((i) => i.path.includes("/steering")).length, 0);
    manager.sessionRuns.discard(sessionId);
    verify("取消后显示正在停止，持久化 cancelled 终态后才恢复交互");
  }

  // 2b. 停止等待期间迟到的 Steering 拒绝不解除取消等待
  {
    const sessionId = randomUUID(), runId = randomUUID();
    let runPolls = 0, runFinished = false, pendingSteering = null;
    const cancelledHistory = {
      session: { session_id: sessionId, title: "stability", active_leaf_id: requestEntryId, created_at: 1_700_000_000_000, updated_at: 1_700_000_000_001 },
      entries: [{ type: "message", entry_id: requestEntryId, parent_id: null, run_id: null, created_at: 1, message: { role: "user", text: "开始执行", timestamp: 1, attachments: [] } }],
      runs: [runObject(sessionId, runId, { status: "cancelled", stop_reason: "cancelled", error_code: "cancelled", error_message: "执行已取消。" })],
      steering: [], confirmations: [], pending_proposals: [],
    };
    const scenario = useScenario((req, res, url, body) => {
      if (url.pathname.endsWith("/history")) return json(res, 200, runFinished ? cancelledHistory : emptyHistory(sessionId));
      if (url.pathname === "/api/agent/run") { res.writeHead(200, sseHeaders(sessionId, body.operation_id, runId, requestEntryId)); res.write(": keep-alive\n\n"); return; }
      if (url.pathname === `/api/agent/runs/${runId}/steering`) { pendingSteering = res; return; }
      if (url.pathname === `/api/sessions/${sessionId}/runs/${runId}`) {
        runPolls += 1;
        return json(res, 200, runFinished ? runObject(sessionId, runId, { status: "cancelled", stop_reason: "cancelled", error_code: "cancelled", error_message: "执行已取消。" }) : runObject(sessionId, runId));
      }
      throw new Error(`未安排：${req.method} ${url.pathname}`);
    });
    const record = openRecord(sessionId);
    await waitFor(() => record.snapshot().history === "loaded", "历史加载");
    assert.equal(await record.send("开始执行", []), true);
    await waitFor(() => record.snapshot().operations.some((i) => i.run_id === runId), "运行身份绑定");
    const steeringResult = record.send("迟到的追加", []);
    await waitFor(() => pendingSteering !== null, "Steering 请求到达");
    record.stop();
    const stoppingRoundId = operationsRoundId(record.snapshot());
    assert.equal(record.snapshot().stoppingRoundId, stoppingRoundId);
    assert.equal(record.snapshot().ready, false);
    assert.equal(record.snapshot().rounds.at(-1).status, "running");
    await waitFor(() => runPolls >= 1, "停止后运行查询仍在 running");
    await delay(100);
    assert.equal(record.snapshot().rounds.at(-1).status, "running");
    json(pendingSteering, 409, detailObj("run_closed", "运行已关闭。"));
    pendingSteering = null;
    assert.equal(await steeringResult, false);
    const afterReject = record.snapshot();
    assert.equal(afterReject.stoppingRoundId, stoppingRoundId);
    assert.equal(afterReject.ready, false);
    assert.equal(afterReject.rounds.at(-1).status, "running");
    assert.equal(afterReject.operations.some((i) => i.kind === "steering"), false);
    runFinished = true;
    await waitFor(() => record.snapshot().stoppingRoundId === null && record.snapshot().rounds.at(-1).status === "cancelled" && record.snapshot().ready, "持久化终态结束后恢复交互");
    assert.equal(record.snapshot().rounds.at(-1).error, "执行已取消。");
    assert.equal(scenario.requests.filter((i) => i.path.includes("/steering")).length, 1);
    manager.sessionRuns.discard(sessionId);
    verify("停止等待中迟到的 Steering 拒绝保留取消等待，持久化终态后恢复交互");
  }

  // 3. SSE 无终态 EOF，按已知 run_id 找回结果
  {
    const sessionId = randomUUID(), runId = randomUUID(), messageId = randomUUID();
    let runPolls = 0;
    const scenario = useScenario((req, res, url, body) => {
      if (url.pathname.endsWith("/history")) return json(res, 200, emptyHistory(sessionId));
      if (url.pathname === "/api/agent/run") {
        res.writeHead(200, sseHeaders(sessionId, body.operation_id, runId, requestEntryId));
        res.write(frame("message_start", { run_id: runId, message_id: messageId, content: [] }));
        res.end();
        return;
      }
      if (url.pathname === `/api/sessions/${sessionId}/runs/${runId}`) {
        runPolls += 1;
        return json(res, 200, runObject(sessionId, runId, { status: "completed", last_entry_id: messageId }));
      }
      throw new Error(`未安排：${req.method} ${url.pathname}`);
    });
    const record = openRecord(sessionId);
    await waitFor(() => record.snapshot().history === "loaded", "历史加载");
    await record.send("断流检查", []);
    await waitFor(() => record.snapshot().rounds.at(-1)?.status === "completed", "按 run_id 找回完成终态");
    assert.ok(runPolls >= 1);
    assert.equal(scenario.requests.filter((i) => i.path.includes("/operations/")).length, 0);
    manager.sessionRuns.discard(sessionId);
    verify("SSE 无 done/error EOF 时按原 run_id 查询持久化终态");
  }

  // 4. 响应头丢失、accepted=false 后迟到受理、查询失败恢复
  {
    const sessionId = randomUUID(), runId = randomUUID();
    let operationPolls = 0;
    const scenario = useScenario((req, res, url, body) => {
      if (url.pathname.endsWith("/history")) return json(res, 200, emptyHistory(sessionId));
      if (url.pathname === "/api/agent/run") {
        res.writeHead(200, { "Content-Type": "text/event-stream", "X-Session-ID": sessionId, "X-Operation-ID": body.operation_id, "X-Request-Entry-ID": requestEntryId });
        res.end();
        return;
      }
      if (url.pathname.startsWith(`/api/sessions/${sessionId}/operations/`)) {
        const pathOpId = url.pathname.split("/").at(-1);
        operationPolls += 1;
        if (operationPolls === 1) return json(res, 500, detailObj("internal_error", "查询暂时失败。"));
        if (operationPolls === 2) return json(res, 200, { operation_id: pathOpId, session_id: sessionId, accepted: false, kind: null, run: null, steering: null });
        return json(res, 200, { operation_id: pathOpId, session_id: sessionId, accepted: true, kind: "send", run: runObject(sessionId, runId), steering: null });
      }
      if (url.pathname === `/api/sessions/${sessionId}/runs/${runId}`) return json(res, 200, runObject(sessionId, runId, { status: "completed" }));
      throw new Error(`未安排：${req.method} ${url.pathname}`);
    });
    const record = openRecord(sessionId);
    await waitFor(() => record.snapshot().history === "loaded", "历史加载");
    await record.send("响应头丢失", []);
    await waitFor(() => record.snapshot().operations.length === 1, "保留原操作身份");
    const operation = record.snapshot().operations[0], roundId = record.snapshot().rounds.at(-1).id;
    for (let i = 0; i < 4; i += 1) record.confirmOperation(roundId, operation);
    await waitFor(() => record.snapshot().rounds.at(-1)?.status === "completed", "迟到受理后收敛终态", 20_000);
    assert.equal(operationPolls, 3);
    assert.equal(scenario.requests.filter((i) => i.path === "/api/agent/run").length, 1);
    assert.equal(scenario.requests.filter((i) => i.path.includes("/confirmations")).length, 0);
    assert.ok(scenario.requests.filter((i) => i.path.includes("/operations/")).every((i) => i.path.endsWith(operation.operation_id)));
    await delay(2_500);
    assert.equal(operationPolls, 3);
    manager.sessionRuns.discard(sessionId);
    verify("响应头丢失、accepted=false 与查询失败均按原 operation_id 有界恢复");
  }

  // 4b. 运行查询 404 且原操作已受理仍 running 时保留退避
  {
    const sessionId = randomUUID(), runId = randomUUID();
    let runPolls = 0, operationPolls = 0, firstRunAt = null, secondRunAt = null;
    const scenario = useScenario((req, res, url, body) => {
      if (url.pathname.endsWith("/history")) return json(res, 200, emptyHistory(sessionId));
      if (url.pathname === "/api/agent/run") { res.writeHead(200, sseHeaders(sessionId, body.operation_id, runId, requestEntryId)); res.end(": heartbeat\n\n"); return; }
      if (url.pathname === `/api/sessions/${sessionId}/runs/${runId}`) {
        if (++runPolls === 1) { firstRunAt = performance.now(); return json(res, 404, detailObj("not_found", "运行不存在。")); }
        secondRunAt = performance.now();
        return json(res, 200, runObject(sessionId, runId, { status: "completed" }));
      }
      if (url.pathname.startsWith(`/api/sessions/${sessionId}/operations/`)) {
        operationPolls += 1;
        return json(res, 200, { operation_id: url.pathname.split("/").at(-1), session_id: sessionId, accepted: true, kind: "send", run: runObject(sessionId, runId), steering: null });
      }
      throw new Error(`未安排：${req.method} ${url.pathname}`);
    });
    const record = openRecord(sessionId);
    await waitFor(() => record.snapshot().history === "loaded", "历史加载");
    await record.send("运行查询 404 退避", []);
    await waitFor(() => record.snapshot().rounds.at(-1)?.status === "completed", "404 后按退避收敛终态");
    assert.equal(runPolls, 2);
    assert.equal(operationPolls, 1);
    assert.ok(firstRunAt !== null && secondRunAt !== null && secondRunAt - firstRunAt >= 1_500);
    assert.equal(scenario.requests.filter((i) => i.path === "/api/agent/run").length, 1);
    assert.equal(scenario.requests.filter((i) => i.path.includes("/confirmations")).length, 0);
    manager.sessionRuns.discard(sessionId);
    verify("运行查询 404 时保留退避，不放大恢复查询");
  }

  // 5. SSE 注释、UTF-8 分块与跨块事件
  {
    const sessionId = randomUUID(), runId = randomUUID(), messageId = randomUUID(), text = "中文分块完成";
    useScenario((req, res, url, body) => {
      if (url.pathname.endsWith("/history")) return json(res, 200, emptyHistory(sessionId));
      if (url.pathname === "/api/agent/run") {
        res.writeHead(200, sseHeaders(sessionId, body.operation_id, runId, requestEntryId));
        const payload = Buffer.from([
          ": keep-alive\n\n",
          frame("message_start", { run_id: runId, message_id: messageId, content: [] }),
          ": keep-alive\n\n",
          frame("message_update", { run_id: runId, message_id: messageId, content: textBlock(text), content_index: 0, update_type: "text_delta" }),
          frame("message_end", { run_id: runId, message_id: messageId, content: textBlock(text), stop_reason: "stop", entry_id: messageId, parent_id: null }),
          frame("done", { run_id: runId, status: "completed", stop_reason: "stop" }),
        ].join(""), "utf8");
        const mid = payload.indexOf(Buffer.from("中")) + 1;
        const cuts = [0, 7, mid, mid + 3, payload.length];
        void (async () => { for (let i = 1; i < cuts.length; i += 1) { res.write(payload.subarray(cuts[i - 1], cuts[i])); await delay(10); } res.end(); })();
        return;
      }
      throw new Error(`未安排：${req.method} ${url.pathname}`);
    });
    const record = openRecord(sessionId);
    await waitFor(() => record.snapshot().history === "loaded", "历史加载");
    await record.send("分块检查", []);
    await waitFor(() => record.snapshot().rounds.at(-1)?.status === "completed", "跨块 SSE 完成");
    assert.equal(record.snapshot().rounds.at(-1).entries.find((e) => e.kind === "assistant").content[0].text, text);
    assert.equal(record.snapshot().error, undefined);
    manager.sessionRuns.discard(sessionId);
    verify("SSE 注释心跳、UTF-8 分块与跨块事件解析");
  }

  // 6. 五类停止错误码的解析与终态展示
  {
    for (const [code, status, message] of [
      ["model_timeout", "failed", "模型响应超时，请重新发起请求。"],
      ["tool_timeout", "failed", "工具执行超时，已结束本次运行。"],
      ["run_timeout", "failed", "本次运行已超时结束。"],
      ["slow_consumer", "cancelled", "客户端读取过慢，已结束本次运行。"],
      ["output_too_large", "failed", "输出内容超过单事件上限，已结束本次运行。"],
    ]) {
      const runId = randomUUID(), events = [];
      const parser = reactAgent.createReActParser((e) => events.push(e), runId);
      parser.feed(frame("error", { run_id: runId, status, code, message, tool_call_id: null }));
      parser.finish();
      const ended = reactAgent.applyReActEvent({ id: runId, run_id: runId, status: "running", entries: [] }, events[0]);
      assert.equal(ended.status, status);
      assert.equal(ended.error, message);
    }
    assert.equal(reactAgent.runErrorMessage({ status: "failed", error_message: null, stop_reason: "run_timeout" }), "本次运行已超时结束。");
    const interrupted = reactAgent.concludeReActRound({ id: randomUUID(), status: "running", entries: [] }, "interrupted");
    assert.equal(interrupted.status, "interrupted");
    assert.equal(reactAgent.concludeReActRound(interrupted, "cancelled").status, "interrupted");
    verify("run_timeout、model_timeout、tool_timeout、slow_consumer、output_too_large 全链路");
  }

  // 7. 快照完整性、确认门槛与 output_too_large
  {
    const runId = randomUUID(), messageId = randomUUID(), toolCallId = randomUUID();
    const makeFeed = () => {
      let round = { id: runId, run_id: runId, status: "running", entries: [] };
      const feed = (ev, data) => {
        const events = [];
        reactAgent.createReActParser((i) => events.push(i), runId).feed(frame(ev, { run_id: runId, ...data }));
        round = reactAgent.applyReActEvent(round, events[0]);
        return round;
      };
      feed("message_start", { message_id: messageId, content: [] });
      feed("message_end", { message_id: messageId, content: [{ content_index: 0, type: "tool_call", tool_call_id: toolCallId, name: reactAgent.PREPARE_PROFILE, arguments: {} }], stop_reason: "toolUse", entry_id: messageId, parent_id: null });
      feed("tool_start", { tool_call_id: toolCallId, name: reactAgent.PREPARE_PROFILE, arguments: {} });
      return { feed, get: () => round };
    };
    const f1 = makeFeed(), partial = '{"proposal_id":"' + proposalId + '","payload":';
    f1.feed("tool_execution_update", { tool_call_id: toolCallId, tool_name: reactAgent.PREPARE_PROFILE, content: partial, is_error: false });
    const partialEntry = f1.get().entries.find((e) => e.id === toolCallId);
    assert.equal(partialEntry.profile, undefined);
    assert.equal(partialEntry.content, partial);
    assert.throws(() => f1.feed("tool_result", { tool_call_id: toolCallId, content: partial, is_error: false, entry_id: displayEntryId, parent_id: messageId }), /Unexpected end|JSON/);
    f1.feed("error", { status: "failed", code: "output_too_large", message: "输出内容超过单事件上限，已结束本次运行。", tool_call_id: null });
    assert.equal(f1.get().status, "failed");
    assert.equal(confirmations.confirmationButtonState("profile", proposalId, displayEntryId, [], [], true), "unavailable");

    const f2 = makeFeed();
    f2.feed("tool_result", { tool_call_id: toolCallId, content: JSON.stringify(proposal), is_error: false, entry_id: displayEntryId, parent_id: messageId });
    assert.equal(f2.get().entries.find((e) => e.kind === "tool").profile.proposal_id, proposalId);
    const ref = { business_kind: "profile", proposal_id: proposalId, status: "pending", request_entry_id: requestEntryId, source_entry_id: sourceEntryId, display_entry_id: displayEntryId, confirmation_entry_id: null };
    assert.equal(confirmations.confirmationButtonState("profile", proposalId, displayEntryId, [ref], [], true), "available");
    assert.equal(confirmations.confirmationButtonState("profile", proposalId, displayEntryId, [ref], [], false), "busy");
    verify("不完整帧与 output_too_large 不可确认，完整有效快照保持确认资格");
  }

  // 8 & 8b. 确认结果未知按原操作 ID 恢复（首次已保存 / 首次未登记迟到保存）
  for (const [label, missFirst] of [
    ["确认结果未知按原 operation_id 恢复，已保存结果保留", false],
    ["确认首次未登记后按原操作 ID 有界核对，迟到保存自动收敛", true],
  ]) {
    const sessionId = randomUUID();
    let posted = null, postedOperation = null, historyCalls = 0, gets = 0;
    const getTimes = [];
    const scenario = useScenario((req, res, url, body) => {
      if (url.pathname.endsWith("/history")) { historyCalls += 1; return json(res, 200, proposalHistory(sessionId, postedOperation)); }
      if (url.pathname === `/api/sessions/${sessionId}/confirmations`) { posted = body; postedOperation = savedConfirmation(sessionId, body.operation_id); res.destroy(); return; }
      if (url.pathname === `/api/sessions/${sessionId}/confirmations/${posted?.operation_id}`) {
        gets += 1;
        getTimes.push(performance.now());
        if (missFirst && gets === 1) return json(res, 404, detailObj("confirmation_not_found", "确认操作不存在。"));
        return json(res, 200, postedOperation);
      }
      throw new Error(`未安排：${req.method} ${url.pathname}`);
    });
    const record = openRecord(sessionId);
    await waitFor(() => record.snapshot().history === "loaded" && record.snapshot().ready, "历史加载");
    assert.equal(record.snapshot().proposals.length, 1);
    if (!missFirst) {
      assert.equal(record.snapshot().rounds.some((r) => r.entries.some((e) => e.kind === "tool" && e.profile !== undefined)), true);
      record.confirmProposal("profile", proposalId, randomUUID());
      await delay(100);
      assert.equal(posted, null);
      record.confirmProposal("profile", randomUUID(), displayEntryId);
      await delay(100);
      assert.equal(posted, null);
    }
    record.confirmProposal("profile", proposalId, displayEntryId);
    await waitFor(() => posted !== null, "确认请求提交");
    await waitFor(() => record.snapshot().rounds.some((r) => r.confirmation?.status === "saved"), "原确认操作收敛为已保存");
    assert.equal(record.snapshot().confirmations.length, 0);
    assert.equal(scenario.requests.filter((i) => i.method === "POST" && i.path === `/api/sessions/${sessionId}/confirmations`).length, 1);
    const qs = scenario.requests.filter((i) => i.method === "GET" && i.path.includes("/confirmations/"));
    assert.ok(qs.length >= (missFirst ? 2 : 1));
    assert.ok(qs.every((i) => i.path.endsWith(posted.operation_id)));
    if (missFirst) assert.ok(gets >= 2 && getTimes[1] - getTimes[0] >= 800);
    assert.equal(confirmations.readConfirmationLedger(sessionId).length, 0);
    assert.ok(historyCalls >= 2);
    manager.sessionRuns.discard(sessionId);
    verify(label);
  }

  // 9. 真实组件渲染：正在停止与已中断
  {
    const sessionId = randomUUID(), runId = randomUUID();
    const render = (rounds, stoppingRoundId) => renderTranscript({
      sessionId, rounds, stoppingRoundId, onRetry: () => {}, onWithdraw: () => {},
      canEdit: false, canConfirm: false, proposals: [], confirmations: [],
      onConfirm: () => {}, onRetryConfirmation: () => {}, onEdit: () => Promise.resolve(true), onRegenerate: () => {},
    });
    const running = { id: runId, run_id: runId, status: "running", entries: [{ kind: "user", id: requestEntryId, request: "执行中的请求。" }] };
    const stoppingMarkup = render([running], runId);
    assert.ok(stoppingMarkup.includes("正在停止") && stoppingMarkup.includes('aria-label="正在停止"') && !stoppingMarkup.includes('aria-label="执行中"'));
    const runningMarkup = render([running], null);
    assert.ok(!runningMarkup.includes("正在停止") && runningMarkup.includes('aria-label="执行中"'));
    assert.ok(render([{ id: runId, run_id: runId, status: "interrupted", entries: [] }], null).includes("已中断"));
    verify("真实组件渲染正在停止与已中断状态");
  }

  // 10. interrupted 展示与已保存结果保留
  {
    const sessionId = randomUUID(), interruptedRun = u(0xa01);
    const rounds = sessionHistory.historyToRounds({
      session: { session_id: sessionId, title: "stability", active_leaf_id: null, created_at: 1, updated_at: 2 },
      entries: [], runs: [runObject(sessionId, interruptedRun, { status: "interrupted", request_entry_id: requestEntryId })],
      steering: [], confirmations: [], pending_proposals: [],
    });
    assert.equal(rounds.length, 1);
    assert.equal(rounds[0].status, "interrupted");
    assert.equal(rounds[0].error, undefined);
    const saved = confirmations.confirmationOperationDisplay(savedConfirmation(sessionId, randomUUID()));
    assert.equal(saved.status, "saved");
    assert.equal(saved.text, "已保存");
    verify("interrupted 展示与已保存结果保留");
  }
} finally {
  current = null;
  await new Promise((r) => server.close(r));
}
console.log(`PASS: 任务四定向验证完成（${passed.length} 组）`);
