import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Event
from typing import Any

from pydantic import ValidationError

from app.ai.messages import AssistantMessage, TextContent, ToolCall, ToolResultMessage
from app.ai.types import check_cancelled
from app.application.business.coordination import ReplacementCoordinator
from app.application.session.queries import SessionQueries
from app.domain.business import errors as be
from app.domain.business import models as bm
from app.domain.business.repository import BusinessRepository
from app.domain.session.errors import SessionNotFound
from app.domain.session.models import SessionMessageEntry

BUSINESS_TIMEZONE = "Asia/Shanghai"
# 固定 UTC+8 换算自然日；Asia/Shanghai 1991 年后无夏令时。
_BUSINESS_OFFSET = timezone(timedelta(hours=8))
_ACTIVE_DISPLAY_STATUSES = frozenset({"pending", "processing", "saved"})


@dataclass(frozen=True)
class KindSpec:
    kind: str
    prefix: str
    service_attr: str
    auth_method: str
    save_method: str
    access_denied: type[be.BusinessError]
    confirmation_invalid: type[be.BusinessError]
    invalidated: type[be.BusinessError]
    not_found: type[be.BusinessError]
    processing: type[be.BusinessError]
    conflict: type[be.BusinessError]
    status_model: type[Any]
    save_args: type[Any]
    pending_model: type[Any]
    pending_extra: tuple[str, ...]

    def repo_name(self, action: str) -> str:
        p = self.prefix
        return f"release_{self.kind}_processing" if action == "release" else {
            "get_snapshot": f"get_{p}snapshot", "get_record": f"get_{p}save_record",
            "list_snapshots": f"list_{p}snapshots", "list_records": f"list_{p}save_records",
            "bind_display": f"bind_{p}display_entry", "begin_save": f"begin_{p}save",
            "set_status": f"set_{p}snapshot_status",
            "delete_entries": f"delete_{p}snapshots_for_entries",
            "delete_session": f"delete_{p}snapshots_for_session",
        }[action]


KIND_SPECS: dict[str, KindSpec] = {
    "profile": KindSpec(
        "profile", "", "profile", "check_profile_save_authorization", "save_profile_update",
        be.ProfileAccessDenied, be.ProfileConfirmationInvalid, be.ProfileProposalInvalidated,
        be.ProfileProposalNotFound, be.ProfileUpdateProcessing, be.ProfileVersionConflict,
        bm.ProfileStatusResult, bm.ProfileSaveArguments, bm.ProfilePendingProposal, ("profile_id", "base_profile_version"),
    ),
    "plan": KindSpec(
        "plan", "plan_", "plans", "check_plan_save_authorization", "save_plan",
        be.PlanAccessDenied, be.PlanConfirmationInvalid, be.PlanProposalInvalidated,
        be.PlanProposalNotFound, be.PlanSaveProcessing, be.PlanVersionConflict,
        bm.PlanStatusResult, bm.PlanSaveArguments, bm.PlanPendingProposal, ("preparation_kind", "base_profile_version", "base_plan_id"),
    ),
    "workout": KindSpec(
        "workout", "workout_", "workouts", "check_workout_save_authorization", "save_workout",
        be.WorkoutAccessDenied, be.WorkoutConfirmationInvalid, be.WorkoutProposalInvalidated,
        be.WorkoutProposalNotFound, be.WorkoutSaveProcessing, be.WorkoutVersionConflict,
        bm.WorkoutStatusResult, bm.WorkoutSaveArguments, bm.WorkoutPendingProposal, ("performed_on", "base_workout_id", "base_workout_version"),
    ),
}


def business_date(created_at_ms: int) -> str:
    return datetime.fromtimestamp(created_at_ms / 1000, _BUSINESS_OFFSET).date().isoformat()


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def entries_by_id(branch: list[SessionMessageEntry]) -> dict[str, SessionMessageEntry]:
    return {e.id: e for e in branch}


def field_errors(error: ValidationError) -> list[bm.BusinessFieldError]:
    return [bm.BusinessFieldError(path="/payload" + "".join(f"/{p}" for p in i.get("loc", ())), message="字段取值不合法。") for i in error.errors()]


def require_role(entries: dict[str, SessionMessageEntry], entry_id: str, role: str, error_type: type[be.BusinessError], missing_message: str, mismatch_message: str) -> None:
    entry = entries.get(entry_id)
    if entry is None:
        raise error_type(missing_message)
    if entry.messages[0].role != role:
        raise error_type(mismatch_message)


def validate_content(model: Any, payload: Any) -> Any:
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        raise be.InvalidBusinessPayload(field_errors(error)) from error


async def require_session(sessions: SessionQueries, session_id: str) -> None:
    try:
        await sessions.get_session(session_id)
    except SessionNotFound as error:
        raise be.ProfileSessionNotFound() from error


