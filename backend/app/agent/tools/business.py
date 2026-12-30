from datetime import date, timedelta

from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.agent.tools.common import MainLoopCall
from app.agent.tools.exercises import bind_exercise_tools, exercise_tool_declarations
from app.agent.tools.health import bind_health_tools, health_tool_declarations
from app.agent.tools.memory import bind_memory_tools, memory_tool_declarations
from app.application.business.plans import PlanService
from app.application.business.profile import ProfileService
from app.application.business.proposals import PendingProposalService
from app.application.business.service import BusinessService
from app.application.business.workouts import WorkoutService
from app.application.memory.store import MemoryStore
from app.domain.business.models import (
    BusinessContext,
    BusinessModel,
    PendingProposalArguments,
    PlanAdjustmentArguments,
    PlanGetArguments,
    PlanImportArguments,
    PlanProposalArguments,
    PlanStatusArguments,
    ProfileProposalArguments,
    ProfileStatusArguments,
    WorkoutGetArguments,
    WorkoutListArguments,
    WorkoutProposalArguments,
    WorkoutStatusArguments,
)

CALCULATE_DATE_DESCRIPTION = '按后端可信 business_date 计算相对日期，返回 {"date":"YYYY-MM-DD"}。days_offset 为严格整数（0 今天、-1 昨天、-N N 天前，近七日起始为 -6）；禁传基准日期或时区。'

GET_PENDING_PROPOSAL_DESCRIPTION = "按 business_kind（profile/plan/workout）与标准 UUID proposal_id 读取当前会话、当前路径且已展示的 pending 快照完整内容及准备依据；只读，非 pending 按业务错误拒绝。"
CANCEL_PENDING_PROPOSAL_DESCRIPTION = "按 business_kind（profile/plan/workout）与真实 proposal_id 使当前会话、当前路径且已展示的 pending 快照失效；成功返回 status=invalidated，不影响已保存数据及其他提案。"

GET_PROFILE_DESCRIPTION = "读取已保存的个人画像，返回 version 与 content；未建档时均为 null。"
PREPARE_PROFILE_UPDATE_DESCRIPTION = "创建完整五键画像（goal/experience/gender/height_cm/body_weight_kg）的待确认快照（不保存）。profile_id 固定为 1，base_profile_version 取 get_profile 返回值（未建档为 null）；五键全部必填非 null，goal/experience 非空字符串，height_cm/body_weight_kg 有限正数，gender 为 male/female，缺失先向用户收集不得编造。"
GET_PROFILE_UPDATE_STATUS_DESCRIPTION = "按原 proposal_id 只读核对画像快照状态（pending/processing/saved/invalidated/conflicted），仅 saved 返回完整固定结果。"


class CalculateDateArguments(BusinessModel):
    days_offset: int


class EmptyPlanArguments(BusinessModel):
    pass


class GetProfileArguments(BusinessModel):
    pass


_DATE_SPECS = (C.ToolSpec("calculate_date", CALCULATE_DATE_DESCRIPTION, CalculateDateArguments),)

_PENDING_PROPOSAL_SPECS = (
    C.ToolSpec("get_pending_proposal", GET_PENDING_PROPOSAL_DESCRIPTION, PendingProposalArguments),
    C.ToolSpec("cancel_pending_proposal", CANCEL_PENDING_PROPOSAL_DESCRIPTION, PendingProposalArguments, execution_mode="sequential"),
)

_PLAN_IMPORT_PREPARE = C.normalize_null_literals("base_profile_version", "base_plan_id")
_PLAN_ADJUST_PREPARE = C.normalize_null_literals("base_plan_id")
_PLAN_IMPORT_SPECS = (
    C.ToolSpec("prepare_plan_import", "录入用户提供的现有计划并创建待确认快照（不保存），无建档前置要求。无画像时 base_profile_version 为 null，已有画像传真实版本；base_plan_id 取当前计划 id 或 null，准备类型由后端决定。", PlanImportArguments, execution_mode="sequential", prepare_arguments=_PLAN_IMPORT_PREPARE),
    C.ToolSpec("prepare_plan_adjustment", "调整当前计划或用户本次提供的计划并创建完整最终 payload 的待确认快照（不保存），须已保存含身高体重的画像（base_profile_version 为正整数，base_plan_id 取当前计划 id 或 null）。准备前须查最近 10 条实际训练记录；保留未涉及字段及全部原有 suggested_fields，修改说明、依据与删除说明须写入 payload 或训练日 notes。", PlanAdjustmentArguments, execution_mode="sequential", prepare_arguments=_PLAN_ADJUST_PREPARE),
)

