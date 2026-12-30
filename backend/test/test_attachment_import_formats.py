import base64
import itertools
import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import aiosqlite
import httpx
import pytest
from markdown_it import MarkdownIt
from pydantic import ValidationError

from app.agent.permissions import is_pure_attachment_message
from app.ai.messages import UserMessage
from app.application.session import attachment_files as attachment_files_mod
from app.application.session.attachment_files import AttachmentFiles
from app.application.session.attachment_normalize import (
    MAX_JSON_DEPTH,
    decode_attachment_bytes,
    normalize_attachment,
    normalize_html,
    normalize_json,
    normalize_markdown,
)
from app.application.session.attachments import SessionAttachments
from app.application.session.credentials import (
    reject_credentials,
    reject_request_credentials,
)
from app.application.session.queries import SessionQueries
from app.domain.business.models import (
    PlanImportArguments,
    WorkoutProposalArguments,
)
from app.domain.session.attachments import (
    MAX_ATTACHMENT_BYTES,
    AttachmentError,
    AttachmentMetadata,
    AttachmentUpload,
    attachment_extension,
    attachment_storage_ref,
)
from app.domain.session.errors import CredentialDetected
from app.domain.session.models import SendRequest, Session
from app.infrastructure.persistence.sqlite.database import (
    SCHEMA_VERSION,
    _enable_foreign_keys,
    _migrate,
    _verify_schema,
    open_database,
)
from app.infrastructure.persistence.sqlite.repository import SqliteSessionRepository
from app.interfaces.http import app

SESSION_ID = "00000000-0000-0000-0000-000000000010"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _upload_dict(file_name: str, data: bytes, att_id: str | None = None) -> dict:
    return {
        "kind": "upload",
        "attachment_id": att_id or str(uuid4()),
        "file_name": file_name,
        "data_base64": _b64(data),
    }


def _files(tmp_path: Path, secrets: tuple[str, ...] = ()) -> AttachmentFiles:
    return AttachmentFiles(
        tmp_path,
        check_credentials=lambda value: reject_credentials(value, secrets),
    )


@pytest.mark.parametrize(
    ("file_name", "expected_ext", "expected_storage_suffix"),
    [
        ("plan.md", ".md", ".md"),
        ("PLAN.MD", ".md", ".md"),
        ("notes.txt", ".txt", ".txt"),
        ("NOTES.TXT", ".txt", ".txt"),
        ("plan.html", ".html", ".md"),
        ("PLAN.HTML", ".html", ".md"),
        ("plan.json", ".json", ".md"),
        ("PLAN.JSON", ".json", ".md"),
    ],
)
def test_supported_extensions_and_storage_ref(file_name, expected_ext, expected_storage_suffix):
    att_id = str(uuid4())
    assert attachment_extension(file_name) == expected_ext
    ref = attachment_storage_ref(SESSION_ID, att_id, file_name)
    assert ref == f"tmp/sessions/{SESSION_ID}/attachments/{att_id}{expected_storage_suffix}"


@pytest.mark.parametrize("bad_name", ["plan.pdf", "plan.htm", "plan.csv", ".md", ".txt", ".html", ".json", "a/b.md"])
def test_rejected_extensions_and_names(bad_name):
    with pytest.raises((AttachmentError, ValidationError, ValueError)):
        AttachmentUpload(kind="upload", attachment_id=str(uuid4()), file_name=bad_name, data_base64=_b64(b"ok"))


