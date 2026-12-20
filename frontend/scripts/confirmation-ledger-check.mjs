import assert from "node:assert/strict";
import { setTimeout as delay } from "node:timers/promises";
import { QueryObserver } from "@tanstack/react-query";
import { createRouteFetch, loadSrc, makeProfile, resetTempStorage, u } from "./_harness.mjs";

resetTempStorage("../temp/confirmation-ledger");
const [api, manager, confirmations, { queryClient }] = await loadSrc([
  "/src/lib/api.ts",
  "/src/features/chat/utils/sessionRunManager.ts",
  "/src/features/chat/utils/confirmations.ts",
  "/src/lib/query.ts",
]);

const profileContent = makeProfile();
const proposalId = u(8);
const profileResult = { proposal_id: proposalId, profile_id: 1, version: 3, content: profileContent, saved_at: 1_700_000_000_000 };
const ok = (payload) => ({ status: 200, payload });
const http = (status, payload) => ({ status, payload });
const rejected = (status, code, message, extra) => http(status, { detail: { code, message, ...extra } });
const HISTORY = "GET /api/sessions/:id/history", POST = "POST /api/sessions/:id/confirmations";
const GET = "GET /api/sessions/:id/confirmations/:id", RUN = "POST /api/agent/run", PROVIDER = "GET /api/provider";

const rf = createRouteFetch(installBusinessRoutes);
const { requests, setRoute, setSticky, resetRoutes } = rf;
rf.install();

const ids = { requestEntry: u(2), sourceEntry: u(3), displayEntry: u(4), confirmationEntry: u(5), runId: u(20) };
const defaultChain = { request: ids.requestEntry, source: ids.sourceEntry, display: ids.displayEntry, proposal: proposalId, run: ids.runId, tool: "tc1" };
const secondChain = { request: u(85), source: u(86), display: u(87), proposal: u(88), run: u(89), tool: "tc2" };
const node = (entryId, parentId, role, chain = defaultChain) => ({
  type: "message", entry_id: entryId, parent_id: parentId, run_id: role === "user" ? null : chain.run, created_at: 1,
  message: role === "user"
    ? { role: "user", text: "整理画像", timestamp: 1, attachments: [] }
    : role === "assistant"
      ? { role: "assistant", content: [{ content_index: 0, type: "tool_call", tool_call_id: chain.tool, name: "prepare_profile_update", arguments: { profile_id: 1, base_profile_version: 2, payload: profileContent } }], stop_reason: "toolUse", timestamp: 1 }
      : { role: "toolResult", tool_call_id: chain.tool, tool_name: "prepare_profile_update", content: JSON.stringify({ proposal_id: chain.proposal, profile_id: 1, base_profile_version: 2, payload: profileContent }), is_error: false, timestamp: 1 },
});
const referenceFor = (chain, overrides) => ({
  business_kind: "profile", proposal_id: chain.proposal, status: "pending",
  request_entry_id: chain.request, source_entry_id: chain.source, display_entry_id: chain.display, confirmation_entry_id: null, ...overrides,
});
const pendingReference = (overrides) => referenceFor(defaultChain, overrides);
const operation = (sessionId, overrides) => ({
  session_id: sessionId, operation_id: u(7), business_kind: "profile", proposal_id: proposalId,
  display_entry_id: ids.displayEntry, confirmation_entry_id: ids.confirmationEntry, status: "saved",
  result: profileResult, error: null, created_at: 1, updated_at: 2, ...overrides,
});
const posts = () => requests.filter((i) => i.method === "POST" && i.url.endsWith("/confirmations"));
const lastPostId = () => posts().at(-1).body.operation_id;
const agentRuns = () => requests.filter((i) => i.url === RUN.slice(5));
const agentEdits = () => requests.filter((i) => i.url === "/api/agent/edit");
const queries = (opId) => requests.filter((i) => i.url.includes(`/confirmations/${opId}`));
const resolveVal = (v) => (typeof v === "function" ? v() : v);

