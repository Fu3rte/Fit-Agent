from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.application.business.plans import PlanService
from app.domain.business.models import (
    BusinessContext,
    PlanAdjustmentArguments,
    PlanImportArguments,
)

_PREPARE = C.normalize_null_literals("base_profile_version", "base_plan_id")
_ADJUST_PREPARE = C.normalize_null_literals("base_plan_id")
_SPECS = (
    C.ToolSpec("prepare_plan_import", "录入用户提供的现有计划并创建待确认快照（不保存），无建档前置要求。无画像时 base_profile_version 为 null，已有画像传真实版本；base_plan_id 取当前计划 id 或 null，准备类型由后端决定。", PlanImportArguments, execution_mode="sequential", prepare_arguments=_PREPARE),
    C.ToolSpec("prepare_plan_adjustment", "调整当前计划或用户本次提供的计划并创建完整最终 payload 的待确认快照（不保存），须已保存含身高体重的画像（base_profile_version 为正整数，base_plan_id 取当前计划 id 或 null）。准备前须查最近 10 条实际训练记录；保留未涉及字段及全部原有 suggested_fields，修改说明、依据与删除说明须写入 payload 或训练日 notes。", PlanAdjustmentArguments, execution_mode="sequential", prepare_arguments=_ADJUST_PREPARE),
)

def plan_import_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_plan_import_tools(service: PlanService, context: BusinessContext, call: C.MainLoopCall, prepared: dict[str, str]) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_SPECS, {
        "prepare_plan_import": lambda tid, p, sig, _u: C.business_result(service.prepare_plan_import(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
        "prepare_plan_adjustment": lambda tid, p, sig, _u: C.business_result(service.prepare_plan_adjustment(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
    }, trusted_context=frozen)