_PLAN_SPECS = (
    C.ToolSpec("get_current_plan", "读取当前计划的 id 和完整 content；无当前计划时均为 null。", EmptyPlanArguments),
    C.ToolSpec("get_plan", "按标准 UUID 读取完整计划版本，含 is_current 与 created_at。", PlanGetArguments),
    C.ToolSpec("list_plans", "返回全部完整计划版本数组（按 created_at、id 降序）；无版本时返回 []。", EmptyPlanArguments),
    C.ToolSpec("prepare_plan", "创建新训练计划建议的待确认快照（不保存），需已保存且含身高体重的画像（base_profile_version 为正整数，base_plan_id 取当前计划 id 或 null）。训练日须含具体动作且 sets 必填，reps 或 duration_seconds 至少一个有值；校验失败须修正本工具重试，禁改用录入或调整绕过。", PlanProposalArguments, execution_mode="sequential", prepare_arguments=C.normalize_null_literals("base_plan_id")),
    C.ToolSpec("get_plan_save_status", "按原 proposal_id 只读核对计划快照状态（pending/processing/saved/invalidated/conflicted），仅 saved 返回完整固定结果；是否当前版本请用计划查询核对。", PlanStatusArguments),
)

_PROFILE_SPECS = (
    C.ToolSpec("get_profile", GET_PROFILE_DESCRIPTION, GetProfileArguments),
    C.ToolSpec("prepare_profile_update", PREPARE_PROFILE_UPDATE_DESCRIPTION, ProfileProposalArguments, execution_mode="sequential", prepare_arguments=C.normalize_null_literals("base_profile_version")),
    C.ToolSpec("get_profile_update_status", GET_PROFILE_UPDATE_STATUS_DESCRIPTION, ProfileStatusArguments),
)

_WORKOUT_SPECS = (
    C.ToolSpec("get_workout", "按标准 UUID 读取完整最新实际训练记录。", WorkoutGetArguments),
    C.ToolSpec("list_workouts", "按日期范围（含边界，倒序，默认第 1 页每页 10 条）分页查询完整实际训练记录；查单日时 date_from=date_to。", WorkoutListArguments),
    C.ToolSpec("prepare_workout", "创建单日完整实际训练的待确认快照（不保存），performed_on 禁止晚于可信 business_date。新增时 base_workout_id/base_workout_version 均为 null，同日已有记录时重写完整内容；payload.notes 仅记用户明确表达的感受或不适，否则为 null。", WorkoutProposalArguments, execution_mode="sequential", prepare_arguments=C.normalize_null_literals("base_workout_id", "base_workout_version")),
    C.ToolSpec("get_workout_save_status", "按原 proposal_id 只读核对训练快照状态（pending/processing/saved/invalidated/conflicted）；仅 saved 携带完整固定结果（可能早于当前最新版本）。", WorkoutStatusArguments),
)


def date_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_DATE_SPECS)


def bind_date_tools(context: BusinessContext) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_DATE_SPECS, {"calculate_date": lambda _i, p, _s, _u: C.envelope({"date": (date.fromisoformat(frozen.business_date) + timedelta(days=p.days_offset)).isoformat()})}, trusted_context=frozen)


def pending_proposal_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_PENDING_PROPOSAL_SPECS)


def bind_pending_proposal_tools(service: PendingProposalService, context: BusinessContext, call: C.MainLoopCall) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_PENDING_PROPOSAL_SPECS, {
        "get_pending_proposal": lambda _i, p, sig, _u: C.business_result(service.get_pending_proposal(frozen, p, sig), call),
        "cancel_pending_proposal": lambda _i, p, sig, _u: C.business_result(service.cancel_pending_proposal(frozen, p, sig), call),
    })


