import asyncio
import re
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from app.ai.messages import Message, SystemMessage, serialize_message
from app.application.session.credentials import CREDENTIAL_SAFE_MESSAGE
from app.application.session.service import SessionService
from app.domain.session.errors import (
    CredentialDetected,
    EntryNotFound,
    InvalidTargetEntry,
    OperationExpired,
    SessionConflict,
    SessionNotFound,
)
from app.domain.session.models import (
    EditCommand,
    EditRequest,
    RegenerateCommand,
    RegenerateRequest,
    SendCommand,
    SendRequest,
    Session,
    SessionMessageEntry,
    SteeringCommand,
    SteeringRequest,
)
from app.infrastructure.persistence.sqlite.database import open_database
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository

_adapter = TypeAdapter(Message)
BACKEND = Path(__file__).resolve().parents[1]
TEMP_ROOT = BACKEND / "temp" / "session-store"

SEND_OP = str(uuid4())
ST2_OP = str(uuid4())
CONC_OP = str(uuid4())
RESTORE_OP = str(uuid4())
BLOCKED_OP = str(uuid4())
REJECTED_OP = str(uuid4())

_UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

SYSTEM_SOURCE = {
    "role": "system",
    "content": [{"type": "text", "text": "instructions", "text_signature": "sig"}],
    "sections": {"active": "指令片段", "removed": None},
    "tools_added": [{
        "name": "lookup", "description": "lookup data",
        "parameters": {"type": "object", "properties": {"query": {"type": "string", "examples": ["a", {"b": 1}]}}, "required": ["query"], "additionalProperties": False, "x-provider": {"nested": [None, True, 2.5]}},
        "constrained_sampling": {"type": "grammar", "variants": {"openai_regex": "[a-z]+"}},
    }],
    "tools_removed": [{"name": "old-tool"}],
    "timestamp": 1.5,
}
USER_SOURCE = {
    "role": "user",
    "content": [{"type": "text", "text": "问题"}, {"type": "image", "data": "base64", "mime_type": "image/png"}],
    "timestamp": 2,
}
ASSISTANT_SOURCE = {
    "role": "assistant",
    "content": [
        {"type": "thinking", "thinking": "plan", "thinking_signature": "enc", "redacted": True},
        {"type": "toolCall", "id": "call-1", "name": "lookup", "arguments": {"query": "a", "nested": {"values": [1, None]}}, "thought_signature": "thought-signature", "namespace": "tools"},
        {"type": "text", "text": "done", "text_signature": '{"v":1,"id":"response-1"}'},
    ],
    "api": "openai-completions", "provider": "example", "model": "model-1",
    "response_model": "actual-model", "response_id": "response-1",
    "usage": {"input": 1, "output": 2, "cache_read": 3, "cache_write": 4, "cache_write_1h": 5, "reasoning": 1, "total_tokens": 10, "cost": {"input": 0.1, "output": 0.2, "cache_read": 0.3, "cache_write": 0.4, "total": 1}},
    "stop_reason": "toolUse",
    "diagnostics": [{"type": "provider", "timestamp": 3, "error": {"name": "Error", "message": "safe", "stack": "redacted-stack", "code": 7.5}, "details": {"response": {"status": 429}}}],
    "deferred": {"provider": "example", "model_id": "model-1", "api": "custom", "id": "task-1", "expires_at": 123.5, "poll_after_ms": 2.5, "data": {"cursor": [1, {"next": None}]}},
    "timestamp": 3,
}
ASSISTANT_FINAL_SOURCE = {
    "role": "assistant",
    "content": [{"type": "text", "text": "done", "text_signature": '{"v":1}'}],
    "api": "openai-completions", "provider": "example", "model": "model-1",
    "usage": {"input": 1, "output": 2, "cache_read": 3, "cache_write": 4, "total_tokens": 10},
    "stop_reason": "stop", "timestamp": 5,
}
TOOL_RESULT_SOURCE = {
    "role": "toolResult", "tool_call_id": "call-1", "tool_name": "lookup",
    "content": [{"type": "text", "text": "result"}, {"type": "image", "data": "base64", "mime_type": "image/jpeg"}],
    "is_error": False, "timestamp": 4, "details": None,
    "nested_calls": {"calls": [{"id": "nested-1", "name": "fetch", "arguments": {"id": 9}, "arguments_bytes": 8.5, "status": "ok", "duration_ms": 2.5, "error": "safe-error"}], "complete": True},
}


def message(source: dict, **overrides: object) -> Message:
    return _adapter.validate_python({**deepcopy(source), **overrides})


