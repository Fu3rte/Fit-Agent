import assert from "node:assert/strict";
import { loadSrc, makeProfile, u } from "./_harness.mjs";

const [{ applyReActEvent }, { historyToRounds, mergeHistoryRounds }, { parseProfileContent, parseProfileResponse, parseProfileProposalArguments }] =
  await loadSrc(["/src/features/chat/utils/reactAgent.ts", "/src/features/chat/utils/sessionHistory.ts", "/src/lib/business.ts"]);

const [runId, sessionId, userEntry, assistantId, prepareNode, proposalId] = [1, 2, 3, 4, 5, 6].map(u);
const prepareCall = "tc-prepare";
const payload = makeProfile({ environment: "家庭", availability: "每周三晚", forbidden_exercise_ids: [], height_cm: 175.5, body_weight_kg: 70.25 });

assert.deepEqual(parseProfileContent(payload), payload);
assert.deepEqual(parseProfileResponse({ version: null, content: null }), { version: null, content: null });
for (const key of ["height_cm", "body_weight_kg", "body_weight_measured_on"]) {
  const missing = { ...payload };
  delete missing[key];
  assert.throws(() => parseProfileContent(missing), `${key} 缺失须拒绝`);
}
for (const key of ["height_cm", "body_weight_kg"])
  for (const invalid of [null, true, "70", 0, -1, NaN, Infinity, -Infinity])
    assert.throws(() => parseProfileContent({ ...payload, [key]: invalid }), `${key} 非法值须拒绝`);
for (const invalid of ["2025-02-29", "2024-13-01", "0000-01-01", "2024-2-01", 20240229])
  assert.throws(() => parseProfileContent({ ...payload, body_weight_measured_on: invalid }));
for (const date of ["0001-01-01", "0099-12-31", "2024-02-29"])
  assert.equal(parseProfileContent({ ...payload, body_weight_measured_on: date }).body_weight_measured_on, date);
assert.throws(() => parseProfileContent({ ...payload, extra: 1 }));
assert.throws(() => parseProfileProposalArguments({ profile_id: 1, base_profile_version: null, payload: { ...payload, height_cm: null } }));

const prepareArguments = { profile_id: 1, base_profile_version: 2, payload };
const prepared = JSON.stringify({ proposal_id: proposalId, profile_id: 1, base_profile_version: 2, payload });
const event = (name, data) => ({ event: name, data: { run_id: runId, ...data } });
const callBlock = (callId, name, args) => ({ content_index: 0, type: "tool_call", tool_call_id: callId, name, arguments: args });
const buildHistory = (args, content) => ({
  session: { session_id: sessionId, title: "会话", active_leaf_id: prepareNode, created_at: 1, updated_at: 2 },
  entries: [
    { type: "message", entry_id: userEntry, parent_id: null, run_id: null, created_at: 1, message: { role: "user", text: "整理画像。", timestamp: 1, attachments: [] } },
    { type: "message", entry_id: assistantId, parent_id: userEntry, run_id: runId, created_at: 2, message: { role: "assistant", content: [callBlock(prepareCall, "prepare_profile_update", args)], stop_reason: "toolUse", timestamp: 2 } },
    { type: "message", entry_id: prepareNode, parent_id: assistantId, run_id: runId, created_at: 3, message: { role: "toolResult", tool_call_id: prepareCall, tool_name: "prepare_profile_update", content, is_error: false, timestamp: 3 } },
  ],
  runs: [{ session_id: sessionId, run_id: runId, request_entry_id: userEntry, last_entry_id: prepareNode, status: "completed", started_at: 1, finished_at: 4, error_code: null, error_message: null, stop_reason: null }],
  steering: [], confirmations: [], pending_proposals: [],
});
function roundWithTool(callId, name, args) {
  let round = { id: runId, run_id: runId, entries: [], status: "running" };
  round = applyReActEvent(round, event("message_start", { message_id: assistantId, content: [] }));
  round = applyReActEvent(round, event("message_end", { message_id: assistantId, content: [callBlock(callId, name, args)], stop_reason: "toolUse", entry_id: assistantId, parent_id: userEntry }));
  return applyReActEvent(round, event("tool_start", { tool_call_id: callId, name, arguments: args }));
}
const preparedRound = () => roundWithTool(prepareCall, "prepare_profile_update", prepareArguments);

