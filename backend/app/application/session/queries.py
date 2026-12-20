from dataclasses import dataclass

from app.agent.compaction import EffectiveContext, build_effective_context
from app.ai.context import validate_tool_pairs
from app.ai.messages import Message, serialize_message
from app.domain.session.attachments import AttachmentError
from app.domain.session.branch import (
    build_session_context,
    build_session_path,
    message_entries,
)
from app.domain.session.errors import (
    EntryNotFound,
    IncompleteToolChain,
    InvalidTargetEntry,
    RunBusy,
    RunNotFound,
    SessionNotFound,
)
from app.domain.session.models import (
    Session,
    SessionEntry,
    SessionHistory,
    SessionMessageEntry,
    SessionRun,
    SteeringInput,
)
from app.domain.session.repository import SessionRepository


@dataclass(frozen=True)
class SessionProjection:
    path: list[SessionEntry]
    context: EffectiveContext
def is_role(entry: SessionEntry | None, role: str) -> bool:
    return isinstance(entry, SessionMessageEntry) and entry.messages[0].role == role
class SessionQueries:
    def __init__(self, repository: SessionRepository) -> None:
        self._repository = repository
    async def get_session(self, session_id: str) -> Session:
        return await self.require_session(session_id)
    async def list_sessions(self) -> list[Session]:
        return await self._repository.list_sessions()
    async def get_run(self, session_id: str, run_id: str) -> SessionRun:
        return await self.require_run(session_id, run_id)
    async def find_run_any(self, run_id: str) -> SessionRun | None:
        return await self._repository.get_run_by_id(run_id)
    async def find_running_run_for_session(self, session_id: str) -> SessionRun | None:
        return await self._repository.find_running_run_for_session(session_id)
    async def get_entry(self, session_id: str, entry_id: str) -> SessionEntry:
        async with self._repository.transaction():
            return await self.require_entry(session_id, entry_id)
    async def list_entries(self, session_id: str) -> list[SessionEntry]:
        await self.require_session(session_id)
        return await self._repository.list_entries(session_id)
    async def _attach_user_entries(self, session_id: str, entries: list[SessionEntry]) -> None:
        for entry in entries:
            if is_role(entry, "user"):
                entry.attachments = await self._repository.list_entry_attachments(session_id, entry.id)
    async def get_current_branch(self, session_id: str) -> list[SessionMessageEntry]:
        async with self._repository.transaction():
            return await self._branch(session_id, (await self.require_session(session_id)).active_leaf_id)
    async def get_session_history(self, session_id: str) -> SessionHistory:
        async with self._repository.transaction():
            session = await self.require_session(session_id)
            path = build_session_path(session_id, await self._repository.list_entries(session_id), session.active_leaf_id)
            nodes = {e.id: e for e in path}
            await self._attach_user_entries(session_id, path)
            ref = {e.run_id for e in path if e.run_id is not None}
            runs = sorted((r for r in await self._repository.list_runs(session_id) if r.id in ref or (r.request_entry_id in nodes and (r.last_entry_id is None or r.status == "running"))), key=lambda r: (r.started_at, r.id))
            steering: list[SteeringInput] = []
            for run in runs:
                if not is_role(nodes.get(run.request_entry_id), "user"):
                    raise AttachmentError("internal_error", "运行请求节点不是用户消息")
                steering.extend(await self._repository.list_steering(session_id, run.id))
            steering.sort(key=lambda i: (i.created_at, i.id))
            for item in steering:
                item.attachments = await self._repository.list_steering_attachments(session_id, item.id)
                if item.status == "consumed":
                    consumed = nodes.get(item.entry_id)
                    if not is_role(consumed, "user"):
                        raise AttachmentError("internal_error", "Steering 消费节点不是用户消息")
                    if consumed.attachments != item.attachments or serialize_message(consumed.messages[0]) != serialize_message(item.message):
                        raise AttachmentError("internal_error", "Steering 附件关联损坏")
            return SessionHistory(session=session, entries=path, runs=runs, steering=steering)
    async def get_branch(self, session_id: str, leaf_id: str | None) -> list[SessionMessageEntry]:
        async with self._repository.transaction():
            await self.require_session(session_id)
            return await self._branch(session_id, leaf_id)
    async def get_context(self, session_id: str, leaf_id: str | None) -> list[Message]:
        return build_session_context(session_id, await self.list_entries(session_id), leaf_id)
    async def get_projection(self, session_id: str, leaf_id: str | None) -> SessionProjection:
        async with self._repository.transaction():
            await self.require_session(session_id)
            path = build_session_path(session_id, await self._repository.list_entries(session_id), leaf_id)
            await self._attach_user_entries(session_id, path)
            return SessionProjection(path=path, context=build_effective_context(path))
    async def list_runs(self, session_id: str) -> list[SessionRun]:
        async with self._repository.transaction():
            await self.require_session(session_id)
            return await self._repository.list_runs(session_id)
    async def get_steering(self, session_id: str, steering_id: str) -> SteeringInput:
        async with self._repository.transaction():
            return await self.require_steering(session_id, steering_id)
    async def list_steering(self, session_id: str, run_id: str) -> list[SteeringInput]:
        async with self._repository.transaction():
            await self.require_session(session_id)
            await self.require_run(session_id, run_id)
            inputs = await self._repository.list_steering(session_id, run_id)
            for item in inputs:
                item.attachments = await self._repository.list_steering_attachments(session_id, item.id)
            return inputs
    async def ensure_idle(self) -> None:
        if (running := await self._repository.find_running_run()) is not None:
            raise RunBusy(f"已有运行正在执行: {running.id}")
    async def ensure_pairable(self, session_id: str, entries: list[SessionEntry], leaf_id: str | None) -> None:
        try:
            validate_tool_pairs(build_session_context(session_id, entries, leaf_id))
        except ValueError as error:
            raise IncompleteToolChain(str(error)) from error
    async def require_session(self, session_id: str) -> Session:
        if (session := await self._repository.get_session(session_id)) is None:
            raise SessionNotFound(f"会话不存在: {session_id}")
        return session
    async def require_entry(self, session_id: str, entry_id: str | None) -> SessionEntry:
        if entry_id is None:
            raise EntryNotFound("节点 ID 为空")
        if (entry := await self._repository.get_entry(session_id, entry_id)) is None:
            raise EntryNotFound(f"节点不存在: {entry_id}")
        if is_role(entry, "user"):
            entry.attachments = await self._repository.list_entry_attachments(session_id, entry_id)
        return entry
    async def require_message_entry(self, session_id: str, entry_id: str | None) -> SessionMessageEntry:
        entry = await self.require_entry(session_id, entry_id)
        if not isinstance(entry, SessionMessageEntry):
            raise InvalidTargetEntry("目标节点必须是消息节点")
        return entry
    async def require_run(self, session_id: str, run_id: str) -> SessionRun:
        if (run := await self._repository.get_run(session_id, run_id)) is None:
            raise RunNotFound(f"运行不存在: {run_id}")
        return run
    async def require_steering(self, session_id: str, steering_id: str) -> SteeringInput:
        if (steering := await self._repository.get_steering(session_id, steering_id)) is None:
            raise SessionNotFound(f"Steering 输入不存在: {steering_id}")
        steering.attachments = await self._repository.list_steering_attachments(session_id, steering_id)
        return steering
    async def _branch(self, session_id: str, leaf_id: str | None) -> list[SessionMessageEntry]:
        branch = message_entries(build_session_path(session_id, await self._repository.list_entries(session_id), leaf_id))
        await self._attach_user_entries(session_id, branch)
        return branch
