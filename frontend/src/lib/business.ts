import type {
  AttachmentContentWire, AttachmentInputWire, AttachmentWire, ConfirmationBusinessKindWire,
  ConfirmationErrorWire, ConfirmationSaveResultWire, CurrentPlanWire, ModelApi,
  PendingProposalReferenceWire, PlanAdjustmentProposalWire, PlanBusinessErrorWire,
  PlanContentWire, PlanDayWire, PlanExerciseWire, PlanGetArgumentsWire, PlanImportArgumentsWire,
  PlanImportProposalWire, PlanListWire, PlanProposalArgumentsWire, PlanProposalWire,
  PlanRecordWire, PlanSaveArgumentsWire, PlanSaveResultWire, PlanStatusArgumentsWire,
  PlanStatusResultWire, ProfileContentWire, ProfileProposalArgumentsWire, ProfileProposalWire,
  ProfileResponseWire, ProfileSaveArgumentsWire, ProfileSaveResultWire, ProfileStatusArgumentsWire,
  ProfileStatusResultWire, ProviderStatusWire, ProviderTestWire, ProviderWriteBody,
  SaveConfirmationOperationWire, SaveConfirmationRequestWire, WorkoutContentWire,
  WorkoutExerciseWire, WorkoutListWire, WorkoutProposalWire, WorkoutRecordWire,
  WorkoutSaveResultWire, WorkoutSetWire, WorkoutStatusResultWire,
} from "@/lib/contract";

export const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const BASE64_PATTERN = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
const DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/;

export const isObject = (v: unknown): v is Record<string, unknown> => v !== null && typeof v === "object" && !Array.isArray(v);
function fail(msg: string): never { throw new Error(msg); }
const nullable = <T>(v: unknown, fn: (x: unknown, f: string) => T, f: string): T | null => (v === null ? null : fn(v, f));
const obj = (v: unknown, keys: readonly string[], label: string): Record<string, unknown> => {
  if (!isObject(v)) fail(`${label}无效。`);
  exactKeys(v, keys, label);
  return v;
};

export const requireUuid = (v: unknown, f: string): string => typeof v === "string" && UUID_PATTERN.test(v) ? v : fail(`${f} 身份无效。`);
export const nullableUuid = (v: unknown, f: string): string | null => nullable(v, requireUuid, f);
export const requireString = (v: unknown, f: string): string => typeof v === "string" && v !== "" ? v : fail(`${f} 无效。`);
export const requireText = (v: unknown, f: string): string => typeof v === "string" ? v : fail(`${f} 无效。`);
export const nullableString = (v: unknown, f: string): string | null => nullable(v, requireString, f);
export const requireMillis = (v: unknown, f: string): number => Number.isSafeInteger(v) && (v as number) >= 0 ? (v as number) : fail(`${f} 无效。`);
export const nullableMillis = (v: unknown, f: string): number | null => nullable(v, requireMillis, f);
export const requireNonNegativeInt = requireMillis;
export const requireBoolean = (v: unknown, f: string): boolean => typeof v === "boolean" ? v : fail(`${f} 无效。`);
export const requireEnum = <T extends string>(v: unknown, allowed: readonly T[], f: string): T =>
  typeof v === "string" && (allowed as readonly string[]).includes(v) ? (v as T) : fail(`${f} 无效。`);
export const requireArray = (v: unknown, f: string): unknown[] => Array.isArray(v) ? v : fail(`${f} 无效。`);

export function exactKeys(value: Record<string, unknown>, keys: readonly string[], field: string): void {
  const known = new Set(keys);
  for (const key of Object.keys(value)) if (!known.has(key)) fail(`${field} 含未定义字段。`);
  for (const key of keys) if (!(key in value)) fail(`${field} 缺少必填字段。`);
}