def test_attachment_upload_validates_base64_nonempty_and_raw_size_but_allows_non_utf8():
    gb_bytes = "周一 卧推 3组10次".encode("gb18030")
    item = AttachmentUpload(
        kind="upload",
        attachment_id=str(uuid4()),
        file_name="plan.txt",
        data_base64=_b64(gb_bytes),
    )
    assert base64.b64decode(item.data_base64) == gb_bytes

    with pytest.raises(ValidationError):
        AttachmentUpload(kind="upload", attachment_id=str(uuid4()), file_name="a.txt", data_base64="")

    with pytest.raises(ValidationError):
        AttachmentUpload(kind="upload", attachment_id=str(uuid4()), file_name="a.txt", data_base64="not-base64!")

    with pytest.raises(ValidationError) as exc_info:
        AttachmentUpload(
            kind="upload",
            attachment_id=str(uuid4()),
            file_name="big.txt",
            data_base64=_b64(b"a" * (MAX_ATTACHMENT_BYTES + 1)),
        )
    assert exc_info.value.errors()[0]["type"] == "attachment_size_exceeded"


def test_decode_utf8_bom_gb18030_html_meta_and_normalization():
    bom_real = "\ufeffcafe\u0301\r\nline2\rline3".encode("utf-8")
    assert decode_attachment_bytes(bom_real, "a.txt") == "caf\u00e9\nline2\nline3"

    gb_text = "推日：杠铃卧推 4组×8次\r\n哑铃飞鸟 3组×12次"
    assert decode_attachment_bytes(gb_text.encode("gb18030"), "plan.txt") == gb_text.replace("\r\n", "\n")

    html_meta = '<html><head><meta charset="gb18030"></head><body><p>深蹲 5组5次</p></body></html>'
    assert "深蹲 5组5次" in decode_attachment_bytes(html_meta.encode("gb18030"), "plan.html")

    html_http_equiv = '<html><head><meta http-equiv="Content-Type" content="text/html; charset=gb18030"></head><body><p>硬拉 3组5次</p></body></html>'
    assert "硬拉 3组5次" in decode_attachment_bytes(html_http_equiv.encode("gb18030"), "plan.html")

    mismatched = '<html><head><meta charset="utf-8"></head><body>深蹲</body></html>'.encode("gb18030")
    with pytest.raises(AttachmentError) as err:
        decode_attachment_bytes(mismatched, "bad.html")
    assert err.value.code == "attachment_format_invalid"


@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"",
        "\ufffd".encode("utf-8"),
        "正常文本\ufffd结尾".encode("utf-8"),
        b"\x80\x81\x82\x83",
        b"\xff\xfe\xfd\xfc",
        b"\xfe\xff\x80\x81\x82\x83",
        b"\xc3\x28",
        b"\x81\x30\x81\x30",
        b"abc\x00def",
        b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n",
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
        b"PK\x03\x04\x14\x00\x00\x00",
    ],
)
def test_decode_rejects_fffd_binary_and_undecodable_bytes(bad_bytes):
    with pytest.raises(AttachmentError) as err:
        decode_attachment_bytes(bad_bytes, "bad.txt")
    assert err.value.code == "attachment_format_invalid"


def test_credentials_handle_gb18030_html_json_and_binary_without_500():
    secret = "sk-test-secret-987654"
    gb_secret = f"计划秘钥：{secret}".encode("gb18030")
    req_gb = SendRequest(
        text="查看",
        attachments=[AttachmentUpload(kind="upload", attachment_id=str(uuid4()), file_name="p.txt", data_base64=_b64(gb_secret))],
    )
    with pytest.raises(CredentialDetected):
        reject_request_credentials(req_gb, (secret,))

    for label, payload in (
        ("script.html", f'<html><body><script>const k="{secret}"</script><p>卧推</p></body></html>'.encode("utf-8")),
        ("attr.html", f'<html><body><img src="x" onerror="fetch(\'{secret}\')"><p>卧推</p></body></html>'.encode("utf-8")),
        ("comment.html", f"<html><body><!-- {secret} --><p>卧推</p></body></html>".encode("utf-8")),
        ("plan.json", json.dumps({"note": secret}).encode("utf-8")),
    ):
        req = SendRequest(
            text="查看",
            attachments=[AttachmentUpload(kind="upload", attachment_id=str(uuid4()), file_name=label, data_base64=_b64(payload))],
        )
        with pytest.raises(CredentialDetected):
            reject_request_credentials(req, (secret,))

    req_bad = SendRequest(
        text="查看",
        attachments=[AttachmentUpload(kind="upload", attachment_id=str(uuid4()), file_name="bad.txt", data_base64=_b64(b"\x80\x81\x82\x83"))],
    )
    with pytest.raises(AttachmentError) as err:
        reject_request_credentials(req_bad, (secret,))
    assert err.value.code == "attachment_format_invalid"


