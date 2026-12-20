import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { loadSrc, makeExercise, u } from "./_harness.mjs";

const [{ applyReActEvent }, { historyToRounds, mergeHistoryRounds }, { parseSessionHistory }, { PlanBoard: PlanFields }, { PLAN_QUERY_KEY, queryClient }] =
  await loadSrc([
    "/src/features/chat/utils/reactAgent.ts",
    "/src/features/chat/utils/sessionHistory.ts",
    "/src/lib/api.ts",
    "/src/features/plans/PlanFields.tsx",
    "/src/lib/query.ts",
  ]);

const [runId, sessionId, userEntry, assistantId, prepareNode, proposalId, confirmationEntry, savedPlanId] =
  [1, 2, 3, 4, 5, 6, 7, 8].map(u);
const prepareCall = "tc-prepare", queryCall = "tc-query";
const payload = {
  repeat: true,
  days: [
    {
      kind: "training", focus: "推",
      exercises: [
        makeExercise({ exercise_id: "0409", name: "俯卧撑", sets: 3, reps: 12, weight_kg: null, load_convention: null }),
        makeExercise({ exercise_id: null, name: "俯卧撑", sets: 3, reps: null, duration_seconds: 45, weight_kg: 0, load_convention: "per_side", rest_seconds: 0 }),
      ],
      notes: "组间可休息3–5分钟，结合心率恢复和自身状态判断。",
    },
    { kind: "rest", focus: null, exercises: [], notes: null },
  ],
  notes: "依据已保存画像安排。",
  suggested_fields: ["/days/0/exercises", "/days/1", "/notes"],
};
const proposal = { proposal_id: proposalId, base_profile_version: 2, base_plan_id: null, payload };
const prepared = JSON.stringify(proposal);
const saveResult = { proposal_id: proposalId, id: savedPlanId, content: payload, created_at: 1780272000000, saved_at: 1780272000000 };
const currentPlanText = JSON.stringify({ id: savedPlanId, content: payload });
const event = (name, data) => ({ event: name, data: { run_id: runId, ...data } });
const callBlock = (index, callId, name, args) => ({ content_index: index, type: "tool_call", tool_call_id: callId, name, arguments: args });
const prepareCallSpec = { id: prepareCall, name: "prepare_plan", args: { base_profile_version: 2, base_plan_id: null, payload } };
const entryOf = (round, callId) => round.entries.find((item) => item.kind === "tool" && item.id === callId);

function roundWithCalls(calls) {
  let round = { id: runId, run_id: runId, entries: [], status: "running" };
  round = applyReActEvent(round, event("message_start", { message_id: assistantId, content: [] }));
  round = applyReActEvent(round, event("message_end", { message_id: assistantId, content: calls.map((c, i) => callBlock(i, c.id, c.name, c.args)), stop_reason: "toolUse", entry_id: assistantId, parent_id: userEntry }));
  for (const c of calls) round = applyReActEvent(round, event("tool_start", { tool_call_id: c.id, name: c.name, arguments: c.args }));
  return round;
}
const preparedRound = () => roundWithCalls([prepareCallSpec]);

let round = preparedRound();
for (const name of ["tool_execution_update", "tool_execution_end"])
  round = applyReActEvent(round, event(name, { tool_call_id: prepareCall, tool_name: "prepare_plan", content: prepared, is_error: false }));
assert.equal(entryOf(round, prepareCall).plan, undefined);
assert.equal(round.entries.length, 2);

round = applyReActEvent(round, event("tool_result", { tool_call_id: prepareCall, content: prepared, is_error: false, entry_id: prepareNode, parent_id: assistantId }));
const liveTool = entryOf(round, prepareCall);
assert.deepEqual(liveTool.plan, proposal);
assert.equal(liveTool.entry_id, prepareNode);
assert.equal(liveTool.id, prepareCall);
assert.equal(round.entries.length, 2);
assert.deepEqual(liveTool.plan.payload.days[0].exercises.map((i) => i.name), ["俯卧撑", "俯卧撑"]);

let parallel = roundWithCalls([prepareCallSpec, { id: queryCall, name: "get_current_plan", args: {} }]);
parallel = applyReActEvent(parallel, event("tool_result", { tool_call_id: queryCall, content: currentPlanText, is_error: false, entry_id: u(30), parent_id: assistantId }));
assert.equal(entryOf(parallel, queryCall).plan, undefined);
parallel = applyReActEvent(parallel, event("tool_result", { tool_call_id: prepareCall, content: prepared, is_error: false, entry_id: prepareNode, parent_id: assistantId }));
assert.deepEqual(entryOf(parallel, prepareCall).plan, proposal);
assert.equal(entryOf(parallel, queryCall).plan, undefined);

