import re
from dataclasses import dataclass

from app.application.business import retrieval_fts as rf
from app.application.business import retrieval_text as rt
from app.application.business.catalog import Catalog
from app.application.business.retrieval_search import SearchConditions
from app.domain.business import errors as be
from app.domain.business.models import CatalogSearchArguments, ProfileContent

EXACT_FIELDS, BODY_WEIGHT = ("equipment", "body_part", "target", "muscle_group"), "body weight"
HOME_ENVIRONMENT_TOKENS = ("居家", "家里", "家中", "宅家", "宿舍", "卧室", "客厅", "公寓")
HOME_ENVIRONMENT_VALUES = ("在家", "在家练", "在家训练", "在家锻炼", "家庭", "家庭练", "家庭训练", "屋里", "室内徒手", "at home")
OUTDOOR_ENVIRONMENT_TOKENS = ("户外", "室外", "公园", "操场", "小区", "露台", "阳台", "草地")
_ENV_ASCII_PATTERN = re.compile(r"\b(?:home|outdoors?|parks?)\b")
_HOME_NEG_IN_PHRASE = ("不在家", "非居家", "非家庭", "非户外", "非室外")

@dataclass(frozen=True)
class RetrievalProfile:
    environment: str | None
    unavailable_equipment: list[str] | None
    forbidden_exercise_ids: list[str] | None

@dataclass(frozen=True)
class EvaluatedConditions:
    conditions: SearchConditions
    filtered_fields: tuple[str, ...]
    condition_notes: tuple[str, ...]

def _req(condition: bool, message: str, exc: type[Exception] = be.InvalidSearchCondition) -> None:
    if not condition:
        raise exc(message)

def _allowed_values(field: str, catalog: Catalog) -> frozenset[str]:
    return catalog.equipment if field == "equipment" else frozenset(getattr(ex, field) for ex in catalog.all())

def _resolve_field(field: str, raw: str, catalog: Catalog, mappings: dict) -> str:
    allowed = _allowed_values(field, catalog)
    if raw in allowed:
        return raw
    hits = rt.query_canonical(mappings, field, raw)
    _req(bool(hits), f"{field}: 取值无法映射到动作目录。")
    _req(len(hits) == 1, f"{field}: 取值存在多个目录映射，无法唯一定位。")
    _req((canonical := next(iter(hits))) in allowed, f"{field}: 取值映射到目录外标识。")
    return canonical

def _resolve_equipment_terms(terms: list[str], catalog: Catalog, mappings: dict, field: str) -> set[str]:
    resolved: set[str] = set()
    for term in terms:
        hits = {term} if term in catalog.equipment else rt.query_canonical(mappings, "equipment", term)
        _req(bool(hits), f"{field}: 器械引用无法映射到动作目录。")
        resolved |= hits
    return resolved

def _require_catalog_ids(ids: list[str], catalog: Catalog) -> list[str]:
    _req(all(eid in catalog.exercise_ids for eid in ids), "excluded_ids: 动作 ID 不存在于动作目录。")
    return list(ids)

def _is_home_or_outdoor(environment: str | None) -> bool:
    if not environment:
        return False
    n = rt.normalize(environment)
    if any(neg in n for neg in _HOME_NEG_IN_PHRASE):
        return False
    return (
        n in HOME_ENVIRONMENT_VALUES
        or "在家" in n
        or "家庭" in n
        or any(t in n for t in (*HOME_ENVIRONMENT_TOKENS, *OUTDOOR_ENVIRONMENT_TOKENS))
        or bool(_ENV_ASCII_PATTERN.search(n))
    )

def evaluate_search_conditions(arguments: CatalogSearchArguments, profile: ProfileContent | RetrievalProfile | None, catalog: Catalog, mappings: dict) -> EvaluatedConditions:
    filtered = {f: _resolve_field(f, raw, catalog, mappings) for f in EXACT_FIELDS if (raw := getattr(arguments, f)) is not None}
    rp = profile if isinstance(profile, RetrievalProfile) else None
    saved_unavail = set(rp.unavailable_equipment or []) if rp else set()
    saved_forbid = list(rp.forbidden_exercise_ids or []) if rp else []
    declared = _resolve_equipment_terms(arguments.available_equipment, catalog, mappings, "available_equipment") if arguments.available_equipment is not None else set()
    temp_unavail = _resolve_equipment_terms(arguments.unavailable_equipment, catalog, mappings, "unavailable_equipment") if arguments.unavailable_equipment is not None else set()
    temp_excl_equip = _resolve_equipment_terms(arguments.excluded_equipment, catalog, mappings, "excluded_equipment") if arguments.excluded_equipment is not None else set()
    temp_excl = _require_catalog_ids(list(arguments.excluded_ids or []), catalog)
    if arguments.purpose == "lookup":
        # Lookup bypasses profile restrictions, environment defaults, and NL fallback; explicit per-call exclusions still apply.
        available, excluded = set(catalog.equipment) - temp_unavail - temp_excl_equip, sorted(set(temp_excl))
        notes = [
            *(["本次不可用器械含" + "/".join(sorted(temp_unavail))] if temp_unavail else []),
            *(["本次排除器械含" + "/".join(sorted(temp_excl_equip))] if temp_excl_equip else []),
            *([f"本次排除{len(excluded)}个动作"] if excluded else []),
        ]
    else:
        env = arguments.task_environment if arguments.task_environment is not None else (rp.environment if rp else None)
        unavail = saved_unavail | temp_unavail
        removed = unavail | temp_excl_equip
        _req(not (declared & removed), "available_equipment: 本次可用器械与已保存或临时不可用限制冲突。", be.EquipmentRestrictionConflict)
        # Lightweight NL negation fallback only narrows implicit candidates; explicit equipment constraints take priority.
        nl_neg = rf.parse_negated_equipment(arguments.name, mappings)
        explicit_eq = {filtered["equipment"]} if filtered.get("equipment") else set()
        nl_only_excl = (set(nl_neg.excluded_equipment) & set(catalog.equipment)) - declared - explicit_eq - removed
        is_bw_env = _is_home_or_outdoor(env)
        base_available = {BODY_WEIGHT} if (is_bw_env or nl_neg.no_equipment) else set(catalog.equipment)
        available = (base_available | declared | explicit_eq) - (removed | nl_only_excl)
        excluded = sorted(set(saved_forbid) | set(temp_excl))
        notes = [
            *([f"环境={env}"] if env is not None else []),
            *(["检索词提示无器械(仅徒手)"] if (nl_neg.no_equipment and not is_bw_env) else []),
            *(["可用器械含" + "/".join(sorted(declared))] if declared else []),
            *(["不可用器械含" + "/".join(sorted(unavail))] if unavail else []),
            *(["排除器械含" + "/".join(sorted(temp_excl_equip))] if temp_excl_equip else []),
            *(["检索词排除器械含" + "/".join(sorted(nl_only_excl))] if nl_only_excl else []),
            *([f"排除{len(excluded)}个受限动作"] if excluded else []),
        ]
    return EvaluatedConditions(SearchConditions(equipment=filtered.get("equipment"), body_part=filtered.get("body_part"), target=filtered.get("target"), muscle_group=filtered.get("muscle_group"), available_equipment=tuple(sorted(available)), excluded_ids=tuple(excluded)), tuple(filtered), tuple(notes))
