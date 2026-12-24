from functools import partial

from app.agent.tool import AgentTool, AgentToolResult, ToolDeclaration
from app.agent.tools import common as C
from app.agent.tools.common import FRAMEWORK_ERRORS
from app.application.business.retrieval_response import DETAILS_BUDGET, SEARCH_BUDGET
from app.application.business.service import BusinessService
from app.domain.business.errors import BusinessError
from app.domain.business.models import CatalogSearchArguments, ExerciseDetailsArguments

SEARCH_EXERCISES_DESCRIPTION = '按语义查询检索只读动作目录，支持中文、英文、别名与描述文本；purpose 区分用途：lookup 用于核实具体动作事实（允许返回画像受限动作），generation 用于生成计划建议，replacement 用于替换动作（generation/replacement 应用环境默认、可用/不可用器械与排除动作）。name 为语义查询；equipment、body_part、target、muscle_group 为目录 canonical 精确筛选。task_environment、available_equipment、unavailable_equipment、excluded_equipment、excluded_ids 为本次任务条件，不写入长期画像；available_equipment 表示本次明确可用声明（并入环境默认集合），"只用某种器械"应通过 equipment 精确筛选表达。返回 items 与 has_more：items 最多 5 条，每项含 id、name、equipment、target 与可核实的 matches 说明；has_more 仅表示同一候选池中还有通过门槛但被数量或预算裁剪的候选，不提供其身份；如需完整步骤与重量口径，按返回的 id 调用 get_exercise_details。'
GET_EXERCISE_DETAILS_DESCRIPTION = "按动作 ID 批量读取只读动作目录的完整事实，最多 5 个；返回 items、has_more、remaining_ids，每项包含九个目录字段及完整中英文步骤与重量口径。输入 ids 按原顺序返回，未知、空白、重复或超过上限明确报错。详情读取只核实事实，不构成推荐或保存授权。"
__all__ = ["FRAMEWORK_ERRORS", "GET_EXERCISE_DETAILS_DESCRIPTION", "SEARCH_EXERCISES_DESCRIPTION", "bind_exercise_tools", "exercise_tool_declarations"]

def _validate_retrieval_output(result: AgentToolResult, *, budget: int) -> None:
    C.validate_json_object_output(result, budget=budget, label="检索工具")

def _retrieval_envelope(payload: object, is_error: bool = False, *, budget: int) -> AgentToolResult:
    result = C.envelope(payload, is_error)
    _validate_retrieval_output(result, budget=budget)
    return result

def _framework_error(code: str, *, budget: int) -> AgentToolResult:
    return C.format_framework_error(code, lambda p, err: _retrieval_envelope(p, err, budget=budget))

_SPECS = (
    C.ToolSpec("search_exercises", SEARCH_EXERCISES_DESCRIPTION, CatalogSearchArguments, format_error=partial(_framework_error, budget=SEARCH_BUDGET), validate_output=partial(_validate_retrieval_output, budget=SEARCH_BUDGET)),
    C.ToolSpec("get_exercise_details", GET_EXERCISE_DETAILS_DESCRIPTION, ExerciseDetailsArguments, format_error=partial(_framework_error, budget=DETAILS_BUDGET), validate_output=partial(_validate_retrieval_output, budget=DETAILS_BUDGET)),
)

def exercise_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_exercise_tools(service: BusinessService, call: C.MainLoopCall) -> dict[str, AgentTool]:
    def run_call(fn, budget: int) -> AgentToolResult:
        try:
            return _retrieval_envelope(fn().model_dump(), budget=budget)
        except BusinessError as error:
            return _retrieval_envelope(error.detail(), True, budget=budget)
    return C.make_tools(_SPECS, {
        "search_exercises": lambda tid, p, sig, _u: run_call(lambda: call(service.search_exercises(p, signal=sig, tool_call_id=tid)), SEARCH_BUDGET),
        "get_exercise_details": lambda _i, p, _s, _u: run_call(lambda: service.exercise_details(p), DETAILS_BUDGET),
    })
