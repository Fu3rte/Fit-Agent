from collections.abc import Sequence

from app.agent.compaction import build_effective_context
from app.ai.messages import UserMessage, serialize_message
from app.application.session.credentials import contains_credential
from app.application.session.positions import new_id, now_ms, run_position, set_leaf
from app.application.session.queries import SessionQueries
from app.application.session.runs import SessionRuns
from app.domain.session.branch import build_session_path
from app.domain.session.errors import SessionConflict
from app.domain.session.models import (
    AppendOutcome,
    BusinessContextEntry,
    BusinessContextOutcome,
    BusinessContextSnapshot,
    CompactionEntry,
    CompactionOutcome,
    SaveConfirmation,
    SessionEntry,
    SessionMessageEntry,
    validate_business_context_projection,
)
from app.domain.session.repository import SessionRepository


def _message_plain_text(message) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(b.text for b in content if getattr(b, "type", None) == "text" and isinstance(getattr(b, "text", None), str))


class SessionEntries:
    def __init__(self, repository: SessionRepository, queries: SessionQueries, runs: SessionRuns, memory=None) -> None:
        self._repository, self._queries, self._runs, self._memory = repository, queries, runs, memory
    def attach_memory(self, memory) -> None:
        self._memory = memory
    async def _index_entry(self, entry: SessionMessageEntry) -> None:
        if self._memory is None or entry.model_omitted or not entry.messages:
            return
        msg = entry.messages[0]
        if msg.role not in {"user", "assistant"}:
            return
        await self._memory.index_session_entry(entry.session_id, entry.id, msg.role, _message_plain_text(msg), entry.created_at, is_active_branch=True)
    async def append_confirmation_entry(self, session_id: str, confirmation: SaveConfirmation) -> SessionMessageEntry:
        session = await self._queries.require_session(session_id)
        await self._queries.ensure_pairable(session_id, await self._repository.list_entries(session_id), session.active_leaf_id)
        now = now_ms()
        entry = SessionMessageEntry(session_id=session_id, id=new_id(), parent_id=session.active_leaf_id, run_id=None, type="message", messages=[UserMessage(role="user", content=confirmation.text, timestamp=now)], confirmation=confirmation, created_at=now)
        await self._repository.insert_entry(entry)
        await set_leaf(self._repository, session, entry.id, now)
        await self._index_entry(entry)
        return entry
    async def _require_append_target(self, session_id: str, run_id: str, parent_id: str, label: str):
        run = await self._queries.require_run(session_id, run_id)
        if run.status != "running":
            raise SessionConflict(f"运行未在运行，拒绝{label}")
        session, position = await self._queries.require_session(session_id), run_position(run)
        if parent_id != position:
            raise SessionConflict("父节点与运行追加位置不一致")
        if session.active_leaf_id != position:
            raise SessionConflict("当前分支指针与运行进度不一致")
        return session, run, position
    async def _append_single(self, entry, outcome_cls, same_fn, label: str, credentials: Sequence[str]):
        if contains_credential(entry.model_dump(exclude_unset=True), credentials):
            return outcome_cls(created=False, credential_detected=True, entry=None, run=await self._runs.fail_on_credential_hit(entry.session_id, entry.run_id))
        async with self._repository.transaction():
            if (existing := await self._repository.get_entry(entry.session_id, entry.id)) is not None:
                if not same_fn(existing, entry):
                    raise SessionConflict(f"节点 ID 冲突: {entry.id}")
                return outcome_cls(created=False, credential_detected=False, entry=existing if outcome_cls is AppendOutcome else entry, run=await self._queries.require_run(entry.session_id, entry.run_id))
            session, run, _ = await self._require_append_target(entry.session_id, entry.run_id, entry.parent_id, label)
            await self._repository.insert_entry(entry)
            run = run.model_copy(update={"last_entry_id": entry.id})
            await self._repository.update_run(run)
            await set_leaf(self._repository, session, entry.id, now_ms())
            if isinstance(entry, SessionMessageEntry):
                await self._index_entry(entry)
            return outcome_cls(created=True, credential_detected=False, entry=entry, run=run)
    async def append_entry(self, entry: SessionMessageEntry, *, credentials: Sequence[str] = ()) -> AppendOutcome:
        if entry.run_id is None:
            raise SessionConflict("追加节点必须关联运行")
        if entry.messages[0].role not in {"assistant", "toolResult"}:
            raise SessionConflict("追加节点仅接受助手消息或工具结果")
        return await self._append_single(entry, AppendOutcome, self._same_entry, "追加节点", credentials)
    async def append_business_context(self, entry: BusinessContextEntry, *, credentials: Sequence[str] = ()) -> BusinessContextOutcome:
        validate_business_context_projection(entry.message)
        return await self._append_single(entry, BusinessContextOutcome, lambda a, b: a.model_dump() == b.model_dump(), "追加内部资料节点", credentials)
    async def commit_compaction(self, entry: CompactionEntry, baseline: BusinessContextEntry, *, prepared_position: str, credentials: Sequence[str] = ()) -> CompactionOutcome:
        validate_business_context_projection(baseline.message)
        if not isinstance(baseline.message.details, BusinessContextSnapshot):
            raise SessionConflict("压缩新基线必须是完整业务快照")
        if baseline.parent_id != entry.id or baseline.session_id != entry.session_id or baseline.run_id != entry.run_id:
            raise SessionConflict("新基线节点必须紧跟其压缩检查点")
        if contains_credential({"checkpoint": entry.model_dump(), "baseline": baseline.model_dump()}, credentials):
            return CompactionOutcome(created=False, credential_detected=True, entry=None, baseline=None, run=await self._runs.fail_on_credential_hit(entry.session_id, entry.run_id))
        async with self._repository.transaction():
            if (existing := await self._repository.get_entry(entry.session_id, entry.id)) is not None:
                if not self._same_compaction(existing, entry):
                    raise SessionConflict(f"节点 ID 冲突: {entry.id}")
                committed = await self._repository.get_entry(entry.session_id, baseline.id)
                if committed is None or committed.model_dump() != baseline.model_dump():
                    raise SessionConflict(f"基线节点冲突: {baseline.id}")
                return CompactionOutcome(created=False, credential_detected=False, entry=existing, baseline=committed, run=await self._queries.require_run(entry.session_id, entry.run_id))
            if entry.parent_id != prepared_position:
                raise SessionConflict("压缩检查点父节点与摘要准备位置不一致")
            session, run, position = await self._require_append_target(entry.session_id, entry.run_id, prepared_position, "提交压缩检查点")
            build_effective_context([*build_session_path(entry.session_id, await self._repository.list_entries(entry.session_id), position), entry])
            await self._repository.insert_entry(entry)
            await self._repository.insert_entry(baseline)
            run = run.model_copy(update={"last_entry_id": baseline.id})
            await self._repository.update_run(run)
            await set_leaf(self._repository, session, baseline.id, now_ms())
            return CompactionOutcome(created=True, credential_detected=False, entry=entry, baseline=baseline, run=run)
    def _same_entry(self, a: SessionMessageEntry, b: SessionMessageEntry) -> bool:
        return a.session_id == b.session_id and a.parent_id == b.parent_id and a.run_id == b.run_id and a.type == b.type and a.model_omitted == b.model_omitted and serialize_message(a.messages[0]) == serialize_message(b.messages[0])
    def _same_compaction(self, a: SessionEntry, b: CompactionEntry) -> bool:
        return isinstance(a, CompactionEntry) and a.model_dump(exclude={"created_at"}) == b.model_dump(exclude={"created_at"})
