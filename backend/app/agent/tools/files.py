import stat
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.agent.skills import SKILLS_ROOT, is_skill_path, resolve_skill_path
from app.agent.tool import AgentTool, AgentToolResult
from app.ai.messages import TextContent
from app.domain.session.attachments import TMP_ROOT, validate_uuid

SESSION_DIRECTORY = "sessions"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class PathArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = "."


class ReadArguments(PathArguments):
    offset: int = Field(default=1, ge=1)
    limit: int = Field(default=200, ge=1, le=2000)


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


def check_tool_signal(signal) -> None:
    if signal is not None and signal.is_set():
        raise InterruptedError("工具执行已取消")


def create_file_tools(session_id: str, *, tmp_root: Path = TMP_ROOT, skills_root: Path = SKILLS_ROOT, allow_skills: bool = True) -> dict[str, AgentTool]:
    workspace = Workspace(session_id, tmp_root)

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

    read_desc = "读取 UTF-8 文本；offset 从 1 开始，输出带行号并提示是否仍有后续内容。相对路径以项目根目录 tmp 为根，只允许读取当前会话的附件与工作文件" + ("；固定只读命名空间 skills/ 可读取 Skill 入口与其 Markdown 引用文件。" if allow_skills else "。")
    return {
        "read": AgentTool("read", read_desc, ReadArguments, read, execution_mode="parallel"),
    }
