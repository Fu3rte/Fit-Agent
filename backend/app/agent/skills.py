import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

SKILLS_DIRECTORY, SKILL_ENTRY, SKILLS_NAMESPACE = "skills", "SKILL.md", "skills"
SKILLS_ROOT = Path(__file__).resolve().parents[2] / SKILLS_DIRECTORY
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

class SkillLoadError(ValueError):
    pass
class SkillPathError(PermissionError):
    pass

@dataclass(frozen=True)
class SkillMetadata:
    name: str
    description: str
    path: str

def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & _REPARSE_POINT)
    except FileNotFoundError:
        return False

def _reject_link(path: Path, label: str, error: type[Exception] = SkillLoadError) -> None:
    if _is_link(path):
        raise error(f"{label}不得为链接或 reparse point：{path}")

def _read_metadata(entry: Path) -> tuple[str, str]:
    lines = entry.read_text(encoding="utf-8-sig").splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillLoadError(f"Skill 缺少 YAML frontmatter：{entry}")
    if (end := next((i for i in range(1, len(lines)) if lines[i].strip() in {"---", "..."}), None)) is None:
        raise SkillLoadError(f"Skill frontmatter 未闭合：{entry}")
    try:
        data = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as error:
        raise SkillLoadError(f"Skill frontmatter 无法解析：{entry}") from error
    if not isinstance(data, dict):
        raise SkillLoadError(f"Skill frontmatter 必须为映射：{entry}")
    out = []
    for f in ("name", "description"):
        if not isinstance(v := data.get(f), str) or not v.strip():
            raise SkillLoadError(f"Skill 的 {f} 必须为非空字符串：{entry}")
        out.append(v.strip())
    return out[0], out[1]

def load_skills(root: Path = SKILLS_ROOT) -> tuple[SkillMetadata, ...]:
    directory = Path(root)
    if not directory.is_absolute():
        raise SkillLoadError("Skills 根目录必须为绝对路径")
    if not directory.is_dir():
        raise SkillLoadError(f"Skills 根目录不存在或不是目录：{directory}")
    _reject_link(directory, "Skills 根目录")
    resolved_root, skills, names = directory.resolve(strict=True), [], set()
    for child in sorted(directory.iterdir(), key=lambda i: i.name):
        _reject_link(child, "Skill 目录")
        if child.is_file():
            continue
        if not child.is_dir():
            raise SkillLoadError(f"Skill 路径不是目录：{child}")
        if any(ch in child.name for ch in (":", "\\", "\x00")):
            raise SkillLoadError(f"Skill 目录名无效：{child.name}")
        entry = child / SKILL_ENTRY
        if not entry.exists():
            raise SkillLoadError(f"Skill 目录缺少 {SKILL_ENTRY}：{child}")
        if not entry.is_file():
            raise SkillLoadError(f"Skill 入口不是文件：{entry}")
        _reject_link(entry, "Skill 入口")
        if entry.resolve(strict=True).parent != (resolved_root / child.name).resolve():
            raise SkillLoadError(f"Skill 入口不在固定根目录内：{entry}")
        name, desc = _read_metadata(entry)
        if name in names:
            raise SkillLoadError(f"Skill 名称重复：{name}")
        names.add(name)
        skills.append(SkillMetadata(name, desc, f"{SKILLS_NAMESPACE}/{child.name}/{SKILL_ENTRY}"))
    return tuple(sorted(skills, key=lambda s: s.name))

def is_skill_path(path: str) -> bool:
    n = path.strip().replace("\\", "/")
    return n == SKILLS_NAMESPACE or n.startswith(f"{SKILLS_NAMESPACE}/")

def resolve_skill_path(path: str, root: Path = SKILLS_ROOT) -> Path:
    path = path.strip()
    if "\x00" in path or ":" in path:
        raise SkillPathError("Skills 路径非法")
    normalized = path.replace("\\", "/")
    if normalized.startswith("/"):
        raise SkillPathError("Skills 路径必须为相对路径")
    parts = PurePosixPath(normalized).parts
    if len(parts) < 2 or parts[0] != SKILLS_NAMESPACE:
        raise SkillPathError(f"Skills 路径必须位于固定命名空间内：{SKILLS_NAMESPACE}/")
    rel = parts[1:]
    if any(p in {".", ".."} for p in rel):
        raise SkillPathError("Skills 路径不得包含路径穿越")
    if PurePosixPath(*rel).suffix.lower() != ".md":
        raise SkillPathError("Skills 命名空间只允许读取 Markdown 文件")
    directory = Path(root)
    if not directory.is_absolute():
        raise SkillLoadError("Skills 根目录必须为绝对路径")
    _reject_link(directory, "Skills 根目录", SkillPathError)
    resolved_root = current = directory.resolve(strict=True)
    for part in rel:
        current = current / part
        _reject_link(current, "Skills 路径", SkillPathError)
    resolved = current.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise SkillPathError("Skills 路径越过固定根目录")
    return resolved
