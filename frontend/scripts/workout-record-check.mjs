import assert from "node:assert/strict";
import { loadSrc, u } from "./_harness.mjs";

const [{ applyReActEvent }, { historyToRounds, mergeHistoryRounds }, business, browse, { renderWorkoutFields }] =
  await loadSrc([
    "/src/features/chat/utils/reactAgent.ts",
    "/src/features/chat/utils/sessionHistory.ts",
    "/src/lib/business.ts",
    "/src/features/workout/workoutBrowse.ts",
    "/scripts/workout-fields-tree.tsx",
  ]);

const [runId, sessionId, userEntry, assistantId, prepareNode, proposalId, , baseWorkoutId, savedWorkoutId] =
  [1, 2, 3, 4, 5, 6, 7, 8, 9].map(u);
const prepareCall = "tc-prepare";
const payload = {
  exercises: [
    { exercise_id: "0409", name: "杠铃深蹲", load_convention: "barbell_total", sets: [{ reps: 5, weight_kg: 100, duration_seconds: null }, { reps: null, weight_kg: null, duration_seconds: null }] },
    { exercise_id: null, name: "俯卧撑", load_convention: null, sets: [] },
  ],
  notes: null,
};
const withoutFeedback = renderWorkoutFields(payload);
assert.ok(withoutFeedback.includes("杠铃深蹲"));
assert.ok(!withoutFeedback.includes("训练感受"), "notes=null 时隐藏训练感受区域");
const feedback = "最后一组很吃力，右肩有点不适";
const withFeedback = renderWorkoutFields({ ...payload, notes: feedback });
assert.ok(withFeedback.includes("训练感受"));
assert.ok(withFeedback.includes(feedback), "明确训练反馈完整展示");

const proposal = { proposal_id: proposalId, performed_on: "2026-06-01", base_workout_id: baseWorkoutId, base_workout_version: 2, payload };
const prepared = JSON.stringify(proposal);
const record = { id: savedWorkoutId, performed_on: "2026-06-01", version: 3, content: payload, created_at: 1780000000000, updated_at: 1780272000000 };
const event = (name, data) => ({ event: name, data: { run_id: runId, ...data } });
const callBlock = (callId, name, args) => ({ content_index: 0, type: "tool_call", tool_call_id: callId, name, arguments: args });
const roundWithTool = (callId, name, args) => {
  let round = { id: runId, run_id: runId, entries: [], status: "running" };
  round = applyReActEvent(round, event("message_start", { message_id: assistantId, content: [] }));
  round = applyReActEvent(round, event("message_end", { message_id: assistantId, content: [callBlock(callId, name, args)], stop_reason: "toolUse", entry_id: assistantId, parent_id: userEntry }));
  return applyReActEvent(round, event("tool_start", { tool_call_id: callId, name, arguments: args }));
};
const preparedRound = () => roundWithTool(prepareCall, "prepare_workout", { performed_on: "2026-06-01", payload });

let round = preparedRound();
round = applyReActEvent(round, event("tool_execution_update", { tool_call_id: prepareCall, tool_name: "prepare_workout", content: prepared, is_error: false }));
assert.equal(round.entries.at(-1).workout, undefined, "进度事件不冒充待确认展示");
round = applyReActEvent(round, event("tool_execution_end", { tool_call_id: prepareCall, tool_name: "prepare_workout", content: prepared, is_error: false }));
assert.equal(round.entries.at(-1).workout, undefined, "执行完成通知不冒充已持久化节点");
assert.equal(round.entries.length, 2, "执行通知不产生额外展示条目");

round = applyReActEvent(round, event("tool_result", { tool_call_id: prepareCall, content: prepared, is_error: false, entry_id: prepareNode, parent_id: assistantId }));
const liveTool = round.entries.at(-1);
assert.equal(liveTool.kind, "tool");
assert.deepEqual(liveTool.workout, proposal, "展示内容即快照的日期与完整 payload");
assert.equal(liveTool.workout.payload.exercises[1].sets.length, 0, "sets=[] 保持组数未知");
assert.deepEqual(liveTool.workout.payload.exercises[0].sets[1], { reps: null, weight_kg: null, duration_seconds: null }, "已知组的全未知数值保留");
assert.equal(liveTool.entry_id, prepareNode, "结果节点身份保留为展示节点");
assert.equal(liveTool.id, prepareCall, "工具调用身份保留");
assert.equal(round.entries.length, 2, "实时展示不新增条目，无重复训练记录");

