import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer as createHttpServer, request as upstreamRequest } from "node:http";
import { createWriteStream, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { setTimeout as delay } from "node:timers/promises";
import { QueryObserver } from "@tanstack/react-query";
import { loadSrc } from "./_harness.mjs";

const PORT = "8793";
const work = path.resolve(import.meta.dirname, "../../tmp/frontend-confirmation");
rmSync(work, { recursive: true, force: true });
mkdirSync(work, { recursive: true });
const backend = path.resolve(import.meta.dirname, "../../backend");
const pythonExe = path.join(backend, ".venv/Scripts/python.exe");
const serverScript = path.resolve(import.meta.dirname, "confirmation-http-server.py");
const log = createWriteStream(path.join(work, "server.log"));
const child = spawn(pythonExe, [serverScript], {
  cwd: backend,
  env: { ...process.env, CONFIRM_PROBE_DATA: path.join(work, "data"), CONFIRM_PROBE_PORT: PORT, CONFIRM_PROBE_OUT: path.join(work, "ids.json") },
  stdio: ["ignore", "pipe", "pipe"],
});
child.stdout.pipe(log, { end: false });
child.stderr.pipe(log, { end: false });
const ready = new Promise((resolve, reject) => {
  const deadline = setTimeout(() => reject(new Error("隔离后端启动超时")), 60_000);
  let output = "";
  child.stderr.on("data", (chunk) => {
    output += chunk.toString();
    if (output.includes("Uvicorn running on")) { clearTimeout(deadline); resolve(); }
  });
  child.once("error", (error) => { clearTimeout(deadline); reject(error); });
  child.once("exit", (code) => { clearTimeout(deadline); reject(new Error(`隔离后端退出：${code}\n${log.path}`)); });
});

const traffic = [];
const forwarder = createHttpServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const body = Buffer.concat(chunks);
  const record = { method: req.method, path: req.url, body: body.toString(), status: 0, cache: "" };
  traffic.push(record);
  const outgoing = upstreamRequest({
    host: "127.0.0.1", port: Number(PORT), path: req.url, method: req.method,
    headers: { ...req.headers, host: "127.0.0.1:8000" },
  }, (reply) => {
    record.status = reply.statusCode ?? 0;
    record.cache = String(reply.headers["cache-control"] ?? "");
    if ((req.url ?? "").includes("/confirmations")) {
      const content = [];
      reply.on("data", (chunk) => content.push(chunk));
      reply.on("end", () => {
        const buf = Buffer.concat(content);
        record.response = buf.toString();
        res.writeHead(reply.statusCode ?? 500, reply.headers);
        res.end(buf);
      });
      return;
    }
    res.writeHead(reply.statusCode ?? 500, reply.headers);
    reply.pipe(res);
  });
  outgoing.on("error", (error) => res.destroy(error));
  outgoing.end(body);
});

const confirmationsPath = (sessionId) => `/api/sessions/${sessionId}/confirmations`;
const confirmationsOf = (sessionId) => traffic.filter((item) => item.method === "POST" && item.path === confirmationsPath(sessionId));
const stageConflict = () => new Promise((resolve, reject) => {
  const proc = spawn(pythonExe, [serverScript], {
    cwd: backend, env: { ...process.env, CONFIRM_PROBE_ACTION: "stage", CONFIRM_PROBE_DATA: path.join(work, "data") }, stdio: ["ignore", "pipe", "pipe"],
  });
  let out = "", err = "";
  proc.stdout.on("data", (chunk) => { out += chunk; });
  proc.stderr.on("data", (chunk) => { err += chunk; });
  proc.once("error", reject);
  proc.once("exit", (code) => (code === 0 ? resolve(JSON.parse(out)) : reject(new Error(`冲突场景准备失败：${code}\n${err}`))));
});
const settle = async (predicate, label, timeout = 30_000) => {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) { if (predicate()) return; await delay(20); }
  assert.fail(`等待超时：${label}\n${JSON.stringify(traffic.filter((i) => i.path.includes("/confirmations") && i.response !== undefined).slice(-3).map((i) => [i.method, i.status, i.response]))}`);
};