function historyPayload(sessionId, current) {
  const chains = resolveVal(current.chains);
  const confs = resolveVal(current.confirmations);
  const entries = [];
  let parent = null;
  for (const chain of chains)
    for (const [eid, role] of [[chain.request, "user"], [chain.source, "assistant"], [chain.display, "toolResult"]]) {
      entries.push(node(eid, parent, role, chain));
      parent = eid;
    }
  const emitted = new Set();
  for (const item of confs) {
    if (emitted.has(item.confirmation_entry_id)) continue;
    emitted.add(item.confirmation_entry_id);
    entries.push(node(item.confirmation_entry_id, parent, "user"));
    parent = item.confirmation_entry_id;
  }
  return {
    session: { session_id: sessionId, title: "会话", active_leaf_id: parent, created_at: 1, updated_at: 2 },
    entries,
    runs: chains.map((c) => ({ session_id: sessionId, run_id: c.run, request_entry_id: c.request, last_entry_id: c.display, status: "completed", started_at: 1, finished_at: 2, error_code: null, error_message: null, stop_reason: null })),
    steering: [], confirmations: confs, pending_proposals: resolveVal(current.pending_proposals),
  };
}
const mount = (sessionId, initial = {}) => {
  const chains = initial.chains ?? [defaultChain];
  const current = {
    chains,
    confirmations: initial.confirmations ?? [],
    pending_proposals: initial.pending_proposals === undefined ? chains.map((c) => referenceFor(c, {})) : initial.pending_proposals,
  };
  setSticky(HISTORY, () => ok(historyPayload(sessionId, current)));
  const record = manager.sessionRuns.open(sessionId, false);
  record.mount(false);
  const view = () => record.snapshot();
  return { record, view, loaded: () => view().history === "loaded", set: (patch) => Object.assign(current, patch) };
};
let sequence = 30;
const newSession = () => u(++sequence);
const settle = async (pred, label, timeout = 6000) => {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) { if (pred()) return; await delay(20); }
  assert.fail(`等待超时：${label}\n${JSON.stringify(requests.map((i) => `${i.method} ${i.url}`))}`);
};
const fetches = { profile: 0, plan: 0, workout: 0, sessions: 0 };
function installBusinessRoutes() {
  setSticky("GET /api/profile", ok({ version: 3, content: profileContent }));
  setSticky("GET /api/plans/current", ok({ id: null, content: null }));
  setSticky("GET /api/workouts", ok({ items: [], page: 1, page_size: 10, total: 0 }));
  setSticky("GET /api/sessions", ok({ sessions: [] }));
}
installBusinessRoutes();
for (const [name, key, queryFn] of [
  ["profile", ["profile"], api.getProfile],
  ["plan", ["plan", "current"], api.getCurrentPlan],
  ["workout", ["workout", "list"], () => api.listWorkouts({})],
  ["sessions", ["sessions"], api.listSessions],
])
  new QueryObserver(queryClient, { queryKey: key, queryFn: ({ signal }) => { fetches[name] += 1; return queryFn(signal); }, staleTime: 0 }).subscribe(() => {});
const snapshotFetches = async () => { await delay(60); return { ...fetches }; };

const processingReply = (sid) => ({ body }) => http(202, operation(sid, { operation_id: body.operation_id, status: "processing", result: null }));
const closeHandle = (h, sid) => { h.record.dispose(); manager.sessionRuns.discard(sid); };

// A. 无模型配置也能确认；处理中占用；saved 后刷新历史、列表与业务查询
{
  resetRoutes();
  queryClient.removeQueries({ queryKey: ["provider"] });
  const sid = newSession(), h = mount(sid);
  await settle(h.loaded, "历史加载完成");
  assert.equal(h.view().proposals.length, 1);
  const before = await snapshotFetches();
  setRoute(POST, processingReply(sid));
  h.record.confirmProposal("profile", proposalId, ids.displayEntry);
  await settle(() => posts().length === 1, "确认请求已发出");
  const posted = posts()[0].body;
  assert.deepEqual(Object.keys(posted).sort(), ["business_kind", "display_entry_id", "operation_id", "proposal_id"]);
  assert.equal(posted.display_entry_id, ids.displayEntry);
  assert.equal(posted.proposal_id, proposalId);
  assert.ok(!requests.some((i) => i.url.includes("/api/agent")));
  await settle(() => h.view().confirmations[0]?.phase === "processing", "202 落地为处理中同一操作");
  assert.equal(h.view().confirming, true);

  const executed = requests.length;
  assert.equal(await h.record.send("确认。", []), false);
  assert.equal(await h.record.editMessage(ids.requestEntry, "修改内容", []), false);
  h.record.regenerateMessage(ids.requestEntry);
  assert.ok(!requests.slice(executed).some((i) => i.url.includes("/api/agent")));
  h.record.confirmProposal("profile", u(60), ids.displayEntry);
  assert.equal(posts().length, 1);

  setSticky(GET, () => ok(operation(sid, { operation_id: lastPostId() })));
  h.set({
    confirmations: () => [operation(sid, { operation_id: lastPostId() }), operation(sid, { operation_id: u(61), confirmation_entry_id: u(62) })],
    pending_proposals: [],
  });
  await settle(() => !h.view().confirming, "saved 后释放占用");
  await settle(() => queries(posted.operation_id).length >= 1, "处理中通过专用查询核实原操作");
  assert.equal(confirmations.readConfirmationLedger(sid).length, 0);
  await settle(() => h.view().rounds.some((r) => r.confirmation?.status === "saved"), "确认节点与真实结果独立展示");
  await delay(120);
  assert.deepEqual(
    { profile: fetches.profile > before.profile, plan: fetches.plan > before.plan, workout: fetches.workout > before.workout, sessions: fetches.sessions > before.sessions },
    { profile: true, plan: false, workout: false, sessions: true },
  );
  const shown = h.view().rounds.filter((r) => r.confirmation !== undefined);
  assert.equal(shown.length, 2);
  assert.equal(shown[0].entries.length, 1);
  assert.equal(shown[0].run_id, undefined);
  assert.equal(shown[0].confirmation.text, "已保存");
  assert.equal(h.view().ready, true);
  assert.equal(h.view().confirmations.length, 0);
  closeHandle(h, sid);
}