def system_message() -> SystemMessage:
    return _adapter.validate_python(deepcopy(SYSTEM_SOURCE))


def entry(session_id: str, entry_id: str, parent_id: str | None, run_id: str | None, payload: Message, created_at: int) -> SessionMessageEntry:
    return SessionMessageEntry(session_id=session_id, id=entry_id, parent_id=parent_id, run_id=run_id, type="message", messages=[payload], created_at=created_at)


async def _expect_error(awaitable, exc_type, note: str) -> None:
    try:
        await awaitable
    except exc_type:
        return
    raise AssertionError(note)


async def _send(service, session_id: str, text: str, op_id: str | None = None, **kwargs):
    return await service.accept_send(SendCommand(operation_id=op_id or str(uuid4()), session_id=session_id, request=SendRequest(text=text)), system_message=kwargs.pop("system_message", system_message()), **kwargs)


async def _steer(service, session_id: str, run_id: str, text: str, op_id: str | None = None, **kwargs):
    return await service.accept_steering(SteeringCommand(operation_id=op_id or str(uuid4()), session_id=session_id, request=SteeringRequest(target_run_id=run_id, text=text)), **kwargs)


async def assert_foreign_keys(database) -> None:
    async def run(connection):
        cursor = await connection.execute("PRAGMA foreign_key_check")
        rows = await cursor.fetchall()
        await cursor.close()
        return rows

    assert await database.read(run) == []


async def open_store(path: Path):
    database = await open_database(path)
    repository = SqliteSessionRepository(database)
    return database, repository, SessionService(repository)


async def scenario_session(service, repository) -> None:
    session = await service.create_session("s-basic", "基础会话")
    assert session.active_leaf_id is None and session.created_at == session.updated_at
    assert (await service.queries.get_session("s-basic")).title == "基础会话"
    assert [item.id for item in await service.queries.list_sessions()] == ["s-basic"]

    repeat = await service.create_session("s-basic", "基础会话")
    assert repeat.model_dump() == session.model_dump() and [item.id for item in await service.queries.list_sessions()] == ["s-basic"]
    await _expect_error(service.create_session("s-basic", "重复"), SessionConflict, "重复会话 ID 未冲突")
    await _expect_error(service.queries.get_session("missing"), SessionNotFound, "未知会话未报错")
    assert await repository.get_session("missing") is None

    await service.create_session("s-basic-2", "第二个会话")
    assert [item.id for item in await service.queries.list_sessions()] == ["s-basic", "s-basic-2"]
    concurrent = await asyncio.gather(service.create_session("s-conc-create", "并发创建"), service.create_session("s-conc-create", "并发创建"))
    assert concurrent[0].model_dump() == concurrent[1].model_dump()
    assert len([item for item in await service.queries.list_sessions() if item.id == "s-conc-create"]) == 1


async def scenario_send(service, repository) -> None:
    await service.create_session("s-send", "发送")
    outcome = await _send(service, "s-send", "你好", SEND_OP)
    assert outcome.created is True and outcome.steering is None
    run = outcome.run
    assert run is not None and run.status == "running" and run.last_entry_id is None

    user = await service.queries.get_entry("s-send", run.request_entry_id)
    assert _UUID_PATTERN.fullmatch(run.id) is not None and _UUID_PATTERN.fullmatch(user.id) is not None
    assert user.messages[0].role == "user" and user.messages[0].content == "你好" and user.parent_id is not None and user.run_id is None
    system_entry = await service.queries.get_entry("s-send", user.parent_id)
    assert system_entry.parent_id is None and serialize_message(system_entry.messages[0]) == serialize_message(system_message())
    assert (await service.queries.get_session("s-send")).active_leaf_id == user.id

    operation = await service.operations.get_operation(SEND_OP)
    assert operation is not None and operation.kind == "send" and operation.run_id == run.id
    assert operation.request == {"text": "你好", "accepted_attachments": []} and operation.session_id == "s-send"

    duplicate = await _send(service, "s-send", "你好", SEND_OP)
    assert duplicate.created is False and duplicate.run.id == run.id
    assert len(await service.queries.list_entries("s-send")) == 2 and len(await service.queries.list_runs("s-send")) == 1

    await _expect_error(_send(service, "s-send", "不同", SEND_OP), SessionConflict, "同键不同请求未冲突")
    assert len(await service.queries.list_entries("s-send")) == 2

    appended = await service.entries.append_entry(entry("s-send", "sd-a1", user.id, run.id, message(ASSISTANT_FINAL_SOURCE), 500))
    assert appended.created is True and appended.entry.id == "sd-a1"
    assert (await service.queries.get_session("s-send")).active_leaf_id == "sd-a1"
    assert (await service.queries.get_run("s-send", run.id)).last_entry_id == "sd-a1"

    repeat = await service.entries.append_entry(entry("s-send", "sd-a1", user.id, run.id, message(ASSISTANT_FINAL_SOURCE), 999))
    assert repeat.created is False and repeat.entry.id == "sd-a1"
    assert (await service.queries.get_session("s-send")).active_leaf_id == "sd-a1"
    assert (await service.queries.get_run("s-send", run.id)).last_entry_id == "sd-a1"

    await _expect_error(service.entries.append_entry(entry("s-send", "sd-a1", user.id, run.id, message(ASSISTANT_FINAL_SOURCE, timestamp=77), 501)), SessionConflict, "节点内容不一致未冲突")
    assert (await service.entries.append_entry(entry("s-send", "sd-a2", "sd-a1", run.id, message(ASSISTANT_FINAL_SOURCE), 502))).created is True

    finished = await service.runs.finish_run("s-send", run.id, "completed")
    assert finished.changed is True and finished.run.status == "completed" and finished.run.finished_at is not None
    assert (await service.runs.finish_run("s-send", run.id, "completed")).changed is False
    await _expect_error(service.runs.finish_run("s-send", run.id, "failed"), SessionConflict, "冲突终态未拒绝")


