import re
from dataclasses import dataclass

from evaluation.dataset import EvaluationDataset

# 目录动作 ID 是四位数字原始字符串，前导零有意义，按文本原样匹配。
FOUR_DIGIT = re.compile(r"(?<![0-9A-Za-z._])([0-9]{4})(?![0-9._])")
LONG_DIGIT = re.compile(r"(?<![0-9A-Za-z._])([0-9]{5,})(?![0-9._])")
DATE = re.compile(r"[0-9]{4}[-/.][0-9]{1,2}[-/.][0-9]{1,2}")
UNIT = re.compile(r"\s*(分钟|公斤|千克|小时|kcal|kg|lb|cm|mm|ml|克|磅|组|次|秒|分|度|米|天|周|元|g|L|l|%)")
LEAD = re.compile(r"(第|每组|每次|共|约|各)\s*$")
IDENTIFIER_WORDING = (
    re.compile(r"动作\s*ID", re.IGNORECASE), re.compile(r"动作\s*编号"),
    re.compile(r"目录\s*编号"), re.compile(r"内部\s*(ID|编号|标识)", re.IGNORECASE),
    re.compile(r"exercise_id", re.IGNORECASE),
)
ASSISTANT_OUTPUT = (
    re.compile(r"^\s*(完整)?(画像|计划|训练记录|替换|调整|频率调整|结构调整|参数调整|修正后的记录)快照[:：]"),
    re.compile(r"^\s*合并结果[:：]"), re.compile(r"^\s*已(完整)?读取"),
    re.compile(r"^\s*已保存画像[:：]"), re.compile(r"^\s*重启后核对"),
    re.compile(r"^\s*明白了[:：]"), re.compile(r"请点击[^。]{0,16}确认保存按钮"),
    re.compile(r"^\s*目前有两份待确认内容"),
)
CONTEXT_RADIUS = 16


@dataclass(frozen=True)
class Finding:
    location: str
    field: str
    kind: str
    token: str
    context: str


@dataclass(frozen=True)
class AuditReport:
    findings: tuple[Finding, ...]
    coverage: dict[str, int]
    catalog_size: int

    @property
    def clean(self) -> bool:
        return not self.findings


def _context(text: str, start: int, end: int) -> str:
    return text[max(0, start - CONTEXT_RADIUS) : end + CONTEXT_RADIUS]


def _is_temporal(text: str, start: int) -> bool:
    return bool(DATE.match(text, start)) or text[start + 4 : start + 5] == "年"


def _is_measurement(text: str, start: int, end: int) -> bool:
    return bool(LEAD.search(text[:start])) or UNIT.match(text, end) is not None


def _looks_like_year(token: str) -> bool:
    return 1900 <= int(token) <= 2100


def scan_text(text: str, catalog_ids: set[str], location: str, field: str) -> list[Finding]:
    if not catalog_ids:
        raise ValueError("动作目录 ID 集合为空")
    ints = [int(cid) for cid in catalog_ids]
    lower, upper = min(ints), max(ints)
    findings: list[Finding] = []
    for m in FOUR_DIGIT.finditer(text):
        if _is_temporal(text, m.start()) or _is_measurement(text, m.start(), m.end()):
            continue
        tok = m.group(1)
        kind = "catalog_id" if tok in catalog_ids else ("catalog_range" if lower <= int(tok) <= upper and not _looks_like_year(tok) else None)
        if kind:
            findings.append(Finding(location, field, kind, tok, _context(text, m.start(), m.end())))
    for m in LONG_DIGIT.finditer(text):
        if not _is_measurement(text, m.start(), m.end()):
            findings.append(Finding(location, field, "long_digit", m.group(1), _context(text, m.start(), m.end())))
    for pat in IDENTIFIER_WORDING:
        findings.extend(Finding(location, field, "identifier_wording", m.group(0), _context(text, m.start(), m.end())) for m in pat.finditer(text))
    return findings


def scan_assistant_output(text: str, location: str, field: str) -> list[Finding]:
    return [Finding(location, field, "assistant_output", m.group(0).strip(), _context(text, m.start(), m.end()))
            for pat in ASSISTANT_OUTPUT for m in pat.finditer(text)]


def audit_dataset(dataset: EvaluationDataset) -> AuditReport:
    catalog_ids = {row["corpus_id"] for row in dataset.corpus}
    findings: list[Finding] = []
    coverage = {"queries": 0, "scenario_messages": 0, "prior_user_messages": 0, "event_messages": 0, "assets": 0}

    def scan_both(text: str, loc: str, field: str, key: str) -> None:
        findings.extend(scan_text(text, catalog_ids, loc, field))
        findings.extend(scan_assistant_output(text, loc, field))
        coverage[key] += 1

    for n, q in enumerate(dataset.queries, 1):
        findings.extend(scan_text(q["query"], catalog_ids, f"queries.jsonl:{n}:{q['query_id']}", "query"))
        coverage["queries"] += 1
    for n, sc in enumerate(dataset.scenarios, 1):
        loc = f"scenarios.jsonl:{n}:{sc['scenario_id']}"
        scan_both(sc["input"]["message"], loc, "input.message", "scenario_messages")
        for i, prior in enumerate(sc["input"]["prior_messages"]):
            if prior["role"] == "user":
                scan_both(prior["content"], loc, f"input.prior_messages[{i}]", "prior_user_messages")
        for ev in sc["events"]:
            if ev["type"] == "message" and ev["content"]:
                scan_both(ev["content"], f"{loc}:{ev['event_id']}", f"events[{ev['event_id']}].content", "event_messages")
    for asset_id in sorted(dataset.assets):
        path = dataset.assets[asset_id]
        findings.extend(scan_text(path.read_text(encoding="utf-8"), catalog_ids, f"assets/{path.name}", "asset"))
        coverage["assets"] += 1
    return AuditReport(tuple(findings), coverage, len(catalog_ids))
