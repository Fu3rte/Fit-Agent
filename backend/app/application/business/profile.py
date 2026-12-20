from threading import Event
from uuid import uuid4

from app.ai.types import check_cancelled
from app.application.business import lifecycle as lc
from app.application.business.catalog import Catalog
from app.application.business.coordination import ReplacementCoordinator
from app.application.session.queries import SessionQueries
from app.domain.business import errors as be
from app.domain.business import models as bm
from app.domain.business.repository import BusinessRepository
from app.domain.session.models import SessionMessageEntry

BUSINESS_TIMEZONE, business_date, validate_content = lc.BUSINESS_TIMEZONE, lc.business_date, lc.validate_content
PREPARE_TOOL_NAME = "prepare_profile_update"

__all__ = ["BUSINESS_TIMEZONE", "PREPARE_TOOL_NAME", "ProfileService", "business_date", "validate_content"]


class ProfileService:
    def __init__(self, repository: BusinessRepository, catalog: Catalog, sessions: SessionQueries, replacements: ReplacementCoordinator) -> None:
        self._repository, self._catalog, self._sessions = repository, catalog, sessions
        self._life = lc.SnapshotLifecycle(
            "profile", repository, sessions, replacements,
            lambda s: bm.ProfileProposal.model_validate(s.model_dump(include={"proposal_id", "profile_id", "base_profile_version", "payload"})),
            lambda _: PREPARE_TOOL_NAME, self._commit_save, check_request_role=False, labeled_roles=True,
        )

    async def get_profile(self) -> bm.ProfileResponse:
        async with self._repository.transaction():
            profile = await self._repository.get_profile()
            return bm.ProfileResponse(version=None, content=None) if profile is None else bm.ProfileResponse(version=profile.version, content=profile.content)

    async def prepare_profile_update(
        self, context: bm.BusinessContext, arguments: bm.ProfileProposalArguments, signal: Event | None = None
    ) -> bm.ProfileProposal:
        content = self._validate_profile(arguments.payload)
        check_cancelled(signal)
        async with self._repository.transaction():
            entries = lc.entries_by_id(await lc.require_branch(self._sessions, context.session_id))
            self._require_role(entries, context.request_entry_id, "user", "请求节点")
            self._require_role(entries, context.source_entry_id, "assistant", "来源节点")
            profile = await self._repository.get_profile()
            if arguments.base_profile_version != (None if profile is None else profile.version):
                raise be.ProfileVersionConflict()
            snapshot = bm.ProfileSnapshot(
                proposal_id=str(uuid4()), session_id=context.session_id,
                request_entry_id=context.request_entry_id, source_entry_id=context.source_entry_id,
                profile_id=arguments.profile_id, base_profile_version=arguments.base_profile_version,
                payload=content, status="pending", created_at=lc.now_ms(),
            )
            await self._repository.insert_snapshot(snapshot)
            await self._repository.invalidate_pending(context.session_id, snapshot.profile_id, snapshot.proposal_id)
            return bm.ProfileProposal(
                proposal_id=snapshot.proposal_id, profile_id=snapshot.profile_id,
                base_profile_version=snapshot.base_profile_version, payload=snapshot.payload,
            )

    async def bind_display_entry(self, proposal_id: str, display_entry_id: str) -> None:
        await self._life.bind_display_entry(proposal_id, display_entry_id)
    async def save_profile_update(
        self, context: bm.BusinessContext, arguments: bm.ProfileSaveArguments,
        signal: Event | None = None, *, on_committed=None,
    ) -> bm.ProfileSaveResult:
        return await self._life.save(context, arguments, signal, on_committed=on_committed)
    async def get_profile_update_status(self, context: bm.BusinessContext, proposal_id: str, signal: Event | None = None) -> bm.ProfileStatusResult:
        return await self._life.get_status(context, proposal_id, signal)
    async def list_confirmation_bindings(self, session_id: str) -> dict[str, str]:
        return await self._life.list_confirmation_bindings(session_id)
    async def list_display_bindings(self, session_id: str) -> dict[str, str]:
        return await self._life.list_display_bindings(session_id)
    async def check_profile_save_authorization(self, context: bm.BusinessContext, arguments: bm.ProfileSaveArguments) -> None:
        await self._life.check_authorization(context, arguments)

    async def _commit_save(self, snapshot: bm.ProfileSnapshot, bound: bm.ProfileSnapshot, context: bm.BusinessContext) -> bm.ProfileSaveResult | None:
        if await self._repository.get_snapshot(snapshot.proposal_id) != bound:
            raise be.ProfileUpdateProcessing()
        profile = await self._repository.get_profile()
        if snapshot.base_profile_version != (None if profile is None else profile.version):
            await self._repository.set_snapshot_status(snapshot.proposal_id, "conflicted")
            return None
        content = self._validate_profile(snapshot.payload)
        version, saved_at = (1 if profile is None else profile.version + 1), lc.now_ms()
        await self._repository.save_profile(content, version, saved_at)
        result = bm.ProfileSaveResult(
            proposal_id=snapshot.proposal_id, profile_id=snapshot.profile_id,
            version=version, content=content, saved_at=saved_at,
        )
        await self._repository.complete_save(bm.ProfileSaveRecord(
            proposal_id=snapshot.proposal_id, session_id=snapshot.session_id, profile_id=snapshot.profile_id,
            display_entry_id=bound.display_entry_id, confirmation_entry_id=bound.confirmation_entry_id,
            result=result, saved_at=saved_at,
        ))
        return result

    def _require_prepare_result(self, display: SessionMessageEntry, snapshot: bm.ProfileSnapshot, source: SessionMessageEntry, entries: dict[str, SessionMessageEntry]) -> None:
        self._life.require_result(display, snapshot, source, entries)

    def _require_role(self, entries: dict[str, SessionMessageEntry], entry_id: str, role: str, label: str) -> None:
        self._life.require_role(entries, entry_id, role, label)

    def _validate_profile(self, payload: object) -> bm.ProfileContent:
        content = validate_content(bm.ProfileContent, payload.model_dump() if isinstance(payload, bm.ProfileContent) else payload)
        failures = [
            bm.BusinessFieldError(path=f"/payload/unavailable_equipment/{i}", message="器械标识必须存在于动作目录中。")
            for i, item in enumerate(content.unavailable_equipment or ()) if item not in self._catalog.equipment
        ] + [
            bm.BusinessFieldError(path=f"/payload/forbidden_exercise_ids/{i}", message="动作 ID 必须存在于动作目录中。")
            for i, item in enumerate(content.forbidden_exercise_ids or ()) if item not in self._catalog.exercise_ids
        ]
        if failures:
            raise be.InvalidBusinessPayload(failures)
        return content