async def scenario_branching(service) -> None:
    await service.create_session("s-branch", "分支")
    send_op, edit_op = str(uuid4()), str(uuid4())
    run = (await _send(service, "s-branch", "初始", send_op)).run
    user1 = run.request_entry_id
    system_id = (await service.queries.get_entry("s-branch", user1)).parent_id
    await service.entries.append_entry(entry("s-branch", "br-a1", user1, run.id, message(ASSISTANT_FINAL_SOURCE), 600))
    await service.runs.finish_run("s-branch", run.id, "completed")

    edit = await service.accept_edit(EditCommand(operation_id=edit_op, session_id="s-branch", request=EditRequest(target_entry_id=user1, text="修改后")))
    assert edit.created is True
    edited = await service.queries.get_entry("s-branch", edit.run.request_entry_id)
    assert edited.parent_id == system_id and edited.messages[0].content == "修改后"
    for removed in (user1, "br-a1"):
        await _expect_error(service.queries.get_entry("s-branch", removed), EntryNotFound, "编辑未删除被替换内容")
    assert [item.id for item in await service.queries.get_current_branch("s-branch")] == [system_id, edited.id]
    assert [item.id for item in await service.queries.list_runs("s-branch")] == [edit.run.id]
    assert await service.operations.get_operation(send_op) is None and await service.operations.get_operation_invalidation(send_op) == "s-branch"
    await _expect_error(service.operations.resolve_operation(send_op, "s-branch", "send", SendRequest(text="初始")), OperationExpired, "失效编号未拒绝重试")

    await service.entries.append_entry(entry("s-branch", "br-a2", edited.id, edit.run.id, message(ASSISTANT_FINAL_SOURCE, content=[{"type": "text", "text": "修改回答"}]), 601))
    await service.runs.finish_run("s-branch", edit.run.id, "completed")

    regenerate = await service.accept_regenerate(RegenerateCommand(operation_id=str(uuid4()), session_id="s-branch", request=RegenerateRequest(target_entry_id=edited.id)))
    assert regenerate.created is True and (await service.queries.get_session("s-branch")).active_leaf_id == edited.id and regenerate.run.request_entry_id == edited.id
    await _expect_error(service.queries.get_entry("s-branch", "br-a2"), EntryNotFound, "重新生成未删除目标之后的回答")
    assert [item.id for item in await service.queries.list_runs("s-branch")] == [regenerate.run.id]
    assert await service.operations.get_operation(edit_op) is None and await service.operations.get_operation_invalidation(edit_op) == "s-branch"
    await _expect_error(service.queries.get_run("s-branch", edit.run.id), SessionNotFound, "无留存节点的旧运行未清理")
    assert [item.id for item in await service.queries.get_current_branch("s-branch")] == [system_id, edited.id]

    await service.entries.append_entry(entry("s-branch", "br-a3", edited.id, regenerate.run.id, message(ASSISTANT_FINAL_SOURCE, content=[{"type": "text", "text": "重新生成"}]), 602))
    assert [item.id for item in await service.queries.get_current_branch("s-branch")] == [system_id, edited.id, "br-a3"]
    await service.runs.finish_run("s-branch", regenerate.run.id, "completed")

    await _expect_error(service.accept_edit(EditCommand(operation_id=str(uuid4()), session_id="s-branch", request=EditRequest(target_entry_id=system_id, text="非法"))), InvalidTargetEntry, "非用户目标未拒绝")
    await _expect_error(service.accept_regenerate(RegenerateCommand(operation_id=str(uuid4()), session_id="s-branch", request=RegenerateRequest(target_entry_id=str(uuid4())))), EntryNotFound, "缺失目标未报错")
    await scenario_steering_target(service)


