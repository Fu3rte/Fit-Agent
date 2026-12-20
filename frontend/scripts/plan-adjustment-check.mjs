import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer as createHttpServer } from "node:http";
import { QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { clone, loadSrc, makeExercise, u } from "./_harness.mjs";

const [business, reactAgent, history, api, { PlanBoard: PlanFields }, { default: PlansPage }, { PLAN_QUERY_KEY, EXERCISE_EQUIPMENT_QUERY_KEY, queryClient }, { formatTimestamp }] =
  await loadSrc([
    "/src/lib/business.ts", "/src/features/chat/utils/reactAgent.ts", "/src/features/chat/utils/sessionHistory.ts",
    "/src/lib/api.ts", "/src/features/plans/PlanFields.tsx", "/src/features/plans/PlansPage.tsx",
    "/src/lib/query.ts", "/src/lib/utils.ts",
  ]);

const [PROPOSAL_ID, BASE_PLAN_ID, SAVED_PLAN_ID, OTHER_PROPOSAL_ID, CONFIRM_ENTRY, RUN_ID, SESSION_ID, USER_ENTRY, ASSISTANT_ENTRY, RESULT_NODE, STATUS_NODE] =
  [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11].map((n) => u(n * 0x11111111));
const ADJUSTMENT = "prepare_plan_adjustment", ADJUST_CALL = "tc-adjust-prepare", WORKOUTS_CALL = "tc-recent-workouts", CREATED_AT = 1780272000000;

const dayNotes = [
  "第 1 个杠铃卧推：重量由 75 kg 调整为 80 kg，口径为杠铃含杆总重。",
  "依据 2026-09-28 与 2026-10-05 两次记录，5 组 5 次全部完成且末组仍有储备。",
  "组间休息由 150 秒延长为 180 秒。",
].join("\n");
const planNotes = [
  "本次仅修改推日第 1 个动作的重量与组间休息，其余动作与训练日保持原值。",
  "原计划第 3 天的凳上臂屈伸已删除：该动作依赖可调哑铃，用户本次说明家中无该器械。",
  "肩部不适时立即停止卧推并就医评估。",
].join("\n");
const ex0 = makeExercise({ exercise_id: "0409", name: "杠铃卧推", sets: 5, reps: 5, weight_kg: 80, rest_seconds: 180 });
const adjustmentPayload = {
  repeat: false,
  days: [
    {
      kind: "training", focus: "推",
      exercises: [
        ex0,
        makeExercise({ exercise_id: "0409", name: "杠铃卧推", sets: 3, reps: 8, weight_kg: 0, rest_seconds: 0 }),
        makeExercise({ exercise_id: null, name: "弹力带夹胸", sets: null, reps: null, duration_seconds: 45, weight_kg: null, load_convention: null }),
      ],
      notes: dayNotes,
    },
    { kind: "rest", focus: null, exercises: [], notes: null },
    { kind: "training", focus: "腿", exercises: [], notes: null },
  ],
  notes: planNotes,
  suggested_fields: ["/days/0/exercises/0/weight_kg", "/days/0/exercises/0/rest_seconds", "/days/0/notes", "/days/2", "/notes"],
};
const adjustmentProposal = { proposal_id: PROPOSAL_ID, preparation_kind: "adjustment", base_profile_version: 4, base_plan_id: BASE_PLAN_ID, payload: adjustmentPayload };
const adjustmentText = JSON.stringify(adjustmentProposal);
const dayAt = (index, exercises) => ({ ...adjustmentPayload, days: adjustmentPayload.days.map((d, at) => (at === index ? { ...d, exercises } : d)) });
const unknownPayload = { repeat: null, days: [{ kind: "training", focus: null, exercises: [], notes: null }, { kind: "rest", focus: null, exercises: [], notes: null }], notes: null, suggested_fields: [] };
const nullBasisProposal = { proposal_id: PROPOSAL_ID, preparation_kind: "adjustment", base_profile_version: null, base_plan_id: null, payload: unknownPayload };

assert.deepEqual(business.parsePlanAdjustmentProposal(clone(adjustmentProposal)), adjustmentProposal);
assert.deepEqual(business.preparedPlanAdjustmentProposal(adjustmentText), adjustmentProposal);
assert.deepEqual(business.parsePlanAdjustmentProposal(clone(nullBasisProposal)), nullBasisProposal);

const rejected = (value, message) =>
  assert.throws(() => business.parsePlanAdjustmentProposal(clone(value)), /无效|缺少|含未定义字段|不一致|为空|含动作|携带/, message);
for (const field of ["proposal_id", "preparation_kind", "base_profile_version", "base_plan_id", "payload"]) {
  const missing = { ...adjustmentProposal };
  delete missing[field];
  rejected(missing, `调整快照缺少 ${field}`);
}
rejected({ ...adjustmentProposal, extra: 1 });
rejected({ ...adjustmentProposal, attachments: [] });
for (const kind of ["import", "generation", "ADJUSTMENT", "adjustment ", 1, null]) rejected({ ...adjustmentProposal, preparation_kind: kind });
for (const id of ["11111111111111111111111111111111", "nope", "", 1, undefined]) rejected({ ...adjustmentProposal, proposal_id: id });
for (const id of ["None", "not-a-uuid", "", 1, true]) rejected({ ...adjustmentProposal, base_plan_id: id });
for (const version of ["None", "4", 4.5, 0, -1, true, false, Number.NaN, Infinity, ""]) rejected({ ...adjustmentProposal, base_profile_version: version });
for (const [field, values] of [
  ["sets", ["5", true, 5.5, 0, -1, Number.NaN, Infinity]],
  ["reps", ["5", true, 0, -1, Number.NaN]],
  ["duration_seconds", ["45", true, 0, -1, Number.NaN, Infinity]],
  ["weight_kg", ["80", true, -0.5, Number.NaN, Infinity]],
  ["rest_seconds", ["180", true, -1, Number.NaN, Infinity]],
])
  for (const bad of values)
    rejected({ ...adjustmentProposal, payload: dayAt(0, [{ ...ex0, [field]: bad }, ...adjustmentPayload.days[0].exercises.slice(1)]) });
rejected({ ...adjustmentProposal, payload: dayAt(0, [{ ...ex0, weight_kg: 0, load_convention: null }, ...adjustmentPayload.days[0].exercises.slice(1)]) });
rejected({ ...adjustmentProposal, payload: dayAt(0, [{ ...ex0, load_convention: "heavy" }, ...adjustmentPayload.days[0].exercises.slice(1)]) });
assert.equal(business.parsePlanAdjustmentProposal({ ...adjustmentProposal, payload: dayAt(0, [{ ...ex0, weight_kg: null, load_convention: "barbell_total" }, ...adjustmentPayload.days[0].exercises.slice(1)]) }).payload.days[0].exercises[0].load_convention, "barbell_total");
rejected({ ...adjustmentProposal, payload: { ...adjustmentPayload, days: [] } });
rejected({ ...adjustmentProposal, payload: { ...adjustmentPayload, days: [adjustmentPayload.days[0], { ...adjustmentPayload.days[1], exercises: [ex0] }, adjustmentPayload.days[2]] } });
rejected({ ...adjustmentProposal, payload: { ...adjustmentPayload, repeat: "false" } });
rejected({ ...adjustmentProposal, payload: { ...adjustmentPayload, repeat: 0 } });
rejected({ ...adjustmentProposal, payload: { ...adjustmentPayload, suggested_fields: ["days/0"] } });
rejected({ ...adjustmentProposal, payload: { ...adjustmentPayload, notes: "   " } });
assert.throws(() => business.preparedPlanAdjustmentProposal("{adjustment"), SyntaxError);

assert.deepEqual(reactAgent.preparedPlanDisplay(ADJUSTMENT, adjustmentText), { plan: adjustmentProposal });
assert.throws(() => reactAgent.preparedPlanDisplay("prepare_plan_import", adjustmentText), /无效/);
assert.throws(() => reactAgent.preparedPlanDisplay("prepare_plan", adjustmentText), /含未定义字段/);
assert.throws(() => reactAgent.preparedPlanDisplay(ADJUSTMENT, JSON.stringify({ ...nullBasisProposal, payload: { ...adjustmentPayload, days: [] } })), /缺少/);
for (const name of ["get_current_plan", "get_plan", "list_plans", "save_plan", "get_plan_save_status", "list_workouts", "search_exercises"])
  assert.equal(reactAgent.preparedPlanDisplay(name, adjustmentText), null);

const equipment = Object.fromEntries(JSON.parse(readFileSync(new URL("../../backend/dataset/actions.agent.json", import.meta.url), "utf8")).map((ex) => [ex.id, ex.equipment]));
const renderPlan = (content) => renderToStaticMarkup(createElement(PlanFields, { content, equipment }));
const shown = renderPlan(adjustmentPayload);
for (const text of ["Day 1 · 推", "Day 2", "Day 3 · 腿", "训练日", "休息日", ">5×5<", ">80kg（杠铃含杆总重）<", ">3×8<", ">0kg（杠铃含杆总重）<", ">45s<", "未在动作数据集内核实"])
  assert.ok(shown.includes(text), `展示缺少业务内容：${text}`);
assert.equal(shown.split(">未在动作数据集内核实<").length - 1, 1);
assert.equal(shown.split(">杠铃卧推</span>").length - 1, 2);
assert.ok(!shown.includes("重量未知") && !shown.includes("组间休息未结构化指定"));
assert.ok(shown.indexOf("Day 1 · 推") < shown.indexOf("Day 2") && shown.indexOf("Day 2") < shown.indexOf("Day 3 · 腿"));
assert.ok(shown.indexOf(">80kg（杠铃含杆总重）<") < shown.indexOf(">0kg（杠铃含杆总重）<") && shown.indexOf(">0kg（杠铃含杆总重）<") < shown.indexOf(">45s<"));
const unknownShown = renderPlan(unknownPayload);
assert.ok(!unknownShown.includes("未知") && !unknownShown.includes("循环") && unknownShown.includes("Day 1") && unknownShown.includes("Day 2"));

for (const text of [
  "重量由 75 kg 调整为 80 kg", "依据 2026-09-28 与 2026-10-05 两次记录", "组间休息由 150 秒延长为 180 秒",
  "本次仅修改推日第 1 个动作的重量与组间休息，其余动作与训练日保持原值。", "凳上臂屈伸已删除", "家中无该器械", "肩部不适时立即停止卧推并就医评估。",
])
  assert.ok(shown.includes(text));
assert.ok(shown.includes(dayNotes) && shown.includes(planNotes));
assert.equal(shown.split("whitespace-pre-wrap").length - 1, 2);
const special = renderPlan({ ...adjustmentPayload, notes: '删除 "凳上臂屈伸" <arc_press> 并用 5 & 3 组说明。' });
assert.ok(special.includes("&lt;arc_press&gt;") && special.includes("&amp;") && !special.includes("<arc_press>"));
for (const suggested_fields of [[], ["/days/0"], ["/days/0/exercises/1"], ["/days/0/exercises/0/sets", "/days/0/exercises/0/rest_seconds"], ["/notes"], adjustmentPayload.suggested_fields])
  assert.equal(renderPlan({ ...adjustmentPayload, suggested_fields }), shown);
assert.ok(!shown.includes(">建议<") && !shown.includes(">180s<") && !shown.includes("不安排休息"));

const event = (name, data) => ({ event: name, data: { run_id: RUN_ID, ...data } });
const callBlock = (index, callId, name, args) => ({ content_index: index, type: "tool_call", tool_call_id: callId, name, arguments: args });
const adjustArguments = { base_profile_version: 4, base_plan_id: BASE_PLAN_ID, payload: adjustmentPayload };
const saveResult = { proposal_id: PROPOSAL_ID, id: SAVED_PLAN_ID, content: adjustmentPayload, created_at: CREATED_AT, saved_at: CREATED_AT };
const entryOf = (r, callId) => r.entries.find((i) => i.kind === "tool" && i.id === callId);
const adjustCall = () => ({ id: ADJUST_CALL, name: ADJUSTMENT, args: adjustArguments });
function roundWithCalls(calls) {
  let r = { id: RUN_ID, run_id: RUN_ID, entries: [], status: "running" };
  r = reactAgent.applyReActEvent(r, event("message_start", { message_id: ASSISTANT_ENTRY, content: [] }));
  r = reactAgent.applyReActEvent(r, event("message_end", { message_id: ASSISTANT_ENTRY, content: calls.map((c, i) => callBlock(i, c.id, c.name, c.args)), stop_reason: "toolUse", entry_id: ASSISTANT_ENTRY, parent_id: USER_ENTRY }));
  for (const c of calls) r = reactAgent.applyReActEvent(r, event("tool_start", { tool_call_id: c.id, name: c.name, arguments: c.args }));
  return r;
}

let round = roundWithCalls([adjustCall()]);
const started = entryOf(round, ADJUST_CALL);
assert.equal(started.name, ADJUSTMENT);
assert.deepEqual(started.arguments, adjustArguments);
assert.equal(started.status, "running");
assert.equal(started.plan, undefined);
round = reactAgent.applyReActEvent(round, event("tool_execution_update", { tool_call_id: ADJUST_CALL, tool_name: ADJUSTMENT, content: "正在核对最近 10 条训练记录。", is_error: false }));
assert.equal(entryOf(round, ADJUST_CALL).content, "正在核对最近 10 条训练记录。");
assert.equal(entryOf(round, ADJUST_CALL).plan, undefined);
assert.equal(entryOf(round, ADJUST_CALL).status, "running");
round = reactAgent.applyReActEvent(round, event("tool_execution_end", { tool_call_id: ADJUST_CALL, tool_name: ADJUSTMENT, content: adjustmentText, is_error: false }));
assert.equal(entryOf(round, ADJUST_CALL).status, "completed");
assert.equal(entryOf(round, ADJUST_CALL).plan, undefined);
assert.equal(round.entries.length, 2);
round = reactAgent.applyReActEvent(round, event("tool_result", { tool_call_id: ADJUST_CALL, content: adjustmentText, is_error: false, entry_id: RESULT_NODE, parent_id: ASSISTANT_ENTRY }));
const liveTool = entryOf(round, ADJUST_CALL);
assert.deepEqual(liveTool.plan, adjustmentProposal);
assert.equal(liveTool.entry_id, RESULT_NODE);
assert.equal(liveTool.parent_id, ASSISTANT_ENTRY);
assert.equal(round.entries.length, 2);
assert.throws(() => reactAgent.applyReActEvent(round, event("tool_result", { tool_call_id: ADJUST_CALL, content: adjustmentText, is_error: false, entry_id: u(0xcccccccc), parent_id: ASSISTANT_ENTRY })), /重复返回/);

let parallel = roundWithCalls([adjustCall(), { id: WORKOUTS_CALL, name: "list_workouts", args: { date_from: null, date_to: "2026-10-09", page: 1, page_size: 10 } }]);
parallel = reactAgent.applyReActEvent(parallel, event("tool_result", { tool_call_id: WORKOUTS_CALL, content: JSON.stringify({ items: [], page: 1, page_size: 10, total: 0 }), is_error: false, entry_id: u(0xdddddddd), parent_id: ASSISTANT_ENTRY }));
assert.equal(entryOf(parallel, WORKOUTS_CALL).plan, undefined);
parallel = reactAgent.applyReActEvent(parallel, event("tool_result", { tool_call_id: ADJUST_CALL, content: adjustmentText, is_error: false, entry_id: RESULT_NODE, parent_id: ASSISTANT_ENTRY }));
assert.deepEqual(entryOf(parallel, ADJUST_CALL).plan, adjustmentProposal);
assert.equal(entryOf(parallel, WORKOUTS_CALL).plan, undefined);

const withResult = (value, content, isError) => reactAgent.applyReActEvent(value, event("tool_result", { tool_call_id: ADJUST_CALL, content, is_error: isError, entry_id: RESULT_NODE, parent_id: ASSISTANT_ENTRY }));
for (const body of [
  { code: "plan_proposal_invalidated", message: "待确认快照已失效。" },
  { code: "plan_version_conflict", message: "当前计划已变化。" },
  { code: "profile_version_conflict", message: "画像版本已变化。" },
  { code: "plan_confirmation_invalid", message: "确认绑定非法。" },
  { code: "invalid_business_payload", message: "字段无效。", errors: [{ path: "/payload/days/0/exercises/0/sets", message: "组数无效。" }] },
]) {
  const item = entryOf(withResult(roundWithCalls([adjustCall()]), JSON.stringify(body), true), ADJUST_CALL);
  assert.equal(item.status, "failed");
  assert.equal(item.plan, undefined);
  assert.equal(item.content, JSON.stringify(body));
  assert.equal(item.entry_id, RESULT_NODE);
}
for (const content of [
  "工具执行失败：payload 缺少 days 字段。", "参数预处理失败：base_plan_id 不是合法 UUID。", "权限检查失败：该工具未授权。",
  '{"code":"plan_not_found","message":"计划版本不存在。"}\n\n工具后处理失败：超时。',
])
  assert.equal(entryOf(withResult(roundWithCalls([adjustCall()]), content, true), ADJUST_CALL).content, content);
for (const body of [
  { detail: { code: "plan_not_found" } }, { code: "workout_not_found", message: "错误码集合不一致。" },
  { code: "invalid_business_payload", message: "字段无效。" }, { code: "plan_not_found", message: "缺少字段。", errors: [] },
])
  assert.throws(() => withResult(roundWithCalls([adjustCall()]), JSON.stringify(body), true), /无效|缺少|含未定义字段/);
for (const broken of [
  { ...adjustmentProposal, extra: 1 },
  { ...adjustmentProposal, preparation_kind: "import" },
  { ...adjustmentProposal, base_profile_version: "None" },
  { ...adjustmentProposal, payload: { ...adjustmentPayload, days: [adjustmentPayload.days[0], { ...adjustmentPayload.days[1], exercises: [ex0] }, adjustmentPayload.days[2]] } },
  { ...adjustmentProposal, payload: dayAt(0, [{ ...ex0, load_convention: null }, ...adjustmentPayload.days[0].exercises.slice(1)]) },
])
  assert.throws(() => withResult(roundWithCalls([adjustCall()]), JSON.stringify(broken), false), /无效|缺少|含未定义字段|含动作|为空/);

const pendingReference = {
  business_kind: "plan", proposal_id: PROPOSAL_ID, status: "pending",
  request_entry_id: USER_ENTRY, source_entry_id: ASSISTANT_ENTRY, display_entry_id: RESULT_NODE, confirmation_entry_id: null,
};
const historyWire = (toolName, content, isError, confirmation = null) => {
  const appended = confirmation === null ? [] : [confirmation.entry];
  return {
    session: { session_id: SESSION_ID, title: "调整会话", active_leaf_id: appended.at(-1)?.entry_id ?? RESULT_NODE, created_at: 1, updated_at: 2 },
    entries: [
      { type: "message", entry_id: USER_ENTRY, parent_id: null, run_id: null, created_at: 1, message: { role: "user", text: "把卧推重量提到 80 kg。", timestamp: 1, attachments: [] } },
      { type: "message", entry_id: ASSISTANT_ENTRY, parent_id: USER_ENTRY, run_id: RUN_ID, created_at: 2, message: { role: "assistant", content: [callBlock(0, ADJUST_CALL, ADJUSTMENT, adjustArguments)], stop_reason: "toolUse", timestamp: 2 } },
      { type: "message", entry_id: RESULT_NODE, parent_id: ASSISTANT_ENTRY, run_id: RUN_ID, created_at: 3, message: { role: "toolResult", tool_call_id: ADJUST_CALL, tool_name: toolName, content, is_error: isError, timestamp: 3 } },
      ...appended,
    ],
    runs: [{ session_id: SESSION_ID, run_id: RUN_ID, request_entry_id: USER_ENTRY, last_entry_id: RESULT_NODE, status: "completed", started_at: 1, finished_at: 4, error_code: null, error_message: null, stop_reason: null }],
    steering: [], confirmations: confirmation === null ? [] : [confirmation.operation],
    pending_proposals: confirmation === null && !isError ? [pendingReference] : [],
  };
};
const historyTool = history.historyToRounds(historyWire(ADJUSTMENT, adjustmentText, false))[0].entries.at(-1);
assert.deepEqual(historyTool.plan, liveTool.plan);
assert.equal(historyTool.name, ADJUSTMENT);
assert.equal(historyTool.id, ADJUST_CALL);
assert.deepEqual(historyTool.arguments, adjustArguments);
assert.equal(historyTool.entry_id, RESULT_NODE);
assert.equal(historyTool.parent_id, ASSISTANT_ENTRY);
assert.equal(historyTool.status, "completed");
assert.deepEqual(historyTool.plan.payload.days[0].exercises.map((i) => i.weight_kg), [80, 0, null]);
const invalidatedText = JSON.stringify({ code: "plan_proposal_invalidated", message: "待确认快照已失效。" });
const historyFailed = history.historyToRounds(historyWire(ADJUSTMENT, invalidatedText, true))[0].entries.at(-1);
assert.equal(historyFailed.status, "failed");
assert.equal(historyFailed.plan, undefined);
assert.equal(historyFailed.content, invalidatedText);
assert.equal(history.historyToRounds(historyWire(ADJUSTMENT, "工具执行失败：参数缺少 payload。", true))[0].entries.at(-1).content, "工具执行失败：参数缺少 payload。");
for (const body of [{ detail: { code: "plan_not_found" } }, { code: "workout_not_found", message: "错误码集合不一致。" }, { code: "invalid_business_payload", message: "字段无效。" }])
  assert.throws(() => history.historyToRounds(historyWire(ADJUSTMENT, JSON.stringify(body), true)), /无效|缺少/);
for (const broken of [{ ...adjustmentProposal, proposal_id: "nope" }, { ...adjustmentProposal, preparation_kind: "import" }, { ...adjustmentProposal, base_profile_version: "None" }])
  assert.throws(() => history.historyToRounds(historyWire(ADJUSTMENT, JSON.stringify(broken), false)), /无效|缺少/);
const merged = history.mergeHistoryRounds([{ id: RUN_ID, run_id: RUN_ID, request_entry_id: USER_ENTRY, entries: round.entries, status: "running" }], history.historyToRounds(historyWire(ADJUSTMENT, adjustmentText, false)));
const plans = merged[0].entries.filter((i) => i.kind === "tool" && i.plan !== undefined);
assert.equal(plans.length, 1);
assert.deepEqual(plans[0].plan, adjustmentProposal);
assert.equal(plans[0].id, ADJUST_CALL);
assert.equal(plans[0].entry_id, RESULT_NODE);

const resultEvent = (callId, content, isError = false) => event("tool_result", { tool_call_id: callId, content, is_error: isError, entry_id: STATUS_NODE, parent_id: ASSISTANT_ENTRY });
const pendingParsed = api.parseSessionHistory(SESSION_ID, historyWire(ADJUSTMENT, adjustmentText, false));
assert.deepEqual(pendingParsed.pending_proposals, [pendingReference]);
const pendingTool = history.historyToRounds(pendingParsed)[0].entries.at(-1);
assert.equal(pendingReference.display_entry_id, pendingTool.entry_id);
assert.equal(pendingReference.proposal_id, pendingTool.plan.proposal_id);
const confirmationNodeEntry = { type: "message", entry_id: CONFIRM_ENTRY, parent_id: RESULT_NODE, run_id: null, created_at: 4, message: { role: "user", text: "确认保存计划", timestamp: 4, attachments: [] } };
const savedOperation = {
  session_id: SESSION_ID, operation_id: u(0x12121212), business_kind: "plan", proposal_id: PROPOSAL_ID,
  display_entry_id: RESULT_NODE, confirmation_entry_id: CONFIRM_ENTRY, status: "saved",
  result: saveResult, error: null, created_at: CREATED_AT, updated_at: CREATED_AT,
};
const confirmedHistory = (op) => api.parseSessionHistory(SESSION_ID, historyWire(ADJUSTMENT, adjustmentText, false, { operation: op, entry: confirmationNodeEntry }));
const savedHistory = confirmedHistory(savedOperation);
assert.deepEqual(savedHistory.confirmations[0].result, saveResult);
assert.equal(savedHistory.confirmations[0].display_entry_id, pendingReference.display_entry_id);
assert.deepEqual(business.parsePlanSaveResult(saveResult).content, adjustmentPayload);
const confirmationRound = history.historyToRounds(savedHistory).at(-1);
assert.equal(confirmationRound.id, `confirmation:${CONFIRM_ENTRY}`);
assert.equal(confirmationRound.entries.length, 1);
assert.equal(confirmationRound.entries[0].request, "确认保存计划");
assert.deepEqual(confirmationRound.confirmation, { business_kind: "plan", proposal_id: PROPOSAL_ID, status: "saved", text: "已保存" });
for (const [status, extra, display] of [
  ["processing", { result: null, error: null }, { status: "processing", text: "确认处理中" }],
  ["failed", { result: null, error: { code: "plan_version_conflict", message: "当前计划已变化。" } }, { status: "failed", text: "保存失败", detail: "当前计划已变化。" }],
])
  assert.deepEqual(history.historyToRounds(confirmedHistory({ ...savedOperation, status, ...extra })).at(-1).confirmation, { business_kind: "plan", proposal_id: PROPOSAL_ID, ...display });
for (const values of [
  { status: "processing" }, { status: "saved", result: null }, { status: "failed" },
  { result: { ...saveResult, is_current: true } }, { result: { ...saveResult, created_at: CREATED_AT + 1 } },
  { result: { ...saveResult, proposal_id: OTHER_PROPOSAL_ID } }, { confirmation_entry_id: USER_ENTRY },
])
  assert.throws(() => confirmedHistory({ ...savedOperation, ...values }), /无效|缺少|含未定义字段|不一致|携带|配对|晚于/);

const planKeys = [[...PLAN_QUERY_KEY, "current"], [...PLAN_QUERY_KEY, "list"], [...PLAN_QUERY_KEY, "record", SAVED_PLAN_ID]];
const otherKeys = [["profile"], ["workout", "list"], ["plan_saved"]];
queryClient.getQueryCache().clear();
for (const key of [...planKeys, ...otherKeys]) queryClient.setQueryData(key, { seeded: true });
await queryClient.invalidateQueries({ queryKey: PLAN_QUERY_KEY });
for (const key of planKeys) assert.equal(queryClient.getQueryCache().find({ queryKey: key }).isStale(), true);
for (const key of otherKeys) assert.equal(queryClient.getQueryCache().find({ queryKey: key }).isStale(), false);
queryClient.clear();

const previousContent = { ...adjustmentPayload, notes: "上一版本的整体说明。" };
const previousRecord = { id: BASE_PLAN_ID, is_current: true, created_at: 1780000000000, content: previousContent };
const savedRecord = { id: SAVED_PLAN_ID, is_current: true, created_at: CREATED_AT, content: adjustmentPayload };
const scenario = { current: { status: 200, body: { id: BASE_PLAN_ID, content: previousContent } }, list: [previousRecord], records: new Map([[BASE_PLAN_ID, previousRecord], [SAVED_PLAN_ID, savedRecord]]) };
const stub = createHttpServer((req, res) => {
  const p = new URL(req.url, "http://127.0.0.1").pathname;
  const send = (status, body) => { res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" }); res.end(JSON.stringify(body)); };
  if (p === "/api/plans/current") return send(scenario.current.status, scenario.current.body);
  if (p === "/api/plans") return send(200, scenario.list);
  const rec = scenario.records.get(p.slice("/api/plans/".length));
  return rec ? send(200, rec) : send(404, { detail: { code: "plan_not_found", message: "计划版本不存在。" } });
});
await new Promise((r) => stub.listen(0, "127.0.0.1", r));
const stubOrigin = `http://127.0.0.1:${stub.address().port}`;
const nativeFetch = globalThis.fetch;
globalThis.fetch = (input, init) => nativeFetch(new URL(String(input), stubOrigin), init);

const observers = [
  { key: [...PLAN_QUERY_KEY, "current"], queryFn: ({ signal }) => api.getCurrentPlan(signal) },
  { key: [...PLAN_QUERY_KEY, "list"], queryFn: ({ signal }) => api.listPlans(signal) },
  { key: [...PLAN_QUERY_KEY, "record", SAVED_PLAN_ID], queryFn: ({ signal }) => api.getPlan(SAVED_PLAN_ID, signal) },
].map((spec) => ({ key: spec.key, observer: new QueryObserver(queryClient, { queryKey: spec.key, queryFn: spec.queryFn }) }));
const unsubscribe = observers.map((i) => i.observer.subscribe(() => {}));
const settle = async () => {
  for (let i = 0; i < 800; i += 1) {
    if (observers.every(({ observer }) => { const r = observer.getCurrentResult(); return !r.isFetching && (r.data !== undefined || r.error !== null); })) return;
    await new Promise((r) => setTimeout(r, 10));
  }
  assert.fail("计划查询未收敛");
};
queryClient.setQueryData(EXERCISE_EQUIPMENT_QUERY_KEY, equipment);
const renderPage = () => renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(PlansPage)));
const refreshPlans = async () => { await queryClient.invalidateQueries({ queryKey: PLAN_QUERY_KEY }); await settle(); };

