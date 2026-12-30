import codecs
import json
import re
import unicodedata
from html.parser import HTMLParser
from typing import Any

import charset_normalizer
from markdown_it import MarkdownIt

from app.domain.session.attachments import (
    MAX_ATTACHMENT_BYTES,
    AttachmentError,
    attachment_extension,
)

MAX_JSON_DEPTH = 32
_MAX_COLSPAN = 64
_MAX_ROWSPAN = 256
_MAX_TABLE_CELLS = 10_000
_SKIP_TAGS = frozenset({"script", "style", "iframe", "svg", "form", "object", "embed", "noscript"})
_VOID_SKIP_TAGS = frozenset({"embed"})
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "caption", "dd", "details",
    "dialog", "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "li", "main",
    "nav", "ol", "p", "pre", "section", "summary", "ul",
})
_BINARY_SIGNATURES = (
    b"%PDF-",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"PK\x03\x04",
    b"Rar!\x1a\x07",
    b"\x1f\x8b",
    b"RIFF",
)
_DISALLOWED_CODECS = frozenset({
    "utf_16", "utf_16_be", "utf_16_le",
    "utf_32", "utf_32_be", "utf_32_le",
    "utf_7", "cesu_8",
})
_UNRELIABLE_DETECTED_CODECS = _DISALLOWED_CODECS | frozenset({
    "latin_1", "iso8859_1", "cp1252", "ascii",
})
_META_CHARSET_RE = re.compile(
    r"""<meta\b[^>]{0,512}?\bcharset\s*=\s*["']?([A-Za-z0-9._-]+)["']?""",
    re.IGNORECASE,
)
_META_CONTENT_CHARSET_RE = re.compile(
    r"""<meta\b[^>]{0,512}?\bcontent\s*=\s*["'][^"']{0,256}?charset\s*=\s*([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)
_INLINE_TAG_NAME_RE = re.compile(r"""^<\s*(/?)\s*([A-Za-z][A-Za-z0-9:-]*)\b[^>]*?(/?)\s*>$""", re.DOTALL)
_RESIDUAL_TAG_LT_RE = re.compile(r"<(?=/?(?:[A-Za-z]|\Z))")
_MD_HTML_ON = MarkdownIt("commonmark", {"html": True}).enable("table")
_MD_HTML_OFF = MarkdownIt("commonmark", {"html": False}).enable("table")


def _normalize_text(text: str) -> str:
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


def _validate_decoded_text(text: str) -> str:
    if "\ufffd" in text:
        raise AttachmentError("attachment_format_invalid", "附件包含非法替代字符 U+FFFD")
    if "\x00" in text:
        raise AttachmentError("attachment_format_invalid", "附件包含空字符")
    for ch in text:
        code = ord(ch)
        if (code < 32 and ch not in ("\t", "\n", "\r")) or (0x80 <= code <= 0x9F):
            raise AttachmentError("attachment_format_invalid", "附件包含不支持的控制字符")
    return _normalize_text(text)


def _lookup_text_codec(name: str) -> str | None:
    try:
        info = codecs.lookup(name)
    except LookupError:
        return None
    canonical = info.name.replace("-", "_").lower()
    if canonical in _DISALLOWED_CODECS or not getattr(info, "_is_text_encoding", True):
        return None
    return canonical


def _extract_html_meta_charset(raw: bytes) -> str | None:
    head = raw[:4096].decode("ascii", errors="ignore")
    for pattern in (_META_CHARSET_RE, _META_CONTENT_CHARSET_RE):
        match = pattern.search(head)
        if match:
            return match.group(1).strip()
    return None


def decode_attachment_bytes(raw: bytes, file_name: str) -> str:
    ext = attachment_extension(file_name)
    if not raw:
        raise AttachmentError("attachment_format_invalid", "附件内容不得为空")
    if b"\x00" in raw or any(raw.startswith(sig) for sig in _BINARY_SIGNATURES):
        raise AttachmentError("attachment_format_invalid", "附件不是受支持的文本文件")

    # Reject literal U+FFFD in valid UTF-8 immediately instead of falling through to legacy codecs.
    try:
        utf8_text = raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        utf8_text = None
    if utf8_text is not None:
        return _validate_decoded_text(utf8_text)

    if ext == ".html":
        declared = _extract_html_meta_charset(raw)
        if declared is not None:
            codec = _lookup_text_codec(declared)
            if codec is None:
                raise AttachmentError("attachment_format_invalid", "HTML 声明了不支持的字符编码")
            try:
                return _validate_decoded_text(raw.decode(codec, errors="strict"))
            except UnicodeDecodeError as error:
                raise AttachmentError("attachment_format_invalid", "HTML 内容与声明的字符编码不匹配") from error

    best = charset_normalizer.from_bytes(raw).best()
    if best is not None and best.encoding:
        codec = _lookup_text_codec(best.encoding)
        if codec is not None and codec not in _UNRELIABLE_DETECTED_CODECS:
            try:
                return _validate_decoded_text(raw.decode(codec, errors="strict"))
            except (UnicodeDecodeError, AttachmentError):
                pass

    try:
        return _validate_decoded_text(raw.decode("gb18030", errors="strict"))
    except UnicodeDecodeError as error:
        raise AttachmentError("attachment_format_invalid", "无法识别或解码附件字符编码") from error


def _parse_span(value: str | None, limit: int) -> int:
    if value is None:
        return 1
    try:
        span = int(value.strip())
    except ValueError:
        return 1
    if span <= 0:
        return 1
    if span > limit:
        raise AttachmentError("attachment_format_invalid", "HTML 表格合并跨度超过限制")
    return span


class _TableGrid:
    def __init__(self) -> None:
        self.rows: list[list[str]] = []
        self._pending: dict[tuple[int, int], str] = {}
        self._current_row: dict[int, str] | None = None
        self._current_col: int = 0
        self._cell_parts: list[str] | None = None
        self._cell_colspan: int = 1
        self._cell_rowspan: int = 1
        self._total_cells: int = 0

    def start_row(self) -> None:
        if self._current_row is not None:
            self.end_row()
        row_idx = len(self.rows)
        filled: dict[int, str] = {}
        for (r, c), text in list(self._pending.items()):
            if r == row_idx:
                filled[c] = text
                del self._pending[(r, c)]
        self._current_row = filled
        self._current_col = 0

    def start_cell(self, attrs: dict[str, str | None]) -> None:
        if self._current_row is None:
            self.start_row()
        if self._cell_parts is not None:
            self.end_cell()
        self._cell_colspan = _parse_span(attrs.get("colspan"), _MAX_COLSPAN)
        self._cell_rowspan = _parse_span(attrs.get("rowspan"), _MAX_ROWSPAN)
        if self._cell_colspan * self._cell_rowspan > _MAX_TABLE_CELLS:
            raise AttachmentError("attachment_format_invalid", "HTML 表格合并单元格超过限制")
        self._cell_parts = []

    def add_text(self, text: str) -> None:
        if self._cell_parts is not None:
            self._cell_parts.append(text)

    def end_cell(self) -> None:
        if self._cell_parts is None or self._current_row is None:
            return
        text = " ".join("".join(self._cell_parts).replace("\xa0", " ").split())
        row_idx = len(self.rows)
        col = self._current_col
        while col in self._current_row:
            col += 1
        self._total_cells += self._cell_colspan * self._cell_rowspan
        if self._total_cells > _MAX_TABLE_CELLS:
            raise AttachmentError("attachment_format_invalid", "HTML 表格展开单元格超过限制")
        for dc in range(self._cell_colspan):
            self._current_row[col + dc] = text
            for dr in range(1, self._cell_rowspan):
                self._pending[(row_idx + dr, col + dc)] = text
        self._current_col = col + self._cell_colspan
        self._cell_parts = None

    def end_row(self) -> None:
        if self._cell_parts is not None:
            self.end_cell()
        if self._current_row is None:
            return
        if self._current_row:
            max_col = max(self._current_row)
            row = [self._current_row.get(i, "") for i in range(max_col + 1)]
            if any(row):
                self.rows.append(row)
            else:
                self.rows.append([])
        else:
            self.rows.append([])
        self._current_row = None

    def to_lines(self) -> list[str]:
        if self._current_row is not None:
            self.end_row()
        return [" | ".join(row) for row in self.rows if any(row)]


class _SafeHTMLTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_stack: list[str] = []
        self._tables: list[_TableGrid] = []

    def _emit(self, text: str) -> None:
        if self._tables:
            self._tables[-1].add_text(text)
        else:
            self._parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self._skip_stack:
            if t in _SKIP_TAGS and t not in _VOID_SKIP_TAGS:
                self._skip_stack.append(t)
            return
        if t in _SKIP_TAGS:
            if t not in _VOID_SKIP_TAGS:
                self._skip_stack.append(t)
            return
        if t == "table":
            self._tables.append(_TableGrid())
            return
        if self._tables:
            if t == "tr":
                self._tables[-1].start_row()
                return
            if t in ("td", "th"):
                attr_map = {k.lower(): v for k, v in attrs if k}
                self._tables[-1].start_cell(attr_map)
                return
        if t == "br":
            self._emit("\n" if not self._tables else " ")
        elif t == "hr":
            self._emit("\n---\n")
        elif t == "li":
            self._emit("\n- ")
        elif t in _BLOCK_TAGS:
            self._emit("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self._skip_stack or t in _SKIP_TAGS:
            return
        if t == "br":
            self._emit("\n" if not self._tables else " ")
        elif t == "hr":
            self._emit("\n---\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_stack:
            if t == self._skip_stack[-1]:
                self._skip_stack.pop()
            return
        if t == "table" and self._tables:
            grid = self._tables.pop()
            rendered = "\n".join(grid.to_lines())
            if rendered:
                self._emit(f"\n{rendered}\n")
            return
        if self._tables:
            if t in ("td", "th"):
                self._tables[-1].end_cell()
                return
            if t == "tr":
                self._tables[-1].end_row()
                return
        if t in _BLOCK_TAGS:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_stack:
            self._emit(data)

    def handle_comment(self, data: str) -> None:
        return

    def get_text(self) -> str:
        while self._tables:
            grid = self._tables.pop()
            rendered = "\n".join(grid.to_lines())
            if rendered:
                self._parts.append(f"\n{rendered}\n")
        raw = "".join(self._parts).replace("\xa0", " ")
        lines = [line.rstrip() for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
        cleaned: list[str] = []
        blank_run = 0
        for line in lines:
            if line.strip():
                blank_run = 0
                cleaned.append(line.strip())
            else:
                blank_run += 1
                if blank_run == 1 and cleaned:
                    cleaned.append("")
        return "\n".join(cleaned).strip()


def normalize_html(text: str) -> str:
    parser = _SafeHTMLTextParser()
    parser.feed(text)
    parser.close()
    return parser.get_text()


def _parse_json_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise AttachmentError("attachment_format_invalid", "JSON 包含重复键")
        obj[key] = value
    return obj


def _reject_json_constant(value: str) -> Any:
    raise AttachmentError("attachment_format_invalid", f"JSON 包含非法常量 {value}")


def _check_json_depth(data: Any, max_depth: int = MAX_JSON_DEPTH) -> None:
    stack: list[tuple[Any, int]] = [(data, 1 if isinstance(data, (dict, list)) else 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise AttachmentError("attachment_format_invalid", "JSON 嵌套层级超过限制")
        if isinstance(node, dict):
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))


def normalize_json(text: str) -> str:
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_parse_json_no_duplicates,
        )
    except AttachmentError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as error:
        raise AttachmentError("attachment_format_invalid", "JSON 解析失败或格式不合法") from error
    _check_json_depth(parsed)
    return json.dumps(parsed, ensure_ascii=False, indent=2, allow_nan=False)


def _escape_residual_tag_lt(text: str) -> str:
    # 防止剥离标签后拼接出 <script> 之类的残余标签
    return _RESIDUAL_TAG_LT_RE.sub("&lt;", text)


def _strip_inline_html(segment: str, children: list[Any]) -> str:
    if not any(c.type == "html_inline" for c in children):
        return segment
    out: list[str] = []
    cursor = 0
    skip_stack: list[str] = []
    for child in children:
        if child.type == "code_inline":
            idx = segment.find(child.content, cursor)
            if idx != -1:
                end = idx + len(child.content)
                while end < len(segment) and segment[end] == "`":
                    end += 1
                if not skip_stack:
                    out.append(segment[cursor:end])
                cursor = end
            continue
        if child.type != "html_inline":
            continue
        raw_tag = child.content
        idx = segment.find(raw_tag, cursor)
        if idx == -1:
            continue
        if not skip_stack:
            out.append(_escape_residual_tag_lt(segment[cursor:idx]))
        cursor = idx + len(raw_tag)
        match = _INLINE_TAG_NAME_RE.match(raw_tag)
        if match:
            is_close, name, is_self = match.group(1) == "/", match.group(2).lower(), match.group(3) == "/"
            if name in _SKIP_TAGS and name not in _VOID_SKIP_TAGS and not is_self:
                if is_close:
                    if skip_stack and skip_stack[-1] == name:
                        skip_stack.pop()
                else:
                    skip_stack.append(name)
    if not skip_stack:
        out.append(_escape_residual_tag_lt(segment[cursor:]))
    return "".join(out)


def normalize_markdown(text: str) -> str:
    tokens = _MD_HTML_ON.parse(text)
    has_html = any(
        t.type == "html_block" or any(c.type == "html_inline" for c in (t.children or ()))
        for t in tokens
    )
    if has_html:
        lines = text.splitlines(keepends=True)
        for token in reversed(tokens):
            if token.map is None:
                continue
            start, end = token.map
            if token.type == "html_block":
                cleaned = _escape_residual_tag_lt(normalize_html("".join(lines[start:end])))
                replacement = f"{cleaned}\n" if cleaned else ""
                lines[start:end] = [replacement] if replacement else []
            elif token.type == "inline" and token.children and any(c.type == "html_inline" for c in token.children):
                segment = "".join(lines[start:end])
                lines[start:end] = [_strip_inline_html(segment, token.children)]
        text = "".join(lines)
    # Verify markdown-it-py with html=False produces no raw HTML tokens.
    safe_tokens = _MD_HTML_OFF.parse(text)
    if any(
        t.type in ("html_block", "html_inline")
        or any(c.type in ("html_block", "html_inline") for c in (t.children or ()))
        for t in safe_tokens
    ):
        raise AttachmentError("attachment_format_invalid", "Markdown 包含不安全的原始 HTML")
    return _normalize_text(text)


def normalize_attachment(raw: bytes, file_name: str, *, decoded: str | None = None) -> tuple[str, bytes]:
    ext = attachment_extension(file_name)
    if not raw:
        raise AttachmentError("attachment_format_invalid", "附件内容不得为空")
    if len(raw) > MAX_ATTACHMENT_BYTES:
        raise AttachmentError("attachment_size_exceeded", "附件原始字节超过 100000")
    if decoded is None:
        decoded = decode_attachment_bytes(raw, file_name)
    if ext == ".html":
        normalized = normalize_html(decoded)
    elif ext == ".json":
        normalized = normalize_json(decoded)
    elif ext == ".md":
        normalized = normalize_markdown(decoded)
    else:
        normalized = decoded
    normalized = _normalize_text(normalized)
    normalized_bytes = normalized.encode("utf-8", errors="strict")
    if len(normalized_bytes) > MAX_ATTACHMENT_BYTES:
        raise AttachmentError("attachment_size_exceeded", "附件规范化后字节超过 100000")
    return normalized, normalized_bytes