async def scenario_steering_target(service) -> None:
    await service.create_session("s-steer-target", "转向目标")
    run = (await _send(service, "s-steer-target", "开始")).run
    await service.entries.append_entry(entry("s-steer-target", "st-a1", run.request_entry_id, run.id, message(ASSISTANT_FINAL_SOURCE), 700))
    steering = await _steer(service, "s-steer-target", run.id, "追加")
    consumed = await service.runs.consume_steering("s-steer-target", run.id, steering.steering.id)
    assert consumed.created is True and consumed.entry is not None
    steering_user = consumed.entry.id
    await service.entries.append_entry(entry("s-steer-target", "st-a2", steering_user, run.id, message(ASSISTANT_FINAL_SOURCE), 701))
    await service.runs.finish_run("s-steer-target", run.id, "completed")

    regenerate = await service.accept_regenerate(RegenerateCommand(operation_id=str(uuid4()), session_id="s-steer-target", request=RegenerateRequest(target_entry_id=steering_user)))
    assert regenerate.created is True and regenerate.run.request_entry_id == steering_user
    assert (await service.queries.get_entry("s-steer-target", steering_user)).messages[0].content == "追加"
    await _expect_error(service.queries.get_entry("s-steer-target", "st-a2"), EntryNotFound, "转向目标之后的回答未删除")
    assert (await service.queries.get_run("s-steer-target", run.id)).last_entry_id == steering_user
    await service.runs.finish_run("s-steer-target", regenerate.run.id, "completed")


async def scenario_unpaired(service, repository) -> None:
    await service.create_session("s-unpaired", "未配对")
    run = (await _send(service, "s-unpaired", "调用工具")).run
    await service.entries.append_entry(entry("s-unpaired", "up-a1", run.request_entry_id, run.id, message(ASSISTANT_SOURCE), 700))
    leaf = (await service.queries.get_session("s-unpaired")).active_leaf_id
    assert len(await service.queries.get_context("s-unpaired", leaf)) == 3
    await service.runs.finish_run("s-unpaired", run.id, "cancelled")

    before = len(await service.queries.list_entries("s-unpaired"))
    await _expect_error(_send(service, "s-unpaired", "继续", BLOCKED_OP), SessionConflict, "未配对分支未拒绝新执行")
    assert len(await service.queries.list_entries("s-unpaired")) == before and await service.operations.get_operation(BLOCKED_OP) is None
    assert len(await service.queries.list_runs("s-unpaired")) == 1 and (await service.queries.get_session("s-unpaired")).active_leaf_id == "up-a1"


