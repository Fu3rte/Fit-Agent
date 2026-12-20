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

_PLAN_TOOL_NAMES = {"generation": "prepare_plan", "import": "prepare_plan_import", "adjustment": "prepare_plan_adjustment"}
_PLAN_PROPOSALS = {"generation": bm.PlanProposal, "import": bm.PlanImportProposal, "adjustment": bm.PlanAdjustmentProposal}


class PlanService:
    def __init__(self, repository: BusinessRepository, catalog: Catalog, sessions: SessionQueries, replacements: ReplacementCoordinator) -> None:
        self._repository, self._catalog, self._sessions = repository, catalog, sessions
        self._life = lc.SnapshotLifecycle(
            "plan", repository, sessions, replacements, self._plan_proposal,
            lambda s: _PLAN_TOOL_NAMES[s.preparation_kind], self._commit_plan_save,
            require_full_order=True, on_conflicted=self._raise_plan_conflict,
        )

    async def get_current_plan(self) -> bm.CurrentPlan:
        async with self._repository.transaction():
            record = await self._repository.get_current_plan()
            return bm.CurrentPlan(id=None, content=None) if record is None else bm.CurrentPlan(id=record.id, content=record.content)

    async def get_plan(self, plan_id: str) -> bm.PlanRecord:
        async with self._repository.transaction():
            record = await self._repository.get_plan(plan_id)
            if record is None:
                raise be.PlanNotFound()
            return record

    async def list_plans(self) -> list[bm.PlanRecord]:
        async with self._repository.transaction():
            return await self._repository.list_plans()

    def _validate_plan(self, payload: object, profile: bm.ProfileContent | None, preparation_kind: bm.PlanPreparationKind = "generation") -> bm.PlanContent:
        content = lc.validate_content(bm.PlanContent, payload)
        failures: list[bm.BusinessFieldError] = []
        forbidden = set(profile.forbidden_exercise_ids or ()) if profile is not None else set()
        unavailable = set(profile.unavailable_equipment or ()) if profile is not None else set()
        for day_index, day in enumerate(content.days):
            path = f"/payload/days/{day_index}/exercises"
            if preparation_kind == "generation" and day.kind == "training" and not day.exercises:
                failures.append(bm.BusinessFieldError(path=path, message="生成训练日必须包含具体动作。"))
            for index, ex in enumerate(day.exercises):
                prefix = f"{path}/{index}"
                if preparation_kind == "generation":
                    if ex.sets is None:
                        failures.append(bm.BusinessFieldError(path=prefix + "/sets", message="生成动作必须明确组数。"))
                    if ex.reps is None and ex.duration_seconds is None:
                        failures.append(bm.BusinessFieldError(path=prefix + "/reps", message="生成动作必须明确次数或时长。"))
                if ex.exercise_id is None:
                    continue
                referenced = self._catalog.get(ex.exercise_id)
                if referenced is None:
                    failures.append(bm.BusinessFieldError(path=prefix + "/exercise_id", message="动作 ID 必须存在于动作目录中。"))
                elif ex.exercise_id in forbidden or referenced.equipment in unavailable:
                    failures.append(bm.BusinessFieldError(path=prefix + "/exercise_id", message="动作不符合已保存画像的动作或器械限制。"))
        if failures:
            raise be.InvalidBusinessPayload(failures)
        return content

    def _plan_role(self, entries: dict[str, SessionMessageEntry], entry_id: str, role: str) -> None:
        self._life.require_role(entries, entry_id, role)
    async def prepare_plan(self, context: bm.BusinessContext, arguments: bm.PlanProposalArguments, signal: Event | None = None) -> bm.PlanProposal:
        return await self._prepare_plan(context, arguments, "generation", signal)
    async def prepare_plan_import(self, context: bm.BusinessContext, arguments: bm.PlanImportArguments, signal: Event | None = None) -> bm.PlanImportProposal:
        return await self._prepare_plan(context, arguments, "import", signal)
    async def prepare_plan_adjustment(self, context: bm.BusinessContext, arguments: bm.PlanAdjustmentArguments, signal: Event | None = None) -> bm.PlanAdjustmentProposal:
        return await self._prepare_plan(context, arguments, "adjustment", signal)

    def _plan_profile_conflict(self, profile: bm.ProfileRecord | None, version: int | None, preparation_kind: bm.PlanPreparationKind) -> be.BusinessError | None:
        if profile is None and preparation_kind in {"generation", "adjustment"}:
            return be.ProfileRequired()
        if (None if profile is None else profile.version) != version:
            return be.ProfileVersionConflict()
        return None

    async def _raise_plan_conflict(self, snapshot: bm.PlanSnapshot) -> None:
        conflict = self._plan_profile_conflict(await self._repository.get_profile(), snapshot.base_profile_version, snapshot.preparation_kind)
        if conflict is not None:
            raise conflict

    async def _prepare_plan(
        self, context: bm.BusinessContext, arguments: bm.PlanProposalArguments | bm.PlanImportArguments,
        preparation_kind: bm.PlanPreparationKind, signal: Event | None,
    ) -> bm.PlanProposal | bm.PlanImportProposal | bm.PlanAdjustmentProposal:
        check_cancelled(signal)
        async with self._repository.transaction():
            entries = lc.entries_by_id(await lc.require_branch(self._sessions, context.session_id))
            self._plan_role(entries, context.request_entry_id, "user")
            self._plan_role(entries, context.source_entry_id, "assistant")
            order = {entry_id: index for index, entry_id in enumerate(entries)}
            if order[context.request_entry_id] >= order[context.source_entry_id]:
                raise be.PlanConfirmationInvalid("请求与来源节点时序不合法。")
            profile = await self._repository.get_profile()
            conflict = self._plan_profile_conflict(profile, arguments.base_profile_version, preparation_kind)
            if conflict is not None:
                raise conflict
            current = await self._repository.get_current_plan()
            if arguments.base_plan_id != (None if current is None else current.id):
                raise be.PlanVersionConflict()
            content = self._validate_plan(arguments.payload, None if profile is None else profile.content, preparation_kind)
            snapshot = bm.PlanSnapshot(
                **arguments.model_dump(exclude={"payload"}), payload=content, preparation_kind=preparation_kind,
                proposal_id=str(uuid4()), session_id=context.session_id,
                request_entry_id=context.request_entry_id, source_entry_id=context.source_entry_id,
                status="pending", created_at=lc.now_ms(),
            )
            await self._repository.insert_plan_snapshot(snapshot)
            await self._repository.invalidate_pending_plans(context.session_id, snapshot.proposal_id)
            return self._plan_proposal(snapshot)

    def _plan_proposal(self, snapshot: bm.PlanSnapshot) -> bm.PlanProposal | bm.PlanImportProposal | bm.PlanAdjustmentProposal:
        fields = {"proposal_id", "base_profile_version", "base_plan_id", "payload"}
        if snapshot.preparation_kind != "generation":
            fields.add("preparation_kind")
        return _PLAN_PROPOSALS[snapshot.preparation_kind].model_validate(snapshot.model_dump(include=fields))

    def _require_plan_result(self, display: SessionMessageEntry, snapshot: bm.PlanSnapshot, source: SessionMessageEntry, entries: dict[str, SessionMessageEntry]) -> None:
        self._life.require_result(display, snapshot, source, entries)

    async def bind_plan_display_entry(self, proposal_id: str, display_entry_id: str) -> None:
        await self._life.bind_display_entry(proposal_id, display_entry_id)
    async def save_plan(self, context: bm.BusinessContext, arguments: bm.PlanSaveArguments, signal: Event | None = None, *, on_committed=None) -> bm.PlanSaveResult:
        return await self._life.save(context, arguments, signal, on_committed=on_committed)
    async def check_plan_save_authorization(self, context: bm.BusinessContext, arguments: bm.PlanSaveArguments) -> None:
        await self._life.check_authorization(context, arguments)

    async def _commit_plan_save(self, snapshot: bm.PlanSnapshot, bound: bm.PlanSnapshot, context: bm.BusinessContext) -> bm.PlanSaveResult | be.BusinessError:
        if await self._repository.get_plan_snapshot(snapshot.proposal_id) != bound:
            raise be.PlanSaveProcessing()
        await self._life.check_binding(
            context, await lc.require_branch(self._sessions, context.session_id), bound,
            bm.PlanSaveArguments(proposal_id=bound.proposal_id, display_entry_id=bound.display_entry_id, confirmation_entry_id=bound.confirmation_entry_id),
        )
        profile, current = await self._repository.get_profile(), await self._repository.get_current_plan()
        conflict = self._plan_profile_conflict(profile, snapshot.base_profile_version, snapshot.preparation_kind)
        if conflict is None and snapshot.base_plan_id != (None if current is None else current.id):
            conflict = be.PlanVersionConflict()
        if conflict is not None:
            await self._repository.set_plan_snapshot_status(snapshot.proposal_id, "conflicted")
            return conflict
        content = self._validate_plan(snapshot.payload, None if profile is None else profile.content, snapshot.preparation_kind)
        saved_at = lc.now_ms()
        record = bm.PlanRecord(id=str(uuid4()), is_current=True, content=content, created_at=saved_at)
        await self._repository.insert_plan(record)
        result = bm.PlanSaveResult(proposal_id=snapshot.proposal_id, id=record.id, content=content, created_at=saved_at, saved_at=saved_at)
        await self._repository.complete_plan_save(bm.PlanSaveRecord(
            proposal_id=snapshot.proposal_id, session_id=snapshot.session_id,
            display_entry_id=bound.display_entry_id, confirmation_entry_id=bound.confirmation_entry_id,
            result=result, saved_at=saved_at,
        ))
        return result

    async def get_plan_save_status(self, context: bm.BusinessContext, proposal_id: str, signal: Event | None = None) -> bm.PlanStatusResult:
        return await self._life.get_status(context, proposal_id, signal)
    async def list_plan_display_bindings(self, session_id: str) -> dict[str, str]:
        return await self._life.list_display_bindings(session_id)
    async def list_plan_confirmation_bindings(self, session_id: str) -> dict[str, str]:
        return await self._life.list_confirmation_bindings(session_id)
