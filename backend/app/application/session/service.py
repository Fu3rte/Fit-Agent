from collections.abc import Callable, Sequence
from pathlib import Path

from app.ai.messages import SystemMessage, UserMessage
from app.application.session.attachments import SessionAttachments
from app.application.session.content_removal import ContentRemoval, SnapshotStore
from app.application.session.credentials import reject_credentials
from app.application.session.entries import SessionEntries
from app.application.session.operations import SessionOperations
from app.application.session.positions import new_id, new_run, now_ms, set_leaf
from app.application.session.queries import SessionQueries
from app.application.session.runs import SessionRuns
from app.domain.session.attachments import (
    PROJECT_ROOT,
    AttachmentError,
    AttachmentReference,
)
from app.domain.session.errors import InvalidTargetEntry, RunClosed, SessionConflict
from app.domain.session.models import (
    EditCommand,
    OperationOutcome,
    RegenerateCommand,
    SendCommand,
    Session,
    SessionMessageEntry,
    SteeringCommand,
    SteeringInput,
)
from app.domain.session.repository import SessionRepository


class SessionService:
    def __init__(self, repository: SessionRepository, snapshots: SnapshotStore | None = None, *, project_root: Path | None = None, memory=None) -> None:
        self._repository, self._snapshots, self._project_root, self._memory = repository, snapshots, project_root or PROJECT_ROOT, memory
        self.queries = SessionQueries(repository)
        self.runs = SessionRuns(repository, self.queries, memory=memory)
        self.entries = SessionEntries(repository, self.queries, self.runs, memory=memory)
        self.operations = SessionOperations(repository, self.queries)
        self.attachments = SessionAttachments(repository, self.queries, project_root=self._project_root)
        self.removal = ContentRemoval(repository)
        if snapshots is not None:
            self.removal.attach_snapshots(snapshots)
    def attach_snapshots(self, snapshots: SnapshotStore) -> None:
        self._snapshots = snapshots
        self.removal.attach_snapshots(snapshots)
    def attach_memory(self, memory) -> None:
        self._memory = memory
        self.runs.attach_memory(memory)
        self.entries.attach_memory(memory)
    async def create_session(self, session_id: str, title: str, *, credentials: Sequence[str] = ()) -> Session:
        return (await self.create_session_result(session_id, title, credentials=credentials))[1]
    async def create_session_result(self, session_id: str, title: str, *, credentials: Sequence[str] = ()) -> tuple[bool, Session]:
        reject_credentials({"session_id": session_id, "title": title}, credentials)
        now = now_ms()
        async with self._repository.transaction():
            if (existing := await self._repository.get_session(session_id)) is not None:
                if existing.title != title:
                    raise SessionConflict(f"会话已存在: {session_id}")
                return False, existing
            session = Session(id=session_id, title=title, active_leaf_id=None, created_at=now, updated_at=now)
            await self._repository.insert_session(session)
        return True, session
    async def delete_session(self, session_id: str) -> None:
        async with self._repository.transaction():
            if await self._repository.get_session(session_id) is None:
                return
            await self._repository.defer_foreign_keys()
            if self._snapshots is not None:
                await self._snapshots.remove_for_session(session_id)
            if self._memory is not None:
                await self._memory.cleanup_session_fts(session_id)
            await self._repository.delete_session(session_id)
    async def _commit_user_run(self, session: Session, command, kind: str, parent_id: str | None, text: str, attachments, now: int, user_ts: int) -> OperationOutcome:
        user_entry = SessionMessageEntry(session_id=command.session_id, id=new_id(), parent_id=parent_id, run_id=None, type="message", messages=[UserMessage(role="user", content=text, timestamp=user_ts)], created_at=now)
        run = new_run(command.session_id, user_entry.id, now)
        await self._repository.insert_entry(user_entry)
        await self._repository.bind_entry_attachments(command.session_id, user_entry.id, [i.attachment_id for i in attachments])
        await self._repository.insert_run(run)
        op = await self.operations.record_operation(command.operation_id, command.session_id, kind, command.request, run.id, accepted_attachments=attachments)
        await set_leaf(self._repository, session, user_entry.id, now)
        if self._memory is not None:
            await self._memory.index_session_entry(command.session_id, user_entry.id, "user", text, now, is_active_branch=True)
        return OperationOutcome(created=True, operation=op, run=run, steering=None)
    async def _require_user_target(self, session_id: str, entry_id: str, msg: str):
        target = await self.queries.require_message_entry(session_id, entry_id)
        if target.messages[0].role != "user":
            raise InvalidTargetEntry(msg)
        return target
    async def accept_send(self, command: SendCommand, *, system_message: SystemMessage | Callable[[], SystemMessage], credentials: Sequence[str] = (), now: int | None = None) -> OperationOutcome:
        req = command.request
        reject_credentials(command.model_dump(exclude_unset=True), credentials)
        if not callable(system_message):
            reject_credentials(system_message.model_dump(exclude_unset=True), credentials)
        async with self.attachments.attachment_transaction(command, "send", credentials) as created:
            if (resolved := await self.operations.resolve_operation(command.operation_id, command.session_id, "send", req, credentials=credentials)) is not None:
                return resolved
            await self.queries.ensure_idle()
            session = await self.queries.require_session(command.session_id)
            await self.queries.ensure_pairable(command.session_id, await self._repository.list_entries(command.session_id), session.active_leaf_id)
            ts = now_ms() if now is None else now
            attachments = await self.attachments.accept_attachments(command.session_id, req.attachments, created, ts, credentials)
            parent_id, user_ts = session.active_leaf_id, ts
            if parent_id is None:
                # Resolve lazy factory only when persisting the session root.
                if callable(system_message):
                    resolved_system = system_message()
                    reject_credentials(resolved_system.model_dump(exclude_unset=True), credentials)
                else:
                    resolved_system = system_message
                sys_entry = SessionMessageEntry(session_id=command.session_id, id=new_id(), parent_id=None, run_id=None, type="message", messages=[resolved_system], created_at=ts)
                await self._repository.insert_entry(sys_entry)
                parent_id, user_ts = sys_entry.id, resolved_system.timestamp
            return await self._commit_user_run(session, command, "send", parent_id, req.text, attachments, ts, user_ts)
    async def accept_edit(self, command: EditCommand, *, credentials: Sequence[str] = ()) -> OperationOutcome:
        req = command.request
        reject_credentials(command.model_dump(exclude_unset=True), credentials)
        async with self.attachments.attachment_transaction(command, "edit", credentials) as created:
            if (resolved := await self.operations.resolve_operation(command.operation_id, command.session_id, "edit", req, credentials=credentials)) is not None:
                return resolved
            await self.queries.ensure_idle()
            session = await self.queries.require_session(command.session_id)
            target = await self._require_user_target(command.session_id, req.target_entry_id, "编辑目标必须是同会话用户消息节点")
            entries = await self._repository.list_entries(command.session_id)
            await self.queries.ensure_pairable(command.session_id, entries, target.parent_id)
            ts = now_ms()
            inputs = req.attachments if "attachments" in req.model_fields_set else [AttachmentReference(kind="reference", attachment_id=i.attachment_id) for i in await self._repository.list_entry_attachments(command.session_id, target.id)]
            if not inputs and not req.text.strip():
                raise AttachmentError("invalid_request", "请求必须包含文字或附件")
            attachments = await self.attachments.accept_attachments(command.session_id, inputs, created, ts, credentials)
            await self.removal.remove_content(command.session_id, target.id, entries, include_target=True)
            outcome = await self._commit_user_run(session, command, "edit", target.parent_id, req.text, attachments, ts, ts)
            if self._memory is not None:
                await self._memory.sync_session_entries(command.session_id)
            return outcome
    async def accept_regenerate(self, command: RegenerateCommand, *, credentials: Sequence[str] = ()) -> OperationOutcome:
        req = command.request
        reject_credentials(command.model_dump(exclude_unset=True), credentials)
        async with self._repository.transaction():
            if (resolved := await self.operations.resolve_operation(command.operation_id, command.session_id, "regenerate", req, credentials=credentials)) is not None:
                return resolved
            await self.queries.ensure_idle()
            session = await self.queries.require_session(command.session_id)
            target = await self._require_user_target(command.session_id, req.target_entry_id, "重新生成目标必须是同会话用户消息节点")
            if target.confirmation is not None:
                raise InvalidTargetEntry("结构化确认节点不支持模型重新生成。")
            reject_credentials(target.model_dump(), credentials)
            attachments = await self.attachments.accept_attachments(command.session_id, [AttachmentReference(kind="reference", attachment_id=i.attachment_id) for i in target.attachments], [], now_ms(), credentials)
            entries = await self._repository.list_entries(command.session_id)
            await self.queries.ensure_pairable(command.session_id, entries, target.id)
            await self.removal.remove_content(command.session_id, target.id, entries, include_target=False)
            ts = now_ms()
            run = new_run(command.session_id, target.id, ts)
            await self._repository.insert_run(run)
            op = await self.operations.record_operation(command.operation_id, command.session_id, "regenerate", req, run.id, accepted_attachments=attachments)
            await set_leaf(self._repository, session, target.id, ts)
            if self._memory is not None:
                await self._memory.sync_session_entries(command.session_id)
            return OperationOutcome(created=True, operation=op, run=run, steering=None)
    async def accept_steering(self, command: SteeringCommand, *, credentials: Sequence[str] = ()) -> OperationOutcome:
        req = command.request
        reject_credentials(command.model_dump(exclude_unset=True), credentials)
        async with self.attachments.attachment_transaction(command, "steering", credentials) as created:
            if (resolved := await self.operations.resolve_operation(command.operation_id, command.session_id, "steering", req, credentials=credentials)) is not None:
                return resolved
            await self.queries.require_session(command.session_id)
            run = await self.queries.require_run(command.session_id, req.target_run_id)
            if run.status != "running":
                raise RunClosed("目标运行未在接受输入")
            ts = now_ms()
            attachments = await self.attachments.accept_attachments(command.session_id, req.attachments, created, ts, credentials)
            steering = SteeringInput(session_id=command.session_id, id=new_id(), run_id=run.id, message=UserMessage(role="user", content=req.text, timestamp=ts), status="pending", entry_id=None, reason=None, created_at=ts, updated_at=ts)
            await self._repository.insert_steering(steering)
            await self._repository.bind_steering_attachments(command.session_id, steering.id, [i.attachment_id for i in attachments])
            op = await self.operations.record_operation(command.operation_id, command.session_id, "steering", req, run.id, steering_id=steering.id, accepted_attachments=attachments)
            steering.attachments = attachments
            return OperationOutcome(created=True, operation=op, run=None, steering=steering)
