from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.application.business import retrieval_index as ri
from app.application.business import retrieval_text as rt

FTS_SCHEMA_VERSION = "actions-fts5-plan-a-v2"
FTS_COLLECTION = "fit_agent_actions_fts5"
DEFAULT_FTS_DB_PATH = rt.BACKEND_ROOT / "data" / "actions-fts.db"

BM25_TOK_WEIGHTS = (10.0, 8.0, 7.0, 4.0, 2.0, 1.0, 0.8)
BM25_TRI_WEIGHTS = (10.0, 8.0, 7.0, 4.0)

_RE_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_RE_SEGMENT = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+|[a-z0-9]+")
# Unambiguous CJK function/equipment-modifier boundaries stripped before relaxed bigrams & trigram terms.
# Excludes morphemes present in real catalog names (e.g. 双只/双把手/被动/退让/早安式/地面).
_RE_CJK_BOUNDARY = re.compile(r"(?:[只仅]?用|[的得了着或及也还很更类种个些这那])+")

# Core single-character body-part and movement-pattern tokens preserved in relaxed search.
_CORE_SINGLE_CHARS = frozenset("胸背腿肩臀腰腹臂推拉蹲举划弯飞跳跑撑")
_SINGLE_CHAR_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "胸": ("chest", "pectorals"),
    "背": ("back", "lats"),
    "腿": ("upper legs", "quads"),
    "肩": ("shoulders", "delts"),
    "臀": ("glutes",),
    "腰": ("waist", "lower back"),
    "腹": ("waist", "abs"),
    "臂": ("upper arms",),
    "推": ("press", "push"),
    "拉": ("pull", "row"),
    "蹲": ("squat",),
}
_ENGLISH_ABBREV_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "bar": ("barbell",),
    "bb": ("barbell",),
    "db": ("dumbbell",),
    "kb": ("kettlebell",),
    "bw": ("body weight",),
}
NEGATION_PREFIXES = (
    "不需要",
    "不借助",
    "不要",
    "不用",
    "别用",
    "没有",
    "没带",
    "排除",
    "去掉",
    "不带",
    "无",
    "没",
)
_GENERIC_EQUIPMENT_TERMS = ("器械", "器材")
_NEGATED_EQUIPMENT_PATTERNS = tuple(
    f"{prefix}{term}" for prefix in NEGATION_PREFIXES for term in _GENERIC_EQUIPMENT_TERMS
)
_NEGATION_FILLER = r"(?:使用|任何|什么|别的|其他|用|带|掉)?"
_NEGATION_CONJ = r"\s*[、和或与及/]\s*"
_COMPILED_NEGATION_CACHE: dict[
    tuple[tuple[str, tuple[str, ...]], ...],
    tuple[re.Pattern[str], re.Pattern[str], dict[str, set[str]]],
] = {}


@dataclass(frozen=True)
class NegatedEquipmentResult:
    cleaned_text: str
    excluded_equipment: frozenset[str]
    no_equipment: bool


def _build_negation_index(
    mappings: dict[str, Any],
) -> tuple[re.Pattern[str], re.Pattern[str], dict[str, set[str]]]:
    term_map: dict[str, set[str]] = {}
    for canonical, meta in mappings.get("fields", {}).get("equipment", {}).items():
        c_norm = rt.normalize(canonical)
        if len(c_norm) >= 2:
            term_map.setdefault(c_norm, set()).add(canonical)
        zh_norm = rt.normalize(meta.get("zh", ""))
        if len(zh_norm) >= 2:
            term_map.setdefault(zh_norm, set()).add(canonical)
        for raw_term in meta.get("terms", ()):
            t_norm = rt.normalize(raw_term)
            # Skip generic/single-char tokens (e.g. "绳" in "无绳跳绳", "无器械" which means bodyweight-only).
            if len(t_norm) < 2 or t_norm in _GENERIC_EQUIPMENT_TERMS or t_norm == "无器械":
                continue
            term_map.setdefault(t_norm, set()).add(canonical)
    cache_key = tuple(sorted((k, tuple(sorted(v))) for k, v in term_map.items()))
    if (cached := _COMPILED_NEGATION_CACHE.get(cache_key)) is not None:
        return cached
    # Longest-first alternation ensures "固定器械" / "辅助器械" / "曲杆杠铃" beat "器械" / "杠铃".
    all_terms = sorted({*term_map, *_GENERIC_EQUIPMENT_TERMS}, key=len, reverse=True)
    term_alts = "|".join(
        rf"{re.escape(t)}(?![a-z0-9])" if t.isascii() else re.escape(t)
        for t in all_terms
    )
    prefix_alts = "|".join(
        rf"(?<!有){re.escape(p)}" if p.startswith("没") else re.escape(p)
        for p in NEGATION_PREFIXES
    )
    pattern = re.compile(rf"(?:{prefix_alts}){_NEGATION_FILLER}(?:{term_alts})(?:{_NEGATION_CONJ}(?:{term_alts}))*")
    term_pattern = re.compile(term_alts)
    compiled = (pattern, term_pattern, term_map)
    _COMPILED_NEGATION_CACHE[cache_key] = compiled
    return compiled


