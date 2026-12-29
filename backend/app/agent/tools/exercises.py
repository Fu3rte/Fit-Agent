from functools import partial

from app.agent.tool import AgentTool, AgentToolResult, ToolDeclaration
from app.agent.tools import common as C
from app.agent.tools.common import FRAMEWORK_ERRORS
from app.application.business.retrieval_response import DETAILS_BUDGET, SEARCH_BUDGET
from app.application.business.service import BusinessService
from app.domain.business.errors import BusinessError
from app.domain.business.models import CatalogSearchArguments, ExerciseDetailsArguments

SEARCH_EXERCISES_DESCRIPTION = "按语义查询（中英文/别名/描述）检索只读动作目录，最多返回 5 条简要候选及 has_more 标记。purpose 取 lookup（核实事实，不过滤受限动作）、generation 或 replacement（应用环境默认与器械/动作排除）；task_* 与 excluded_* 为本次任务条件，不写入长期画像；excluded_equipment 本次排除器械(lookup 亦生效)；精确筛选用 equipment/body_part/target/muscle_group。"
GET_EXERCISE_DETAILS_DESCRIPTION = "按最多 5 个动作 ID 批量读取完整只读目录事实（含中英文步骤与重量口径），按输入顺序返回；未知、重复或超限报错。"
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
