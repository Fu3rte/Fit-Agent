import json
import unicodedata
from pathlib import Path

from app.domain.business.models import CatalogExercise

ENCODING_RULE_VERSION, SEGMENT_SEPARATOR = "retrieval-text-2026-10-14.2", "\n"
FIELD_ORDER = ("name", "aliases", "english_name", "equipment", "body_part", "target", "muscle_group", "steps_zh", "steps_en")
MAPPING_FIELDS = ("equipment", "body_part", "target", "muscle_group")
BACKEND_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_MAPPINGS_PATH = BACKEND_ROOT / "dataset" / "action-field-mappings.json"
DEFAULT_SUPPLEMENTS_PATH = BACKEND_ROOT / "dataset" / "action-supplements.published.json"
CANDIDATE_SUPPLEMENTS_PATH = BACKEND_ROOT / "dataset" / "action-supplements.candidates.json"

def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()

def load_mappings(path: Path = DEFAULT_MAPPINGS_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))

def load_supplements(path: Path = DEFAULT_SUPPLEMENTS_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))

def supplement_index(document: dict) -> dict[str, dict]:
    return {entry["id"]: entry for entry in document["entries"]}

def mapped_field(mappings: dict, field: str, canonical: str) -> str:
    if (value := mappings["fields"][field].get(canonical)) is None:
        raise ValueError(f"字段 {field} 缺少 canonical 映射: {canonical}")
    return f"{canonical} {value['zh']}"

def query_canonical(mappings: dict, field: str, term: str) -> set[str]:
    target = normalize(term)
    return {c for c, v in mappings["fields"][field].items() if any(normalize(i) == target for i in (c, v["zh"], *v["terms"]))}

def approved_aliases(supplement: dict | None) -> list[str]:
    return [] if supplement is None else [a["text"] for a in supplement["aliases"] if a["review_status"] == "approved"]

def approved_english_name(supplement: dict | None) -> str:
    return supplement["english_name"]["text"] if supplement is not None and supplement["english_name"]["review_status"] == "approved" else ""

def build_unified_text(exercise: CatalogExercise, supplement: dict | None, mappings: dict, *, include_unreviewed: bool = False) -> str:
    aliases, english_name = ([a["text"] for a in supplement["aliases"]], supplement["english_name"]["text"]) if include_unreviewed and supplement is not None else (approved_aliases(supplement), approved_english_name(supplement))
    segments = {"name": exercise.name, "aliases": " ".join(sorted(aliases)), "english_name": english_name, **{f: mapped_field(mappings, f, getattr(exercise, f)) for f in MAPPING_FIELDS}, "steps_zh": " ".join(exercise.steps.zh), "steps_en": " ".join(exercise.steps.en)}
    return SEGMENT_SEPARATOR.join(p for f in FIELD_ORDER if segments[f] and (p := normalize(segments[f])))

def provenance(mappings: dict, document: dict) -> dict:
    return {"encoding_rule_version": ENCODING_RULE_VERSION, "field_order": list(FIELD_ORDER), "segment_separator": SEGMENT_SEPARATOR, "catalog_sha256": mappings["catalog"]["sha256"], "catalog_count": mappings["catalog"]["count"], "mappings_version": mappings["version"], "supplements_version": document["version"], "review_status": document["review_status"], "entry_count": len(document["entries"])}
