import base64
from collections.abc import Sequence

from app.application.session.attachment_normalize import decode_attachment_bytes
from app.domain.session.attachments import AttachmentUpload
from app.domain.session.errors import CredentialDetected

CREDENTIAL_ERROR_CODE = "credential_detected"
CREDENTIAL_SAFE_MESSAGE = "检测到受保护凭据，操作已拒绝"


class CredentialFilter:
    def __init__(self, secrets):
        self._secrets = tuple(s for s in secrets if s)
        self._hold = max((len(s) for s in self._secrets), default=0) - 1

    def contains(self, value) -> bool:
        return contains_credential(value, self._secrets)

    def tail_safe(self, text: str) -> str:
        return text if self._hold <= 0 else text[: max(0, len(text) - self._hold)]


def _iter_strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _iter_strings(k)
            yield from _iter_strings(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)


def contains_credential(value: object, credentials: Sequence[str]) -> bool:
    secrets = tuple(s for s in credentials if s)
    return bool(secrets) and any(s in t for t in _iter_strings(value) for s in secrets)


def reject_credentials(value: object, credentials: Sequence[str]) -> None:
    if contains_credential(value, credentials):
        raise CredentialDetected("请求命中受保护凭据")


def reject_request_credentials(request: object, credentials: Sequence[str]) -> None:
    reject_credentials(request.model_dump(exclude_unset=True), credentials)
    for item in getattr(request, "attachments", []):
        if isinstance(item, AttachmentUpload):
            raw = base64.b64decode(item.data_base64, validate=True)
            decoded = decode_attachment_bytes(raw, item.file_name)
            reject_credentials({"file_name": item.file_name, "text": decoded}, credentials)