async def scenario_steering(service, repository) -> None:
    await service.create_session("s-steer", "转向")
    run = (await _send(service, "s-steer", "开始")).run
    recv1 = await _steer(service, "s-steer", run.id, "补充一", ST2_OP)
    assert recv1.created is True and recv1.steering.status == "pending" and recv1.run is None
    recv2 = await _steer(service, "s-steer", run.id, "补充二")
    duplicate = await _steer(service, "s-steer", run.id, "补充一", ST2_OP)
    assert duplicate.created is False and duplicate.steering.id == recv1.steering.id
    assert len(await service.queries.list_steering("s-steer", run.id)) == 2
    assert (await service.queries.get_session("s-steer")).active_leaf_id == run.request_entry_id
    assert (await service.queries.get_run("s-steer", run.id)).last_entry_id is None

    consumed = await service.runs.consume_steering("s-steer", run.id, recv1.steering.id)
    assert consumed.created is True and consumed.steering.status == "consumed"
    assert consumed.entry.messages[0].content == "补充一" and consumed.entry.messages[0].timestamp == recv1.steering.message.timestamp
    assert (await service.queries.get_session("s-steer")).active_leaf_id == consumed.entry.id
    assert (await service.queries.get_run("s-steer", run.id)).last_entry_id == consumed.entry.id
    again = await service.runs.consume_steering("s-steer", run.id, recv1.steering.id)
    assert again.created is False and again.entry.id == consumed.entry.id

    withdrawn = await service.runs.withdraw_steering("s-steer", run.id, recv2.steering.id)
    assert withdrawn.changed is True and withdrawn.steering.status == "withdrawn"
    assert (await service.runs.withdraw_steering("s-steer", run.id, recv2.steering.id)).changed is False
    assert (await service.runs.consume_steering("s-steer", run.id, recv2.steering.id)).entry is None
    await _expect_error(service.runs.withdraw_steering("s-steer", run.id, recv1.steering.id), SessionConflict, "已消费输入未拒绝撤回")

    steering_nodes = [item for item in await service.queries.list_entries("s-steer") if item.run_id == run.id and item.messages[0].role == "user"]
    assert [item.id for item in steering_nodes] == [consumed.entry.id]

    recv3 = await _steer(service, "s-steer", run.id, "补充三")
    await service.runs.finish_run("s-steer", run.id, "completed")
    discarded = await service.queries.get_steering("s-steer", recv3.steering.id)
    assert discarded.status == "discarded" and discarded.reason == "completed"

    run2 = (await _send(service, "s-steer", "第二轮")).run
    recv4 = await _steer(service, "s-steer", run2.id, "中断前")
    assert [item.id for item in await service.runs.recover_interrupted()] == [run2.id]
    interrupted = await service.queries.get_run("s-steer", run2.id)
    assert interrupted.status == "interrupted" and interrupted.finished_at is None
    dropped = await service.queries.get_steering("s-steer", recv4.steering.id)
    assert dropped.status == "discarded" and dropped.reason == "interrupted" and await service.runs.recover_interrupted() == []


async def scenario_roundtrip(service) -> None:
    await service.create_session("s-rt", "往返")
    run = (await _send(service, "s-rt", "问")).run
    user = await service.queries.get_entry("s-rt", run.request_entry_id)
    system_id = user.parent_id
    await service.entries.append_entry(entry("s-rt", "rt-a1", user.id, run.id, message(ASSISTANT_SOURCE), 800))
    await service.entries.append_entry(entry("s-rt", "rt-t1", "rt-a1", run.id, message(TOOL_RESULT_SOURCE), 801))
    await service.entries.append_entry(entry("s-rt", "rt-a2", "rt-t1", run.id, message(ASSISTANT_FINAL_SOURCE), 802))

    stored = {item.id: item for item in await service.queries.list_entries("s-rt")}
    expected = {
        system_id: system_message(), user.id: message(USER_SOURCE, content="问", timestamp=user.messages[0].timestamp),
        "rt-a1": message(ASSISTANT_SOURCE), "rt-t1": message(TOOL_RESULT_SOURCE), "rt-a2": message(ASSISTANT_FINAL_SOURCE),
    }
    for key, source in expected.items():
        assert serialize_message(stored[key].messages[0]) == serialize_message(source)
        assert stored[key].messages[0].model_dump(exclude_unset=True) == source.model_dump(exclude_unset=True)

    assistant = stored["rt-a1"].messages[0]
    assert assistant.diagnostics[0].error.code == 7.5 and assistant.deferred.data == {"cursor": [1, {"next": None}]}
    dumped = stored["rt-t1"].messages[0].model_dump(exclude_unset=True)
    assert "details" in dumped and dumped["details"] is None and "usage" not in dumped
    system = stored[system_id].messages[0]
    assert system.sections == {"active": "指令片段", "removed": None} and system.tools_removed[0].name == "old-tool"
    await service.runs.finish_run("s-rt", run.id, "completed")


async def scenario_credentials(service, repository) -> None:
    await service.create_session("s-cred", "凭据")
    await _expect_error(_send(service, "s-cred", "secret-key-123", REJECTED_OP, credentials=["secret-key-123"]), CredentialDetected, "用户请求凭据未拒绝")
    assert await service.operations.get_operation(REJECTED_OP) is None and await service.queries.list_entries("s-cred") == []

    run = (await _send(service, "s-cred", "正常")).run
    await _expect_error(_steer(service, "s-cred", run.id, "secret-key-123", credentials=["secret-key-123"]), CredentialDetected, "Steering 凭据未拒绝")
    assert await service.queries.list_steering("s-cred", run.id) == [] and (await service.queries.get_run("s-cred", run.id)).status == "running"

    pending = await _steer(service, "s-cred", run.id, "待消费")
    outcome = await service.entries.append_entry(entry("s-cred", "cr-a1", run.request_entry_id, run.id, message(ASSISTANT_FINAL_SOURCE, content=[{"type": "text", "text": "secret-key-123"}]), 900), credentials=["secret-key-123"])
    assert outcome.credential_detected is True and outcome.entry is None and await repository.get_entry("s-cred", "cr-a1") is None
    failed = await service.queries.get_run("s-cred", run.id)
    assert failed.status == "failed" and failed.error_code == "credential_detected" and failed.error_message == CREDENTIAL_SAFE_MESSAGE
    dropped = await service.queries.get_steering("s-cred", pending.steering.id)
    assert dropped.status == "discarded" and dropped.reason == "failed"