const requirePositiveInt = (v: unknown, f: string): number => Number.isSafeInteger(v) && (v as number) >= 1 ? (v as number) : fail(`${f} 无效。`);
const requireBase64 = (v: unknown, f: string): string => typeof v === "string" && BASE64_PATTERN.test(v) ? v : fail(`${f} 无效。`);
const requireNonBlank = (v: unknown, f: string): string => { const t = requireString(v, f); return t.trim() === "" ? fail(`${f} 无效。`) : t; };
const nullableNonBlank = (v: unknown, f: string): string | null => nullable(v, requireNonBlank, f);
const requireNonNegative = (v: unknown, f: string): number => typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : fail(`${f} 无效。`);
const requirePositiveNumber = (v: unknown, f: string): number => typeof v === "number" && Number.isFinite(v) && v > 0 ? v : fail(`${f} 无效。`);
const requireTargetProfile = (v: unknown, f: string): number => Number.isSafeInteger(v) && v === 1 ? 1 : fail(`${f} 画像标识无效。`);
const requireDate = (v: unknown, f: string): string => {
  if (typeof v !== "string" || !DATE_PATTERN.test(v)) return fail(`${f} 无效。`);
  const [y, m, d] = v.split("-").map(Number);
  const dt = new Date(0);
  dt.setUTCFullYear(y, m - 1, d);
  return y >= 1 && dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d ? v : fail(`${f} 无效。`);
};
const requireFieldPath = (v: unknown, f: string): string => {
  const t = requireNonBlank(v, f);
  return t.startsWith("/") ? t : fail(`${f} 无效。`);
};
const uniqueList = <T>(list: T[], key: (item: T) => string, msg: string): T[] =>
  new Set(list.map(key)).size === list.length ? list : fail(msg);

const PROPOSAL_STATUSES = ["pending", "processing", "saved", "invalidated", "conflicted"] as const;
const TEXT_KEYS = ["goal", "experience", "environment", "availability", "health_notes", "movement_restrictions"] as const;
const LIST_KEYS = ["unavailable_equipment", "forbidden_exercise_ids"] as const;
const SAVE_ARGS_KEYS = ["proposal_id", "display_entry_id", "confirmation_entry_id"] as const;
const STATUS_KEYS = ["proposal_id", "status", "result"] as const;
const WORKOUT_LOAD_CONVENTIONS = ["per_implement", "barbell_total", "machine_display", "plates_total", "per_side", "added_weight", "assistance_weight"] as const;
const PLAN_DAY_KINDS = ["training", "rest"] as const;
const PLAN_ERROR_CODES = [
  "plan_not_found", "plan_proposal_not_found", "plan_proposal_invalidated", "plan_save_processing",
  "plan_version_conflict", "profile_required", "profile_version_conflict", "plan_confirmation_invalid",
  "plan_access_denied", "proposal_already_saved", "session_not_found",
] as const;

function parseSaveArgs(v: unknown, label: string): ProfileSaveArgumentsWire {
  const r = obj(v, SAVE_ARGS_KEYS, label);
  return {
    proposal_id: requireUuid(r.proposal_id, "proposal_id"),
    display_entry_id: requireUuid(r.display_entry_id, "display_entry_id"),
    confirmation_entry_id: requireUuid(r.confirmation_entry_id, "confirmation_entry_id"),
  };
}

function parseStatusResult<T extends { proposal_id: string }>(
  v: unknown, label: string, parseResult: (x: unknown) => T,
): { proposal_id: string; status: "saved"; result: T } | { proposal_id: string; status: Exclude<(typeof PROPOSAL_STATUSES)[number], "saved">; result: null } {
  const r = obj(v, STATUS_KEYS, label);
  const status = requireEnum(r.status, PROPOSAL_STATUSES, label);
  if (status === "saved") {
    if (r.result === null) fail("已保存快照缺少固定结果。");
    const result = parseResult(r.result);
    if (result.proposal_id !== r.proposal_id) fail("固定结果的快照标识不一致。");
    return { proposal_id: result.proposal_id, status, result };
  }
  if (r.result !== null) fail("未保存快照携带保存结果。");
  return { proposal_id: requireUuid(r.proposal_id, "proposal_id"), status, result: null };
}

export function parseProfileContent(value: unknown): ProfileContentWire {
  const r = obj(value, [...TEXT_KEYS, ...LIST_KEYS, "height_cm", "body_weight_kg", "body_weight_measured_on"], "画像");
  const content: Partial<ProfileContentWire> = {
    height_cm: requirePositiveNumber(r.height_cm, "height_cm"),
    body_weight_kg: requirePositiveNumber(r.body_weight_kg, "body_weight_kg"),
    body_weight_measured_on: nullable(r.body_weight_measured_on, requireDate, "body_weight_measured_on"),
  };
  for (const k of TEXT_KEYS) content[k] = nullableNonBlank(r[k], k);
  for (const k of LIST_KEYS) {
    content[k] = r[k] === null ? null : uniqueList(requireArray(r[k], k).map((x) => requireNonBlank(x, k)), (s) => s, `${k} 含重复项。`);
  }
  return content as ProfileContentWire;
}

