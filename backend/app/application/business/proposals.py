from dataclasses import dataclass
from threading import Event

from app.ai.messages import AssistantMessage, ToolCall, text_projection
from app.ai.types import check_cancelled
from app.application.business import lifecycle as lc
from app.application.business.plans import PlanService
from app.application.business.profile import ProfileService
from app.application.business.workouts import WorkoutService
from app.application.session.queries import SessionQueries
from app.domain.business import errors as be
from app.domain.business import models as bm
from app.domain.business.repository import BusinessRepository
from app.domain.session.models import SessionMessageEntry

_REMOVAL_REASONS = {"saved": "saved", "invalidated": "invalidated", "conflicted": "conflicted", "pending": "out_of_scope", "processing": "out_of_scope"}


@dataclass(frozen=True)
class PendingProposalReference:
    business_kind: str
    proposal_id: str
    status: str
    request_entry_id: str
    source_entry_id: str
    display_entry_id: str | None
    confirmation_entry_id: str | None


class PendingProposalService:
    def __init__(self, repository: BusinessRepository, sessions: SessionQueries, profile: ProfileService, plans: PlanService, workouts: WorkoutService) -> None:
        self._repository, self._sessions = repository, sessions
        self._profile, self._plans, self._workouts = profile, plans, workouts

    async def list_pending_references(self, session_id: str) -> list[PendingProposalReference]:
        async with self._repository.transaction():
            await lc.require_session(self._sessions, session_id)
            return [
                PendingProposalReference(
                    business_kind=kind, proposal_id=s.proposal_id, status=s.status,
                    request_entry_id=s.request_entry_id, source_entry_id=s.source_entry_id,
                    display_entry_id=s.display_entry_id, confirmation_entry_id=s.confirmation_entry_id,
                )
                for kind, spec in lc.KIND_SPECS.items()
                for s in await getattr(self._repository, spec.repo_name("list_snapshots"))(session_id)
                if s.status in {"pending", "processing"}
            ]

    async def removed_proposal_reason(self, business_kind: str, proposal_id: str) -> str:
        spec = lc.KIND_SPECS.get(business_kind)
        if spec is None:
            raise ValueError(f"未知业务类型: {business_kind}")
        async with self._repository.transaction():
            snapshot = await getattr(self._repository, spec.repo_name("get_snapshot"))(proposal_id)
            if await getattr(self._repository, spec.repo_name("get_record"))(proposal_id) is not None:
                return "saved"
            if snapshot is None:
                return "deleted"
            if snapshot.status in _REMOVAL_REASONS:
                return _REMOVAL_REASONS[snapshot.status]
            raise RuntimeError(f"无法确定提案移出原因: {business_kind}/{proposal_id} 状态 {snapshot.status}")

    async def remove_for_entries(self, session_id: str, entry_ids: set[str]) -> None:
        for spec in lc.KIND_SPECS.values():
            await getattr(self._repository, spec.repo_name("delete_entries"))(session_id, entry_ids)
        await self._repository.delete_confirmation_operations_for_entries(session_id, entry_ids)

    async def remove_for_session(self, session_id: str) -> None:
        for spec in lc.KIND_SPECS.values():
            await getattr(self._repository, spec.repo_name("delete_session"))(session_id)
        await self._repository.delete_confirmation_operations_for_session(session_id)

    async def get_pending_proposal(self, context: bm.BusinessContext, arguments: bm.PendingProposalArguments, signal: Event | None = None) -> bm.ProfilePendingProposal | bm.PlanPendingProposal | bm.WorkoutPendingProposal:
        check_cancelled(signal)
        async with self._repository.transaction():
            return await self._pending_for_kind(arguments.business_kind, context, lc.entries_by_id(await lc.require_branch(self._sessions, context.session_id)), arguments.proposal_id)

    async def cancel_pending_proposal(self, context: bm.BusinessContext, arguments: bm.PendingProposalArguments, signal: Event | None = None) -> bm.PendingProposalCancellation:
        check_cancelled(signal)
        async with self._repository.transaction():
            proposal = await self.get_pending_proposal(context, arguments, signal)
            branch = await lc.require_branch(self._sessions, context.session_id)
            entries = lc.entries_by_id(branch)
            request, source = entries.get(context.request_entry_id), entries.get(context.source_entry_id)
            if request is None or request.messages[0].role != "user" or request.confirmation is not None or not text_projection(request.messages[0].content).strip() or source is None or not isinstance(source.messages[0], AssistantMessage):
                raise be.ProposalCancellationInvalid()
            order = {e.id: i for i, e in enumerate(branch)}
            if not (order[proposal.display_entry_id] < order[request.id] < order[source.id]) or not any(
                isinstance(b, ToolCall) and b.name == "cancel_pending_proposal" and b.arguments == arguments.model_dump() for b in source.messages[0].content
            ):
                raise be.ProposalCancellationInvalid()
            spec = lc.KIND_SPECS[arguments.business_kind]
            if any(op.business_kind == arguments.business_kind and op.proposal_id == arguments.proposal_id for op in await self._repository.list_processing_confirmation_operations()):
                raise spec.processing()
            check_cancelled(signal)
            await getattr(self._repository, spec.repo_name("set_status"))(arguments.proposal_id, "invalidated")
            check_cancelled(signal)
            return bm.PendingProposalCancellation(business_kind=arguments.business_kind, proposal_id=arguments.proposal_id)

    async def _pending_for_kind(self, business_kind: str, context: bm.BusinessContext, entries: dict[str, SessionMessageEntry], proposal_id: str) -> bm.ProfilePendingProposal | bm.PlanPendingProposal | bm.WorkoutPendingProposal:
        spec = lc.KIND_SPECS[business_kind]
        snapshot = await getattr(self._repository, spec.repo_name("get_snapshot"))(proposal_id)
        if snapshot is None:
            raise spec.not_found()
        if snapshot.session_id != context.session_id:
            raise spec.access_denied()
        life = getattr(self, f"_{spec.service_attr}")._life
        life.require_role(entries, snapshot.request_entry_id, "user", "请求节点")
        life.require_role(entries, snapshot.source_entry_id, "assistant", "来源节点")
        if snapshot.display_entry_id is not None:
            life.require_role(entries, snapshot.display_entry_id, "toolResult", "展示节点")
        err_map = {"processing": spec.processing, "invalidated": spec.invalidated, "conflicted": spec.conflict, "saved": be.ProposalAlreadySaved}
        if snapshot.status in err_map:
            raise err_map[snapshot.status]()
        if snapshot.display_entry_id is None:
            raise spec.confirmation_invalid("展示节点尚未绑定。")
        life.require_result(entries[snapshot.display_entry_id], snapshot, entries[snapshot.source_entry_id], entries)
        return spec.pending_model(
            business_kind=business_kind, proposal_id=snapshot.proposal_id, status=snapshot.status,
            payload=snapshot.payload, request_entry_id=snapshot.request_entry_id,
            source_entry_id=snapshot.source_entry_id, display_entry_id=snapshot.display_entry_id,
            confirmation_entry_id=snapshot.confirmation_entry_id,
            **{field: getattr(snapshot, field) for field in spec.pending_extra},
        )