async def scenario_transaction(service, repository, database) -> None:
    async def failing():
        async with repository.transaction():
            await repository.insert_session(Session(id="tx-fail", title="x", active_leaf_id=None, created_at=1, updated_at=1))
            raise RuntimeError("boom")

    await _expect_error(failing(), RuntimeError, "事务内异常未传播")
    assert await repository.get_session("tx-fail") is None

    entered = asyncio.Event()

    async def hanging():
        async with repository.transaction():
            await repository.insert_session(Session(id="tx-cancel", title="x", active_leaf_id=None, created_at=1, updated_at=1))
            entered.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(hanging())
    await entered.wait()
    task.cancel()
    await _expect_error(task, asyncio.CancelledError, "取消未传播")
    assert await repository.get_session("tx-cancel") is None
    await service.create_session("tx-ok", "锁释放")
    assert (await repository.get_session("tx-ok")) is not None

    order: list[tuple[str, int]] = []

    async def worker(index: int) -> None:
        async with repository.transaction():
            order.append(("enter", index))
            await asyncio.sleep(0)
            order.append(("exit", index))

    await asyncio.gather(worker(1), worker(2))
    assert order in ([("enter", 1), ("exit", 1), ("enter", 2), ("exit", 2)], [("enter", 2), ("exit", 2), ("enter", 1), ("exit", 1)]), order

    run = (await _send(service, "tx-ok", "原子")).run
    leaf = (await service.queries.get_session("tx-ok")).active_leaf_id
    payload = entry("tx-ok", "at-a1", run.request_entry_id, run.id, message(ASSISTANT_FINAL_SOURCE), 1000)

    async def failing_append():
        async with repository.transaction():
            await repository.insert_entry(payload)
            await repository.update_run(run.model_copy(update={"last_entry_id": "at-a1"}))
            raise RuntimeError("boom")

    await _expect_error(failing_append(), RuntimeError, "追加失败未传播")
    assert await repository.get_entry("tx-ok", "at-a1") is None
    assert (await service.queries.get_session("tx-ok")).active_leaf_id == leaf and (await service.queries.get_run("tx-ok", run.id)).last_entry_id is None

    assert (await service.entries.append_entry(payload)).created is True
    kept_leaf, kept_run = (await service.queries.get_session("tx-ok")).active_leaf_id, (await service.queries.get_run("tx-ok", run.id)).last_entry_id
    second = await service.entries.append_entry(payload)
    assert second.created is False and second.entry.id == "at-a1"
    assert (await service.queries.get_session("tx-ok")).active_leaf_id == kept_leaf and (await service.queries.get_run("tx-ok", run.id)).last_entry_id == kept_run
    await service.runs.finish_run("tx-ok", run.id, "cancelled")


async def scenario_concurrency(service) -> None:
    await service.create_session("s-conc", "并发")
    command = SendCommand(operation_id=CONC_OP, session_id="s-conc", request=SendRequest(text="并发请求"))
    first, second = await asyncio.gather(service.accept_send(command, system_message=system_message()), service.accept_send(command, system_message=system_message()))
    assert first.run.id == second.run.id and sorted([first.created, second.created]) == [False, True]
    assert len(await service.queries.list_entries("s-conc")) == 2 and len(await service.queries.list_runs("s-conc")) == 1
    await _expect_error(_send(service, "s-conc", "另一个", CONC_OP), SessionConflict, "并发同键不同请求未冲突")
    await service.runs.finish_run("s-conc", first.run.id, "completed")


async def _main_database_file(connection) -> Path:
    cursor = await connection.execute("PRAGMA database_list")
    rows = await cursor.fetchall()
    await cursor.close()
    files = [Path(row[2]).resolve() for row in rows if row[1] == "main"]
    assert len(files) == 1
    return files[0]