async def require_branch(sessions: SessionQueries, session_id: str) -> list[SessionMessageEntry]:
    await require_session(sessions, session_id)
    return await sessions.get_current_branch(session_id)


def saved_result(context: bm.BusinessContext, snapshot: Any, record: Any, access_denied: type[be.BusinessError], proposal_not_found: type[be.BusinessError]) -> Any:
    # 幂等记录在会话及消息删除后仍是已完成保存的归属与固定结果来源。
    owner = snapshot if record is None else record
    if owner is None:
        return None
    if owner.session_id != context.session_id:
        raise access_denied()
    if record is not None:
        return record.result
    if snapshot.status == "saved":
        raise proposal_not_found("已保存快照缺少幂等记录。")
    return None


def require_batch_result(display: SessionMessageEntry, source: SessionMessageEntry, entries: dict[str, SessionMessageEntry], error_type: type[be.BusinessError]) -> None:
    path = list(entries.values())
    order = {entry.id: i for i, entry in enumerate(path)}
    if source.id not in order or display.id not in order or order[source.id] >= order[display.id]:
        raise error_type("来源与展示节点须在当前消息路径中且时序有效。")
    assistant = source.messages[0]
    if not isinstance(assistant, AssistantMessage):
        raise error_type("来源节点不是助手消息。")
    calls = [b for b in assistant.content if isinstance(b, ToolCall)]
    if len({c.id for c in calls}) != len(calls):
        raise error_type("来源批次调用标识重复。")
    results = path[order[source.id] + 1 : order[display.id] + 1]
    if len(results) > len(calls):
        raise error_type("展示节点超出来源工具批次。")
    parent_id = source.id
    for entry, call in zip(results, calls):
        msg = entry.messages[0]
        if entry.parent_id != parent_id or not isinstance(msg, ToolResultMessage) or msg.tool_call_id != call.id or msg.tool_name != call.name:
            raise error_type("展示路径与来源批次调用顺序或结果配对不一致。")
        parent_id = entry.id


async def ensure_confirmation_exclusive(
    repository: BusinessRepository, session_id: str, confirmation_entry_id: str,
    proposal_id: str, error_type: type[be.BusinessError], message: str,
) -> None:
    # 一条确认消息只授权保存一个快照，原绑定保持不变。
    for fn in (
        repository.find_snapshot_by_confirmation, repository.find_save_record_by_confirmation,
        repository.find_workout_snapshot_by_confirmation, repository.find_workout_save_record_by_confirmation,
        repository.find_plan_snapshot_by_confirmation, repository.find_plan_save_record_by_confirmation,
    ):
        located = await fn(session_id, confirmation_entry_id)
        if located is not None and located.proposal_id != proposal_id:
            raise error_type(message)


async def check_explicit_confirmation(
    repository: BusinessRepository, session_id: str, entries: dict[str, SessionMessageEntry],
    arguments: Any, business_kind: str, error_type: type[be.BusinessError],
) -> None:
    entry = entries.get(arguments.confirmation_entry_id)
    if entry is None or entry.confirmation is None:
        raise error_type("请点击待确认内容的确认保存操作。")
    auth, target = entry.confirmation, (business_kind, arguments.proposal_id, arguments.display_entry_id)
    if (auth.business_kind, auth.proposal_id, auth.display_entry_id) != target:
        raise error_type("用户确认操作与保存目标不一致。")
    ops = await repository.list_confirmation_operations_by_entry(session_id, arguments.confirmation_entry_id)
    if not any(op.status == "processing" and (op.business_kind, op.proposal_id, op.display_entry_id) == target for op in ops):
        raise error_type("确认事件已失效，无法授权保存。")


async def save_with_replacement(
    repository: BusinessRepository, replacements: ReplacementCoordinator, context: bm.BusinessContext,
    arguments: Any, signal: Event | None, begin: Callable[..., Awaitable[Any]],
    commit: Callable[..., Awaitable[Any]], reset: Callable[[str, str], Awaitable[None]],
    conflict_type: type[be.BusinessError], *, on_committed: Callable[[Any], Awaitable[None]] | None = None,
) -> Any:
    while True:
        check_cancelled(signal)
        async with repository.transaction():
            started = await begin(context, arguments)
        if isinstance(started, (bm.ProfileSaveResult, bm.WorkoutSaveResult, bm.PlanSaveResult)):
            return started
        snapshot, bound = started
        try:
            async with repository.transaction(lambda: replacements.pending_count(context.session_id) > 0):
                result = await commit(snapshot, bound, context)
                # 确认操作为成功终态时，与业务写入在同一提交事务内落地。
                if on_committed is not None and result is not None and not isinstance(result, be.BusinessError):
                    await on_committed(result)
        except be.CommitVetoed:
            check_cancelled(signal)
            async with repository.transaction():
                await reset(snapshot.proposal_id, "pending")
            await replacements.wait_clear(context.session_id)
            continue
        if isinstance(result, be.BusinessError):
            raise result
        if result is not None:
            return result
        raise conflict_type()