const failedResult = (content) => applyReActEvent(preparedRound(), event("tool_result", { tool_call_id: prepareCall, content, is_error: true, entry_id: prepareNode, parent_id: assistantId }));
const failedRound = failedResult(JSON.stringify({ code: "invalid_business_payload", message: "字段无效。", errors: [{ path: "payload.days.0.exercises.0.sets", message: "组数无效。" }] }));
assert.equal(entryOf(failedRound, prepareCall).plan, undefined);
assert.equal(entryOf(failedRound, prepareCall).status, "failed");
assert.equal(entryOf(failedResult("工具执行失败：参数缺少 payload。"), prepareCall).plan, undefined);
assert.equal(failedResult(JSON.stringify({ code: "plan_version_conflict", message: "当前计划已变化。" })).entries.at(-1).status, "failed");

for (const [label, content] of [
  ["缺 code 的对象", JSON.stringify({ detail: { code: "plan_not_found" } })],
  ["非计划错误码", JSON.stringify({ code: "workout_not_found", message: "错误码集合不一致。" })],
  ["内容校验错误缺字段列表", JSON.stringify({ code: "invalid_business_payload", message: "字段无效。" })],
  ["业务错误含未定义字段", JSON.stringify({ code: "plan_not_found", message: "缺少字段。", errors: [] })],
])
  assert.throws(() => failedResult(content), /无效|缺少|含未定义字段/, `${label} 在解析位置报错`);
for (const content of [
  "工具执行失败：参数缺少 payload。", "参数预处理失败：base_plan_id 不是合法 UUID。", "权限检查失败：该工具未授权。",
  '{"code":"plan_not_found","message":"计划版本不存在。"}\n\n工具后处理失败：超时。',
])
  assert.equal(failedResult(content).entries.at(-1).content, content);

for (const [name, broken] of [
  ["含未定义字段", { ...proposal, extra: 1 }],
  ["训练日缺少动作", { ...proposal, payload: { ...payload, days: [{ ...payload.days[0], exercises: [] }] } }],
  ["动作缺少组数", { ...proposal, payload: { ...payload, days: [{ ...payload.days[0], exercises: [{ ...payload.days[0].exercises[0], sets: null }] }] } }],
  ["次数与时长同时未知", { ...proposal, payload: { ...payload, days: [{ ...payload.days[0], exercises: [{ ...payload.days[0].exercises[0], reps: null, duration_seconds: null }] }] } }],
  ["休息日含动作", { ...proposal, payload: { ...payload, days: [...payload.days, { ...payload.days[1], exercises: [payload.days[0].exercises[0]] }] } }],
  ["依据画像版本缺失", { ...proposal, base_profile_version: null }],
  ["非法快照标识", { ...proposal, proposal_id: "nope" }],
])
  assert.throws(() => applyReActEvent(preparedRound(), event("tool_result", { tool_call_id: prepareCall, content: JSON.stringify(broken), is_error: false, entry_id: prepareNode, parent_id: assistantId })), /无效|缺少|含未定义字段|含动作|为空|身份/, `${name} 在解析位置报错`);

const pendingReference = {
  business_kind: "plan", proposal_id: proposalId, status: "pending",
  request_entry_id: userEntry, source_entry_id: assistantId, display_entry_id: prepareNode, confirmation_entry_id: null,
};
const historyBody = (confirmations, pending_proposals, extraEntries) => ({
  session: { session_id: sessionId, title: "会话", active_leaf_id: (extraEntries.at(-1) ?? { entry_id: prepareNode }).entry_id, created_at: 1, updated_at: 2 },
  entries: [
    { type: "message", entry_id: userEntry, parent_id: null, run_id: null, created_at: 1, message: { role: "user", text: "给我一份训练计划。", timestamp: 1, attachments: [] } },
    { type: "message", entry_id: assistantId, parent_id: userEntry, run_id: runId, created_at: 2, message: { role: "assistant", content: [callBlock(0, prepareCall, "prepare_plan", prepareCallSpec.args)], stop_reason: "toolUse", timestamp: 2 } },
    { type: "message", entry_id: prepareNode, parent_id: assistantId, run_id: runId, created_at: 3, message: { role: "toolResult", tool_call_id: prepareCall, tool_name: "prepare_plan", content: prepared, is_error: false, timestamp: 3 } },
    ...extraEntries,
  ],
  runs: [{ session_id: sessionId, run_id: runId, request_entry_id: userEntry, last_entry_id: prepareNode, status: "completed", started_at: 1, finished_at: 4, error_code: null, error_message: null, stop_reason: null }],
  steering: [], confirmations, pending_proposals,
});
const pendingHistory = parseSessionHistory(sessionId, historyBody([], [pendingReference], []));
assert.deepEqual(pendingHistory.pending_proposals, [pendingReference]);
const historyRounds = historyToRounds(pendingHistory);
assert.deepEqual(historyRounds[0].entries.at(-1).plan, liveTool.plan);
assert.equal(historyRounds[0].entries.at(-1).id, liveTool.id);
const merged = mergeHistoryRounds([{ id: runId, run_id: runId, request_entry_id: userEntry, entries: round.entries, status: "running" }], historyRounds);
assert.equal(merged[0].entries.filter((i) => i.kind === "tool" && i.plan !== undefined).length, 1);

