from datetime import date, timedelta

from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.domain.business.models import BusinessContext, BusinessModel

CALCULATE_DATE_DESCRIPTION = '按后端绑定的可信 business_date 计算相对日期，无副作用。days_offset 为必填严格整数：0 今天、-1 昨天、-N 为 N 天前，正数按同一规则得到未来日期；近七个自然日的起始偏移为 -6，截止日为可信 business_date。结果为一个 JSON 文本：{"date":"YYYY-MM-DD"}。禁止传入基准日期、时区或身份字段；计算失败直接反馈。'

class CalculateDateArguments(BusinessModel):
    days_offset: int

_SPECS = (C.ToolSpec("calculate_date", CALCULATE_DATE_DESCRIPTION, CalculateDateArguments),)

def date_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_date_tools(context: BusinessContext) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_SPECS, {"calculate_date": lambda _i, p, _s, _u: C.envelope({"date": (date.fromisoformat(frozen.business_date) + timedelta(days=p.days_offset)).isoformat()})}, trusted_context=frozen)