const historyRounds = historyToRounds({
  session: { session_id: sessionId, title: "会话", active_leaf_id: prepareNode, created_at: 1, updated_at: 2 },
  entries: [
    { type: "message", entry_id: userEntry, parent_id: null, run_id: null, created_at: 1, message: { role: "user", text: "记录今天的训练。", timestamp: 1, attachments: [] } },
    { type: "message", entry_id: assistantId, parent_id: userEntry, run_id: runId, created_at: 2, message: { role: "assistant", content: [callBlock(prepareCall, "prepare_workout", { performed_on: "2026-06-01", payload })], stop_reason: "toolUse", timestamp: 2 } },
    { type: "message", entry_id: prepareNode, parent_id: assistantId, run_id: runId, created_at: 3, message: { role: "toolResult", tool_call_id: prepareCall, tool_name: "prepare_workout", content: prepared, is_error: false, timestamp: 3 } },
  ],
  runs: [{ session_id: sessionId, run_id: runId, request_entry_id: userEntry, last_entry_id: prepareNode, status: "completed", started_at: 1, finished_at: 4, error_code: null, error_message: null, stop_reason: null }],
  steering: [], confirmations: [], pending_proposals: [],
});
assert.equal(historyRounds.length, 1, "历史重建为单一轮次");
assert.deepEqual(historyRounds[0].entries.at(-1).workout, liveTool.workout, "实时与历史训练展示一致");
assert.equal(historyRounds[0].entries.at(-1).id, liveTool.id, "训练展示按工具调用身份去重");

const merged = mergeHistoryRounds([{ id: runId, run_id: runId, request_entry_id: userEntry, entries: round.entries, status: "running" }], historyRounds);
assert.equal(merged.length, 1, "同运行合并为单一轮次");
assert.equal(merged[0].entries.filter((item) => item.kind === "tool" && item.workout !== undefined).length, 1, "历史刷新不重复训练记录展示");

for (const [name, broken] of [
  ["未定义字段", { ...proposal, extra: 1 }],
  ["缺少实际动作", { ...proposal, payload: { ...payload, exercises: [] } }],
  ["字符串数值", { ...proposal, payload: { ...payload, exercises: [{ ...payload.exercises[0], sets: [{ reps: "10", weight_kg: null, duration_seconds: null }] }] } }],
  ["零次数", { ...proposal, payload: { ...payload, exercises: [{ ...payload.exercises[0], sets: [{ reps: 0, weight_kg: null, duration_seconds: null }] }] } }],
  ["重量缺口径", { ...proposal, payload: { ...payload, exercises: [{ exercise_id: null, name: "卧推", load_convention: null, sets: [{ reps: null, weight_kg: 60, duration_seconds: null }] }] } }],
  ["空白感受", { ...proposal, payload: { ...payload, notes: "   " } }],
  ["依据身份不完整", { ...proposal, base_workout_id: null }],
  ["非法日期", { ...proposal, performed_on: "2026-02-30" }],
])
  assert.throws(() => applyReActEvent(preparedRound(), event("tool_result", { tool_call_id: prepareCall, content: JSON.stringify(broken), is_error: false, entry_id: prepareNode, parent_id: assistantId })), /无效|缺少|含未定义字段|不完整/, `${name} 在解析位置报错`);

const failedRound = applyReActEvent(preparedRound(), event("tool_result", {
  tool_call_id: prepareCall,
  content: JSON.stringify({ code: "invalid_business_payload", message: "字段无效。", errors: [{ path: "/payload/exercises/0/sets", message: "组数据无效。" }] }),
  is_error: true, entry_id: prepareNode, parent_id: assistantId,
}));
assert.equal(failedRound.entries.at(-1).workout, undefined, "失败结果不展示待确认记录");
assert.equal(failedRound.entries.at(-1).status, "failed", "失败结果按失败展示");

