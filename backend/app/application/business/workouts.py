from functools import partial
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


class WorkoutService:
    def __init__(self, repository: BusinessRepository, catalog: Catalog, sessions: SessionQueries, replacements: ReplacementCoordinator) -> None:
        self._repository, self._catalog, self._sessions = repository, catalog, sessions
        self._life = lc.SnapshotLifecycle(
            "workout", repository, sessions, replacements, self._workout_proposal,
            lambda _: "prepare_workout", self._commit_workout_save,
            extra_binding_check=lambda ctx, snap: self._check_workout_date(ctx, snap.performed_on),
        )

    async def get_workout(self, workout_id: str) -> bm.WorkoutRecord:
        async with self._repository.transaction():
            record = await self._repository.get_workout(workout_id)
            if record is None:
                raise be.WorkoutNotFound()
            return record

    async def list_workouts(self, arguments: bm.WorkoutListArguments) -> bm.WorkoutListResult:
        return await self._repository.list_workouts(arguments)

    def _validate_workout(self, payload: object) -> bm.WorkoutContent:
        content = lc.validate_content(bm.WorkoutContent, payload)
        failures = [
            bm.BusinessFieldError(path=f"/payload/exercises/{i}/exercise_id", message="动作 ID 必须存在于动作目录中。")
            for i, ex in enumerate(content.exercises)
            if ex.exercise_id is not None and ex.exercise_id not in self._catalog.exercise_ids
        ]
        if failures:
            raise be.InvalidBusinessPayload(failures)
        return content

    def _check_workout_date(self, context: bm.BusinessContext, performed_on: str) -> None:
        if performed_on > context.business_date:
            raise be.InvalidBusinessPayload([bm.BusinessFieldError(path="/performed_on", message="训练日期不能晚于业务日期。")])

    def _workout_role(self, entries: dict[str, SessionMessageEntry], entry_id: str, role: str) -> None:
        self._life.require_role(entries, entry_id, role)

    def _check_mode(self, snapshot: bm.WorkoutSnapshot, updating: bool) -> None:
        if updating != (snapshot.base_workout_id is not None):
            raise be.WorkoutConfirmationInvalid("保存工具与快照的新增或更新类型不一致。")

    async def prepare_workout(self, context: bm.BusinessContext, arguments: bm.WorkoutProposalArguments, signal: Event | None = None) -> bm.WorkoutProposal:
        content = self._validate_workout(arguments.payload)
        self._check_workout_date(context, arguments.performed_on)
        check_cancelled(signal)
        async with self._repository.transaction():
            entries = lc.entries_by_id(await lc.require_branch(self._sessions, context.session_id))
            self._workout_role(entries, context.request_entry_id, "user")
            self._workout_role(entries, context.source_entry_id, "assistant")
            current = await self._repository.get_workout_by_date(arguments.performed_on)
            if not self._workout_base_matches(arguments, current):
                raise be.WorkoutVersionConflict()
            snapshot = bm.WorkoutSnapshot(
                **arguments.model_dump(exclude={"payload"}), payload=content, proposal_id=str(uuid4()),
                session_id=context.session_id, request_entry_id=context.request_entry_id,
                source_entry_id=context.source_entry_id, status="pending", created_at=lc.now_ms(),
            )
            await self._repository.insert_workout_snapshot(snapshot)
            await self._repository.invalidate_pending_workouts(context.session_id, snapshot.performed_on, snapshot.proposal_id)
            return self._workout_proposal(snapshot)

    def _workout_proposal(self, snapshot: bm.WorkoutSnapshot) -> bm.WorkoutProposal:
        return bm.WorkoutProposal.model_validate(snapshot.model_dump(include={
            "proposal_id", "performed_on", "base_workout_id", "base_workout_version", "payload",
        }))

    def _workout_base_matches(self, proposal: bm.WorkoutProposalArguments | bm.WorkoutSnapshot, current: bm.WorkoutRecord | None) -> bool:
        if current is None:
            return proposal.base_workout_id is None and proposal.base_workout_version is None
        return (proposal.base_workout_id, proposal.base_workout_version) == (current.id, current.version)

    async def bind_workout_display_entry(self, proposal_id: str, display_entry_id: str) -> None:
        await self._life.bind_display_entry(proposal_id, display_entry_id)
    def _require_workout_result(self, display: SessionMessageEntry, snapshot: bm.WorkoutSnapshot, source: SessionMessageEntry, entries: dict[str, SessionMessageEntry]) -> None:
        self._life.require_result(display, snapshot, source, entries)
    async def save_workout(self, context: bm.BusinessContext, arguments: bm.WorkoutSaveArguments, signal: Event | None = None, *, on_committed=None) -> bm.WorkoutSaveResult:
        return await self._life.save(
            context, arguments, signal, on_committed=on_committed,
            begin_fn=partial(self._life.begin_save, snapshot_check=lambda s: self._check_mode(s, False)),
        )
    async def update_workout(self, context: bm.BusinessContext, arguments: bm.WorkoutSaveArguments, signal: Event | None = None, *, on_committed=None) -> bm.WorkoutSaveResult:
        return await self._life.save(
            context, arguments, signal, on_committed=on_committed,
            begin_fn=partial(self._life.begin_save, snapshot_check=lambda s: self._check_mode(s, True)),
        )
    async def check_workout_save_authorization(self, context: bm.BusinessContext, arguments: bm.WorkoutSaveArguments, *, updating: bool) -> None:
        await self._life.check_authorization(context, arguments, snapshot_check=lambda s: self._check_mode(s, updating))

    async def _commit_workout_save(self, snapshot: bm.WorkoutSnapshot, bound: bm.WorkoutSnapshot, context: bm.BusinessContext) -> bm.WorkoutSaveResult | None:
        if await self._repository.get_workout_snapshot(snapshot.proposal_id) != bound:
            raise be.WorkoutSaveProcessing()
        await self._life.check_binding(
            context, await lc.require_branch(self._sessions, context.session_id), bound,
            bm.WorkoutSaveArguments(proposal_id=bound.proposal_id, display_entry_id=bound.display_entry_id, confirmation_entry_id=bound.confirmation_entry_id),
        )
        current = await self._repository.get_workout_by_date(snapshot.performed_on)
        if not self._workout_base_matches(snapshot, current):
            await self._repository.set_workout_snapshot_status(snapshot.proposal_id, "conflicted")
            return None
        content, saved_at = self._validate_workout(snapshot.payload), lc.now_ms()
        if current is None:
            record = bm.WorkoutRecord(id=str(uuid4()), performed_on=snapshot.performed_on, version=1, content=content, created_at=saved_at, updated_at=saved_at)
            await self._repository.insert_workout(record)
        else:
            if not await self._repository.update_workout(current.id, current.version, content, saved_at):
                await self._repository.set_workout_snapshot_status(snapshot.proposal_id, "conflicted")
                return None
            record = current.model_copy(update={"version": current.version + 1, "content": content, "updated_at": saved_at})
        result = bm.WorkoutSaveResult(**record.model_dump(), proposal_id=snapshot.proposal_id, saved_at=saved_at)
        await self._repository.complete_workout_save(bm.WorkoutSaveRecord(
            proposal_id=snapshot.proposal_id, session_id=snapshot.session_id,
            display_entry_id=bound.display_entry_id, confirmation_entry_id=bound.confirmation_entry_id,
            result=result, saved_at=saved_at,
        ))
        return result

    async def get_workout_save_status(self, context: bm.BusinessContext, proposal_id: str, signal: Event | None = None) -> bm.WorkoutStatusResult:
        return await self._life.get_status(context, proposal_id, signal)
    async def list_workout_display_bindings(self, session_id: str) -> dict[str, str]:
        return await self._life.list_display_bindings(session_id)
    async def list_workout_confirmation_bindings(self, session_id: str) -> dict[str, str]:
        return await self._life.list_confirmation_bindings(session_id)
