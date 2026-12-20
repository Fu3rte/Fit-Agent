import assert from "node:assert/strict";
import { loadSrc, makeExercise, u } from "./_harness.mjs";

const [api, history, confirmations, { renderTranscript, primeEquipment }] = await loadSrc([
  "/src/lib/api.ts",
  "/src/features/chat/utils/sessionHistory.ts",
  "/src/features/chat/utils/confirmations.ts",
  "/scripts/confirmation-display-tree.tsx",
]);
primeEquipment();

const [sessionId, runId, request, planSource, planDisplay, workoutAddSource, workoutAddDisplay, workoutUpdateSource, workoutUpdateDisplay, confirmation] =
  [1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map(u);
const proposalIds = { plan: u(20), workoutAdd: u(21), workoutUpdate: u(22) };

const userNode = (entryId, parentId, text) => ({ type: "message", entry_id: entryId, parent_id: parentId, run_id: null, created_at: 1, message: { role: "user", text, timestamp: 1, attachments: [] } });
const callNode = (entryId, parentId, toolCallId, name, args) => ({
  type: "message", entry_id: entryId, parent_id: parentId, run_id: runId, created_at: 1,
  message: { role: "assistant", content: [{ content_index: 0, type: "tool_call", tool_call_id: toolCallId, name, arguments: args }], stop_reason: "toolUse", timestamp: 1 },
});
const resultNode = (entryId, parentId, toolCallId, name, payload) => ({
  type: "message", entry_id: entryId, parent_id: parentId, run_id: runId, created_at: 1,
  message: { role: "toolResult", tool_call_id: toolCallId, tool_name: name, content: JSON.stringify(payload), is_error: false, timestamp: 1 },
});

const planPayload = {
  proposal_id: proposalIds.plan, base_profile_version: 4, base_plan_id: null,
  payload: { repeat: null, days: [{ kind: "training", focus: " PLAN_MARKER ", exercises: [makeExercise({ exercise_id: null, name: "PLAN_EXERCISE", weight_kg: null, load_convention: null })], notes: null }], notes: null, suggested_fields: [] },
};
const workoutAddPayload = {
  proposal_id: proposalIds.workoutAdd, performed_on: "2026-10-11", base_workout_id: null, base_workout_version: null,
  payload: { exercises: [{ exercise_id: null, name: "WORKOUT_ADD_EXERCISE", load_convention: null, sets: [{ reps: 5, weight_kg: null, duration_seconds: null }] }], notes: null },
};
const workoutUpdatePayload = {
  ...workoutAddPayload, proposal_id: proposalIds.workoutUpdate, performed_on: "2026-10-12", base_workout_id: u(30), base_workout_version: 2,
  payload: { exercises: [{ exercise_id: null, name: "WORKOUT_UPDATE_EXERCISE", load_convention: null, sets: [{ reps: 6, weight_kg: null, duration_seconds: null }] }], notes: null },
};

const entries = [
  userNode(request, null, "整理计划与训练记录"),
  callNode(planSource, request, "tc-plan", "prepare_plan", planPayload),
  resultNode(planDisplay, planSource, "tc-plan", "prepare_plan", planPayload),
  callNode(workoutAddSource, planDisplay, "tc-add", "prepare_workout", workoutAddPayload),
  resultNode(workoutAddDisplay, workoutAddSource, "tc-add", "prepare_workout", workoutAddPayload),
  callNode(workoutUpdateSource, workoutAddDisplay, "tc-update", "prepare_workout", workoutUpdatePayload),
  resultNode(workoutUpdateDisplay, workoutUpdateSource, "tc-update", "prepare_workout", workoutUpdatePayload),
];
const reference = (kind, proposalId, displayEntryId, requestEntryId, overrides) => ({
  business_kind: kind, proposal_id: proposalId, status: "pending",
  request_entry_id: requestEntryId ?? request, source_entry_id: overrides?.source_entry_id ?? planSource,
  display_entry_id: displayEntryId, confirmation_entry_id: null, ...overrides,
});
const baseWire = (overrides) => ({
  session: { session_id: sessionId, title: "会话", active_leaf_id: overrides?.active_leaf_id ?? workoutUpdateDisplay, created_at: 1, updated_at: 2 },
  entries: overrides?.entries ?? entries,
  runs: [{ session_id: sessionId, run_id: runId, request_entry_id: request, last_entry_id: overrides?.last_entry_id ?? workoutUpdateDisplay, status: "completed", started_at: 1, finished_at: 2, error_code: null, error_message: null, stop_reason: null }],
  steering: [], confirmations: overrides?.confirmations ?? [],
  pending_proposals: overrides?.pending_proposals ?? [
    reference("plan", proposalIds.plan, planDisplay),
    reference("workout", proposalIds.workoutAdd, workoutAddDisplay, null, { source_entry_id: workoutAddSource }),
    reference("workout", proposalIds.workoutUpdate, workoutUpdateDisplay, null, { source_entry_id: workoutUpdateSource }),
  ],
});
const workoutSaveResult = (p, id, version) => ({
  proposal_id: p.proposal_id, id, performed_on: p.performed_on, version, content: p.payload,
  created_at: 1_700_000_000_000, updated_at: 1_700_000_000_000, saved_at: 1_700_000_000_000,
});
const failAction = () => { throw new Error("静态展示不发起操作"); };
const render = (rounds, props) => renderTranscript({
  sessionId, rounds, onRetry: failAction, onWithdraw: failAction, retrying: null,
  canEdit: true, canConfirm: true, proposals: [], confirmations: [],
  onConfirm: () => {}, onRetryConfirmation: failAction, onEdit: () => Promise.resolve(true), onRegenerate: failAction, ...props,
});
const count = (markup, needle) => markup.split(needle).length - 1;

{
  const parsed = api.parseSessionHistory(sessionId, baseWire());
  const markup = render(history.historyToRounds(parsed), { proposals: parsed.pending_proposals });
  assert.equal(count(markup, "确认保存计划"), 1);
  assert.equal(count(markup, "确认保存训练记录"), 2);
  assert.equal(markup.includes("确认保存画像"), false);
  const [planAt, addAt, updateAt, planBtn, wBtn0, wBtn1] = [
    markup.indexOf("PLAN_EXERCISE"), markup.indexOf("WORKOUT_ADD_EXERCISE"), markup.indexOf("WORKOUT_UPDATE_EXERCISE"),
    markup.indexOf("确认保存计划"), markup.indexOf("确认保存训练记录"), markup.lastIndexOf("确认保存训练记录"),
  ];
  assert.ok(planAt >= 0 && addAt >= 0 && updateAt >= 0);
  assert.ok(planAt < planBtn && planBtn < addAt && addAt < wBtn0 && wBtn0 < updateAt && updateAt < wBtn1);
  assert.ok(markup.includes("<button") && markup.includes("确认保存计划</button>"));
}

{
  const parsed = api.parseSessionHistory(sessionId, baseWire());
  assert.equal(count(render(history.historyToRounds(parsed), { proposals: parsed.pending_proposals, canConfirm: false }), 'disabled=""'), 3);
  const processing = api.parseSessionHistory(sessionId, baseWire({ pending_proposals: [reference("plan", proposalIds.plan, planDisplay, null, { status: "processing" })] }));
  const processingMarkup = render(history.historyToRounds(processing), { proposals: processing.pending_proposals });
  assert.equal(count(processingMarkup, "确认保存"), 0);
  assert.ok(processingMarkup.includes("PLAN_EXERCISE"));
  const saved = api.parseSessionHistory(sessionId, baseWire({ pending_proposals: [] }));
  assert.equal(count(render(history.historyToRounds(saved), { proposals: saved.pending_proposals }), "确认保存"), 0);
}

{
  const operation = {
    session_id: sessionId, operation_id: u(40), business_kind: "workout", proposal_id: proposalIds.workoutUpdate,
    display_entry_id: workoutUpdateDisplay, confirmation_entry_id: confirmation, status: "saved",
    result: workoutSaveResult(workoutUpdatePayload, u(41), 3), error: null, created_at: 1, updated_at: 2,
  };
  const parsed = api.parseSessionHistory(sessionId, baseWire({
    entries: [...entries, userNode(confirmation, workoutUpdateDisplay, "确认保存训练记录")],
    active_leaf_id: confirmation, last_entry_id: workoutUpdateDisplay,
    confirmations: [operation, { ...operation, operation_id: u(42) }],
    pending_proposals: [
      reference("plan", proposalIds.plan, planDisplay),
      reference("workout", proposalIds.workoutAdd, workoutAddDisplay, null, { source_entry_id: workoutAddSource }),
    ],
  }));
  const rounds = history.historyToRounds(parsed);
  const markup = render(rounds, { proposals: parsed.pending_proposals });
  const round = rounds.find((item) => item.confirmation !== undefined);
  assert.equal(round.id, `confirmation:${confirmation}`);
  assert.equal(round.run_id, undefined);
  assert.equal(round.confirmation.text, "已保存");
  assert.equal(count(markup, "已保存"), 1);
  assert.equal(count(markup, "确认保存训练记录 · 已保存"), 1);
  assert.equal(count(markup, "确认保存训练记录"), 3);
  assert.equal(count(markup, 'aria-label="重新生成"'), count(markup, 'aria-label="编辑消息"') - 1);
  assert.ok(markup.includes("WORKOUT_UPDATE_EXERCISE"));
}

{
  const failed = {
    session_id: sessionId, operation_id: u(50), business_kind: "plan", proposal_id: proposalIds.plan,
    display_entry_id: planDisplay, confirmation_entry_id: confirmation, status: "failed", result: null,
    error: { code: "invalid_business_payload", message: "内容校验失败。", errors: [{ path: "/days/0", message: "训练日缺少动作" }] },
    created_at: 1, updated_at: 2,
  };
  const parsed = api.parseSessionHistory(sessionId, baseWire({
    entries: [...entries, userNode(confirmation, workoutUpdateDisplay, "确认保存计划")],
    active_leaf_id: confirmation, last_entry_id: workoutUpdateDisplay, confirmations: [failed], pending_proposals: [],
  }));
  const markup = render(history.historyToRounds(parsed), { proposals: parsed.pending_proposals });
  assert.ok(markup.includes("保存失败") && markup.includes("训练日缺少动作") && !markup.includes("已保存"));
}

{
  const attempts = [{
    session_id: sessionId,
    request: { operation_id: u(60), business_kind: "plan", proposal_id: proposalIds.plan, display_entry_id: planDisplay },
    created_at: 1, phase: "processing", operation: null,
  }];
  const proposals = [
    reference("plan", proposalIds.plan, planDisplay),
    reference("workout", proposalIds.workoutAdd, workoutAddDisplay, null, { source_entry_id: workoutAddSource }),
  ];
  const state = (kind, pid, did, ps, as, can) => confirmations.confirmationButtonState(kind, pid, did, ps, as, can);
  assert.deepEqual([state("plan", proposalIds.plan, planDisplay, proposals, [], true), state("workout", proposalIds.workoutAdd, workoutAddDisplay, proposals, [], true)], ["available", "available"]);
  assert.deepEqual([state("plan", proposalIds.plan, planDisplay, proposals, attempts, true), state("workout", proposalIds.workoutAdd, workoutAddDisplay, proposals, attempts, true)], ["busy", "busy"]);
  assert.equal(state("workout", proposalIds.workoutAdd, u(99), proposals, [], true), "unavailable");
  assert.equal(state("workout", proposalIds.workoutAdd, workoutAddDisplay, [], [], true), "unavailable");
  assert.equal(state("workout", proposalIds.workoutAdd, workoutAddDisplay, proposals, [], false), "busy");
}

console.log("PASS: 三类快照入口绑定与顺序、占用与失效不开放提交、确认节点独立展示与去重、失败原因展示、多份内容分别确认");