export function parseProfileResponse(body: unknown): ProfileResponseWire {
  const r = obj(body, ["version", "content"], "画像响应");
  const version = nullable(r.version, requirePositiveInt, "version");
  const content = r.content === null ? null : parseProfileContent(r.content);
  if ((version === null) !== (content === null)) fail("画像版本与内容不同步。");
  return { version, content };
}

function profileProposalFields(r: Record<string, unknown>, field: string): ProfileProposalArgumentsWire {
  const base_profile_version = nullable(r.base_profile_version, requirePositiveInt, "base_profile_version");
  const payload = parseProfileContent(r.payload);
  if (base_profile_version === null && Object.values(payload).every((x) => x === null)) fail(`${field} 首次建档缺少任何已知信息。`);
  return { profile_id: requireTargetProfile(r.profile_id, `${field} 画像`), base_profile_version, payload };
}

export const parseProfileProposalArguments = (v: unknown): ProfileProposalArgumentsWire =>
  profileProposalFields(obj(v, ["profile_id", "base_profile_version", "payload"], "画像准备输入"), "画像准备输入");
export const parseProfileProposal = (v: unknown): ProfileProposalWire => {
  const r = obj(v, ["proposal_id", "profile_id", "base_profile_version", "payload"], "画像快照");
  return { proposal_id: requireUuid(r.proposal_id, "proposal_id"), ...profileProposalFields(r, "画像快照") };
};
export const preparedProfileProposal = (text: string): ProfileProposalWire => parseProfileProposal(JSON.parse(text) as unknown);
export const parseProfileSaveArguments = (v: unknown): ProfileSaveArgumentsWire => parseSaveArgs(v, "画像保存输入");
export const parseProfileSaveResult = (v: unknown): ProfileSaveResultWire => {
  const r = obj(v, ["proposal_id", "profile_id", "version", "content", "saved_at"], "画像保存结果");
  return {
    proposal_id: requireUuid(r.proposal_id, "proposal_id"),
    profile_id: requireTargetProfile(r.profile_id, "画像保存结果"),
    version: requirePositiveInt(r.version, "version"),
    content: parseProfileContent(r.content),
    saved_at: requirePositiveInt(r.saved_at, "saved_at"),
  };
};
export const parseProfileStatusArguments = (v: unknown): ProfileStatusArgumentsWire => ({
  proposal_id: requireUuid(obj(v, ["proposal_id"], "画像状态查询输入").proposal_id, "proposal_id"),
});
export const parseProfileStatusResult = (v: unknown): ProfileStatusResultWire => parseStatusResult(v, "画像保存状态", parseProfileSaveResult);

function parseWorkoutSet(v: unknown): WorkoutSetWire {
  const r = obj(v, ["reps", "weight_kg", "duration_seconds"], "训练组");
  return {
    reps: nullable(r.reps, requirePositiveInt, "reps"),
    weight_kg: nullable(r.weight_kg, requireNonNegative, "weight_kg"),
    duration_seconds: nullable(r.duration_seconds, requirePositiveNumber, "duration_seconds"),
  };
}

function parseWorkoutExercise(v: unknown): WorkoutExerciseWire {
  const r = obj(v, ["exercise_id", "name", "load_convention", "sets"], "训练动作");
  const sets = requireArray(r.sets, "sets").map(parseWorkoutSet);
  const load_convention = r.load_convention === null ? null : requireEnum(r.load_convention, WORKOUT_LOAD_CONVENTIONS, "load_convention");
  if (load_convention === null && sets.some((s) => s.weight_kg !== null)) fail("训练动作缺少重量口径。");
  return { exercise_id: nullableNonBlank(r.exercise_id, "exercise_id"), name: requireNonBlank(r.name, "name"), load_convention, sets };
}