const nativeFetch = globalThis.fetch;
let queryClient, record;
try {
  await ready;
  await new Promise((resolve) => forwarder.listen(0, "127.0.0.1", resolve));
  const origin = `http://127.0.0.1:${forwarder.address().port}`;
  globalThis.fetch = (input, init) => nativeFetch(new URL(typeof input === "string" ? input : input.url, origin), init);

  const [api, manager, confirmations, query] = await loadSrc([
    "/src/lib/api.ts", "/src/features/chat/utils/sessionRunManager.ts",
    "/src/features/chat/utils/confirmations.ts", "/src/lib/query.ts",
  ]);
  queryClient = query.queryClient;
  localStorage.clear();

  const seeded = JSON.parse(readFileSync(path.join(work, "ids.json"), "utf8"));
  const sessionId = seeded.session;
  traffic.length = 0;

  assert.deepEqual(await api.getProvider(), { api: null, base_url: null, model: null, api_key: null, provider: null, thinking: "high", max_tokens: null, context_window: null });
  const profileBefore = await api.getProfile();
  const workoutsBefore = await api.listWorkouts({});
  const initial = await api.readSessionHistory(sessionId);
  assert.equal(initial.confirmations.length, 0);
  assert.deepEqual(initial.pending_proposals.map((item) => item.business_kind).sort(), ["profile", "workout"]);
  const profileRef = initial.pending_proposals.find((item) => item.business_kind === "profile");
  const workoutRef = initial.pending_proposals.find((item) => item.business_kind === "workout");
  assert.equal(profileRef.display_entry_id, seeded.profile.display);
  assert.equal(profileRef.proposal_id, seeded.profile.proposal);
  assert.equal(workoutRef.display_entry_id, seeded.workout.display);
  for (const item of initial.pending_proposals) assert.equal(item.status, "pending");

  const fetches = { profile: 0, plan: 0, workout: 0, sessions: 0 };
  for (const [name, key, queryFn] of [
    ["profile", ["profile"], api.getProfile],
    ["plan", ["plan", "current"], api.getCurrentPlan],
    ["workout", ["workout", "list"], () => api.listWorkouts({})],
    ["sessions", ["sessions"], api.listSessions],
  ])
    new QueryObserver(queryClient, { queryKey: key, queryFn: ({ signal }) => { fetches[name] += 1; return queryFn(signal); }, staleTime: 0 }).subscribe(() => {});

  record = manager.sessionRuns.open(sessionId, false);
  record.mount(false);
  const view = () => record.snapshot();
  await settle(() => view().history === "loaded", "真实历史加载");
  assert.equal(view().proposals.length, 2);
  const beforeClick = { ...fetches };
  record.confirmProposal("profile", profileRef.proposal_id, profileRef.display_entry_id);
  await settle(() => confirmationsOf(sessionId).some((item) => item.status > 0), "确认请求已收到响应");
  const posted = JSON.parse(confirmationsOf(sessionId)[0].body);
  assert.deepEqual(Object.keys(posted).sort(), ["business_kind", "display_entry_id", "operation_id", "proposal_id"]);
  assert.equal(confirmationsOf(sessionId)[0].status, 200);
  await settle(() => view().proposals.length === 1 && view().confirmations.length === 0, "saved 后仅画像收敛、训练记录保持待确认");
  assert.equal(view().proposals[0].business_kind, "workout");
  assert.equal(confirmations.readConfirmationLedger(sessionId).length, 0);
  assert.equal(view().confirming, false);
  assert.equal(view().ready, true);
  const shown = view().rounds.filter((r) => r.confirmation !== undefined);
  assert.equal(shown.length, 1);
  assert.equal(shown[0].run_id, undefined);
  assert.equal(shown[0].confirmation.status, "saved");
  assert.equal(shown[0].confirmation.text, "已保存");
  assert.equal(shown[0].entries[0].request, "确认保存画像");
  assert.ok(!traffic.some((item) => item.path.startsWith("/api/agent")));
  const profileAfter = await api.getProfile();
  assert.equal(profileBefore.version, null);
  assert.equal(profileAfter.version, 1);
  assert.equal(profileAfter.content.goal, "增肌");
  assert.equal((await api.listWorkouts({})).total, workoutsBefore.total);
  await settle(() => fetches.profile > beforeClick.profile && fetches.sessions > beforeClick.sessions, "saved 刷新画像查询与会话列表");
  assert.equal(fetches.workout, beforeClick.workout);

  const stored = await api.getSaveConfirmation(sessionId, posted.operation_id);
  const repeat = await api.postSaveConfirmation(sessionId, posted);
  assert.deepEqual(repeat, stored);
  assert.equal(repeat.status, "saved");
  await assert.rejects(
    () => api.postSaveConfirmation(sessionId, { ...posted, business_kind: "workout", proposal_id: workoutRef.proposal_id, display_entry_id: workoutRef.display_entry_id }),
    (error) => error.http_status === 409 && error.code === "operation_conflict",
  );
  const conflict = JSON.parse(confirmationsOf(sessionId).at(-1).response);
  assert.deepEqual(Object.keys(conflict), ["detail"]);
  assert.deepEqual(Object.keys(conflict.detail).sort(), ["code", "message"]);
  assert.equal(conflict.detail.code, "operation_conflict");
  assert.ok(conflict.detail.message.length > 0);
  const reconfirm = await api.postSaveConfirmation(sessionId, { ...posted, operation_id: randomUUID() });
  assert.equal(reconfirm.status, "saved");
  assert.deepEqual(reconfirm.result, stored.result);
  assert.equal(reconfirm.confirmation_entry_id, stored.confirmation_entry_id);
  assert.deepEqual(await api.getProfile(), profileAfter);
  const deduped = await api.readSessionHistory(sessionId);
  assert.equal(deduped.confirmations.length, 2);
  assert.equal(new Set(deduped.confirmations.map((i) => i.confirmation_entry_id)).size, 1);
  assert.ok(deduped.confirmations.every((i) => i.status === "saved" && i.result.version === profileAfter.version));

  await assert.rejects(() => api.getSaveConfirmation(sessionId, randomUUID()), (e) => e.http_status === 404 && e.code === "confirmation_not_found");
  const beforeReject = await api.readSessionHistory(sessionId);
  await assert.rejects(
    () => api.postSaveConfirmation(sessionId, { operation_id: randomUUID(), business_kind: "profile", proposal_id: randomUUID(), display_entry_id: profileRef.display_entry_id }),
    (e) => e.http_status === 404 && e.code === "profile_proposal_not_found",
  );
  const missing = JSON.parse(confirmationsOf(sessionId).at(-1).response);
  assert.deepEqual(Object.keys(missing), ["detail"]);
  assert.equal(missing.detail.code, "profile_proposal_not_found");
  assert.ok(missing.detail.message.length > 0);
  const afterReject = await api.readSessionHistory(sessionId);
  assert.equal(afterReject.confirmations.length, beforeReject.confirmations.length);
  assert.equal(afterReject.pending_proposals.length, 1);

  record.confirmProposal("workout", workoutRef.proposal_id, workoutRef.display_entry_id);
  await settle(() => view().proposals.length === 0, "全部快照已落定");
  const workoutPost = confirmationsOf(sessionId).at(-1);
  assert.equal(JSON.parse(workoutPost.body).proposal_id, workoutRef.proposal_id);
  assert.equal(workoutPost.status, 200);
  assert.equal(view().rounds.filter((r) => r.confirmation !== undefined).length, 2);
  assert.equal(view().rounds.filter((r) => r.confirmation !== undefined).map((r) => r.confirmation.business_kind).sort().join(","), "profile,workout");
  assert.equal((await api.listWorkouts({})).total, workoutsBefore.total + 1);
  assert.equal((await api.readSessionHistory(sessionId)).confirmations.length, 3);
  assert.equal(confirmations.readConfirmationLedger(sessionId).length, 0);

  record.dispose();
  manager.sessionRuns.discard(sessionId);
  record = manager.sessionRuns.open(sessionId, false);
  record.mount(false);
  await settle(() => view().history === "loaded", "刷新后真实历史加载");
  const rounds = view().rounds.filter((r) => r.confirmation !== undefined);
  assert.equal(rounds.length, 2);
  assert.deepEqual(rounds.map((r) => r.confirmation.business_kind), ["profile", "workout"]);
  assert.equal(view().proposals.length, 0);
  assert.equal(view().confirmations.length, 0);
  assert.equal(view().confirming, false);
  assert.equal(confirmations.readConfirmationLedger(sessionId).length, 0);

  await api.putProvider({ api: "openai-completions", base_url: "http://127.0.0.1:11434/v1", model: "vendor/model-name", api_key: "sk-integration-placeholder", provider: "example" });
  await assert.rejects(
    () => api.runReActStream({ session_id: sessionId, operation_id: randomUUID(), target_entry_id: deduped.confirmations[0].confirmation_entry_id }, () => {}, new AbortController().signal, () => {}, "/api/agent/regenerate"),
    (e) => e.http_status === 409 && e.code === "invalid_target_entry",
  );
  assert.equal(traffic.some((item) => item.path.startsWith("/api/agent") && item.status < 400), false);

  const conflictCase = await stageConflict();
  const conflictBefore = await api.readSessionHistory(conflictCase.session);
  assert.equal(conflictBefore.confirmations.length, 0);
  assert.deepEqual(conflictBefore.pending_proposals.map((item) => item.proposal_id), [conflictCase.stale.proposal]);
  const conflictRecord = manager.sessionRuns.open(conflictCase.session, false);
  conflictRecord.mount(false);
  await settle(() => conflictRecord.snapshot().history === "loaded", "冲突会话历史加载");
  assert.equal(conflictRecord.snapshot().proposals.length, 1);
  conflictRecord.confirmProposal("profile", conflictCase.stale.proposal, conflictCase.stale.display);
  await settle(() => conflictRecord.snapshot().rounds.some((r) => r.confirmation?.status === "failed"), "真实失败操作按确认节点展示");
  const failed = conflictRecord.snapshot().rounds.find((r) => r.confirmation?.status === "failed");
  assert.equal(failed.confirmation.text, "保存失败");
  assert.match(failed.confirmation.detail, /画像版本已变化/);
  assert.equal(failed.run_id, undefined);
  assert.equal(conflictRecord.snapshot().confirming, false);
  assert.equal(conflictRecord.snapshot().confirmations.length, 0);
  assert.equal(confirmations.readConfirmationLedger(conflictCase.session).length, 0);
  const afterConflict = await api.readSessionHistory(conflictCase.session);
  assert.equal(afterConflict.confirmations.length, 1);
  assert.equal(afterConflict.confirmations[0].status, "failed");
  assert.equal(afterConflict.confirmations[0].error.code, "profile_version_conflict");
  assert.equal(afterConflict.confirmations[0].error.errors, undefined);
  assert.equal(confirmations.confirmationOperationDisplay(afterConflict.confirmations[0]).detail, afterConflict.confirmations[0].error.message);
  conflictRecord.dispose();
  manager.sessionRuns.discard(conflictCase.session);

  assert.equal(traffic.every((item) => item.cache === "no-store"), true);
  record.dispose();
  manager.sessionRuns.discard(sessionId);
  writeFileSync(path.join(work, "evidence.json"), JSON.stringify({ seeded, traffic }, null, 2), "utf8");
  console.log("PASS: 真实后端确认保存、无模型配置确认、四字段请求、200/幂等/冲突/未登记、拒绝零提交、确认节点独立展示与查询刷新");
} finally {
  globalThis.fetch = nativeFetch;
  record?.dispose();
  queryClient?.clear();
  forwarder.closeAllConnections();
  await new Promise((resolve) => forwarder.close(resolve));
  child.kill();
  await new Promise((resolve) => (child.exitCode !== null ? resolve() : child.once("exit", resolve)));
  log.end();
}