def test_html_strips_active_tags_and_attrs_and_flattens_colspan_rowspan():
    html = """
    <html>
      <head>
        <style>.x { color: red; }</style>
        <script>alert("xss")</script>
      </head>
      <body onclick="evil()">
        <!-- hidden -->
        <h1 class="title">四日分化</h1>
        <iframe src="https://evil.example">frame text</iframe>
        <svg><text>svg text</text></svg>
        <form action="/steal"><input value="pw"><button>submit</button></form>
        <object data="x">obj text</object>
        <embed src="x">
        <noscript>ns text</noscript>
        <p style="font-size:1px">热身 5 分钟</p>
        <table>
          <tr><th rowspan="2">训练日</th><th colspan="2">训练内容</th></tr>
          <tr><th>动作</th><th>组次</th></tr>
          <tr><td rowspan="2">推</td><td>杠铃卧推</td><td>4x8</td></tr>
          <tr><td>上斜哑铃</td><td>3x10</td></tr>
          <tr><td>腿</td><td colspan="2">深蹲 5x5</td></tr>
        </table>
      </body>
    </html>
    """
    out = normalize_html(html)
    for forbidden in ("alert", "xss", "evil", "frame text", "svg text", "submit", "obj text", "ns text", "onclick", "style=", "color: red", "hidden"):
        assert forbidden not in out
    assert "四日分化" in out
    assert "热身 5 分钟" in out
    assert "训练日 | 训练内容 | 训练内容" in out
    assert "训练日 | 动作 | 组次" in out
    assert "推 | 杠铃卧推 | 4x8" in out
    assert "推 | 上斜哑铃 | 3x10" in out
    assert "腿 | 深蹲 5x5 | 深蹲 5x5" in out

    with pytest.raises(AttachmentError) as err:
        normalize_html('<table><tr><td colspan="999999">boom</td></tr></table>')
    assert err.value.code == "attachment_format_invalid"


def test_json_formatting_and_strict_rejections():
    compact = '{"name":"推拉腿","days":[{"title":"推","sets":4}]}'
    formatted = normalize_json(compact)
    assert formatted == json.dumps(json.loads(compact), ensure_ascii=False, indent=2)
    assert "\n" in formatted

    for bad_json in (
        '{"x": NaN}',
        '{"x": Infinity}',
        '{"x": -Infinity}',
        '{"a": 1, "a": 2}',
        '{"nested": {"k": 1, "k": 2}}',
        "{bad json",
    ):
        with pytest.raises(AttachmentError) as err:
            normalize_json(bad_json)
        assert err.value.code == "attachment_format_invalid"

    too_deep = "[" * (MAX_JSON_DEPTH + 1) + "1" + "]" * (MAX_JSON_DEPTH + 1)
    with pytest.raises(AttachmentError) as err:
        normalize_json(too_deep)
    assert err.value.code == "attachment_format_invalid"

    huge_depth = "[" * 2500 + "1" + "]" * 2500
    with pytest.raises(AttachmentError) as err:
        normalize_json(huge_depth)
    assert err.value.code == "attachment_format_invalid"