def parse_negated_equipment(
    text: str,
    mappings: dict[str, Any],
    *,
    compiled: tuple[re.Pattern[str], re.Pattern[str], dict[str, set[str]]] | None = None,
) -> NegatedEquipmentResult:
    norm = rt.normalize(text)
    if not norm:
        return NegatedEquipmentResult("", frozenset(), False)
    pattern, term_pattern, term_map = compiled if compiled is not None else _build_negation_index(mappings)
    excluded: set[str] = set()
    no_equipment = False
    spans: list[tuple[int, int]] = []
    for match in pattern.finditer(norm):
        spans.append(match.span())
        for tmatch in term_pattern.finditer(match.group(0)):
            term = tmatch.group(0)
            if term in _GENERIC_EQUIPMENT_TERMS:
                no_equipment = True
            else:
                excluded.update(term_map.get(term, ()))
    if not spans:
        return NegatedEquipmentResult(norm, frozenset(), False)
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(norm[cursor:start])
        parts.append(" ")
        cursor = end
    parts.append(norm[cursor:])
    cleaned = re.sub(r"\s+", " ", "".join(parts)).strip()
    return NegatedEquipmentResult(cleaned, frozenset(excluded), no_equipment)


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _split_segments(text: str) -> list[str]:
    return _RE_SEGMENT.findall(rt.normalize(text))


def _cjk_ngrams(chunk: str, n: int) -> list[str]:
    if len(chunk) < n:
        return []
    return [chunk[i : i + n] for i in range(len(chunk) - n + 1)]


def pretokenize_for_index(text: str, *, keep_long_chunks: bool = True) -> str:
    if not text:
        return ""
    tokens: list[str] = []
    for seg in _split_segments(text):
        if _RE_CJK.fullmatch(seg):
            if len(seg) >= 2 and (keep_long_chunks or len(seg) <= 4):
                tokens.append(seg)
            if len(seg) >= 2:
                tokens.extend(_cjk_ngrams(seg, 2))
            tokens.extend(seg)
        else:
            tokens.append(seg)
    return " ".join(tokens)