export function parseWorkoutContent(v: unknown): WorkoutContentWire {
  const r = obj(v, ["exercises", "notes"], "训练记录内容");
  const exercises = requireArray(r.exercises, "exercises").map(parseWorkoutExercise);
  if (exercises.length === 0) fail("训练记录缺少实际动作。");
  return { exercises, notes: nullableNonBlank(r.notes, "notes") };
}

export const parseWorkoutRecord = (v: unknown): WorkoutRecordWire => {
  const r = obj(v, ["id", "performed_on", "version", "content", "created_at", "updated_at"], "训练记录");
  return {
    id: requireUuid(r.id, "id"), performed_on: requireDate(r.performed_on, "performed_on"),
    version: requirePositiveInt(r.version, "version"), content: parseWorkoutContent(r.content),
    created_at: requirePositiveInt(r.created_at, "created_at"), updated_at: requirePositiveInt(r.updated_at, "updated_at"),
  };
};

export function parseWorkoutList(body: unknown): WorkoutListWire {
  const r = obj(body, ["items", "page", "page_size", "total"], "训练记录列表响应");
  const page_size = requirePositiveInt(r.page_size, "page_size");
  if (page_size > 100) fail("page_size 无效。");
  return { items: requireArray(r.items, "items").map(parseWorkoutRecord), page: requirePositiveInt(r.page, "page"), page_size, total: requireMillis(r.total, "total") };
}

export function parseWorkoutProposal(v: unknown): WorkoutProposalWire {
  const r = obj(v, ["proposal_id", "performed_on", "base_workout_id", "base_workout_version", "payload"], "训练记录快照");
  const base_workout_id = nullableUuid(r.base_workout_id, "base_workout_id");
  const base_workout_version = nullable(r.base_workout_version, requirePositiveInt, "base_workout_version");
  if ((base_workout_id === null) !== (base_workout_version === null)) fail("快照依据的记录身份不完整。");
  return { proposal_id: requireUuid(r.proposal_id, "proposal_id"), performed_on: requireDate(r.performed_on, "performed_on"), base_workout_id, base_workout_version, payload: parseWorkoutContent(r.payload) };
}

export const preparedWorkoutProposal = (text: string): WorkoutProposalWire => parseWorkoutProposal(JSON.parse(text) as unknown);
export const parseWorkoutSaveResult = (v: unknown): WorkoutSaveResultWire => {
  const r = obj(v, ["proposal_id", "id", "performed_on", "version", "content", "created_at", "updated_at", "saved_at"], "训练记录保存结果");
  return {
    proposal_id: requireUuid(r.proposal_id, "proposal_id"), id: requireUuid(r.id, "id"),
    performed_on: requireDate(r.performed_on, "performed_on"), version: requirePositiveInt(r.version, "version"),
    content: parseWorkoutContent(r.content), created_at: requirePositiveInt(r.created_at, "created_at"),
    updated_at: requirePositiveInt(r.updated_at, "updated_at"), saved_at: requirePositiveInt(r.saved_at, "saved_at"),
  };
};
export const parseWorkoutStatusResult = (v: unknown): WorkoutStatusResultWire => parseStatusResult(v, "训练记录保存状态", parseWorkoutSaveResult);

function parsePlanExercise(v: unknown): PlanExerciseWire {
  const r = obj(v, ["exercise_id", "name", "sets", "reps", "duration_seconds", "weight_kg", "load_convention", "rest_seconds"], "计划动作");
  const load_convention = r.load_convention === null ? null : requireEnum(r.load_convention, WORKOUT_LOAD_CONVENTIONS, "load_convention");
  const weight_kg = nullable(r.weight_kg, requireNonNegative, "weight_kg");
  if (load_convention === null && weight_kg !== null) fail("计划动作缺少重量口径。");
  return {
    exercise_id: nullableNonBlank(r.exercise_id, "exercise_id"), name: requireNonBlank(r.name, "name"),
    sets: nullable(r.sets, requirePositiveInt, "sets"), reps: nullable(r.reps, requirePositiveInt, "reps"),
    duration_seconds: nullable(r.duration_seconds, requirePositiveNumber, "duration_seconds"),
    weight_kg, load_convention, rest_seconds: nullable(r.rest_seconds, requireNonNegative, "rest_seconds"),
  };
}