async def scenario_lifespan_recovery(root: Path) -> None:
    from app.agent import telemetry as telemetry_module
    from app.infrastructure.persistence.sqlite import database as database_module
    from app.interfaces import http as http_module

    path, trace_path = root / "lifespan.db", root / "lifespan-trace.db"
    database, _, service = await open_store(path)
    await service.create_session("s-life", "生命周期")
    run = (await _send(service, "s-life", "遗留运行")).run
    pending = await _steer(service, "s-life", run.id, "遗留输入")
    await database.close()

    original_database_path, original_trace_path = database_module.default_database_path, telemetry_module.trace_database_path
    database_module.default_database_path = lambda: path
    telemetry_module.trace_database_path = lambda: trace_path
    try:
        async with http_module.lifespan(http_module.app):
            database_file = await _main_database_file(http_module.app.state.database.connection)
            trace_store = http_module.app.state.trace_store
            assert trace_store is not None
            trace_file = await _main_database_file(trace_store._connection)
            assert database_file == path.resolve() and trace_file == trace_path.resolve()
            assert database_file.is_relative_to(root.resolve()) and trace_file.is_relative_to(root.resolve())
    finally:
        database_module.default_database_path = original_database_path
        telemetry_module.trace_database_path = original_trace_path

    assert database_module.default_database_path is original_database_path and telemetry_module.trace_database_path is original_trace_path
    reopened, _, reopened_service = await open_store(path)
    try:
        interrupted = await reopened_service.queries.get_run("s-life", run.id)
        assert interrupted.status == "interrupted" and interrupted.finished_at is None
        dropped = await reopened_service.queries.get_steering("s-life", pending.steering.id)
        assert dropped.status == "discarded" and dropped.reason == "interrupted"
    finally:
        await reopened.close()


async def scenario_restore(path: Path) -> None:
    database, _, service = await open_store(path)
    await service.create_session("s-restore", "恢复")
    run = (await _send(service, "s-restore", "第一问", RESTORE_OP)).run
    user_id = run.request_entry_id
    system_id = (await service.queries.get_entry("s-restore", user_id)).parent_id
    await service.entries.append_entry(entry("s-restore", "rs-a1", user_id, run.id, message(ASSISTANT_FINAL_SOURCE), 1100))
    await service.runs.finish_run("s-restore", run.id, "completed")
    await database.close()

    reopened, _, reopened_service = await open_store(path)
    try:
        assert (await reopened_service.queries.get_session("s-restore")).active_leaf_id == "rs-a1"
        assert [item.id for item in await reopened_service.queries.get_current_branch("s-restore")] == [system_id, user_id, "rs-a1"]
        assert await reopened_service.queries.get_context("s-restore", "rs-a1") is not None
        duplicate = await _send(reopened_service, "s-restore", "第一问", RESTORE_OP)
        assert duplicate.created is False and duplicate.run.id == run.id
        operation = await reopened_service.operations.get_operation(RESTORE_OP)
        assert operation is not None and operation.run_id == run.id and len(await reopened_service.queries.list_entries("s-restore")) == 3
        await assert_foreign_keys(reopened)
    finally:
        await reopened.close()


async def scenario_request_validation(service) -> None:
    await service.create_session("s-valid", "校验")
    rejections = [
        lambda: SendRequest(text=""), lambda: SendRequest(text="\t  \n"), lambda: SendRequest(text="x" * 32001),
        lambda: EditRequest(target_entry_id="e", text="", attachments=[]), lambda: EditRequest(target_entry_id="e", text=" \n ", attachments=[]),
        lambda: RegenerateRequest(), lambda: SteeringRequest(target_run_id="r", text=""), lambda: SteeringRequest(target_run_id="r", text="\t"),
        lambda: SendCommand(operation_id="not-a-uuid", session_id="s-valid", request=SendRequest(text="ok")),
        lambda: EditCommand(operation_id="1234", session_id="s-valid", request=EditRequest(target_entry_id="e", text="ok")),
        lambda: RegenerateCommand(operation_id="zzzz", session_id="s-valid", request=RegenerateRequest(target_entry_id="e")),
        lambda: SteeringCommand(operation_id="", session_id="s-valid", request=SteeringRequest(target_run_id="r", text="ok")),
    ]
    for build in rejections:
        try:
            build()
        except ValidationError:
            continue
        raise AssertionError("非法请求结构未被拒绝")
    SendRequest(text="x" * 32000)
    assert SendRequest(text="  ok  ").text == "  ok  "
    SendCommand(operation_id=str(uuid4()), session_id="s-valid", request=SendRequest(text="ok"))