def build_synonym_maps(mappings: dict[str, Any]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    syn_clusters: dict[str, set[str]] = {}
    for group in mappings.get("synonym_groups", []):
        if len(group) < 2:
            continue
        members = {rt.normalize(item) for item in group[1:]}
        for member in members:
            syn_clusters.setdefault(member, set()).update(members)

    term_expansions: dict[str, set[str]] = {}
    fields = mappings.get("fields", {})
    for field in rt.MAPPING_FIELDS:
        for canonical, meta in fields.get(field, {}).items():
            c_norm = rt.normalize(canonical)
            zh_norm = rt.normalize(meta.get("zh", ""))
            terms_norm = [rt.normalize(t) for t in meta.get("terms", []) if t]
            cluster = syn_clusters.get(c_norm, {c_norm})
            for trigger in (c_norm, zh_norm, *terms_norm):
                if not trigger:
                    continue
                bucket = term_expansions.setdefault(trigger, set())
                bucket.update(cluster)
                if zh_norm:
                    bucket.add(zh_norm)
    return term_expansions, syn_clusters


def _taxonomy_text(exercise: Any, mappings: dict[str, Any], syn_clusters: dict[str, set[str]]) -> str:
    parts: list[str] = []
    fields = mappings.get("fields", {})
    for field in rt.MAPPING_FIELDS:
        canonical = getattr(exercise, field, "")
        if not canonical:
            continue
        c_norm = rt.normalize(canonical)
        meta = fields.get(field, {}).get(canonical, {})
        parts.append(canonical)
        if meta.get("zh"):
            parts.append(meta["zh"])
        parts.extend(meta.get("terms", []))
        for syn in sorted(syn_clusters.get(c_norm, set())):
            if syn != c_norm:
                parts.append(syn)
                syn_meta = fields.get(field, {}).get(syn, {})
                if syn_meta.get("zh"):
                    parts.append(syn_meta["zh"])
                parts.extend(syn_meta.get("terms", []))
    return " ".join(dict.fromkeys(p for p in parts if p))


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE fts_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE actions (
            id TEXT PRIMARY KEY,
            name_zh TEXT NOT NULL,
            english_name TEXT NOT NULL,
            body_part TEXT NOT NULL,
            equipment TEXT NOT NULL,
            target TEXT NOT NULL,
            muscle_group TEXT NOT NULL,
            load_convention TEXT,
            aliases_json TEXT NOT NULL,
            alias_count INTEGER NOT NULL,
            steps_zh TEXT NOT NULL
        );

        CREATE INDEX idx_actions_body_part ON actions(body_part);
        CREATE INDEX idx_actions_equipment ON actions(equipment);
        CREATE INDEX idx_actions_target ON actions(target);
        CREATE INDEX idx_actions_muscle_group ON actions(muscle_group);

        CREATE VIRTUAL TABLE actions_fts_tok USING fts5(
            name_zh,
            english_name,
            aliases,
            taxonomy,
            secondary_muscles,
            steps_zh,
            steps_en,
            tokenize='unicode61 remove_diacritics 2'
        );

        CREATE VIRTUAL TABLE actions_fts_tri USING fts5(
            name_zh,
            english_name,
            aliases,
            taxonomy,
            tokenize='trigram case_sensitive 0'
        );
        """
    )


def expected_manifest_json(corpus: ri.RetrievalCorpus) -> str:
    manifest = corpus.fts_manifest(FTS_SCHEMA_VERSION, sqlite3.sqlite_version)
    return ri.json_text(manifest)


def _read_existing_manifest(db_path: Path) -> str | None:
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM fts_meta WHERE key = 'manifest_json'").fetchone()
            return row[0] if row and isinstance(row[0], str) else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def build_fts_database(corpus: ri.RetrievalCorpus, db_path: Path = DEFAULT_FTS_DB_PATH) -> str:
    manifest_json = expected_manifest_json(corpus)
    mappings = rt.load_mappings()
    supplements = rt.supplement_index(rt.load_supplements())
    _, syn_clusters = build_synonym_maps(mappings)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="actions-fts-", suffix=".db.tmp", dir=str(db_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        conn = sqlite3.connect(str(tmp_path))
        try:
            conn.execute("PRAGMA journal_mode=OFF")
            conn.execute("PRAGMA synchronous=OFF")
            _create_schema(conn)

            action_rows: list[tuple[Any, ...]] = []
            tok_rows: list[tuple[Any, ...]] = []
            tri_rows: list[tuple[Any, ...]] = []

            for rowid, ex in enumerate(corpus.catalog.all(), start=1):
                entry = supplements[ex.id]
                english_name = rt.approved_english_name(entry)
                aliases = rt.approved_aliases(entry)
                aliases_text = " ".join(aliases)
                tax_text = _taxonomy_text(ex, mappings, syn_clusters)
                sec_text = " ".join(ex.secondary_muscles)
                steps_zh = "\n".join(ex.steps.zh)
                steps_en = "\n".join(ex.steps.en)

                action_rows.append(
                    (
                        ex.id,
                        ex.name,
                        english_name,
                        ex.body_part,
                        ex.equipment,
                        ex.target,
                        ex.muscle_group,
                        ex.load_convention,
                        json.dumps(aliases, ensure_ascii=False),
                        len(aliases),
                        steps_zh,
                    )
                )
                tok_rows.append(
                    (
                        rowid,
                        pretokenize_for_index(ex.name),
                        pretokenize_for_index(english_name),
                        pretokenize_for_index(aliases_text),
                        pretokenize_for_index(tax_text),
                        pretokenize_for_index(sec_text, keep_long_chunks=False),
                        pretokenize_for_index(steps_zh, keep_long_chunks=False),
                        pretokenize_for_index(steps_en, keep_long_chunks=False),
                    )
                )
                tri_rows.append(
                    (
                        rowid,
                        rt.normalize(ex.name),
                        rt.normalize(english_name),
                        rt.normalize(aliases_text),
                        rt.normalize(tax_text),
                    )
                )

            conn.executemany(
                """
                INSERT INTO actions (
                    id, name_zh, english_name, body_part, equipment,
                    target, muscle_group, load_convention, aliases_json, alias_count, steps_zh
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                action_rows,
            )
            conn.executemany(
                """
                INSERT INTO actions_fts_tok (
                    rowid, name_zh, english_name, aliases,
                    taxonomy, secondary_muscles, steps_zh, steps_en
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tok_rows,
            )
            conn.executemany(
                """
                INSERT INTO actions_fts_tri (
                    rowid, name_zh, english_name, aliases, taxonomy
                ) VALUES (?, ?, ?, ?, ?)
                """,
                tri_rows,
            )
            conn.execute("INSERT INTO fts_meta(key, value) VALUES('manifest_json', ?)", (manifest_json,))
            conn.execute("INSERT INTO actions_fts_tok(actions_fts_tok) VALUES('optimize')")
            conn.execute("INSERT INTO actions_fts_tri(actions_fts_tri) VALUES('optimize')")
            conn.commit()
            conn.execute("VACUUM")
        finally:
            conn.close()
        os.replace(tmp_path, db_path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return manifest_json


def ensure_fts_database(corpus: ri.RetrievalCorpus, db_path: Path = DEFAULT_FTS_DB_PATH) -> str:
    expected = expected_manifest_json(corpus)
    if _read_existing_manifest(db_path) == expected:
        return expected
    return build_fts_database(corpus, db_path)


class FtsIndexEngine:
    # Read-only SQLite FTS5 dual-path engine (unicode61 + trigram) with deterministic priors.
    def __init__(self, db_path: Path, mappings: dict[str, Any]) -> None:
        self.db_path = db_path
        self._conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._mappings = mappings
        self._negation_index = _build_negation_index(mappings)
        self._term_expansions, _ = build_synonym_maps(mappings)
        self._exact_meta: dict[str, tuple[str, str, tuple[str, ...], int]] = {}
        rows = self._conn.execute(
            "SELECT id, name_zh, english_name, aliases_json, alias_count FROM actions"
        ).fetchall()
        for row in rows:
            aliases = tuple(rt.normalize(a) for a in json.loads(row["aliases_json"]))
            self._exact_meta[row["id"]] = (
                rt.normalize(row["name_zh"]),
                rt.normalize(row["english_name"]),
                aliases,
                int(row["alias_count"]),
            )

    def close(self) -> None:
        self._conn.close()

    def _expand_query_tokens(self, q_norm: str, segments: list[str]) -> tuple[list[str], list[str], list[str]]:
        strict: list[str] = []
        relaxed: list[str] = []
        unigrams: list[str] = []

        # Strip negated-equipment phrases before tokenization and synonym expansion to avoid false triggers.
        negated = parse_negated_equipment(q_norm, self._mappings, compiled=self._negation_index)
        syn_probe_text = negated.cleaned_text
        for pat in _NEGATED_EQUIPMENT_PATTERNS:
            syn_probe_text = syn_probe_text.replace(pat, " ")
        syn_probe_segments = _split_segments(syn_probe_text)
        if negated.excluded_equipment or negated.no_equipment:
            segments = syn_probe_segments or segments

        for seg in segments:
            if _RE_CJK.fullmatch(seg):
                strict.append(seg)
                parts = [p for p in _RE_CJK_BOUNDARY.split(seg) if p] or [seg]
                for part in parts:
                    if len(part) >= 2:
                        relaxed.append(part)
                        relaxed.extend(_cjk_ngrams(part, 2))
                    else:
                        relaxed.append(part)
                for ch in seg:
                    unigrams.append(ch)
                    if ch in _CORE_SINGLE_CHARS:
                        relaxed.append(ch)
                        for exp in _SINGLE_CHAR_EXPANSIONS.get(ch, ()):
                            relaxed.extend(_split_segments(exp))
            else:
                strict.append(seg)
                relaxed.append(seg)
                if seg in _ENGLISH_ABBREV_EXPANSIONS:
                    for exp in _ENGLISH_ABBREV_EXPANSIONS[seg]:
                        relaxed.extend(_split_segments(exp))

        syn_terms: set[str] = set()
        if syn_probe_text in self._term_expansions:
            syn_terms.update(self._term_expansions[syn_probe_text])
        for seg in syn_probe_segments:
            if seg in self._term_expansions:
                syn_terms.update(self._term_expansions[seg])
            if _RE_CJK.fullmatch(seg) and len(seg) >= 2:
                for bg in _cjk_ngrams(seg, 2):
                    if bg in self._term_expansions:
                        syn_terms.update(self._term_expansions[bg])

        for key, vals in self._term_expansions.items():
            if len(key) >= 2 and " " in key and key in syn_probe_text:
                syn_terms.update(vals)
            elif _RE_CJK.fullmatch(key) and len(key) >= 2 and key in syn_probe_text:
                syn_terms.update(vals)

        for st in syn_terms:
            for sseg in _split_segments(st):
                if _RE_CJK.fullmatch(sseg):
                    relaxed.append(sseg)
                    if len(sseg) >= 2:
                        relaxed.extend(_cjk_ngrams(sseg, 2))
                else:
                    relaxed.append(sseg)

        return (
            list(dict.fromkeys(strict)),
            list(dict.fromkeys(relaxed)),
            list(dict.fromkeys(unigrams)),
        )

    def _run_tok_query(
        self, match_expr: str, where_sql: str, where_params: list[Any], fetch_limit: int
    ) -> list[sqlite3.Row]:
        weights = ", ".join(str(w) for w in BM25_TOK_WEIGHTS)
        sql = f"""
            SELECT a.id, a.name_zh, a.equipment, a.body_part, a.target, a.muscle_group,
                   bm25(actions_fts_tok, {weights}) AS bm25_score
            FROM actions_fts_tok
            JOIN actions a ON a.rowid = actions_fts_tok.rowid
            WHERE actions_fts_tok MATCH ?{where_sql}
            ORDER BY bm25_score ASC
            LIMIT ?
        """
        return self._conn.execute(sql, [match_expr, *where_params, fetch_limit]).fetchall()

    def _run_tri_query(
        self, match_expr: str, where_sql: str, where_params: list[Any], fetch_limit: int
    ) -> list[sqlite3.Row]:
        weights = ", ".join(str(w) for w in BM25_TRI_WEIGHTS)
        sql = f"""
            SELECT a.id, a.name_zh, a.equipment, a.body_part, a.target, a.muscle_group,
                   bm25(actions_fts_tri, {weights}) AS bm25_score
            FROM actions_fts_tri
            JOIN actions a ON a.rowid = actions_fts_tri.rowid
            WHERE actions_fts_tri MATCH ?{where_sql}
            ORDER BY bm25_score ASC
            LIMIT ?
        """
        return self._conn.execute(sql, [match_expr, *where_params, fetch_limit]).fetchall()

    def _run_like_query(
        self, q_norm: str, where_sql: str, where_params: list[Any], fetch_limit: int
    ) -> list[sqlite3.Row]:
        pattern = f"%{q_norm}%"
        sql = f"""
            SELECT a.id, a.name_zh, a.equipment, a.body_part, a.target, a.muscle_group,
                   CASE
                       WHEN LOWER(a.name_zh) LIKE ? OR LOWER(a.english_name) LIKE ? THEN 3.0
                       WHEN LOWER(a.aliases_json) LIKE ? THEN 2.0
                       ELSE 1.0
                   END AS like_score
            FROM actions a
            WHERE (LOWER(a.name_zh) LIKE ? OR LOWER(a.english_name) LIKE ?
                   OR LOWER(a.aliases_json) LIKE ? OR LOWER(a.steps_zh) LIKE ?){where_sql}
            ORDER BY like_score DESC, LENGTH(a.name_zh) ASC
            LIMIT ?
        """
        params = [pattern, pattern, pattern, pattern, pattern, pattern, pattern, *where_params, fetch_limit]
        return self._conn.execute(sql, params).fetchall()

    def _boost_for_id(self, aid: str, q_norm: str) -> float:
        meta = self._exact_meta.get(aid)
        if not meta:
            return 0.0
        name_norm, en_norm, aliases_norm, alias_count = meta

        # Smooth monotonic canonicality prior avoids flat saturation cliffs when alias counts exceed 5.
        prior = math.log1p(alias_count) * 2.5
        if "拉伸" in name_norm and "拉伸" not in q_norm and "stretch" not in q_norm:
            prior -= 4.0
        if ("(" in name_norm or "（" in name_norm) and "(" not in q_norm and "（" not in q_norm:
            prior -= 2.0

        if q_norm == name_norm or (en_norm and q_norm == en_norm):
            return 1000.0 + prior
        if q_norm in aliases_norm:
            return 800.0 + prior
        if len(q_norm) >= 2:
            if q_norm in name_norm or (en_norm and q_norm in en_norm):
                return 40.0 + prior
            if any(q_norm in a for a in aliases_norm):
                return 25.0 + prior
        return prior

    def search_sync(
        self,
        query: str,
        where_sql: str,
        where_params: list[Any],
        limit: int,
    ) -> list[tuple[str, float]]:
        q_norm = rt.normalize(query)
        negated = parse_negated_equipment(q_norm, self._mappings, compiled=self._negation_index)
        effective_norm = negated.cleaned_text if _split_segments(negated.cleaned_text) else q_norm
        segments = _split_segments(effective_norm)
        if not segments:
            return []

        strict_toks, relaxed_toks, unigrams = self._expand_query_tokens(effective_norm, segments)
        fetch_limit = max(limit * 3, 60)
        merged: dict[str, float] = {}

        def upsert(aid: str, score: float) -> None:
            prev = merged.get(aid)
            if prev is None or score > prev:
                merged[aid] = score

        # 1) Strict AND query (with English abbrev OR-group expansion e.g. bar -> bar OR barbell)
        if strict_toks:
            strict_parts = []
            for tok in strict_toks:
                if tok in _ENGLISH_ABBREV_EXPANSIONS:
                    alts = [tok, *(s for e in _ENGLISH_ABBREV_EXPANSIONS[tok] for s in _split_segments(e))]
                    strict_parts.append("(" + " OR ".join(_fts_quote(a) for a in dict.fromkeys(alts)) + ")")
                else:
                    strict_parts.append(_fts_quote(tok))
            strict_expr = " AND ".join(strict_parts)
            for row in self._run_tok_query(strict_expr, where_sql, where_params, fetch_limit):
                upsert(row["id"], 200.0 + (-float(row["bm25_score"])))

        # 2) Relaxed OR query (bigrams + core single chars + synonym expansions)
        if len(merged) < limit and relaxed_toks:
            relaxed_expr = " OR ".join(_fts_quote(t) for t in relaxed_toks)
            for row in self._run_tok_query(relaxed_expr, where_sql, where_params, fetch_limit):
                upsert(row["id"], -float(row["bm25_score"]))

        # 3) Trigram substring match for >= 3-char boundary-clean segments
        clean_tri_candidates: list[str] = []
        for s in (effective_norm, *segments):
            if _RE_CJK.fullmatch(s):
                clean_tri_candidates.extend(p for p in _RE_CJK_BOUNDARY.split(s) if len(p) >= 3)
            elif len(s) >= 3:
                clean_tri_candidates.append(s)
        tri_terms = list(dict.fromkeys(clean_tri_candidates))
        if tri_terms and len(merged) < limit:
            tri_expr = " OR ".join(_fts_quote(t) for t in tri_terms)
            for row in self._run_tri_query(tri_expr, where_sql, where_params, fetch_limit):
                upsert(row["id"], 10.0 + (-float(row["bm25_score"])))
        elif tri_terms:
            if len(effective_norm) >= 3 and not (_RE_CJK.fullmatch(effective_norm) and _RE_CJK_BOUNDARY.search(effective_norm)):
                tri_expr = _fts_quote(effective_norm)
            else:
                tri_expr = " OR ".join(_fts_quote(t) for t in tri_terms)
            for row in self._run_tri_query(tri_expr, where_sql, where_params, limit):
                if row["id"] not in merged:
                    upsert(row["id"], 10.0 + (-float(row["bm25_score"])))

        # 4) LIKE fallback for 1-2 char queries or sparse results
        if len(effective_norm) <= 2 or len(merged) < limit:
            for row in self._run_like_query(effective_norm, where_sql, where_params, fetch_limit):
                upsert(row["id"], float(row["like_score"]))

        # 5) Unigram OR fallback when nothing matched
        if not merged and unigrams:
            uni_expr = " OR ".join(_fts_quote(t) for t in unigrams)
            for row in self._run_tok_query(uni_expr, where_sql, where_params, fetch_limit):
                upsert(row["id"], -float(row["bm25_score"]) * 0.1)

        scored = [
            (aid, round(score + self._boost_for_id(aid, effective_norm), 4))
            for aid, score in merged.items()
        ]
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[:limit]