function parsePlanDay(v: unknown): PlanDayWire {
  const r = obj(v, ["kind", "focus", "exercises", "notes"], "计划训练日");
  const kind = requireEnum(r.kind, PLAN_DAY_KINDS, "kind");
  const exercises = requireArray(r.exercises, "exercises").map(parsePlanExercise);
  if (kind === "rest" && exercises.length > 0) fail("休息日含动作。");
  return { kind, focus: nullableNonBlank(r.focus, "focus"), exercises, notes: nullableNonBlank(r.notes, "notes") };
}

export function parsePlanContent(v: unknown): PlanContentWire {
  const r = obj(v, ["repeat", "days", "notes", "suggested_fields"], "计划内容");
  const days = requireArray(r.days, "days").map(parsePlanDay);
  if (days.length === 0) fail("计划缺少训练日。");
  return {
    repeat: nullable(r.repeat, requireBoolean, "repeat"),
    days,
    notes: nullableNonBlank(r.notes, "notes"),
    suggested_fields: requireArray(r.suggested_fields, "suggested_fields").map((x) => requireFieldPath(x, "suggested_fields")),
  };
}

function parseGeneratedPlanPayload(v: unknown): PlanContentWire {
  const content = parsePlanContent(v);
  for (const day of content.days) {
    if (day.kind === "training" && day.exercises.length === 0) fail("生成的计划训练日缺少具体动作。");
    for (const ex of day.exercises) {
      if (ex.sets === null) fail("生成的计划动作缺少组数。");
      if (ex.reps === null && ex.duration_seconds === null) fail("生成的计划动作缺少目标次数或时长。");
    }
  }
  return content;
}

export const parseCurrentPlan = (body: unknown): CurrentPlanWire => {
  const r = obj(body, ["id", "content"], "当前计划响应");
  return r.id === null && r.content === null ? { id: null, content: null } : { id: requireUuid(r.id, "id"), content: parsePlanContent(r.content) };
};
export const parsePlanRecord = (v: unknown): PlanRecordWire => {
  const r = obj(v, ["id", "is_current", "created_at", "content"], "计划版本");
  return { id: requireUuid(r.id, "id"), is_current: requireBoolean(r.is_current, "is_current"), created_at: requireMillis(r.created_at, "created_at"), content: parsePlanContent(r.content) };
};
export const parsePlanList = (body: unknown): PlanListWire => requireArray(body, "计划列表响应").map(parsePlanRecord);
export const parsePlanGetArguments = (v: unknown): PlanGetArgumentsWire => ({ plan_id: requireUuid(obj(v, ["plan_id"], "计划查询输入").plan_id, "plan_id") });

const planProposalFields = (r: Record<string, unknown>): PlanProposalArgumentsWire => ({
  base_profile_version: requirePositiveInt(r.base_profile_version, "base_profile_version"),
  base_plan_id: nullableUuid(r.base_plan_id, "base_plan_id"),
  payload: parseGeneratedPlanPayload(r.payload),
});
const planImportFields = (r: Record<string, unknown>): PlanImportArgumentsWire => ({
  base_profile_version: nullable(r.base_profile_version, requirePositiveInt, "base_profile_version"),
  base_plan_id: nullableUuid(r.base_plan_id, "base_plan_id"),
  payload: parsePlanContent(r.payload),
});
function parseTypedPlanProposal<K extends "import" | "adjustment">(v: unknown, kind: K, label: string) {
  const r = obj(v, ["proposal_id", "preparation_kind", "base_profile_version", "base_plan_id", "payload"], label);
  return { proposal_id: requireUuid(r.proposal_id, "proposal_id"), preparation_kind: requireEnum(r.preparation_kind, [kind] as const, "preparation_kind"), ...planImportFields(r) };
}