def plan_import_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_PLAN_IMPORT_SPECS)


def bind_plan_import_tools(service: PlanService, context: BusinessContext, call: C.MainLoopCall, prepared: dict[str, str]) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_PLAN_IMPORT_SPECS, {
        "prepare_plan_import": lambda tid, p, sig, _u: C.business_result(service.prepare_plan_import(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
        "prepare_plan_adjustment": lambda tid, p, sig, _u: C.business_result(service.prepare_plan_adjustment(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
    }, trusted_context=frozen)


def plan_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_PLAN_SPECS)


def bind_plan_tools(service: PlanService, context: BusinessContext, call: C.MainLoopCall, prepared: dict[str, str]) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_PLAN_SPECS, {
        "get_current_plan": lambda _i, _p, _s, _u: C.business_result(service.get_current_plan(), call),
        "get_plan": lambda _i, p, _s, _u: C.business_result(service.get_plan(p.plan_id), call),
        "list_plans": lambda _i, _p, _s, _u: C.envelope([item.model_dump() for item in call(service.list_plans())]),
        "prepare_plan": lambda tid, p, sig, _u: C.business_result(service.prepare_plan(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
        "get_plan_save_status": lambda _i, p, sig, _u: C.business_result(service.get_plan_save_status(frozen, p.proposal_id, sig), call),
    })


def profile_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_PROFILE_SPECS)


def bind_profile_tools(service: ProfileService, context: BusinessContext, call: C.MainLoopCall, prepared: dict[str, str]) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_PROFILE_SPECS, {
        "get_profile": lambda _i, _p, _s, _u: C.business_result(service.get_profile(), call),
        "prepare_profile_update": lambda tid, p, sig, _u: C.business_result(service.prepare_profile_update(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
        "get_profile_update_status": lambda _i, p, sig, _u: C.business_result(service.get_profile_update_status(frozen, p.proposal_id, sig), call),
    })


def workout_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_WORKOUT_SPECS)


def bind_workout_tools(service: WorkoutService, context: BusinessContext, call: C.MainLoopCall, prepared: dict[str, str]) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_WORKOUT_SPECS, {
        "get_workout": lambda _i, p, _s, _u: C.business_result(service.get_workout(p.workout_id), call),
        "list_workouts": lambda _i, p, _s, _u: C.business_result(service.list_workouts(p), call),
        "prepare_workout": lambda tid, p, sig, _u: C.business_result(service.prepare_workout(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
        "get_workout_save_status": lambda _i, p, sig, _u: C.business_result(service.get_workout_save_status(frozen, p.proposal_id, sig), call),
    })


def business_tool_declarations() -> list[ToolDeclaration]:
    profile = profile_tool_declarations()
    return [
        profile[0], *exercise_tool_declarations(), *date_tool_declarations(),
        *profile[1:], *pending_proposal_tool_declarations(), *workout_tool_declarations(),
        *plan_tool_declarations(), *plan_import_tool_declarations(), *health_tool_declarations(),
        *memory_tool_declarations(),
    ]


def bind_business_tools(
    service: BusinessService, context: BusinessContext, call: MainLoopCall,
    prepared: dict[str, str], workout_prepared: dict[str, str],
    plan_prepared: dict[str, str] | None = None,
    memory: MemoryStore | None = None,
) -> dict[str, AgentTool]:
    profile = bind_profile_tools(service.profile, context, call, prepared)
    plan_registry = {} if plan_prepared is None else plan_prepared
    bound = {
        "get_profile": profile["get_profile"],
        **bind_exercise_tools(service, call),
        **bind_date_tools(context),
        **{k: v for k, v in profile.items() if k != "get_profile"},
        **bind_pending_proposal_tools(service.proposals, context, call),
        **bind_workout_tools(service.workouts, context, call, workout_prepared),
        **bind_plan_tools(service.plans, context, call, plan_registry),
        **bind_plan_import_tools(service.plans, context, call, plan_registry),
        **bind_health_tools(service.health, context, call),
    }
    if memory is not None:
        bound.update(bind_memory_tools(memory, context, call))
    return bound