def test_markdown_html_false_safety_preserves_readable_markdown():
    src = (
        "# 推日计划\n\n"
        "<script>\nalert(1)\n</script>\n\n"
        "<!-- secret -->\n\n"
        "卧推 <img src=x onerror=alert(1)> 4x8，重量 > 60 且 < 100\n\n"
        '参考 <a href="javascript:alert(1)">说明</a>\n\n'
        "保留代码 `` `<script>safe()</script>` `` 和 `<br>`\n\n"
        "| 动作 | 组数 |\n|---|---|\n| 卧推 | 4 |\n"
    )
    out = normalize_markdown(src)
    assert "# 推日计划" in out
    assert "| 动作 | 组数 |" in out
    assert "重量 > 60 且 < 100" in out
    assert "说明" in out
    assert "`` `<script>safe()</script>` ``" in out
    assert "`<br>`" in out
    assert "onerror=" not in out
    assert "javascript:" not in out
    assert "secret" not in out
    assert "<script>\nalert(1)" not in out

    tokens = MarkdownIt("commonmark", {"html": False}).enable("table").parse(out)
    assert not any(t.type in ("html_block", "html_inline") for t in tokens)


@pytest.mark.parametrize(
    "src",
    [
        "<scr<script>ipt>alert(1)</scr</script>ipt>",
        "<<script>script>alert(1)<</script>/script>",
        "<script<script>>alert(1)</script>",
        "<SCR<SCRIPT>IPT>alert(1)</SCR</SCRIPT>IPT>",
    ],
)
def test_normalize_markdown_removes_reassembled_script_tags(src: str):
    out = normalize_markdown(src)
    assert "<script" not in out.lower()
    assert "</script" not in out.lower()
    assert "alert(1)" not in out


def test_normalize_markdown_nested_tag_property_across_fragment_combinations():
    # 组合爆炸属性：任意标签碎片拼接后不得残留 script 起止标签
    fragments = ("<scr", "script>", "<script>", "</script>", "ipt>", "</scr", "<", ">")
    for size in (2, 3):
        for combo in itertools.product(fragments, repeat=size):
            src = "".join(combo)
            out = normalize_markdown(src)
            assert "<script" not in out.lower(), src
            assert "</script" not in out.lower(), src


def test_prepare_decodes_each_upload_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    original_decode = attachment_files_mod.decode_attachment_bytes
    calls: list[str] = []

    def spy_decode(raw: bytes, file_name: str) -> str:
        calls.append(file_name)
        return original_decode(raw, file_name)

    monkeypatch.setattr(attachment_files_mod, "decode_attachment_bytes", spy_decode)
    files = _files(tmp_path)
    files.prepare(
        SESSION_ID,
        [
            _upload_dict("a.html", "<p>卧推</p>".encode("gb18030")),
            _upload_dict("b.md", "# 深蹲\n".encode("utf-8")),
        ],
        existing={},
    )
    assert sorted(calls) == ["a.html", "b.md"]