export const parsePlanProposalArguments = (v: unknown): PlanProposalArgumentsWire => planProposalFields(obj(v, ["base_profile_version", "base_plan_id", "payload"], "计划准备输入"));
export const parsePlanProposal = (v: unknown): PlanProposalWire => {
  const r = obj(v, ["proposal_id", "base_profile_version", "base_plan_id", "payload"], "计划快照");
  return { proposal_id: requireUuid(r.proposal_id, "proposal_id"), ...planProposalFields(r) };
};
export const preparedPlanProposal = (text: string): PlanProposalWire => parsePlanProposal(JSON.parse(text) as unknown);
export const parsePlanImportProposal = (v: unknown): PlanImportProposalWire => parseTypedPlanProposal(v, "import", "计划录入快照");
export const parsePlanAdjustmentProposal = (v: unknown): PlanAdjustmentProposalWire => parseTypedPlanProposal(v, "adjustment", "计划调整快照");
export const preparedPlanImportProposal = (text: string): PlanImportProposalWire => parsePlanImportProposal(JSON.parse(text) as unknown);
export const preparedPlanAdjustmentProposal = (text: string): PlanAdjustmentProposalWire => parsePlanAdjustmentProposal(JSON.parse(text) as unknown);
export const parsePlanSaveArguments = (v: unknown): PlanSaveArgumentsWire => parseSaveArgs(v, "计划保存输入");
export function parsePlanSaveResult(v: unknown): PlanSaveResultWire {
  const r = obj(v, ["proposal_id", "id", "content", "created_at", "saved_at"], "计划保存结果");
  const created_at = requireMillis(r.created_at, "created_at");
  const saved_at = requireMillis(r.saved_at, "saved_at");
  if (created_at !== saved_at) fail("计划保存时间不一致。");
  return { proposal_id: requireUuid(r.proposal_id, "proposal_id"), id: requireUuid(r.id, "id"), content: parsePlanContent(r.content), created_at, saved_at };
}
export const parsePlanStatusArguments = (v: unknown): PlanStatusArgumentsWire => ({
  proposal_id: requireUuid(obj(v, ["proposal_id"], "计划状态查询输入").proposal_id, "proposal_id"),
});
export const parsePlanStatusResult = (v: unknown): PlanStatusResultWire => parseStatusResult(v, "计划保存状态", parsePlanSaveResult);

const parseFieldErrors = (v: unknown, label: string): { path: string; message: string }[] =>
  requireArray(v, label).map((item) => {
    const r = obj(item, ["path", "message"], label);
    return { path: requireString(r.path, "path"), message: requireString(r.message, "message") };
  });

export function parsePlanBusinessError(v: unknown): PlanBusinessErrorWire {
  if (!isObject(v)) return fail("计划业务错误无效。");
  const code = requireString(v.code, "code");
  const message = requireString(v.message, "message");
  if (code === "invalid_business_payload") {
    exactKeys(v, ["code", "message", "errors"], "计划业务错误");
    return { code, message, errors: parseFieldErrors(v.errors, "计划字段错误") };
  }
  exactKeys(v, ["code", "message"], "计划业务错误");
  return { code: requireEnum(code, PLAN_ERROR_CODES, "code"), message };
}

const CONFIRMATION_KINDS = ["profile", "plan", "workout"] as const;
const CONFIRMATION_STATUSES = ["processing", "saved", "failed"] as const;
const PENDING_PROPOSAL_STATUSES = ["pending", "processing"] as const;
const CONFIRMATION_REQUEST_KEYS = ["operation_id", "business_kind", "proposal_id", "display_entry_id"] as const;
const CONFIRMATION_OPERATION_KEYS = [...CONFIRMATION_REQUEST_KEYS, "session_id", "confirmation_entry_id", "status", "result", "error", "created_at", "updated_at"] as const;
const CONFIRMATION_PENDING_KEYS = ["business_kind", "proposal_id", "status", "request_entry_id", "source_entry_id", "display_entry_id", "confirmation_entry_id"] as const;

export function parseConfirmationError(v: unknown): ConfirmationErrorWire {
  if (!isObject(v)) return fail("确认失败对象无效。");
  for (const k of ["code", "message"] as const) if (!(k in v)) fail("确认失败对象缺少必填字段。");
  for (const k of Object.keys(v)) if (k !== "code" && k !== "message" && k !== "errors") fail("确认失败对象含未定义字段。");
  const error: ConfirmationErrorWire = { code: requireString(v.code, "code"), message: requireString(v.message, "message") };
  if (v.errors !== undefined) error.errors = parseFieldErrors(v.errors, "确认字段错误");
  return error;
}