// B. 同一确认节点上的重复结果按确认节点去重
{
  resetRoutes();
  const sid = newSession(), h = mount(sid, { confirmations: [operation(sid, { operation_id: u(41) }), operation(sid, { operation_id: u(42) })], pending_proposals: [] });
  await settle(h.loaded, "重复结果历史加载");
  const shown = h.view().rounds.filter((r) => r.confirmation !== undefined);
  assert.equal(shown.length, 1);
  assert.equal(shown[0].id, `confirmation:${ids.confirmationEntry}`);
  assert.equal(shown[0].confirmation.proposal_id, proposalId);
  closeHandle(h, sid);
}

// C. 断连结果未知：查询未命中时保持未知与占用，显式重试沿用原请求
{
  resetRoutes();
  const sid = newSession(), h = mount(sid);
  await settle(h.loaded, "历史加载完成");
  setRoute(POST, () => new Error("连接已中断"));
  setSticky(GET, () => rejected(404, "confirmation_not_found", "确认操作不存在。"));
  h.record.confirmProposal("profile", proposalId, ids.displayEntry);
  await settle(() => h.view().confirmations[0]?.notice !== undefined, "断连后保持占用并记录真实原因");
  const attempt = h.view().confirmations[0];
  assert.equal(attempt.operation, null);
  assert.equal(confirmations.confirmationAttemptDisplay(attempt).text, "确认结果未知");
  assert.match(attempt.notice, /连接已中断/);
  const stored = confirmations.readConfirmationLedger(sid);
  assert.equal(stored.length, 1);
  assert.equal(stored[0].session_id, sid);
  assert.deepEqual(stored[0].request, attempt.request);
  await settle(() => queries(attempt.request.operation_id).length >= 1, "结果未知走专用 GET");
  assert.equal(h.view().confirmations.length, 1);
  assert.equal(h.view().confirming, true);
  setRoute(POST, processingReply(sid));
  h.record.retryConfirmation(attempt.request.operation_id);
  await settle(() => posts().length >= 2, "显式重试已发出");
  assert.deepEqual(posts().at(-1).body, attempt.request);
  assert.equal(posts().length, 2);
  closeHandle(h, sid);
  assert.equal(confirmations.readConfirmationLedger(sid).length, 0);
}

// D. 占用拒绝：核实未登记后移出账本、解除占用并允许重新点击
{
  resetRoutes();
  const sid = newSession(), h = mount(sid);
  await settle(h.loaded, "历史加载完成");
  setRoute(POST, () => rejected(409, "run_busy", "已有任务正在执行。"));
  setSticky(GET, () => rejected(404, "confirmation_not_found", "确认操作不存在。"));
  h.record.confirmProposal("profile", proposalId, ids.displayEntry);
  await settle(() => !h.view().confirming, "拒绝后解除占用");
  assert.equal(h.view().confirmations.length, 0);
  assert.equal(confirmations.readConfirmationLedger(sid).length, 0);
  assert.match(h.view().error ?? "", /已有任务/);
  setRoute(POST, processingReply(sid));
  const first = posts().at(-1).body.operation_id;
  h.record.confirmProposal("profile", proposalId, ids.displayEntry);
  await settle(() => posts().at(-1).body.operation_id !== first, "重新点击生成新操作");
  assert.equal(confirmations.readConfirmationLedger(sid).length, 1);
  closeHandle(h, sid);
}