def test_raw_and_normalized_size_limits_and_metadata_size_bytes(tmp_path: Path):
    # Compact GB18030 Chinese characters (2 bytes raw -> 3 bytes UTF-8): 40k chars = 80k raw, 120k UTF-8.
    gb_expanding = ("中" * 40_000).encode("gb18030")
    assert len(gb_expanding) == 80_000 <= MAX_ATTACHMENT_BYTES
    with pytest.raises(AttachmentError) as err:
        normalize_attachment(gb_expanding, "big.txt")
    assert err.value.code == "attachment_size_exceeded"

    # Compact JSON expanding past 100_000 B after indent=2 formatting.
    compact_json = json.dumps([{"a": 1}] * 10_000, separators=(",", ":")).encode("utf-8")
    assert len(compact_json) <= MAX_ATTACHMENT_BYTES
    assert len(json.dumps(json.loads(compact_json), indent=2).encode("utf-8")) > MAX_ATTACHMENT_BYTES
    with pytest.raises(AttachmentError) as err:
        normalize_attachment(compact_json, "big.json")
    assert err.value.code == "attachment_size_exceeded"

    # Two files within raw cap individually but exceeding combined raw cap.
    files = _files(tmp_path)
    with pytest.raises(AttachmentError) as err:
        files.prepare(
            SESSION_ID,
            [_upload_dict("a.txt", b"a" * 60_000), _upload_dict("b.txt", b"b" * 45_000)],
            existing={},
        )
    assert err.value.code == "attachment_size_exceeded"

    # size_bytes stores normalized UTF-8 byte count and original file_name is preserved.
    html_raw = '<html><head><meta charset="gb18030"></head><body><script>x()</script><p>卧推</p></body></html>'.encode("gb18030")
    att_id = str(uuid4())
    prepared = files.prepare(SESSION_ID, [_upload_dict("plan.html", html_raw, att_id)], existing={})
    meta = files.write(SESSION_ID, prepared[0], created_at=123)
    assert meta.file_name == "plan.html"
    assert meta.storage_ref == f"tmp/sessions/{SESSION_ID}/attachments/{att_id}.md"
    assert meta.size_bytes == len("卧推".encode("utf-8"))
    assert meta.size_bytes != len(html_raw)
    assert files.read(SESSION_ID, meta) == "卧推"

    # Legacy .txt collision check still prevents same attachment_id colliding across .txt and .md/.html/.json.
    collision_id = str(uuid4())
    p_txt = files.prepare(SESSION_ID, [_upload_dict("old.txt", b"legacy", collision_id)], existing={})
    files.write(SESSION_ID, p_txt[0], created_at=1)
    p_html = files.prepare(SESSION_ID, [_upload_dict("new.html", b"<p>new</p>", collision_id)], existing={})
    with pytest.raises(AttachmentError) as err:
        files.write(SESSION_ID, p_html[0], created_at=2)
    assert err.value.code == "attachment_conflict"