export function parseConfirmationResult(kind: ConfirmationBusinessKindWire, value: unknown, proposalId: string): ConfirmationSaveResultWire {
  const result = kind === "profile" ? parseProfileSaveResult(value) : kind === "plan" ? parsePlanSaveResult(value) : parseWorkoutSaveResult(value);
  return result.proposal_id === proposalId ? result : fail("确认结果的快照标识不一致。");
}

export function parseSaveConfirmationRequest(v: unknown): SaveConfirmationRequestWire {
  const r = obj(v, CONFIRMATION_REQUEST_KEYS, "确认请求");
  return {
    operation_id: requireUuid(r.operation_id, "operation_id"),
    business_kind: requireEnum(r.business_kind, CONFIRMATION_KINDS, "business_kind"),
    proposal_id: requireUuid(r.proposal_id, "proposal_id"),
    display_entry_id: requireUuid(r.display_entry_id, "display_entry_id"),
  };
}

export function parseSaveConfirmationOperation(v: unknown): SaveConfirmationOperationWire {
  const r = obj(v, CONFIRMATION_OPERATION_KEYS, "确认操作对象");
  const business_kind = requireEnum(r.business_kind, CONFIRMATION_KINDS, "business_kind");
  const status = requireEnum(r.status, CONFIRMATION_STATUSES, "status");
  const proposal_id = requireUuid(r.proposal_id, "proposal_id");
  const op: SaveConfirmationOperationWire = {
    session_id: requireUuid(r.session_id, "session_id"), operation_id: requireUuid(r.operation_id, "operation_id"),
    business_kind, proposal_id, display_entry_id: requireUuid(r.display_entry_id, "display_entry_id"),
    confirmation_entry_id: requireUuid(r.confirmation_entry_id, "confirmation_entry_id"),
    status, result: null, error: null, created_at: requireMillis(r.created_at, "created_at"), updated_at: requireMillis(r.updated_at, "updated_at"),
  };
  if (status === "processing") { if (r.result !== null || r.error !== null) fail("处理中确认操作携带结果或错误。"); return op; }
  if (status === "saved") {
    if (r.error !== null || r.result === null) fail("已保存确认操作字段配对无效。");
    op.result = parseConfirmationResult(business_kind, r.result, proposal_id);
    return op;
  }
  if (r.result !== null || r.error === null) fail("失败确认操作字段配对无效。");
  op.error = parseConfirmationError(r.error);
  return op;
}

export function parsePendingProposalReference(v: unknown): PendingProposalReferenceWire {
  const r = obj(v, CONFIRMATION_PENDING_KEYS, "待确认快照引用");
  return {
    business_kind: requireEnum(r.business_kind, CONFIRMATION_KINDS, "business_kind"),
    proposal_id: requireUuid(r.proposal_id, "proposal_id"),
    status: requireEnum(r.status, PENDING_PROPOSAL_STATUSES, "status"),
    request_entry_id: requireUuid(r.request_entry_id, "request_entry_id"),
    source_entry_id: requireUuid(r.source_entry_id, "source_entry_id"),
    display_entry_id: requireUuid(r.display_entry_id, "display_entry_id"),
    confirmation_entry_id: nullableUuid(r.confirmation_entry_id, "confirmation_entry_id"),
  };
}

export const ATTACHMENT_TOTAL_BYTES = 100_000;
const ATTACHMENT_EXTENSIONS = ["md", "txt"] as const;
const ATTACHMENT_WIRE_KEYS = ["attachment_id", "file_name", "size_bytes", "created_at"] as const;

export function hasAttachmentExtension(fileName: string): boolean {
  const at = fileName.lastIndexOf(".");
  return at > 0 && (ATTACHMENT_EXTENSIONS as readonly string[]).includes(fileName.slice(at + 1).toLowerCase());
}
export function requireAttachmentName(v: unknown, f: string): string {
  const text = requireNonBlank(v, f);
  return /[\\/\0:]|\.\./.test(text) ? fail(`${f} 含路径形式。`) : text;
}
const attachmentFields = (r: Record<string, unknown>): AttachmentWire => ({
  attachment_id: requireUuid(r.attachment_id, "attachment_id"),
  file_name: requireAttachmentName(r.file_name, "file_name"),
  size_bytes: requireNonNegativeInt(r.size_bytes, "size_bytes"),
  created_at: requireMillis(r.created_at, "created_at"),
});
export const parseAttachmentWire = (v: unknown): AttachmentWire => attachmentFields(obj(v, ATTACHMENT_WIRE_KEYS, "附件元数据"));
export const parseAttachmentWireList = (v: unknown, f: string): AttachmentWire[] =>
  uniqueList(requireArray(v, f).map(parseAttachmentWire), (x) => x.attachment_id, `${f} 含重复附件。`);
