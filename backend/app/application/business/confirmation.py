import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event
from time import perf_counter
from typing import Any

from app.agent.cloud_trace import SpanExportSink
from app.agent.telemetry import RunTrace, TraceSpan, TraceStore
from app.ai.types import check_cancelled
from app.application.business import lifecycle as lc
from app.application.business.proposals import PendingProposalReference
from app.application.session.entries import SessionEntries
from app.application.session.operations import SessionOperations
from app.application.session.queries import SessionQueries
from app.domain.business import errors as be
from app.domain.business import models as bm
from app.domain.business.repository import BusinessRepository
from app.domain.session.errors import RunBusy, SessionNotFound
from app.domain.session.models import SaveConfirmation

_INTERRUPTED_MESSAGE = "确认操作已中断。"
def _now_ms() -> int: return time.time_ns() // 1_000_000
def _dump(v: object) -> str: return json.dumps(v, ensure_ascii=False, allow_nan=False)


@dataclass(frozen=True)
class ConfirmationHistory:
    confirmations: list[bm.SaveConfirmationOperation]
    pending_proposals: list[PendingProposalReference]


class ConfirmationService:
    def __init__(self, repository: BusinessRepository, queries: SessionQueries, operations: SessionOperations, entries: SessionEntries, business: Any) -> None:
        self._repository, self._queries, self._operations, self._entries, self._business = repository, queries, operations, entries, business

    async def confirm(
        self, session_id: str, request: bm.SaveConfirmationRequest, signal: Event | None = None,
        *, trace_store: TraceStore | None = None, sink: SpanExportSink | None = None,
        contains: Callable[[object], bool] | None = None, now: int | None = None,
    ) -> bm.SaveConfirmationOperation:
        check_cancelled(signal)
        effective_now = _now_ms() if now is None else now
        operation, accepted = await self._accept(session_id, request, effective_now)
        return operation if not accepted else await self._execute(operation, request, signal, trace_store=trace_store, sink=sink, contains=contains, now=effective_now)

    async def get(self, session_id: str, operation_id: str) -> bm.SaveConfirmationOperation:
        async with self._repository.transaction():
            await self._require_session(session_id)
            op = await self._repository.get_confirmation_operation(operation_id)
            if op is None or op.session_id != session_id:
                raise be.ConfirmationNotFound()
            return op

    async def history(self, session_id: str) -> ConfirmationHistory:
        async with self._repository.transaction():
            await self._require_session(session_id)
            order = {e.id: i for i, e in enumerate(await self._queries.get_current_branch(session_id))}
            confirmations = sorted((i for i in await self._repository.list_confirmation_operations(session_id) if i.confirmation_entry_id in order), key=lambda i: (order[i.confirmation_entry_id], i.operation_id))
            references = [i for i in await self._business.proposals.list_pending_references(session_id) if i.display_entry_id is not None and i.display_entry_id in order]
            return ConfirmationHistory(confirmations=confirmations, pending_proposals=references)

    async def recover_interrupted(self) -> int:
        recovered = 0
        async with self._repository.transaction():
            for op in await self._repository.list_processing_confirmation_operations():
                spec = lc.KIND_SPECS[op.business_kind]
                record = await getattr(self._repository, spec.repo_name("get_record"))(op.proposal_id)
                if record is not None:
                    await self._repository.set_confirmation_operation_outcome(op.operation_id, "saved", _dump(record.result.model_dump()), None, _now_ms())
                else:
                    err = bm.ConfirmationError(code="confirmation_interrupted", message=_INTERRUPTED_MESSAGE)
                    await self._repository.set_confirmation_operation_outcome(op.operation_id, "failed", None, _dump(err.model_dump()), _now_ms())
                    await getattr(self._repository, spec.repo_name("release"))(op.proposal_id, op.confirmation_entry_id)
                recovered += 1
        return recovered

    async def _accept(self, session_id: str, request: bm.SaveConfirmationRequest, now: int) -> tuple[bm.SaveConfirmationOperation, bool]:
        spec = lc.KIND_SPECS[request.business_kind]
        async with self._repository.transaction():
            await self._require_session(session_id)
            if await self._operations.get_operation(request.operation_id) is not None:
                raise be.ConfirmationOperationConflict("该操作 ID 已用于聊天操作。")
            # 聊天与确认共用操作 ID 命名空间，编辑失效标记同样禁止跨入口复用编号。
            invalidated = await self._operations.get_operation_invalidation(request.operation_id)
            if invalidated is not None:
                if invalidated == session_id:
                    raise be.ConfirmationOperationConflict("该操作 ID 对应的原操作已因内容编辑失效。", reason="operation_expired")
                raise be.ConfirmationOperationConflict("该操作 ID 已被其他会话的操作占用。")
            stored = await self._repository.get_confirmation_operation(request.operation_id)
            if stored is not None:
                if (stored.session_id, stored.business_kind, stored.proposal_id, stored.display_entry_id) != (session_id, request.business_kind, request.proposal_id, request.display_entry_id):
                    raise be.ConfirmationOperationConflict("该操作 ID 已用于其他确认请求。")
                return stored, False
            try:
                await self._queries.ensure_idle()
            except RunBusy as error:
                raise be.ConfirmationBusy() from error
            snapshot, record = await self._load(spec, request.proposal_id)
            if (record.session_id if record is not None else snapshot.session_id) != session_id:
                raise spec.access_denied()
            if record is not None:
                if (snapshot.display_entry_id if snapshot is not None else record.display_entry_id) != request.display_entry_id:
                    raise spec.confirmation_invalid("展示节点与后端绑定不一致。")
                op = self._build_operation(session_id, request, record.confirmation_entry_id, "saved", record.result, None, now)
                await self._repository.insert_confirmation_operation(op)
                return op, False
            if snapshot.status != "pending":
                raise {"processing": spec.processing, "invalidated": spec.invalidated, "conflicted": spec.conflict}.get(snapshot.status, spec.not_found)()
            if snapshot.display_entry_id != request.display_entry_id:
                raise spec.confirmation_invalid("展示节点与后端绑定不一致。")
            entry = await self._entries.append_confirmation_entry(session_id, SaveConfirmation(business_kind=request.business_kind, proposal_id=request.proposal_id, display_entry_id=request.display_entry_id))
            op = self._build_operation(session_id, request, entry.id, "processing", None, None, now)
            await self._repository.insert_confirmation_operation(op)
            ctx = self._context(session_id, entry.id, snapshot.source_entry_id, now)
            args = spec.save_args(proposal_id=request.proposal_id, display_entry_id=request.display_entry_id, confirmation_entry_id=ctx.request_entry_id)
            kwargs = {"updating": snapshot.base_workout_id is not None} if spec.kind == "workout" else {}
            await getattr(getattr(self._business, spec.service_attr), spec.auth_method)(ctx, args, **kwargs)
            return op, True

    async def _execute(
        self, operation: bm.SaveConfirmationOperation, request: bm.SaveConfirmationRequest, signal: Event | None,
        *, trace_store: TraceStore | None = None, sink: SpanExportSink | None = None,
        contains: Callable[[object], bool] | None = None, now: int | None = None,
    ) -> bm.SaveConfirmationOperation:
        if trace_store is None and sink is None:
            return await self._run_save(operation, request, signal, now=now)
        trace = RunTrace(session_id=operation.session_id, operation_id=operation.operation_id, run_id=None, contains=contains, accepted_at=_now_ms(), accepted_perf=perf_counter())

        async def settle(root: TraceSpan) -> bm.SaveConfirmationOperation:
            result = await self._run_save(operation, request, signal, now=now)
            root.set_status("completed") if result.status == "saved" else root.set_status("failed", None if result.error is None else result.error.code)
            return result

        try:
            return await trace.start_span("confirmation", {"business_kind": operation.business_kind}, settle)
        finally:
            await trace.finish(trace_store, sink)

    async def _run_save(self, operation: bm.SaveConfirmationOperation, request: bm.SaveConfirmationRequest, signal: Event | None, *, now: int | None = None) -> bm.SaveConfirmationOperation:
        spec = lc.KIND_SPECS[request.business_kind]
        snapshot, _ = await self._load(spec, request.proposal_id)
        ctx = self._context(operation.session_id, operation.confirmation_entry_id, snapshot.source_entry_id, _now_ms() if now is None else now)

        async def on_committed(result: Any) -> None:
            await self._repository.set_confirmation_operation_outcome(operation.operation_id, "saved", _dump(result.model_dump()), None, _now_ms())

        save_name = "update_workout" if spec.kind == "workout" and snapshot.base_workout_id is not None else spec.save_method
        args = spec.save_args(proposal_id=request.proposal_id, display_entry_id=request.display_entry_id, confirmation_entry_id=operation.confirmation_entry_id)
        try:
            await getattr(getattr(self._business, spec.service_attr), save_name)(ctx, args, signal, on_committed=on_committed)
        except be.BusinessError as error:
            payload = bm.ConfirmationError(code=error.code, message=str(error), errors=error.errors or None)
            async with self._repository.transaction():
                await self._repository.set_confirmation_operation_outcome(operation.operation_id, "failed", None, _dump(payload.model_dump()), _now_ms())
        async with self._repository.transaction():
            stored = await self._repository.get_confirmation_operation(operation.operation_id)
            assert stored is not None, operation.operation_id
            return stored

    def _context(self, session_id: str, request_entry_id: str, source_entry_id: str, now: int) -> bm.BusinessContext:
        return bm.BusinessContext(timezone=lc.BUSINESS_TIMEZONE, business_date=lc.business_date(now), session_id=session_id, run_id="", request_entry_id=request_entry_id, source_entry_id=source_entry_id)

    async def _load(self, spec: lc.KindSpec, proposal_id: str) -> tuple[Any, Any]:
        snapshot, record = await getattr(self._repository, spec.repo_name("get_snapshot"))(proposal_id), await getattr(self._repository, spec.repo_name("get_record"))(proposal_id)
        if snapshot is None and record is None:
            raise spec.not_found()
        return snapshot, record

    async def _require_session(self, session_id: str) -> None:
        try:
            await self._queries.get_session(session_id)
        except SessionNotFound as error:
            raise be.ConfirmationSessionNotFound() from error

    def _build_operation(self, session_id: str, request: bm.SaveConfirmationRequest, confirmation_entry_id: str, status: str, result: Any, error: Any, now: int) -> bm.SaveConfirmationOperation:
        return bm.SaveConfirmationOperation(
            session_id=session_id, operation_id=request.operation_id, business_kind=request.business_kind,
            proposal_id=request.proposal_id, display_entry_id=request.display_entry_id,
            confirmation_entry_id=confirmation_entry_id, status=status, result=result, error=error, created_at=now, updated_at=now,
        )
