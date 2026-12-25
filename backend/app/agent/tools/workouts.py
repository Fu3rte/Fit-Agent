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
    C.ToolSpec("list_workouts", "查询完整实际训练记录，日期范围含边界，日期倒序；默认第1页、每页10条。查询同一天时 date_from 和 date_to 传相同具体日期，先读取再整理当天内容。", WorkoutListArguments),
    C.ToolSpec("prepare_workout", '创建完整实际训练待确认快照，不保存记录。必填 performed_on、base_workout_id、base_workout_version、payload；基础ID/版本使用先前查询的原值，新增两键必须存在且值为JSON null字面量，参数预处理仅将两基础字段精确字符串"None"转为null，其他字段和值保持原样；禁止"null"、0或省略。示例：{"base_workout_id":null,"base_workout_version":null}。同日已有记录时重写完整当天内容，保留本次未涉及的内容。payload.notes 仅记录用户明确表达的训练感受或不适；新增记录未提供时必须为 JSON null。更新同日记录时保留本次未涉及的已有真实反馈。日期换算、目录匹配、字段缺失及处理过程等说明放在普通对话回复中，禁止写入 notes。结果持久化后绑定真实展示节点，完整payload由结果展示，等待用户点击该快照的确认按钮。日期禁止晚于可信business_date。', WorkoutProposalArguments, execution_mode="sequential", prepare_arguments=C.normalize_null_literals("base_workout_id", "base_workout_version")),
    C.ToolSpec("get_workout_save_status", "按原proposal_id核对训练新增或更新操作。返回proposal_id/status/result，状态为pending/processing/saved/invalidated/conflicted，仅saved携带完整固定结果。固定结果可为较早版本；记录查询返回最新版本。结果核实前禁止创建新的保存操作。", WorkoutStatusArguments),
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