export const parseAttachmentContent = (v: unknown): AttachmentContentWire => {
  const r = obj(v, [...ATTACHMENT_WIRE_KEYS, "text"], "附件内容响应");
  return { ...attachmentFields(r), text: requireText(r.text, "text") };
};
export function parseAttachmentInputWire(v: unknown): AttachmentInputWire {
  if (!isObject(v)) return fail("附件输入无效。");
  if (v.kind === "upload") {
    const r = obj(v, ["kind", "attachment_id", "file_name", "data_base64"], "附件上传输入");
    return { kind: "upload", attachment_id: requireUuid(r.attachment_id, "attachment_id"), file_name: requireAttachmentName(r.file_name, "file_name"), data_base64: requireBase64(r.data_base64, "data_base64") };
  }
  if (v.kind === "reference") {
    const r = obj(v, ["kind", "attachment_id"], "附件引用输入");
    return { kind: "reference", attachment_id: requireUuid(r.attachment_id, "attachment_id") };
  }
  return fail("附件输入类型无效。");
}
export const parseAttachmentInputList = (v: unknown, f = "attachments"): AttachmentInputWire[] =>
  uniqueList(requireArray(v, f).map(parseAttachmentInputWire), (x) => x.attachment_id, `${f} 含重复附件。`);

const MODEL_APIS = ["openai-completions", "anthropic-messages"] as const;
const PROVIDER_FIELDS = ["api", "base_url", "model", "api_key", "provider"] as const;
const PROVIDER_REQUIRED_FIELDS = ["api", "base_url", "model", "api_key"] as const;
const requireModelApi = (v: unknown, f: string): ModelApi => requireEnum(v, MODEL_APIS, f);
function requireHttpUrl(v: unknown, f: string): string {
  const text = requireNonBlank(v, f);
  let url: URL;
  try { url = new URL(text); } catch { return fail(`${f} 无效。`); }
  return (url.protocol === "http:" || url.protocol === "https:") && url.hostname !== "" ? text : fail(`${f} 无效。`);
}
export const parseProviderStatus = (body: unknown): ProviderStatusWire => {
  const r = obj(body, PROVIDER_FIELDS, "模型配置响应");
  return {
    api: nullable(r.api, requireModelApi, "api"), base_url: nullable(r.base_url, requireHttpUrl, "base_url"),
    model: nullableNonBlank(r.model, "model"), api_key: nullableNonBlank(r.api_key, "api_key"), provider: nullableNonBlank(r.provider, "provider"),
  };
};
export function parseProviderWriteBody(v: unknown): ProviderWriteBody {
  if (!isObject(v)) return fail("模型配置请求无效。");
  for (const k of Object.keys(v)) if (!(PROVIDER_FIELDS as readonly string[]).includes(k)) fail("模型配置请求 含未定义字段。");
  for (const k of PROVIDER_REQUIRED_FIELDS) if (!(k in v)) fail("模型配置请求 缺少必填字段。");
  let provider: string | undefined;
  if (v.provider !== undefined) {
    if (typeof v.provider !== "string") fail("服务标识 无效。");
    provider = v.provider.trim() || undefined;
  }
  return {
    api: requireModelApi(v.api, "协议"), base_url: requireHttpUrl(v.base_url, "Base URL"),
    model: requireNonBlank(v.model, "模型 ID"), api_key: requireNonBlank(v.api_key, "API Key"),
    ...(provider === undefined ? {} : { provider }),
  };
}
export const parseProviderTest = (body: unknown): ProviderTestWire => {
  const r = obj(body, ["ok", "latency_ms", "message"], "模型诊断响应");
  return { ok: requireBoolean(r.ok, "ok"), latency_ms: requireNonNegativeInt(r.latency_ms, "latency_ms"), message: requireString(r.message, "message") };
};