// E. 授权登记后的业务冲突
{
  resetRoutes();
  const sid = newSession(), h = mount(sid);
  await settle(h.loaded, "历史加载完成");
  const before = await snapshotFetches();
  setRoute(POST, () => rejected(409, "profile_version_conflict", "画像版本已变化。"));
  h.record.confirmProposal("profile", proposalId, ids.displayEntry);
  await settle(() => posts().length === 1, "确认请求已发出");
  const failed = () => operation(sid, { operation_id: lastPostId(), status: "failed", result: null, error: { code: "profile_version_conflict", message: "画像版本已变化。" } });
  setSticky(GET, () => ok(failed()));
  h.set({ confirmations: () => [failed()], pending_proposals: () => [pendingReference({ status: "processing", confirmation_entry_id: ids.confirmationEntry })] });
  await settle(() => h.view().rounds.some((r) => r.confirmation?.status === "failed"), "失败结果落地展示");
  const shown = h.view().rounds.find((r) => r.confirmation !== undefined);
  assert.equal(shown.confirmation.detail, "画像版本已变化。");
  assert.equal(shown.confirmation.text, "保存失败");
  await delay(120);
  assert.equal(fetches.profile, before.profile);
  assert.equal(fetches.plan, before.plan);
  assert.equal(fetches.workout, before.workout);
  assert.ok(requests.filter((i) => i.url.includes("/history")).length >= 2);
  assert.equal(confirmations.readConfirmationLedger(sid).length, 0);
  assert.equal(h.view().proposals[0].status, "processing");
  closeHandle(h, sid);
}

// F. 失效操作冲突
{
  resetRoutes();
  const sid = newSession(), h = mount(sid);
  await settle(h.loaded, "历史加载完成");
  const histories = () => requests.filter((i) => i.url.includes("/history")).length;
  const before = histories();
  setRoute(POST, () => rejected(409, "operation_conflict", "操作请求冲突。", { reason: "operation_expired" }));
  h.record.confirmProposal("profile", proposalId, ids.displayEntry);
  await settle(() => h.view().confirmations.length === 0, "失效操作静默移出");
  assert.equal(h.view().error ?? "", "");
  assert.equal(confirmations.readConfirmationLedger(sid).length, 0);
  assert.ok(histories() > before);
  assert.equal(posts().length, 1);
  closeHandle(h, sid);
}

// G. 刷新恢复
{
  resetRoutes();
  const request = { operation_id: u(70), business_kind: "profile", proposal_id: proposalId, display_entry_id: ids.displayEntry };
  const sid = newSession();
  confirmations.updateConfirmationLedger(sid, () => [{ session_id: sid, request }]);
  setSticky(GET, () => ok(operation(sid, { operation_id: request.operation_id })));
  const h = mount(sid);
  await settle(() => queries(request.operation_id).length >= 1, "刷新后按原操作 ID 核实");
  await settle(() => confirmations.readConfirmationLedger(sid).length === 0, "核实后账本收敛");
  assert.equal(h.view().confirmations[0].phase, "saved");
  assert.equal(h.view().confirmations[0].operation.result.version, profileResult.version);
  assert.equal(h.view().confirming, false);
  closeHandle(h, sid);

  const covered = newSession();
  confirmations.updateConfirmationLedger(covered, () => [{ session_id: covered, request }]);
  const mark = requests.length;
  const second = mount(covered, { confirmations: [operation(covered, { operation_id: request.operation_id })], pending_proposals: [] });
  await settle(second.loaded, "覆盖历史加载");
  assert.equal(confirmations.readConfirmationLedger(covered).length, 0);
  assert.ok(!requests.slice(mark).some((i) => i.url.includes(`/confirmations/${request.operation_id}`)));
  assert.equal(second.view().rounds.filter((r) => r.confirmation !== undefined).length, 1);
  closeHandle(second, covered);
}