async def test_migration_v17_to_v18_preserves_fks_rows_and_enforces_checks(tmp_path: Path):
    db_path = tmp_path / "v17.db"
    raw = await aiosqlite.connect(db_path, isolation_level=None)
    raw.row_factory = sqlite3.Row
    sid = SESSION_ID
    att_md = str(uuid4())
    att_txt = str(uuid4())
    eid = str(uuid4())
    rid = str(uuid4())
    st_id = str(uuid4())
    try:
        await _enable_foreign_keys(raw)
        await _migrate(raw, 1, 17)
        await raw.execute("INSERT INTO sessions (id, title, active_leaf_id, created_at, updated_at) VALUES (?, 's', NULL, 1, 1)", (sid,))
        await raw.execute(
            "INSERT INTO session_entries (session_id, id, parent_id, run_id, type, messages, created_at) VALUES (?, ?, NULL, NULL, 'message', ?, 1)",
            (sid, eid, json.dumps([{"role": "user", "content": "hi", "timestamp": 1}])),
        )
        await raw.execute(
            "INSERT INTO session_runs (session_id, id, request_entry_id, last_entry_id, status, started_at, finished_at, error_code, error_message) VALUES (?, ?, ?, NULL, 'running', 1, NULL, NULL, NULL)",
            (sid, rid, eid),
        )
        await raw.execute(
            "INSERT INTO steering_inputs (session_id, id, run_id, message, status, entry_id, reason, created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', NULL, NULL, 1, 1)",
            (sid, st_id, rid, json.dumps({"role": "user", "content": "s", "timestamp": 1})),
        )
        await raw.execute(
            "INSERT INTO session_attachments (attachment_id, session_id, file_name, size_bytes, storage_ref, created_at) VALUES (?, ?, 'legacy.md', 4, ?, 1)",
            (att_md, sid, f"tmp/sessions/{sid}/attachments/{att_md}.md"),
        )
        await raw.execute(
            "INSERT INTO session_attachments (attachment_id, session_id, file_name, size_bytes, storage_ref, created_at) VALUES (?, ?, 'legacy.txt', 4, ?, 1)",
            (att_txt, sid, f"tmp/sessions/{sid}/attachments/{att_txt}.txt"),
        )
        await raw.execute(
            "INSERT INTO session_entry_attachments (session_id, entry_id, attachment_id, position) VALUES (?, ?, ?, 0)",
            (sid, eid, att_md),
        )
        await raw.execute(
            "INSERT INTO steering_input_attachments (session_id, steering_id, attachment_id, position) VALUES (?, ?, ?, 0)",
            (sid, st_id, att_txt),
        )
    finally:
        await raw.close()

    migrated = await open_database(db_path)
    try:
        conn = migrated.connection
        cur = await conn.execute("PRAGMA user_version")
        assert (await cur.fetchone())[0] == SCHEMA_VERSION == 18
        await _verify_schema(conn)

        cur = await conn.execute("SELECT COUNT(*) FROM session_entry_attachments")
        assert (await cur.fetchone())[0] == 1
        cur = await conn.execute("SELECT COUNT(*) FROM steering_input_attachments")
        assert (await cur.fetchone())[0] == 1

        att_html = str(uuid4())
        att_json = str(uuid4())
        await conn.execute(
            "INSERT INTO session_attachments (attachment_id, session_id, file_name, size_bytes, storage_ref, created_at) VALUES (?, ?, 'plan.html', 10, ?, 2)",
            (att_html, sid, f"tmp/sessions/{sid}/attachments/{att_html}.md"),
        )
        await conn.execute(
            "INSERT INTO session_attachments (attachment_id, session_id, file_name, size_bytes, storage_ref, created_at) VALUES (?, ?, 'plan.json', 10, ?, 2)",
            (att_json, sid, f"tmp/sessions/{sid}/attachments/{att_json}.md"),
        )

        # Immutable trigger preserved
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute("UPDATE session_attachments SET file_name = 'x.md' WHERE attachment_id = ?", (att_html,))

        # Invalid extension / mismatched storage_ref / bare extension rejected
        for fname, suffix in [("bad.pdf", ".md"), ("bad.htm", ".md"), (".html", ".md"), ("ok.html", ".html"), ("ok.json", ".json"), ("ok.md", ".txt")]:
            bad_id = str(uuid4())
            with pytest.raises(sqlite3.IntegrityError):
                await conn.execute(
                    "INSERT INTO session_attachments (attachment_id, session_id, file_name, size_bytes, storage_ref, created_at) VALUES (?, ?, ?, 1, ?, 2)",
                    (bad_id, sid, fname, f"tmp/sessions/{sid}/attachments/{bad_id}{suffix}"),
                )
    finally:
        await migrated.close()


async def test_http_errors_for_size_format_and_credentials_without_500():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000", timeout=30) as c:
        sid = str(uuid4())
        # Raw > 100_000 -> 413 attachment_size_exceeded (not 422)
        big = await c.post(
            "/api/agent/run",
            json={"session_id": sid, "operation_id": str(uuid4()), "request": "", "attachments": [_upload_dict("big.txt", b"a" * (MAX_ATTACHMENT_BYTES + 1))]},
        )
        assert big.status_code == 413
        assert big.json()["detail"]["code"] == "attachment_size_exceeded"

        # Unsupported extension -> 422 attachment_format_invalid
        pdf = await c.post(
            "/api/agent/run",
            json={"session_id": sid, "operation_id": str(uuid4()), "request": "", "attachments": [_upload_dict("plan.pdf", b"%PDF-1.7")]},
        )
        assert pdf.status_code == 422
        assert pdf.json()["detail"]["code"] == "attachment_format_invalid"