let round = preparedRound();
assert.equal(round.entries.at(-1).profile, undefined, "调用中无画像展示");
round = applyReActEvent(round, event("tool_execution_end", { tool_call_id: prepareCall, tool_name: "prepare_profile_update", content: prepared, is_error: false }));
assert.equal(round.entries.at(-1).profile, undefined, "执行完成通知不冒充已持久化节点");
assert.equal(round.entries.length, 2, "执行通知不产生额外展示条目");

round = applyReActEvent(round, event("tool_result", { tool_call_id: prepareCall, content: prepared, is_error: false, entry_id: prepareNode, parent_id: assistantId }));
const liveTool = round.entries.at(-1);
assert.equal(liveTool.kind, "tool");
assert.deepEqual(liveTool.profile, { proposal_id: proposalId, profile_id: 1, base_profile_version: 2, payload }, "展示条目携带快照完整对象");
assert.equal(liveTool.entry_id, prepareNode, "结果节点身份保留为展示节点");
assert.equal(liveTool.id, prepareCall, "工具调用身份保留");
assert.equal(round.entries.length, 2, "实时展示不新增条目，无重复画像");

const historyRounds = historyToRounds(buildHistory(prepareArguments, prepared));
assert.equal(historyRounds.length, 1, "历史重建为单一轮次");
assert.deepEqual(historyRounds[0].entries.at(-1).profile, liveTool.profile, "实时与历史画像展示一致");
assert.equal(historyRounds[0].entries.at(-1).id, liveTool.id, "画像展示按工具调用身份去重");

const merged = mergeHistoryRounds([{ id: runId, run_id: runId, request_entry_id: userEntry, entries: round.entries, status: "running" }], historyRounds);
assert.equal(merged.length, 1, "同运行合并为单一轮次");
assert.equal(merged[0].entries.filter((item) => item.kind === "tool" && item.profile !== undefined).length, 1, "历史刷新不重复画像展示");

assert.throws(() => applyReActEvent(preparedRound(), event("tool_result", {
  tool_call_id: prepareCall, content: JSON.stringify({ ...JSON.parse(prepared), extra: 1 }), is_error: false, entry_id: prepareNode, parent_id: assistantId,
})), /含未定义字段/, "快照含未定义字段在解析位置报错");
const failedRound = applyReActEvent(preparedRound(), event("tool_result", {
  tool_call_id: prepareCall,
  content: JSON.stringify({ code: "invalid_business_payload", message: "字段无效。", errors: [{ path: "/goal", message: "缺少内容。" }] }),
  is_error: true, entry_id: prepareNode, parent_id: assistantId,
}));
assert.equal(failedRound.entries.at(-1).profile, undefined, "失败结果不展示画像");
assert.equal(failedRound.entries.at(-1).status, "failed", "失败结果按失败展示");

for (const equipment of [null, [], ["barbell"], ["barbell", "dumbbell"]]) {
  const variant = { ...payload, unavailable_equipment: equipment };
  const variantArgs = { profile_id: 1, base_profile_version: 2, payload: variant };
  const variantContent = JSON.stringify({ proposal_id: proposalId, profile_id: 1, base_profile_version: 2, payload: variant });
  const liveVariant = applyReActEvent(roundWithTool(prepareCall, "prepare_profile_update", variantArgs), event("tool_result", {
    tool_call_id: prepareCall, content: variantContent, is_error: false, entry_id: prepareNode, parent_id: assistantId,
  }));
  assert.deepEqual(liveVariant.entries.at(-1).profile.payload.unavailable_equipment, equipment, `实时结果保留不可用器械 ${JSON.stringify(equipment)}`);
  assert.deepEqual(historyToRounds(buildHistory(variantArgs, variantContent))[0].entries.at(-1).profile.payload.unavailable_equipment, equipment, `历史恢复保留不可用器械 ${JSON.stringify(equipment)}`);
}

console.log("PASS: 画像快照完整对象展示、实时与历史一致、不可用器械三种状态保留、失败与协议异常不形成展示");