const savedOperation = {
  session_id: sessionId, operation_id: u(60), business_kind: "plan", proposal_id: proposalId,
  display_entry_id: prepareNode, confirmation_entry_id: confirmationEntry, status: "saved",
  result: saveResult, error: null, created_at: 1780272000000, updated_at: 1780272000000,
};
const confirmationNodeEntry = {
  type: "message", entry_id: confirmationEntry, parent_id: prepareNode, run_id: null, created_at: 4,
  message: { role: "user", text: "确认保存计划", timestamp: 4, attachments: [] },
};
const confirmedHistory = (ops) => parseSessionHistory(sessionId, historyBody(ops, [], [confirmationNodeEntry]));
const savedHistory = confirmedHistory([savedOperation]);
assert.deepEqual(savedHistory.confirmations[0].result, saveResult);
assert.deepEqual(savedHistory.confirmations[0].result.content, payload);
const confirmationRound = historyToRounds(savedHistory).at(-1);
assert.equal(confirmationRound.id, `confirmation:${confirmationEntry}`);
assert.equal(confirmationRound.entries.length, 1);
assert.equal(confirmationRound.entries[0].kind, "user");
assert.deepEqual(confirmationRound.confirmation, { business_kind: "plan", proposal_id: proposalId, status: "saved", text: "已保存" });

for (const [status, extra, display] of [
  ["processing", { result: null, error: null }, { status: "processing", text: "确认处理中" }],
  ["failed", { result: null, error: { code: "plan_version_conflict", message: "当前计划已变化。" } }, { status: "failed", text: "保存失败", detail: "当前计划已变化。" }],
])
  assert.deepEqual(historyToRounds(confirmedHistory([{ ...savedOperation, status, ...extra }])).at(-1).confirmation, { business_kind: "plan", proposal_id: proposalId, ...display });

for (const field of ["confirmations", "pending_proposals"]) {
  const missing = historyBody([], [pendingReference], []);
  delete missing[field];
  assert.throws(() => parseSessionHistory(sessionId, missing), /无效/);
}
for (const [values, message] of [
  [{ status: "processing" }, "处理中确认操作携带结果属协议异常"],
  [{ status: "saved", result: null }, "已保存确认操作缺少结果属协议异常"],
  [{ status: "failed" }, "失败确认操作缺少错误对象属协议异常"],
  [{ result: { ...saveResult, is_current: true } }, "固定结果携带动态当前标记属协议异常"],
  [{ result: { ...saveResult, saved_at: saveResult.saved_at + 1 } }, "保存时间与创建时间必须一致"],
  [{ result: { ...saveResult, proposal_id: u(61) } }, "结果快照标识与操作标识必须一致"],
  [{ confirmation_entry_id: userEntry }, "确认节点未晚于完整展示属协议异常"],
])
  assert.throws(() => confirmedHistory([{ ...savedOperation, ...values }]), /无效|缺少|含未定义字段|不一致|携带|配对|晚于/, message);
assert.throws(() => parseSessionHistory(sessionId, historyBody([], [{ ...pendingReference, display_entry_id: assistantId }], [])), /无效/);

const planKeys = [[...PLAN_QUERY_KEY, "current"], [...PLAN_QUERY_KEY, "list"], [...PLAN_QUERY_KEY, "record", savedPlanId]];
const otherKeys = [["profile"], ["workout", "list"], ["profile_saved"]];
for (const key of [...planKeys, ...otherKeys]) queryClient.setQueryData(key, { seeded: true });
await queryClient.invalidateQueries({ queryKey: PLAN_QUERY_KEY });
for (const key of planKeys) assert.equal(queryClient.getQueryCache().find({ queryKey: key }).isStale(), true);
for (const key of otherKeys) assert.equal(queryClient.getQueryCache().find({ queryKey: key }).isStale(), false);
queryClient.clear();

const equipment = Object.fromEntries(JSON.parse(readFileSync(new URL("../../backend/dataset/actions.agent.json", import.meta.url), "utf8")).map((ex) => [ex.id, ex.equipment]));
const render = (suggestedFields) => renderToStaticMarkup(createElement(PlanFields, { content: { ...payload, suggested_fields: suggestedFields }, equipment }));
const shown = render(payload.suggested_fields);
for (const text of ["Day 1 · 推", "Day 2", "训练日", "休息日", "3×12", "3×45s", "0kg（单侧加载重量）", "组间可休息3–5分钟，结合心率恢复和自身状态判断。", "依据已保存画像安排。", "未在动作数据集内核实"])
  assert.ok(shown.includes(text), `展示缺少业务内容：${text}`);
assert.ok(!shown.includes("未知") && !shown.includes("循环执行"));
assert.equal(render([]), shown);
assert.equal(render(["/days/0/exercises/0/sets", "/notes"]), shown);
assert.ok(!shown.includes(">建议<") && !shown.includes("不安排休息"));

console.log("PASS: 待确认计划仅由持久化结果绑定、并行与历史同一口径且无重复展示、已保存事实仅来自确认操作对象且 saved 刷新计划查询、已知字段与原始说明完整渲染");