class SnapshotLifecycle:
    def __init__(
        self, kind: str, repository: BusinessRepository, sessions: SessionQueries,
        replacements: ReplacementCoordinator, proposal_of: Callable[[Any], Any],
        tool_name_of: Callable[[Any], str], commit_fn: Callable[[Any, Any, bm.BusinessContext], Awaitable[Any]],
        *, check_request_role: bool = True, require_full_order: bool = False, labeled_roles: bool = False,
        on_conflicted: Callable[[Any], Awaitable[None]] | None = None,
        extra_binding_check: Callable[[bm.BusinessContext, Any], None] | None = None,
    ) -> None:
        self.spec = KIND_SPECS[kind]
        self.repository, self.sessions, self.replacements = repository, sessions, replacements
        self.proposal_of, self.tool_name_of, self.commit_fn = proposal_of, tool_name_of, commit_fn
        self.check_request_role, self.require_full_order, self.labeled_roles = check_request_role, require_full_order, labeled_roles
        self.on_conflicted, self.extra_binding_check = on_conflicted, extra_binding_check

    def _repo(self, attr: str) -> Any:
        return getattr(self.repository, self.spec.repo_name(attr))

    def require_role(self, entries: dict[str, SessionMessageEntry], entry_id: str, role: str, label: str = "") -> None:
        missing = f"{label}不在当前消息路径中。" if self.labeled_roles else "消息节点角色或当前路径不合法。"
        mismatch = f"{label}必须是{role}消息。" if self.labeled_roles else "消息节点角色或当前路径不合法。"
        require_role(entries, entry_id, role, self.spec.confirmation_invalid, missing, mismatch)

    def saved_result(self, context: bm.BusinessContext, snapshot: Any, record: Any) -> Any:
        return saved_result(context, snapshot, record, self.spec.access_denied, self.spec.not_found)

    def require_result(self, display: SessionMessageEntry, snapshot: Any, source: SessionMessageEntry, entries: dict[str, SessionMessageEntry]) -> None:
        err = self.spec.confirmation_invalid
        require_batch_result(display, source, entries, err)
        result = display.messages[0]
        if result.is_error or result.tool_name != self.tool_name_of(snapshot):
            raise err("展示节点不是该准备工具的结果节点。")
        if len(result.content) != 1 or not isinstance(result.content[0], TextContent):
            raise err("展示结果须为完整 JSON text。")
        expected = self.proposal_of(snapshot)
        if type(expected).model_validate(json.loads(result.content[0].text)) != expected:
            raise err("展示内容与快照不一致。")

    async def bind_display_entry(self, proposal_id: str, display_entry_id: str) -> None:
        async with self.repository.transaction():
            snapshot = await self._repo("get_snapshot")(proposal_id)
            if snapshot is None:
                raise self.spec.not_found()
            entries = entries_by_id(await require_branch(self.sessions, snapshot.session_id))
            self.require_role(entries, snapshot.source_entry_id, "assistant", "来源节点")
            display = entries.get(display_entry_id)
            if display is None:
                raise self.spec.confirmation_invalid("展示节点须在当前消息路径中。")
            self.require_result(display, snapshot, entries[snapshot.source_entry_id], entries)
            await self._repo("bind_display")(proposal_id, display_entry_id)

    async def check_binding(self, context: bm.BusinessContext, branch: list[SessionMessageEntry], snapshot: Any, arguments: Any) -> Any:
        err, px = self.spec.confirmation_invalid, ("该" if self.labeled_roles else "")
        if snapshot.display_entry_id != arguments.display_entry_id:
            raise err("展示节点与后端绑定不一致。")
        if snapshot.confirmation_entry_id not in {None, arguments.confirmation_entry_id}:
            raise err(f"{px}快照已绑定其他确认消息。")
        await ensure_confirmation_exclusive(self.repository, context.session_id, arguments.confirmation_entry_id, snapshot.proposal_id, err, f"{px}确认消息已绑定其他快照。")
        entries = entries_by_id(branch)
        self.require_role(entries, snapshot.source_entry_id, "assistant", "来源节点")
        display, confirmation = entries.get(arguments.display_entry_id), entries.get(arguments.confirmation_entry_id)
        if self.check_request_role:
            self.require_role(entries, snapshot.request_entry_id, "user", "请求节点")
            self.require_role(entries, arguments.confirmation_entry_id, "user", "确认节点")
            await check_explicit_confirmation(self.repository, context.session_id, entries, arguments, self.spec.kind, err)
            if display is None:
                raise err("展示节点须在当前消息路径中。")
        else:
            if display is None or confirmation is None:
                raise err("展示及确认节点须在当前消息路径中。")
            if confirmation.messages[0].role != "user":
                raise err("确认节点必须是用户消息。")
            await check_explicit_confirmation(self.repository, context.session_id, entries, arguments, self.spec.kind, err)
        self.require_result(display, snapshot, entries[snapshot.source_entry_id], entries)
        order = {entry.id: i for i, entry in enumerate(branch)}
        ok = (order[snapshot.request_entry_id] < order[snapshot.source_entry_id] < order[display.id] < order[arguments.confirmation_entry_id]) if self.require_full_order else (order[display.id] < order[arguments.confirmation_entry_id])
        if not ok:
            raise err("确认消息必须晚于完整画像展示消息。" if self.labeled_roles else "展示与确认节点时序不合法。")
        if self.extra_binding_check is not None:
            self.extra_binding_check(context, snapshot)
        return snapshot.model_copy(update={"status": "processing", "confirmation_entry_id": arguments.confirmation_entry_id})

    async def _load_or_saved(self, context: bm.BusinessContext, proposal_id: str) -> tuple[Any, Any]:
        snapshot, record = await self._repo("get_snapshot")(proposal_id), await self._repo("get_record")(proposal_id)
        saved = self.saved_result(context, snapshot, record)
        if saved is not None:
            return None, saved
        if snapshot is None:
            raise self.spec.not_found()
        return snapshot, None

    async def check_authorization(self, context: bm.BusinessContext, arguments: Any, *, snapshot_check: Callable[[Any], None] | None = None) -> None:
        async with self.repository.transaction():
            branch = await require_branch(self.sessions, context.session_id)
            snapshot, saved = await self._load_or_saved(context, arguments.proposal_id)
            if saved is not None:
                return
            if snapshot_check is not None:
                snapshot_check(snapshot)
            await self.check_binding(context, branch, snapshot, arguments)

    async def begin_save(self, context: bm.BusinessContext, arguments: Any, *, snapshot_check: Callable[[Any], None] | None = None) -> Any:
        branch = await require_branch(self.sessions, context.session_id)
        snapshot, saved = await self._load_or_saved(context, arguments.proposal_id)
        if saved is not None:
            return saved
        err_map = {"processing": self.spec.processing, "invalidated": self.spec.invalidated}
        if snapshot.status in err_map:
            raise err_map[snapshot.status]()
        if snapshot.status == "conflicted":
            if self.on_conflicted is not None:
                await self.on_conflicted(snapshot)
            raise self.spec.conflict()
        if snapshot_check is not None:
            snapshot_check(snapshot)
        bound = await self.check_binding(context, branch, snapshot, arguments)
        await self._repo("begin_save")(snapshot.proposal_id, arguments.confirmation_entry_id)
        return snapshot, bound

    async def save(
        self, context: bm.BusinessContext, arguments: Any, signal: Event | None = None,
        *, on_committed: Callable[[Any], Awaitable[None]] | None = None, begin_fn: Callable[..., Awaitable[Any]] | None = None,
    ) -> Any:
        return await save_with_replacement(
            self.repository, self.replacements, context, arguments, signal,
            begin_fn or self.begin_save, self.commit_fn, self._repo("set_status"), self.spec.conflict, on_committed=on_committed,
        )

    async def get_status(self, context: bm.BusinessContext, proposal_id: str, signal: Event | None = None) -> Any:
        check_cancelled(signal)
        async with self.repository.transaction():
            await require_session(self.sessions, context.session_id)
            snapshot, saved = await self._load_or_saved(context, proposal_id)
            if saved is not None:
                return self.spec.status_model(proposal_id=proposal_id, status="saved", result=saved)
            return self.spec.status_model(proposal_id=proposal_id, status=snapshot.status, result=None)

    async def list_display_bindings(self, session_id: str) -> dict[str, str]:
        async with self.repository.transaction():
            await require_session(self.sessions, session_id)
            return {i.display_entry_id: i.proposal_id for i in await self._repo("list_snapshots")(session_id) if i.display_entry_id is not None and i.status in _ACTIVE_DISPLAY_STATUSES}

    async def list_confirmation_bindings(self, session_id: str) -> dict[str, str]:
        async with self.repository.transaction():
            await require_session(self.sessions, session_id)
            bindings: dict[str, str] = {}
            for item in [*await self._repo("list_snapshots")(session_id), *await self._repo("list_records")(session_id)]:
                if item.confirmation_entry_id is None:
                    continue
                if item.confirmation_entry_id in bindings and bindings[item.confirmation_entry_id] != item.proposal_id:
                    raise self.spec.confirmation_invalid()
                bindings[item.confirmation_entry_id] = item.proposal_id
            return bindings
