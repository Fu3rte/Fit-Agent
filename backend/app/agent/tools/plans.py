from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.application.business.plans import PlanService
from app.domain.business.models import (
    BusinessContext,
    BusinessModel,
    PlanGetArguments,
    PlanProposalArguments,
    PlanStatusArguments,
)


class EmptyPlanArguments(BusinessModel):
    pass

_SPECS = (
    C.ToolSpec("get_current_plan", "读取当前计划的 id 和完整 content；无当前计划时均为 null。", EmptyPlanArguments),
    C.ToolSpec("get_plan", "按标准 UUID 读取完整计划版本，含 is_current 与 created_at。", PlanGetArguments),
    C.ToolSpec("list_plans", "返回全部完整计划版本数组（按 created_at、id 降序）；无版本时返回 []。", EmptyPlanArguments),
    C.ToolSpec("prepare_plan", "创建新训练计划建议的待确认快照（不保存），需已保存且含身高体重的画像（base_profile_version 为正整数，base_plan_id 取当前计划 id 或 null）。训练日须含具体动作且 sets 必填，reps 或 duration_seconds 至少一个有值；校验失败须修正本工具重试，禁改用录入或调整绕过。", PlanProposalArguments, execution_mode="sequential", prepare_arguments=C.normalize_null_literals("base_plan_id")),
    C.ToolSpec("get_plan_save_status", "按原 proposal_id 只读核对计划快照状态（pending/processing/saved/invalidated/conflicted），仅 saved 返回完整固定结果；是否当前版本请用计划查询核对。", PlanStatusArguments),
)

def plan_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_plan_tools(service: PlanService, context: BusinessContext, call: C.MainLoopCall, prepared: dict[str, str]) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_SPECS, {
        "get_current_plan": lambda _i, _p, _s, _u: C.business_result(service.get_current_plan(), call),
        "get_plan": lambda _i, p, _s, _u: C.business_result(service.get_plan(p.plan_id), call),
        "list_plans": lambda _i, _p, _s, _u: C.envelope([item.model_dump() for item in call(service.list_plans())]),
        "prepare_plan": lambda tid, p, sig, _u: C.business_result(service.prepare_plan(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
        "get_plan_save_status": lambda _i, p, sig, _u: C.business_result(service.get_plan_save_status(frozen, p.proposal_id, sig), call),
    })
