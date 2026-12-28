from datetime import date, timedelta

from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.domain.business.models import BusinessContext, BusinessModel

CALCULATE_DATE_DESCRIPTION = '按后端可信 business_date 计算相对日期，返回 {"date":"YYYY-MM-DD"}。days_offset 为严格整数（0 今天、-1 昨天、-N N 天前，近七日起始为 -6）；禁传基准日期或时区。'

class CalculateDateArguments(BusinessModel):
    days_offset: int

_SPECS = (C.ToolSpec("calculate_date", CALCULATE_DATE_DESCRIPTION, CalculateDateArguments),)

def date_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_date_tools(context: BusinessContext) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_SPECS, {"calculate_date": lambda _i, p, _s, _u: C.envelope({"date": (date.fromisoformat(frozen.business_date) + timedelta(days=p.days_offset)).isoformat()})}, trusted_context=frozen)
