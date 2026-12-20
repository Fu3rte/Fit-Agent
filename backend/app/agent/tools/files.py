import os
import re
import stat
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.agent.skills import SKILLS_ROOT, is_skill_path, resolve_skill_path
from app.agent.tool import (
    AgentTool,
    AgentToolResult,
    BeforeToolCallContext,
    BeforeToolCallResult,
)
from app.ai.messages import TextContent
from app.domain.session.attachments import TMP_ROOT, validate_uuid

SESSION_DIRECTORY, WORKSPACE_DIRECTORY = "sessions", "workspace"
EXCLUDED = {".git", ".venv", "node_modules", "__pycache__"}
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

class PathArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = "."
class ReadArguments(PathArguments):
    offset: int = Field(default=1, ge=1)
    limit: int = Field(default=200, ge=1, le=2000)
class WriteArguments(PathArguments):
    content: str
class EditArguments(PathArguments):
    old_text: str = Field(min_length=1)
    new_text: str
class FindArguments(PathArguments):
    pattern: str
    limit: int = Field(default=100, ge=1, le=1000)
class GrepArguments(FindArguments):
    glob: str = "**/*"
class LsArguments(PathArguments):
    limit: int = Field(default=100, ge=1, le=1000)
class WorkspaceAccessDenied(PermissionError):
    pass

def _text_result(text: str) -> AgentToolResult:
    return AgentToolResult([TextContent(type="text", text=text)])

def is_linked(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & _REPARSE_POINT)
    except FileNotFoundError:
        return False

def reject_links(root: Path, relative: Path) -> None:
    current = root
    for part in (None, *relative.parts):
        current = current if part is None else current / part
        if is_linked(current):
            raise WorkspaceAccessDenied("路径不得包含链接或 reparse point")

class Workspace:
    def __init__(self, session_id: str, tmp_root: Path = TMP_ROOT) -> None:
        self._session_id = validate_uuid(session_id)
        root = Path(tmp_root)
        if root.is_symlink() or root.is_junction():
            raise PermissionError("tmp 根目录不得为链接")
        root.mkdir(parents=True, exist_ok=True)
        self._root = root.resolve(strict=True)
        reject_links(self._root, Path())
        self.session_root = self._root / SESSION_DIRECTORY / self._session_id
        self.workspace_root = self.session_root / WORKSPACE_DIRECTORY
    @property
    def root(self) -> Path:
        return self._root
    def relative(self, path: str) -> Path:
        rel = Path(path)
        if rel.anchor or ".." in rel.parts:
            raise WorkspaceAccessDenied("只允许 tmp 根目录内的相对路径")
        return rel
    def _within(self, relative: Path, allowed: Path, message: str) -> Path:
        reject_links(self._root, relative)
        resolved = (self._root / relative).resolve()
        if not resolved.is_relative_to(allowed):
            raise WorkspaceAccessDenied(message)
        return resolved
    def read_path(self, path: str) -> Path:
        return self._within(self.relative(path), self.session_root, "只允许访问当前会话的附件与工作文件")
    def write_path(self, path: str) -> Path:
        return self._within(self.relative(path), self.workspace_root, "write 和 edit 只允许操作当前会话 workspace")
    def relative_to_root(self, target: Path) -> str:
        return target.relative_to(self._root).as_posix()

class FilePermissionContext(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)
    workspace: Workspace

def check_file_permission(context: BeforeToolCallContext) -> BeforeToolCallResult | None:
    if not isinstance(context.trusted_context, FilePermissionContext):
        raise TypeError("文件工具缺少可信 Workspace 绑定")
    if not isinstance(context.arguments, (WriteArguments, EditArguments)):
        raise TypeError("文件写入参数类型不一致")
    try:
        context.trusted_context.workspace.write_path(context.arguments.path)
    except WorkspaceAccessDenied as error:
        return BeforeToolCallResult(block=True, reason=str(error))
    return None

def check_tool_signal(signal) -> None:
    if signal is not None and signal.is_set():
        raise InterruptedError("工具执行已取消")

def raise_walk_error(error: OSError) -> None:
    raise error

def iter_files(workspace: Workspace, path: str, signal=None):
    check_tool_signal(signal)
    target = workspace.read_path(path)
    if target.is_file():
        yield target
        return
    if not target.is_dir():
        raise NotADirectoryError(target)
    for directory, dirs, names in os.walk(target, onerror=raise_walk_error):
        check_tool_signal(signal)
        dirs[:] = sorted(n for n in dirs if n not in EXCLUDED and not is_linked(Path(directory) / n))
        for name in sorted(names):
            check_tool_signal(signal)
            candidate = Path(directory) / name
            if is_linked(candidate):
                continue
            resolved = candidate.resolve()
            if not resolved.is_relative_to(workspace.session_root):
                raise PermissionError("搜索结果超出当前会话")
            yield resolved

