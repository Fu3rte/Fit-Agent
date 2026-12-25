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
    C.ToolSpec("get_current_plan", "读取当前计划的id和完整content；没有当前计划时两者为null。", EmptyPlanArguments),
    C.ToolSpec("get_plan", "按标准UUID读取完整计划版本，包含is_current和created_at。", PlanGetArguments),
    C.ToolSpec("list_plans", "返回全部完整计划版本的直接数组，按created_at、id降序排列；没有版本时返回[]。", EmptyPlanArguments),
    C.ToolSpec("prepare_plan", '创建完整训练计划待确认快照。须有已确认保存且包含身高体重的画像，base_profile_version使用该画像的真实版本，base_plan_id使用当前计划id原值，无当前计划时传JSON null；payload是完整内容。参数预处理仅将base_plan_id精确字符串"None"转为JSON null，其他字段和值原样严格校验。训练日必须包含具体动作，每个动作sets有值，reps或duration_seconds至少一个有值。生成调用参数校验失败时，依据返回的实际错误修正原prepare_plan调用后重试；禁止改用prepare_plan_import或prepare_plan_adjustment绕过生成约束。结果持久化后绑定真实展示节点，完整payload由结果展示，等待用户点击该快照的确认按钮。用户修改建议时创建新快照并重新展示确认；尚未采纳的生成建议经用户修改时，继续使用prepare_plan创建新快照。', PlanProposalArguments, execution_mode="sequential", prepare_arguments=C.normalize_null_literals("base_plan_id")),
    C.ToolSpec("get_plan_save_status", "按原proposal_id核对计划保存状态，返回proposal_id/status/result。状态为pending/processing/saved/invalidated/conflicted，仅saved携带完整固定结果。版本是否当前通过计划查询核对；结果未知时核对原操作。", PlanStatusArguments),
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
