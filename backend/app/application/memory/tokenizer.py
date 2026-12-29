from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_RE_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_RE_SEGMENT = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+|[a-z0-9]+")


@dataclass(frozen=True)
class FtsQueryPlan:
    normalized: str
    segments: tuple[str, ...]
    strict_tok_expr: str | None
    relaxed_tok_expr: str | None
    unigram_tok_expr: str | None
    trigram_expr: str | None


def normalize_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


def fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def split_segments(text: str) -> list[str]:
    return _RE_SEGMENT.findall(normalize_text(text))


def cjk_ngrams(chunk: str, n: int) -> list[str]:
    if len(chunk) < n:
        return []
    return [chunk[i : i + n] for i in range(len(chunk) - n + 1)]


def pretokenize_for_index(text: str, *, keep_long_chunks: bool = True) -> str:
    """Mirror retrieval_fts CJK pretokenization for unicode61 indexing."""
    if not text:
        return ""
    tokens: list[str] = []
    for seg in split_segments(text):
        if _RE_CJK.fullmatch(seg):
            if len(seg) >= 2 and (keep_long_chunks or len(seg) <= 4):
                tokens.append(seg)
            if len(seg) >= 2:
                tokens.extend(cjk_ngrams(seg, 2))
            tokens.extend(seg)
        else:
            tokens.append(seg)
    return " ".join(tokens)


def build_query_plan(query: str) -> FtsQueryPlan:
    norm = normalize_text(query)
    segments = tuple(split_segments(norm))
    if not segments:
        return FtsQueryPlan(norm, (), None, None, None, None)

    strict: list[str] = []
    relaxed: list[str] = []
    unigrams: list[str] = []
    for seg in segments:
        strict.append(seg)
        if _RE_CJK.fullmatch(seg):
            if len(seg) >= 2:
                relaxed.append(seg)
                relaxed.extend(cjk_ngrams(seg, 2))
            else:
                relaxed.append(seg)
            unigrams.extend(seg)
        else:
            relaxed.append(seg)

    strict_u = list(dict.fromkeys(strict))
    relaxed_u = list(dict.fromkeys(relaxed))
    uni_u = list(dict.fromkeys(unigrams))
    tri_terms = list(dict.fromkeys(s for s in (norm, *segments) if len(s) >= 3))

    return FtsQueryPlan(
        normalized=norm,
        segments=segments,
        strict_tok_expr=" AND ".join(fts_quote(t) for t in strict_u) if strict_u else None,
        relaxed_tok_expr=" OR ".join(fts_quote(t) for t in relaxed_u) if relaxed_u else None,
        unigram_tok_expr=" OR ".join(fts_quote(t) for t in uni_u) if uni_u else None,
        trigram_expr=" OR ".join(fts_quote(t) for t in tri_terms) if tri_terms else None,
    )
