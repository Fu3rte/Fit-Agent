from app.agent.tool import AgentTool, ToolDeclaration
from app.agent.tools import common as C
from app.application.business.proposals import PendingProposalService
from app.domain.business.models import BusinessContext, PendingProposalArguments

GET_PENDING_PROPOSAL_DESCRIPTION = "按 business_kind（profile/plan/workout）与标准 UUID proposal_id 读取当前会话、当前路径且已展示的 pending 快照完整内容及准备依据；只读，非 pending 按业务错误拒绝。"
CANCEL_PENDING_PROPOSAL_DESCRIPTION = "按 business_kind（profile/plan/workout）与真实 proposal_id 使当前会话、当前路径且已展示的 pending 快照失效；成功返回 status=invalidated，不影响已保存数据及其他提案。"
_SPECS = (
    C.ToolSpec("get_pending_proposal", GET_PENDING_PROPOSAL_DESCRIPTION, PendingProposalArguments),
    C.ToolSpec("cancel_pending_proposal", CANCEL_PENDING_PROPOSAL_DESCRIPTION, PendingProposalArguments, execution_mode="sequential"),
)

def pending_proposal_tool_declarations() -> list[ToolDeclaration]:
    return C.declarations(_SPECS)

def bind_pending_proposal_tools(service: PendingProposalService, context: BusinessContext, call: C.MainLoopCall) -> dict[str, AgentTool]:
    frozen = C.freeze_context(context)
    return C.make_tools(_SPECS, {
        "get_pending_proposal": lambda _i, p, sig, _u: C.business_result(service.get_pending_proposal(frozen, p, sig), call),
        "cancel_pending_proposal": lambda _i, p, sig, _u: C.business_result(service.cancel_pending_proposal(frozen, p, sig), call),
    })
