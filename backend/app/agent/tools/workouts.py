from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.application.business.workouts import WorkoutService
from app.domain.business.models import (
    BusinessContext,
    WorkoutGetArguments,
    WorkoutListArguments,
    WorkoutProposalArguments,
    WorkoutStatusArguments,
)

_SPECS = (
    C.ToolSpec("get_workout", "按标准 UUID 读取完整最新实际训练记录。", WorkoutGetArguments),
    C.ToolSpec("list_workouts", "按日期范围（含边界，倒序，默认第 1 页每页 10 条）分页查询完整实际训练记录；查单日时 date_from=date_to。", WorkoutListArguments),
    C.ToolSpec("prepare_workout", "创建单日完整实际训练的待确认快照（不保存），performed_on 禁止晚于可信 business_date。新增时 base_workout_id/base_workout_version 均为 null，同日已有记录时重写完整内容；payload.notes 仅记用户明确表达的感受或不适，否则为 null。", WorkoutProposalArguments, execution_mode="sequential", prepare_arguments=C.normalize_null_literals("base_workout_id", "base_workout_version")),
    C.ToolSpec("get_workout_save_status", "按原 proposal_id 只读核对训练快照状态（pending/processing/saved/invalidated/conflicted）；仅 saved 携带完整固定结果（可能早于当前最新版本）。", WorkoutStatusArguments),
)

def workout_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_workout_tools(service: WorkoutService, context: BusinessContext, call: C.MainLoopCall, prepared: dict[str, str]) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_SPECS, {
        "get_workout": lambda _i, p, _s, _u: C.business_result(service.get_workout(p.workout_id), call),
        "list_workouts": lambda _i, p, _s, _u: C.business_result(service.list_workouts(p), call),
        "prepare_workout": lambda tid, p, sig, _u: C.business_result(service.prepare_workout(frozen, p, sig), call, lambda prop: prepared.__setitem__(tid, prop.proposal_id)),
        "get_workout_save_status": lambda _i, p, sig, _u: C.business_result(service.get_workout_save_status(frozen, p.proposal_id, sig), call),
    })