// H. 删除会话：迟到响应不得恢复
{
  resetRoutes();
  const sid = newSession(), h = mount(sid);
  await settle(h.loaded, "历史加载完成");
  let release;
  const gate = new Promise((r) => { release = r; });
  setRoute(POST, ({ body }) => ({ defer: gate, ...http(200, operation(sid, { operation_id: body.operation_id })) }));
  h.record.confirmProposal("profile", proposalId, ids.displayEntry);
  await settle(() => posts().length >= 1, "确认在途");
  assert.equal(confirmations.readConfirmationLedger(sid).length, 1);
  closeHandle(h, sid);
  const histories = requests.filter((i) => i.url.includes("/history")).length;
  const saved = requests.length;
  release();
  await delay(200);
  assert.equal(requests.length, saved);
  assert.equal(requests.filter((i) => i.url.includes("/history")).length, histories);
  assert.equal(confirmations.readConfirmationLedger(sid).length, 0);
  assert.equal(manager.sessionRuns.open(sid, false).snapshot().confirmations.length, 0);
  manager.sessionRuns.discard(sid);
}

// I. 两份待确认快照：普通文字零提交、执行期间禁用确认、一次只提交一份、编辑不继承授权
{
  resetRoutes();
  const sid = newSession();
  setSticky(PROVIDER, ok({ api: "openai-completions", base_url: "https://models.example.test/v1", model: "example-model", api_key: "local-test-key", provider: "example" }));
  queryClient.setQueryData(["provider"], await api.getProvider());
  const h = mount(sid, { chains: [defaultChain, secondChain] });
  await settle(h.loaded, "两份快照历史加载");
  assert.deepEqual(h.view().proposals.map((i) => i.proposal_id), [proposalId, secondChain.proposal]);
  assert.equal(posts().length, 0);
  let release;
  const gate = new Promise((r) => { release = r; });
  setRoute(RUN, () => ({ defer: gate, status: 202, payload: null }));
  assert.equal(await h.record.send("确认。", []), true);
  await settle(() => agentRuns().length === 1, "运行请求已发出");
  assert.equal(agentRuns()[0].body.request, "确认。");
  assert.deepEqual(Object.keys(agentRuns()[0].body).sort(), ["attachments", "operation_id", "request", "session_id"]);
  assert.equal(posts().length, 0);
  assert.equal(confirmations.readConfirmationLedger(sid).length, 0);
  h.record.confirmProposal("profile", proposalId, ids.displayEntry);
  h.record.confirmProposal("profile", secondChain.proposal, secondChain.display);
  assert.equal(posts().length, 0);
  closeHandle(h, sid);
  release();
  await delay(50);

  resetRoutes();
  const other = newSession(), occupied = mount(other, { chains: [defaultChain, secondChain] });
  await settle(occupied.loaded, "两份快照重新加载");
  setRoute(POST, ({ body }) => http(202, operation(other, { operation_id: body.operation_id, business_kind: body.business_kind, proposal_id: body.proposal_id, display_entry_id: body.display_entry_id, status: "processing", result: null })));
  setSticky(GET, () => ok(operation(other, { operation_id: lastPostId(), status: "processing", result: null })));
  occupied.record.confirmProposal("profile", proposalId, ids.displayEntry);
  await settle(() => posts().length === 1, "第一份快照已提交");
  assert.equal(occupied.view().confirming, true);
  occupied.record.confirmProposal("profile", secondChain.proposal, secondChain.display);
  assert.equal(posts().length, 1);
  assert.equal(confirmations.readConfirmationLedger(other).length, 1);
  assert.deepEqual(confirmations.readConfirmationLedger(other)[0].request, posts()[0].body);
  closeHandle(occupied, other);

  resetRoutes();
  const edited = newSession(), source = mount(edited, { confirmations: [operation(edited, { operation_id: u(90) })], pending_proposals: [] });
  await settle(source.loaded, "确认节点历史加载");
  let hold;
  const holdGate = new Promise((r) => { hold = r; });
  setRoute("POST /api/agent/edit", () => ({ defer: holdGate, status: 202, payload: null }));
  source.record.editMessage(ids.confirmationEntry, "改后的普通消息", []);
  await settle(() => agentEdits().length === 1, "编辑请求已发出");
  assert.deepEqual(Object.keys(agentEdits()[0].body).sort(), ["attachments", "operation_id", "request", "session_id", "target_entry_id"]);
  assert.equal(agentEdits()[0].body.target_entry_id, ids.confirmationEntry);
  assert.equal(posts().length, 0);
  assert.equal(confirmations.readConfirmationLedger(edited).length, 0);
  closeHandle(source, edited);
  hold();
  await delay(50);
}

console.log("PASS: 无模型配置确认、占用与阻断、四字段绑定、202/未知/显式重试、拒绝与失效、失败边界、刷新恢复与删除隔离、普通文字零提交、多快照占用与编辑不继承授权");
