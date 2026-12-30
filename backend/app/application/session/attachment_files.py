import base64
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from app.application.session.attachment_normalize import (
    decode_attachment_bytes,
    normalize_attachment,
)
from app.domain.session.attachments import (
    MAX_ATTACHMENT_BYTES,
    STORAGE_EXTENSIONS,
    AttachmentError,
    AttachmentMetadata,
    AttachmentReference,
    attachment_extension,
    attachment_inputs_adapter,
    attachment_storage_ref,
    validate_uuid,
)


@dataclass(frozen=True)
class PreparedUpload:
    attachment_id: str
    file_name: str
    data: bytes


@dataclass(frozen=True)
class CreatedAttachment:
    project_root: Path
    session_id: str
    attachment_id: str
    file_name: str
    device: int
    inode: int


class AttachmentFiles:
    def __init__(self, project_root: Path, *, check_credentials: Callable[[object], None]) -> None:
        self.project_root = project_root.absolute()
        self.check_credentials = check_credentials
        self._check_path(self.project_root)
        if not self.project_root.is_dir():
            raise AttachmentError("internal_error", "项目根目录不存在")

    def _check_path(self, path: Path) -> None:
        for part in (*reversed(path.parents), path):
            if part.is_symlink():
                raise AttachmentError("internal_error", "附件路径包含链接")
            if part.exists() and getattr(part.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise AttachmentError("internal_error", "附件路径包含 reparse point")

    def _path(self, session_id: str, attachment_id: str, file_name: str) -> Path:
        path = self.project_root / attachment_storage_ref(session_id, attachment_id, file_name)
        self._check_path(path)
        return path

    def read(self, session_id: str, metadata: AttachmentMetadata) -> str:
        sid = validate_uuid(session_id)
        if metadata.session_id != sid:
            raise AttachmentError("attachment_access_denied", "附件不属于当前会话")
        if metadata.storage_ref != attachment_storage_ref(sid, metadata.attachment_id, metadata.file_name):
            raise AttachmentError("internal_error", "附件存储引用损坏")
        path = self._path(sid, metadata.attachment_id, metadata.file_name)
        if not path.is_file():
            raise AttachmentError("internal_error", "附件原文件缺失或损坏")
        data = path.read_bytes()
        if len(data) != metadata.size_bytes:
            raise AttachmentError("internal_error", "附件原文件大小与元数据不一致")
        text = data.decode("utf-8", errors="strict")
        self.check_credentials({"file_name": metadata.file_name, "text": text})
        return text

    def prepare(self, session_id: str, inputs: object, *, existing: Mapping[str, AttachmentMetadata]) -> tuple[PreparedUpload | AttachmentMetadata, ...]:
        sid = validate_uuid(session_id)
        items = attachment_inputs_adapter.validate_python(inputs, strict=True)
        ids = [i.attachment_id for i in items]
        if len(set(ids)) != len(ids):
            raise AttachmentError("invalid_request", "附件 ID 不得重复")
        prepared: list[PreparedUpload | AttachmentMetadata] = []
        raw_total = 0
        normalized_total = 0
        for item in items:
            meta = existing.get(item.attachment_id)
            if isinstance(item, AttachmentReference):
                if meta is None:
                    raise AttachmentError("attachment_not_found", "找不到引用附件")
                if meta.attachment_id != item.attachment_id:
                    raise AttachmentError("internal_error", "引用元数据 ID 不一致")
                self.read(sid, meta)
                raw_total += meta.size_bytes
                normalized_total += meta.size_bytes
                prepared.append(meta)
            else:
                if meta is not None:
                    raise AttachmentError("attachment_conflict", "附件 ID 已被占用")
                attachment_extension(item.file_name)
                raw = base64.b64decode(item.data_base64, validate=True)
                raw_total += len(raw)
                if raw_total > MAX_ATTACHMENT_BYTES:
                    raise AttachmentError("attachment_size_exceeded", "附件原始字节总大小超过 100000")
                decoded = decode_attachment_bytes(raw, item.file_name)
                # Scan decoded content before format stripping so secrets in scripts/attrs are rejected.
                self.check_credentials({"file_name": item.file_name, "text": decoded})
                norm_text, norm_bytes = normalize_attachment(raw, item.file_name, decoded=decoded)
                self.check_credentials({"file_name": item.file_name, "text": norm_text})
                normalized_total += len(norm_bytes)
                prepared.append(PreparedUpload(item.attachment_id, item.file_name, norm_bytes))
            if raw_total > MAX_ATTACHMENT_BYTES:
                raise AttachmentError("attachment_size_exceeded", "附件原始字节总大小超过 100000")
            if normalized_total > MAX_ATTACHMENT_BYTES:
                raise AttachmentError("attachment_size_exceeded", "附件规范化字节总大小超过 100000")
        return tuple(prepared)

    def remove_created(self, created: CreatedAttachment) -> None:
        if created.project_root != self.project_root:
            raise AttachmentError("internal_error", "附件创建根目录无法核实")
        path = self._path(created.session_id, created.attachment_id, created.file_name)
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (created.device, created.inode):
            raise AttachmentError("internal_error", "附件创建身份无法核实")
        path.chmod(stat.S_IWUSR | stat.S_IRUSR)
        path.unlink()

    def write(self, session_id: str, upload: PreparedUpload, *, created_at: int, on_created: Callable[[CreatedAttachment], None] | None = None) -> AttachmentMetadata:
        meta = AttachmentMetadata(attachment_id=upload.attachment_id, session_id=session_id, file_name=upload.file_name, size_bytes=len(upload.data), storage_ref=attachment_storage_ref(session_id, upload.attachment_id, upload.file_name), created_at=created_at)
        self.check_credentials({"file_name": upload.file_name, "text": upload.data.decode("utf-8", errors="strict")})
        path = self._path(meta.session_id, meta.attachment_id, meta.file_name)
        for ext in STORAGE_EXTENSIONS:
            cand = path.with_suffix(ext)
            self._check_path(cand)
            if cand.exists():
                raise AttachmentError("attachment_conflict", "附件 ID 已被占用")
        path.parent.mkdir(parents=True, exist_ok=True)
        self._check_path(path)
        with path.open("xb") as stream:
            st = os.fstat(stream.fileno())
            if on_created is not None:
                on_created(CreatedAttachment(self.project_root, meta.session_id, meta.attachment_id, meta.file_name, st.st_dev, st.st_ino))
            stream.write(upload.data)
            stream.flush()
            os.fsync(stream.fileno())
        path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        return meta