await refreshPlans();
let page = renderPage();
assert.ok(page.includes("Day 1 · 推") && page.includes("上一版本的整体说明。") && page.includes(formatTimestamp(previousRecord.created_at)) && page.includes("查看完整内容"));
assert.equal(page.split(">当前<").length - 1, 1);
assert.equal(page.split(">Day 1 · 推<").length - 1, 1);

scenario.current = { status: 200, body: { id: null, content: null } };
scenario.list = [];
await refreshPlans();
page = renderPage();
assert.ok(page.includes("没有当前计划。") && page.includes("没有已保存的计划版本。"));

scenario.current = { status: 200, body: { id: BASE_PLAN_ID, content: previousContent } };
scenario.list = [previousRecord];
await refreshPlans();
scenario.current = { status: 500, body: { detail: { code: "internal_error", message: "当前计划查询失败。" } } };
await refreshPlans();
page = renderPage();
assert.ok(page.includes('role="alert"') && page.includes("当前计划查询失败。") && page.includes("上一版本的整体说明。") && !page.includes("没有当前计划。"));
assert.equal(observers[0].observer.getCurrentResult().isError, true);

const persistedAdjust = reactAgent.applyReActEvent(roundWithCalls([adjustCall()]), resultEvent(ADJUST_CALL, adjustmentText));
assert.deepEqual(entryOf(persistedAdjust, ADJUST_CALL).plan, adjustmentProposal);
scenario.current = { status: 200, body: { id: SAVED_PLAN_ID, content: adjustmentPayload } };
scenario.list = [savedRecord, { ...previousRecord, is_current: false }];
assert.equal(savedHistory.confirmations[0].result.proposal_id, entryOf(persistedAdjust, ADJUST_CALL).plan.proposal_id);
assert.equal(savedHistory.confirmations[0].status, "saved");
await queryClient.invalidateQueries({ queryKey: PLAN_QUERY_KEY });
await settle();
page = renderPage();
assert.ok(page.includes(planNotes.split("\n")[0]) && !page.includes("上一版本的整体说明。"));
assert.equal(page.split(">当前<").length - 1, 1);
assert.ok(page.indexOf(formatTimestamp(savedRecord.created_at)) < page.indexOf(">当前<") && page.indexOf(">当前<") < page.indexOf(formatTimestamp(previousRecord.created_at)));
const recordData = observers[2].observer.getCurrentResult().data;
assert.deepEqual(recordData.content, adjustmentPayload);
assert.ok(page.includes(renderPlan(recordData.content)));
await assert.rejects(() => api.getPlan(u(0xf0f0f0f0)), (e) => e instanceof reactAgent.ReActHttpError && e.http_status === 404 && e.code === "plan_not_found");
scenario.list = [{ ...previousRecord, is_current: 1 }];
await assert.rejects(() => api.listPlans(), /无效/);

unsubscribe.forEach((d) => d());
globalThis.fetch = nativeFetch;
queryClient.clear();
await new Promise((r) => stub.close(r));
console.log("PASS: 调整结果严格解析、紧凑看板与原始 notes 展示、实时与历史同一 schema 与身份、确认操作配对与 saved 刷新计划查询全部符合契约");