const created = { ...proposal, base_workout_id: null, base_workout_version: null };
assert.deepEqual(business.parseWorkoutProposal(created), created, "新增快照依据同时为空");
assert.throws(() => business.parseWorkoutList({ items: [], page: 1, page_size: 101, total: 0 }), /page_size 无效/, "超出范围的每页条数被拒绝");
assert.throws(() => business.parseWorkoutList({ items: [record], page: 1, page_size: 10, total: -1 }), /total 无效/, "负数总数被拒绝");
assert.throws(() => business.parseWorkoutList({ items: [record], page: 1, page_size: 10 }), /缺少必填字段/, "缺少总数的响应被拒绝");
assert.deepEqual(business.parseWorkoutRecord(record), record, "完整记录通过校验并保留全部字段");
for (const performed_on of ["0001-01-01", "0099-12-31", "2024-02-29"])
  assert.equal(business.parseWorkoutRecord({ ...record, performed_on }).performed_on, performed_on, "有效训练日期保持原值");
for (const performed_on of ["0000-01-01", "0099-02-29", "2025-02-29"])
  assert.throws(() => business.parseWorkoutRecord({ ...record, performed_on }), /performed_on 无效/, "非法训练日期被拒绝");
assert.throws(() => business.parseWorkoutRecord({ ...record, version: 0 }), /version 无效/, "非正整数版本被拒绝");

const today = "2026-06-01";
for (const [start, end, expected] of [["", "", false], [today, "", false], ["", today, false], [today, today, false], ["2026-06-02", today, true]])
  assert.equal(browse.isRejectedDateRange(start, end), expected);

const onPage = [
  { ...record, id: u(50), performed_on: "2026-06-03" },
  { ...record, id: u(51), performed_on: "2026-06-02" },
  { ...record, id: u(52), performed_on: today },
];
assert.equal(browse.resolveSelectedRecord(onPage, null).id, onPage[0].id);
assert.equal(browse.resolveSelectedRecord(onPage, onPage[1].id).id, onPage[1].id);
assert.equal(browse.resolveSelectedRecord(onPage, u(60)).id, onPage[0].id);
assert.equal(browse.resolveSelectedRecord([], null), null);
const refreshed = [{ ...onPage[1], version: 4, content: { ...payload, notes: "状态良好" } }, onPage[0]];
assert.equal(browse.resolveSelectedRecord(refreshed, onPage[1].id).content.notes, "状态良好");

const oneKnownSet = { ...payload.exercises[0], sets: payload.exercises[0].sets.slice(0, 1) };
const noSet = { ...payload.exercises[0], sets: [] };
assert.equal(browse.describeWorkoutContent(payload), "2 个动作 · 已知 2 组 · 1 个动作组数未知");
assert.equal(browse.describeWorkoutContent({ exercises: [oneKnownSet, noSet, noSet], notes: null }), "3 个动作 · 已知 1 组 · 2 个动作组数未知");
assert.equal(browse.describeWorkoutContent({ exercises: [noSet, noSet], notes: null }), "2 个动作 · 组数未知");
assert.equal(browse.describeWorkoutContent({ exercises: [payload.exercises[0], oneKnownSet], notes: null }), "2 个动作 · 3 组");

// 日历月份计算、范围边界与选中日期逻辑
assert.deepEqual(browse.monthParts("2026-11"), { year: 2026, month: 11 });
assert.equal(browse.shiftMonth("2026-01", -1), "2025-12");
assert.equal(browse.shiftMonth("2026-12", 1), "2027-01");
assert.equal(browse.shiftMonth("2026-03", -15), "2024-12");
assert.deepEqual(browse.monthDateRange("2024-02"), { date_from: "2024-02-01", date_to: "2024-02-29" });
assert.deepEqual(browse.monthDateRange("2025-02"), { date_from: "2025-02-01", date_to: "2025-02-28" });
assert.deepEqual(browse.monthDateRange("2026-11"), { date_from: "2026-11-01", date_to: "2026-11-30" });

