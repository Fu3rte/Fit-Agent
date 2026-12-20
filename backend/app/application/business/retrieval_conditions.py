from dataclasses import dataclass

from app.application.business import retrieval_text as rt
from app.application.business.catalog import Catalog
from app.application.business.retrieval_search import SearchConditions
from app.domain.business import errors as be
from app.domain.business.models import CatalogSearchArguments, ProfileContent

EXACT_FIELDS, BODY_WEIGHT = ("equipment", "body_part", "target", "muscle_group"), "body weight"
HOME_ENVIRONMENT_TOKENS, HOME_ENVIRONMENT_VALUES = ("居家", "家里", "家中"), ("在家", "在家训练", "家庭", "家庭训练")
OUTDOOR_ENVIRONMENT_TOKENS = ("户外", "室外")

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
    return bool(environment) and ((n := rt.normalize(environment)) in HOME_ENVIRONMENT_VALUES or any(t in n for t in (*HOME_ENVIRONMENT_TOKENS, *OUTDOOR_ENVIRONMENT_TOKENS)))

def evaluate_search_conditions(arguments: CatalogSearchArguments, profile: ProfileContent | RetrievalProfile | None, catalog: Catalog, mappings: dict) -> EvaluatedConditions:
    filtered = {f: _resolve_field(f, raw, catalog, mappings) for f in EXACT_FIELDS if (raw := getattr(arguments, f)) is not None}
    saved_unavail = set(profile.unavailable_equipment or []) if profile else set()
    saved_forbid = list(profile.forbidden_exercise_ids or []) if profile else []
    declared = _resolve_equipment_terms(arguments.available_equipment, catalog, mappings, "available_equipment") if arguments.available_equipment is not None else set()
    temp_unavail = _resolve_equipment_terms(arguments.unavailable_equipment, catalog, mappings, "unavailable_equipment") if arguments.unavailable_equipment is not None else set()
    temp_excl = _require_catalog_ids(list(arguments.excluded_ids or []), catalog)
    if arguments.purpose == "lookup":
        # Lookup bypasses profile restrictions and environment defaults; declared equipment is not a narrowing filter.
        available, excluded = set(catalog.equipment) - temp_unavail, sorted(set(temp_excl))
        notes = [*(["本次不可用器械含" + "/".join(sorted(temp_unavail))] if temp_unavail else []), *([f"本次排除{len(excluded)}个动作"] if excluded else [])]
    else:
        env = arguments.task_environment if arguments.task_environment is not None else (profile.environment if profile else None)
        removed = saved_unavail | temp_unavail
        _req(not (declared & removed), "available_equipment: 本次可用器械与已保存或临时不可用限制冲突。", be.EquipmentRestrictionConflict)
        available = (({BODY_WEIGHT} if _is_home_or_outdoor(env) else set(catalog.equipment)) | declared) - removed
        excluded = sorted(set(saved_forbid) | set(temp_excl))
        notes = [*([f"环境={env}"] if env is not None else []), *(["可用器械含" + "/".join(sorted(declared))] if declared else []), *(["不可用器械含" + "/".join(sorted(removed))] if removed else []), *([f"排除{len(excluded)}个受限动作"] if excluded else [])]
    return EvaluatedConditions(SearchConditions(equipment=filtered.get("equipment"), body_part=filtered.get("body_part"), target=filtered.get("target"), muscle_group=filtered.get("muscle_group"), available_equipment=tuple(sorted(available)), excluded_ids=tuple(excluded)), tuple(filtered), tuple(notes))