async def test_session_attachments_roundtrip_html_and_json_persistence(tmp_path: Path):
    db = await open_database(tmp_path / "att.db")
    try:
        repo = SqliteSessionRepository(db)
        queries = SessionQueries(repo)
        svc = SessionAttachments(repo, queries, project_root=tmp_path)
        await repo.insert_session(Session(id=SESSION_ID, title="t", active_leaf_id=None, created_at=1, updated_at=1))

        html_id = str(uuid4())
        json_id = str(uuid4())
        html_raw = '<html><head><meta charset="gb18030"></head><body><script>bad()</script><table><tr><td colspan="2">卧推</td></tr></table></body></html>'.encode("gb18030")
        json_raw = '{"day":"推","sets":4}'.encode("utf-8")
        inputs = [
            AttachmentUpload(kind="upload", attachment_id=html_id, file_name="plan.html", data_base64=_b64(html_raw)),
            AttachmentUpload(kind="upload", attachment_id=json_id, file_name="plan.json", data_base64=_b64(json_raw)),
        ]
        created: list = []
        async with repo.transaction():
            metas = await svc.accept_attachments(SESSION_ID, inputs, created, 10, ())

        assert [m.file_name for m in metas] == ["plan.html", "plan.json"]
        assert metas[0].storage_ref.endswith(f"{html_id}.md")
        assert metas[1].storage_ref.endswith(f"{json_id}.md")

        m_html, text_html = await svc.get_attachment_content(SESSION_ID, html_id)
        assert m_html.file_name == "plan.html"
        assert text_html == "卧推 | 卧推"
        assert m_html.size_bytes == len(text_html.encode("utf-8"))

        m_json, text_json = await svc.get_attachment_content(SESSION_ID, json_id)
        assert m_json.file_name == "plan.json"
        assert text_json == json.dumps({"day": "推", "sets": 4}, ensure_ascii=False, indent=2)
        assert m_json.size_bytes == len(text_json.encode("utf-8"))

        secret = "sk-html-secret-42"
        leak_id = str(uuid4())
        leak = [AttachmentUpload(kind="upload", attachment_id=leak_id, file_name="leak.html", data_base64=_b64(f'<script>"{secret}"</script><p>ok</p>'.encode("utf-8")))]
        with pytest.raises(CredentialDetected):
            async with repo.transaction():
                await svc.accept_attachments(SESSION_ID, leak, [], 11, (secret,))
        assert not (tmp_path / f"tmp/sessions/{SESSION_ID}/attachments/{leak_id}.md").exists()
    finally:
        await db.close()


def test_pure_attachment_and_unknown_exercise_id_compatibility():
    att_id = str(uuid4())
    meta = AttachmentMetadata(
        attachment_id=att_id,
        session_id=SESSION_ID,
        file_name="plan.html",
        size_bytes=12,
        storage_ref=attachment_storage_ref(SESSION_ID, att_id, "plan.html"),
        created_at=1,
    )
    assert is_pure_attachment_message(UserMessage(role="user", content="", timestamp=1), [meta]) is True

    plan = PlanImportArguments.model_validate({
        "base_profile_version": None,
        "base_plan_id": None,
        "payload": {
            "repeat": True,
            "days": [
                {
                    "kind": "training",
                    "focus": "推日",
                    "exercises": [
                        {
                            "exercise_id": None,
                            "name": "自创卧推",
                            "sets": 3,
                            "reps": 10,
                            "duration_seconds": None,
                            "weight_kg": None,
                            "load_convention": None,
                            "rest_seconds": None,
                        }
                    ],
                    "notes": None,
                }
            ],
            "notes": "导入自 HTML 表格",
            "suggested_fields": [],
        },
    })
    assert plan.payload.days[0].exercises[0].exercise_id is None

    workout = WorkoutProposalArguments.model_validate({
        "performed_on": "2026-12-30",
        "base_workout_id": None,
        "base_workout_version": None,
        "payload": {
            "exercises": [
                {
                    "exercise_id": None,
                    "name": "自创划船",
                    "load_convention": None,
                    "sets": [{"reps": 10, "weight_kg": None, "duration_seconds": None}],
                }
            ],
            "notes": None,
        },
    })
    assert workout.payload.exercises[0].exercise_id is None