async def scenario_append_roles(service, repository) -> None:
    await service.create_session("s-roles", "入口限制")
    run = (await _send(service, "s-roles", "开始")).run
    for payload in (
        entry("s-roles", "role-u", run.request_entry_id, run.id, message(USER_SOURCE, content="绕过", timestamp=10), 10),
        entry("s-roles", "role-s", run.request_entry_id, run.id, system_message(), 10),
    ):
        await _expect_error(service.entries.append_entry(payload), SessionConflict, "非助手/工具消息被追加入口接受")
    assert await repository.get_entry("s-roles", "role-u") is None and await repository.get_entry("s-roles", "role-s") is None
    assert (await service.queries.get_run("s-roles", run.id)).last_entry_id is None
    await service.runs.finish_run("s-roles", run.id, "cancelled")


async def scenario_identity_credentials(service, repository) -> None:
    secret = "review-protected-token"
    await _expect_error(service.create_session("session:" + secret, "凭据", credentials=(secret,)), CredentialDetected, "会话身份字段凭据未拒绝")
    assert await repository.get_session("session:" + secret) is None

    await service.create_session("s-ident", "身份")
    run = (await _send(service, "s-ident", "正常")).run
    await _expect_error(_send(service, "s-ident", "安全", system_message=SystemMessage(role="system", content=secret, timestamp=1), credentials=(secret,)), CredentialDetected, "系统消息凭据未拒绝")
    assert (await service.queries.get_run("s-ident", run.id)).status == "running"

    outcome = await service.entries.append_entry(entry("s-ident", "entry-" + secret, run.request_entry_id, run.id, message(ASSISTANT_FINAL_SOURCE), 20), credentials=(secret,))
    assert outcome.credential_detected is True and outcome.entry is None and await repository.get_entry("s-ident", "entry-" + secret) is None
    assert (await service.queries.get_run("s-ident", run.id)).status == "failed"


async def scenario_task_isolation(service, repository) -> None:
    await service.create_session("s-task", "任务归属")
    observed: list[bool] = []
    async with repository.transaction():
        await repository.insert_session(Session(id="task-uncommitted", title="x", active_leaf_id=None, created_at=1, updated_at=1))
        assert await repository.get_session("task-uncommitted") is not None
        child = asyncio.create_task(repository.get_session("task-uncommitted"))
        done, _ = await asyncio.wait({child}, timeout=0.1)
        observed.append(child in done)
    assert observed == [False] and await child is not None


async def scenario_cancel_begin(database) -> None:
    loop, worker_entered, release = asyncio.get_running_loop(), asyncio.Event(), Event()

    def hold_worker() -> int:
        loop.call_soon_threadsafe(worker_entered.set)
        assert release.wait(5)
        return 1

    await database.connection.create_function("review_hold_worker", 0, hold_worker)
    queued = asyncio.create_task(database.connection.execute("SELECT review_hold_worker()"))
    await worker_entered.wait()
    entered_body = False

    async def transaction() -> None:
        nonlocal entered_body
        async with database.transaction_scope():
            entered_body = True

    task = asyncio.create_task(transaction())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()
    release.set()
    results = await asyncio.gather(task, return_exceptions=True)
    cursor = await queued
    await cursor.close()
    assert isinstance(results[0], asyncio.CancelledError) and entered_body is False and not database.connection.in_transaction

    async with database.transaction_scope():
        pass
    assert not database.connection.in_transaction

    async def probe(connection):
        reader = await connection.execute("SELECT 1")
        row = await reader.fetchone()
        await reader.close()
        return row[0]

    assert await database.read(probe) == 1


async def run() -> None:
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=TEMP_ROOT, ignore_cleanup_errors=True) as directory:
        root = Path(directory)
        database, repository, service = await open_store(root / "main.db")
        try:
            await scenario_session(service, repository)
            await scenario_send(service, repository)
            await scenario_branching(service)
            await scenario_unpaired(service, repository)
            await scenario_steering(service, repository)
            await scenario_roundtrip(service)
            await scenario_credentials(service, repository)
            await scenario_transaction(service, repository, database)
            await scenario_concurrency(service)
            await scenario_request_validation(service)
            await scenario_append_roles(service, repository)
            await scenario_identity_credentials(service, repository)
            await scenario_task_isolation(service, repository)
            await scenario_cancel_begin(database)
            await assert_foreign_keys(database)
        finally:
            await database.close()
        await scenario_restore(root / "restore.db")
        await scenario_lifespan_recovery(root)
    print("会话存储与事务用例：创建、读取、关闭重开、分支恢复、四种受理、Steering 状态、重复写入、并发幂等、凭据保护、事务回滚与取消自检通过")


def check() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    check()