def create_file_tools(session_id: str, *, tmp_root: Path = TMP_ROOT, skills_root: Path = SKILLS_ROOT, allow_skills: bool = True) -> dict[str, AgentTool]:
    workspace, write_ctx = Workspace(session_id, tmp_root), None
    write_ctx = FilePermissionContext(workspace=workspace)
    def read(_id, params: ReadArguments, signal, _u) -> AgentToolResult:
        if is_skill_path(params.path):
            if not allow_skills:
                raise WorkspaceAccessDenied("当前运行未开放知识库读取")
            target = resolve_skill_path(params.path, skills_root)
        else:
            target = workspace.read_path(params.path)
        collected, following = [], False
        with target.open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                if number % 256 == 1:
                    check_tool_signal(signal)
                if number < params.offset:
                    continue
                if len(collected) == params.limit:
                    following = True
                    break
                collected.append((number, line))
        if not collected:
            return _text_result(f"[无内容：offset {params.offset} 位于文件末尾之后]")
        text = "".join(f"{n}: {line.rstrip()}\n" for n, line in collected)
        return _text_result(text + (f"\n[仅显示到第 {collected[-1][0]} 行，文件仍有后续内容；继续读取请使用 offset={collected[-1][0] + 1}]" if following else ""))
    def write(_id, params: WriteArguments, signal, _u) -> AgentToolResult:
        check_tool_signal(signal)
        target = workspace.write_path(params.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Re-check after mkdir in case a link was swapped in.
        target = workspace.write_path(params.path)
        target.write_text(params.content, encoding="utf-8")
        return _text_result(f"已写入 {workspace.relative_to_root(target)}")
    def edit(_id, params: EditArguments, signal, _u) -> AgentToolResult:
        check_tool_signal(signal)
        target = workspace.write_path(params.path)
        content = target.read_text(encoding="utf-8")
        if content.count(params.old_text) != 1:
            raise ValueError("old_text 必须在文件中精确匹配一次")
        target.write_text(content.replace(params.old_text, params.new_text, 1), encoding="utf-8")
        return _text_result(f"已编辑 {workspace.relative_to_root(target)}")
    def find(_id, params: FindArguments, signal, _u) -> AgentToolResult:
        matches: list[str] = []
        for c in iter_files(workspace, params.path, signal):
            if (rel := c.relative_to(workspace.root)).full_match(params.pattern):
                matches.append(rel.as_posix())
                if len(matches) == params.limit:
                    return _text_result("\n".join(matches) + "\n[已达到 limit]")
        return _text_result("\n".join(matches))
    def grep(_id, params: GrepArguments, signal, _u) -> AgentToolResult:
        expr, matches = re.compile(params.pattern), []
        for c in iter_files(workspace, params.path, signal):
            if not (rel := c.relative_to(workspace.root)).full_match(params.glob):
                continue
            with c.open(encoding="utf-8") as stream:
                for n, line in enumerate(stream, 1):
                    if n % 256 == 1:
                        check_tool_signal(signal)
                    if expr.search(line):
                        matches.append(f"{rel.as_posix()}:{n}: {line.rstrip()}")
                        if len(matches) == params.limit:
                            return _text_result("\n".join(matches) + "\n[已达到 limit]")
        return _text_result("\n".join(matches))
    def ls(_id, params: LsArguments, signal, _u) -> AgentToolResult:
        check_tool_signal(signal)
        entries = sorted(workspace.read_path(params.path).iterdir(), key=lambda i: i.name)
        text = "\n".join(i.name + ("/" if i.is_dir() else "") for i in entries[: params.limit])
        return _text_result(text + ("\n[输出截断：已达到 limit]" if len(entries) > params.limit else ""))
    read_desc = "读取 UTF-8 文本；offset 从 1 开始，输出带行号并提示是否仍有后续内容。相对路径以项目根目录 tmp 为根，只允许读取当前会话的附件与工作文件" + ("；固定只读命名空间 skills/ 可读取 Skill 入口与其 Markdown 引用文件。" if allow_skills else "。")
    specs = (
        ("read", read_desc, ReadArguments, read, "parallel", None, None),
        ("edit", "精确替换唯一一处 old_text；直接写入文件。相对路径以项目根目录 tmp 为根，只允许编辑当前会话 workspace 内的文件。", EditArguments, edit, "sequential", write_ctx, 50_000),
        ("write", "写入 UTF-8 文本，创建父目录，覆盖已有文件。相对路径以项目根目录 tmp 为根，只允许写入当前会话 workspace。", WriteArguments, write, "sequential", write_ctx, 50_000),
        ("grep", "用 regex 搜索 UTF-8 文件；glob 用于筛选文件；只允许访问当前会话的附件与工作文件。", GrepArguments, grep, "parallel", None, 50_000),
        ("find", "按相对项目根目录 tmp 的 glob 查找文件；只允许访问当前会话的附件与工作文件。", FindArguments, find, "parallel", None, 50_000),
        ("ls", "列出目录的直接子项；只允许访问当前会话的附件与工作文件。", LsArguments, ls, "parallel", None, 50_000),
    )
    return {name: AgentTool(name, desc, schema, fn, execution_mode=mode, trusted_context=ctx, max_output_chars=cap) for name, desc, schema, fn, mode, ctx, cap in specs}
