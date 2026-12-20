import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from app.application.session.attachment_files import (
    AttachmentFiles,
    CreatedAttachment,
    PreparedUpload,
)
from app.application.session.credentials import reject_credentials
from app.application.session.operations import same_request
from app.application.session.queries import SessionQueries
from app.domain.session.attachments import (
    PROJECT_ROOT,
    AttachmentError,
    AttachmentInput,
    AttachmentMetadata,
)
from app.domain.session.models import EditCommand, SendCommand, SteeringCommand
from app.domain.session.repository import SessionRepository


class SessionAttachments:
    def __init__(self, repository: SessionRepository, queries: SessionQueries, *, project_root: Path | None = None) -> None:
        self._repository, self._queries, self._project_root = repository, queries, project_root or PROJECT_ROOT

    def files(self, credentials: Sequence[str]) -> AttachmentFiles:
        return AttachmentFiles(self._project_root, check_credentials=partial(reject_credentials, credentials=credentials))

    @asynccontextmanager
    async def attachment_transaction(self, command: SendCommand | EditCommand | SteeringCommand, kind: str, credentials: Sequence[str]) -> AsyncIterator[list[CreatedAttachment]]:
        created: list[CreatedAttachment] = []
        try:
            async with self._repository.transaction():
                yield created
        except BaseException:
            if not created:
                raise
            pending = asyncio.create_task(self._verify_or_cleanup(command, kind, created, credentials))
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    asyncio.current_task().uncancel()
            pending.result()
            raise

    async def _verify_or_cleanup(self, command, kind: str, created: list[CreatedAttachment], credentials: Sequence[str]) -> None:
        async with self._repository.transaction():
            if await self._repository.get_session(command.session_id) is None:
                raise AttachmentError("internal_error", "会话受理事实无法核实")
            op = await self._repository.get_operation(command.operation_id)
            if await self._repository.get_operation_invalidation(command.operation_id) is not None:
                raise AttachmentError("internal_error", "受理事实无法核实")
            committed = await self._repository.get_attachments([i.attachment_id for i in created])
            if op is not None:
                if op.session_id != command.session_id or op.kind != kind or not same_request(kind, op.request, command.request):
                    raise AttachmentError("internal_error", "受理身份无法核实")
                run = await self._queries.require_run(op.session_id, op.run_id)
                if kind == "steering":
                    st = await self._queries.require_steering(op.session_id, op.steering_id)
                    if st.run_id != run.id:
                        raise AttachmentError("internal_error", "受理关联无法核实")
                    actual = st.attachments
                else:
                    await self._queries.require_entry(op.session_id, run.request_entry_id)
                    actual = await self._repository.list_entry_attachments(op.session_id, run.request_entry_id)
                expected = [AttachmentMetadata.model_validate(i) for i in op.request["accepted_attachments"]]
                if actual != expected or any(i.attachment_id not in committed for i in created):
                    raise AttachmentError("internal_error", "受理附件事实无法核实")
                return
            if committed:
                raise AttachmentError("internal_error", "附件提交事实无法核实")
            for item in created:
                self.files(credentials).remove_created(item)

    async def accept_attachments(self, session_id: str, inputs: list[AttachmentInput], created: list[CreatedAttachment], now: int, credentials: Sequence[str]) -> list[AttachmentMetadata]:
        if not inputs:
            return []
        files = self.files(credentials)
        existing = await self._repository.get_attachments([i.attachment_id for i in inputs])
        result: list[AttachmentMetadata] = []
        for item in files.prepare(session_id, [i.model_dump() for i in inputs], existing=existing):
            if isinstance(item, PreparedUpload):
                try:
                    stored = files.write(session_id, item, created_at=now, on_created=created.append)
                except FileExistsError as error:
                    raise AttachmentError("attachment_conflict", "附件 ID 已被占用") from error
                await self._repository.insert_attachment(stored)
                result.append(stored)
            else:
                result.append(item)
        return result

    async def get_attachment_content(self, session_id: str, attachment_id: str, *, credentials: Sequence[str] = ()) -> tuple[AttachmentMetadata, str]:
        async with self._repository.transaction():
            await self._queries.require_session(session_id)
            meta = (await self._repository.get_attachments([attachment_id])).get(attachment_id)
            if meta is None:
                raise AttachmentError("attachment_not_found", "附件不存在")
            return meta, self.files(credentials).read(session_id, meta)
