from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

from app.ai.messages import AssistantMessage, ToolCall, ToolResultMessage, UserMessage
from app.domain.session.models import (
    AssistantNodeReference,
    BusinessContextData,
    BusinessContextDelta,
    BusinessContextEntry,
    BusinessContextSnapshot,
    MessageNodeReference,
    PendingProposalReference,
    ProposalKey,
    RemovedPendingProposal,
    RequestContext,
    SessionEntry,
    SessionMessageEntry,
    ToolResultNodeReference,
    UserNodeReference,
)

MessageNodeState = dict[str, MessageNodeReference]
ProposalState = dict[tuple[str, str], PendingProposalReference]
TrackedState = tuple[RequestContext, MessageNodeState, ProposalState]
@dataclass(frozen=True)
class BusinessBindings:
    profile_confirmations: Mapping[str, str]
    workout_confirmations: Mapping[str, str]
    plan_confirmations: Mapping[str, str]
    profile_displays: Mapping[str, str]
    workout_displays: Mapping[str, str]
    plan_displays: Mapping[str, str]
def _proposal_key(*candidates: tuple[str, str | None]) -> ProposalKey | None:
    found = [(k, pid) for k, pid in candidates if pid is not None]
    if len(found) > 1:
        raise RuntimeError("节点具有多类业务绑定")
    return None if not found else ProposalKey(business_kind=found[0][0], proposal_id=found[0][1])
def collect_message_nodes(entries: Sequence[SessionMessageEntry], bindings: BusinessBindings) -> MessageNodeState:
    nodes: MessageNodeState = {}
    for entry in entries:
        msg = entry.messages[0]
        if isinstance(msg, UserMessage):
            key = _proposal_key(("profile", bindings.profile_confirmations.get(entry.id)), ("workout", bindings.workout_confirmations.get(entry.id)), ("plan", bindings.plan_confirmations.get(entry.id)))
            nodes[entry.id] = UserNodeReference(entry_id=entry.id, role="user", confirmation=entry.confirmation, proposal=key)
        elif isinstance(msg, AssistantMessage):
            nodes[entry.id] = AssistantNodeReference(entry_id=entry.id, role="assistant", tool_call_ids=[b.id for b in msg.content if isinstance(b, ToolCall)])
        elif isinstance(msg, ToolResultMessage):
            key = _proposal_key(("profile", bindings.profile_displays.get(entry.id)), ("workout", bindings.workout_displays.get(entry.id)), ("plan", bindings.plan_displays.get(entry.id)))
            nodes[entry.id] = ToolResultNodeReference(entry_id=entry.id, role="toolResult", tool_name=msg.tool_name, tool_call_id=msg.tool_call_id, proposal=key)
    return nodes
def collect_pending_proposals(references: Sequence[object], path_ids: set[str]) -> ProposalState:
    return {
        (r.business_kind, r.proposal_id): PendingProposalReference(business_kind=r.business_kind, proposal_id=r.proposal_id, status=r.status, request_entry_id=r.request_entry_id, source_entry_id=r.source_entry_id, display_entry_id=r.display_entry_id, confirmation_entry_id=r.confirmation_entry_id)
        for r in references if r.request_entry_id in path_ids and r.source_entry_id in path_ids and (r.display_entry_id is None or r.display_entry_id in path_ids)
    }
def tracked_state(path: Sequence[SessionEntry]) -> TrackedState | None:
    state: TrackedState | None = None
    for entry in path:
        if not isinstance(entry, BusinessContextEntry):
            continue
        d = entry.message.details
        if isinstance(d, BusinessContextSnapshot):
            state = (d.request, {n.entry_id: n for n in d.message_nodes}, {(p.business_kind, p.proposal_id): p for p in d.pending_proposals})
            continue
        if state is None:
            raise RuntimeError("分支首个资料事件必须是完整基线")
        req, nodes, proposals = state
        rm_n, rm_p = set(d.remove_message_node_ids), {(r.business_kind, r.proposal_id) for r in d.remove_pending_proposals}
        next_n = {**{k: v for k, v in nodes.items() if k not in rm_n}, **{n.entry_id: n for n in d.upsert_message_nodes}}
        next_p = {**{k: v for k, v in proposals.items() if k not in rm_p}, **{(p.business_kind, p.proposal_id): p for p in d.upsert_pending_proposals}}
        state = (d.request if d.request is not None else req, next_n, next_p)
    return state
async def next_business_context_event(*, path: Sequence[SessionEntry], request: RequestContext, nodes: MessageNodeState, proposals: ProposalState, removal_reason: Callable[[str, str], Awaitable[str]]) -> BusinessContextData | None:
    if (state := tracked_state(path)) is None:
        return BusinessContextSnapshot(mode="snapshot", request=request, message_nodes=list(nodes.values()), pending_proposals=list(proposals.values()))
    prev_req, prev_nodes, prev_props = state
    up_n = [n for eid, n in nodes.items() if prev_nodes.get(eid) != n]
    rm_n = [eid for eid in prev_nodes if eid not in nodes]
    up_p = [p for k, p in proposals.items() if prev_props.get(k) != p]
    rm_p = [RemovedPendingProposal(business_kind=k[0], proposal_id=k[1], reason=await removal_reason(k[0], k[1])) for k in prev_props if k not in proposals]
    req_field = request if request != prev_req else None
    return None if req_field is None and not (up_n or rm_n or up_p or rm_p) else BusinessContextDelta(mode="delta", request=req_field, upsert_message_nodes=up_n, remove_message_node_ids=rm_n, upsert_pending_proposals=up_p, remove_pending_proposals=rm_p)