// 2026-11-01 是周日 -> 周一起点前导 6 个空白，共 36 格
const novGrid = browse.buildMonthGrid("2026-11");
assert.equal(novGrid.slice(0, 6).every((c) => c === null), true);
assert.equal(novGrid[6], "2026-11-01");
assert.equal(novGrid.at(-1), "2026-11-30");
assert.equal(novGrid.length, 36);
// 2026-06-01 是周一 -> 无前导空白，共 30 格
const junGrid = browse.buildMonthGrid("2026-06");
assert.equal(junGrid[0], "2026-06-01");
assert.equal(junGrid.length, 30);

assert.deepEqual(
  browse.computeMonthBounds("2026-01-05", "2026-06-20", "2026-12"),
  { min: "2026-01", max: "2026-12", initial: "2026-06" },
);
assert.deepEqual(
  browse.computeMonthBounds("2026-03-01", "2027-02-10", "2026-12"),
  { min: "2026-03", max: "2027-02", initial: "2027-02" },
);
assert.deepEqual(
  browse.computeMonthBounds(null, null, "2026-12"),
  { min: "2026-12", max: "2026-12", initial: "2026-12" },
);
assert.equal(browse.clampMonth("2025-12", "2026-01", "2026-12"), "2026-01");
assert.equal(browse.clampMonth("2027-01", "2026-01", "2026-12"), "2026-12");
assert.equal(browse.clampMonth("2026-05", "2026-01", "2026-12"), "2026-05");

const sameDayA = { ...record, id: u(70), performed_on: "2026-06-10" };
const sameDayB = { ...record, id: u(71), performed_on: "2026-06-10" };
const earlierJun = { ...record, id: u(72), performed_on: "2026-06-02" };
const otherMonth = { ...record, id: u(73), performed_on: "2026-05-29" };
const monthItems = [sameDayA, sameDayB, earlierJun, otherMonth];
const grouped = browse.groupRecordsByDate(monthItems);
assert.equal(grouped.get("2026-06-10").length, 2);
assert.equal(grouped.get("2026-06-02").length, 1);

assert.equal(browse.latestDateInMonth(monthItems, "2026-06"), "2026-06-10");
assert.equal(browse.latestDateInMonth(monthItems, "2026-07"), null);
assert.equal(browse.resolveSelectedDate(monthItems, null, "2026-06"), "2026-06-10");
assert.equal(browse.resolveSelectedDate(monthItems, "2026-06-02", "2026-06"), "2026-06-02");
assert.equal(browse.resolveSelectedDate(monthItems, "2026-06-25", "2026-06"), "2026-06-10");
assert.equal(browse.resolveSelectedDate(monthItems, "2026-05-29", "2026-06"), "2026-06-10");
assert.equal(browse.resolveSelectedDate(monthItems, "2026-07-01", "2026-07"), null);

assert.equal(browse.formatDayLabel("2026-06-03"), "6 月 3 日");
assert.equal(browse.weekdayCN("2026-11-01"), "周日");
assert.equal(browse.weekdayCN("2026-06-01"), "周一");
assert.equal(
  browse.describeDayRecords("2026-06-02", [{ ...record, content: { exercises: [oneKnownSet], notes: null } }]),
  "周二 · 1 个动作 · 1 组",
);
assert.equal(
  browse.describeDayRecords("2026-06-10", [
    { ...sameDayA, content: { exercises: [oneKnownSet], notes: null } },
    { ...sameDayB, content: { exercises: [oneKnownSet, noSet], notes: null } },
  ]),
  "周三 · 2 条记录 · 3 个动作 · 已知 2 组 · 1 个动作组数未知",
);

console.log("PASS: 训练记录待确认快照完整对象展示、实时与历史一致、未知值保持 null、协议异常就地报错、日期筛选边界与列表选中保持有效");
