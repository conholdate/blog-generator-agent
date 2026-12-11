from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Sequence

import numpy as np

from .logging_utils import get_logger
from .normalization import CONVERSION_TOKEN_SET, canonical_file_format, normalize_text

log = get_logger("cg-cover.similarity")

# Cosine floor for the semantic stage, calibrated on the Aspose.Cells blog
# index (qwen3-embedding-8b): same-topic pairs median 0.80 / p25 0.77,
# unrelated pairs p95 0.68 / p99 0.78. Best-of-N selection compounds false
# positives, so the semantic stage also requires token overlap and no
# conversion-format conflict (see _semantic_guard_ok).
DEFAULT_SEMANTIC_THRESHOLD = 0.80
# Minimum content-token Dice overlap for a semantic match to be accepted.
SEMANTIC_MIN_TOKEN_OVERLAP = 0.25

_STOPWORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "of", "in", "on", "for", "with", "using", "via",
        "by", "from", "into", "to", "how", "your", "you", "its", "it", "is", "are",
        "programmatically", "tutorial", "guide", "example", "examples", "api",
        "net", "dotnet", "csharp", "c", "java", "python", "cpp", "nodejs", "node", "js",
        "android", "php", "aspose", "groupdocs", "conholdate",
        "convert", "converting", "conversion", "converter", "file", "files",
    }
)
_CONVERSION_PAIR_RE = re.compile(r"\b([a-z0-9]{2,20})\s+(?:to|into)\s+([a-z0-9]{2,20})\b")


@dataclass(frozen=True)
class MatchResult:
    matched: bool
    score: float
    candidate_id: Optional[str] = None
    candidate_title: Optional[str] = None
    candidate_topic: Optional[str] = None
    candidate_url: Optional[str] = None
    candidate_rank: Optional[int] = None
    match_type: str = "lexical"
    match_band: str = "none"


@dataclass(frozen=True)
class MatchConfig:
    threshold_strict: float = 0.86
    threshold_loose: float = 0.80
    top_k: int = 5
    no_embeddings: bool = False
    semantic_threshold: float = DEFAULT_SEMANTIC_THRESHOLD

    def normalized(self) -> "MatchConfig":
        strict = _clamp01(self.threshold_strict)
        loose = _clamp01(self.threshold_loose)
        if loose > strict:
            loose = strict
        return MatchConfig(
            threshold_strict=strict,
            threshold_loose=loose,
            top_k=max(1, int(self.top_k or 1)),
            no_embeddings=bool(self.no_embeddings),
            semantic_threshold=_clamp01(self.semantic_threshold),
        )


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


# -----------------------------
# Lexical stage
# -----------------------------


@lru_cache(maxsize=65536)
def _tokens(text: str) -> tuple[str, ...]:
    """Normalized tokens with file-format synonyms canonicalized (excel -> xlsx, word -> docx)."""
    return tuple(_format_of(t) or t for t in normalize_text(text).split())


def _content_tokens(tokens: Sequence[str]) -> frozenset[str]:
    return frozenset(t for t in tokens if t not in _STOPWORDS)


@lru_cache(maxsize=65536)
def _format_of(token: str) -> str:
    if len(token) < 2:
        return ""
    fmt = canonical_file_format(token)
    return fmt if fmt in CONVERSION_TOKEN_SET else ""


@lru_cache(maxsize=65536)
def _conversion_pairs(text: str) -> frozenset[tuple[str, str]]:
    normalized = " ".join(_tokens(text))
    pairs = set()
    for m in _CONVERSION_PAIR_RE.finditer(normalized):
        src, dst = _format_of(m.group(1)), _format_of(m.group(2))
        if src and dst and src != dst:
            pairs.add((src, dst))
    return frozenset(pairs)


@lru_cache(maxsize=65536)
def _formats(text: str) -> frozenset[str]:
    return frozenset(f for f in (_format_of(t) for t in _tokens(text)) if f)


def _pair_covered_by(pairs: frozenset[tuple[str, str]], other_text: str) -> bool:
    """True if `other_text` mentions both formats of at least one pair."""
    formats = _formats(other_text)
    return any(src in formats and dst in formats for src, dst in pairs)


def conversion_conflict(baseline_topic: str, candidate_topic: str) -> bool:
    """
    Two topics describing different file conversions must never match,
    e.g. "PDF to DOCX" vs "DOCX to PDF" or "DOC to PDF" vs "DOCX to PDF".
    """
    pb = _conversion_pairs(baseline_topic)
    pc = _conversion_pairs(candidate_topic)
    if pb and pc:
        return not (pb & pc)
    if pb:
        return not _pair_covered_by(pb, candidate_topic)
    if pc:
        return not _pair_covered_by(pc, baseline_topic)
    return False


def _contains_token_run(longer: Sequence[str], shorter: Sequence[str]) -> bool:
    n = len(shorter)
    if n == 0 or n > len(longer):
        return False
    return any(tuple(longer[i : i + n]) == tuple(shorter) for i in range(len(longer) - n + 1))


def token_overlap(a: str, b: str) -> float:
    """Dice coefficient over content tokens (stopwords and platform names removed)."""
    ta, tb = _content_tokens(_tokens(a)), _content_tokens(_tokens(b))
    if not ta or not tb:
        return 0.0
    return 2.0 * len(ta & tb) / (len(ta) + len(tb))


def lexical_fast_match(baseline_topic: str, candidate_topic: str) -> MatchResult:
    """
    Deterministic, graded lexical score in [0, 1]:
      - identical normalized text                               -> 1.0
      - conflicting file conversions                            -> 0.0
      - shorter topic is a contiguous *token* run of the longer
        one and carries >= 2 content tokens                     -> 0.8 + 0.2 * len_short/len_long
      - otherwise                                               -> 0.9 * Dice(content tokens)

    Character substrings never count: "DOC to PDF" does not match "DOCX to PDF"
    and the single token "PDF" does not match "Convert PDF to Word".
    `matched` is True when the score reaches the default loose band (0.80).
    """
    b_tokens = _tokens(baseline_topic or "")
    c_tokens = _tokens(candidate_topic or "")
    if not b_tokens or not c_tokens:
        return MatchResult(matched=False, score=0.0)

    if b_tokens == c_tokens:
        return MatchResult(matched=True, score=1.0)

    if conversion_conflict(baseline_topic, candidate_topic):
        return MatchResult(matched=False, score=0.0)

    shorter, longer = (b_tokens, c_tokens) if len(b_tokens) <= len(c_tokens) else (c_tokens, b_tokens)
    score = 0.0
    if len(_content_tokens(shorter)) >= 2 and _contains_token_run(longer, shorter):
        score = 0.8 + 0.2 * (len(shorter) / len(longer))
    else:
        score = 0.9 * token_overlap(baseline_topic, candidate_topic)

    score = round(score, 4)
    return MatchResult(matched=score >= 0.80, score=score)


def match_band(score: float, config: MatchConfig) -> str:
    cfg = config.normalized()
    if score >= cfg.threshold_strict:
        return "strict"
    if score >= cfg.threshold_loose:
        return "loose"
    return "none"


def _candidate_text(candidate: Any) -> str:
    return (getattr(candidate, "topic", "") or getattr(candidate, "title", "") or "").strip()


def _result_for(candidate: Any, *, score: float, rank: int, match_type: str, band: str) -> MatchResult:
    return MatchResult(
        matched=True,
        score=float(score),
        candidate_id=getattr(candidate, "id", None),
        candidate_title=getattr(candidate, "title", None),
        candidate_topic=getattr(candidate, "topic", None),
        candidate_url=getattr(candidate, "url", None),
        candidate_rank=rank,
        match_type=match_type,
        match_band=band,
    )


def best_lexical_record_match(
    baseline_topic: str,
    candidates: Sequence[Any],
    *,
    config: MatchConfig,
) -> MatchResult:
    """
    Rank candidates lexically and return the best candidate inside top_k that
    reaches threshold_loose.
    """
    cfg = config.normalized()
    scored: list[tuple[float, int, Any]] = []
    for idx, candidate in enumerate(candidates):
        score = lexical_fast_match(baseline_topic, _candidate_text(candidate)).score
        scored.append((score, idx, candidate))

    scored.sort(key=lambda item: (-item[0], item[1]))
    for rank, (score, _idx, candidate) in enumerate(scored[: cfg.top_k], start=1):
        band = match_band(score, cfg)
        if band == "none":
            continue
        return _result_for(candidate, score=score, rank=rank, match_type="lexical", band=band)

    best_score = scored[0][0] if scored else 0.0
    return MatchResult(matched=False, score=float(best_score), match_type="lexical", match_band="none")


# -----------------------------
# Semantic stage (embeddings cached by the indexer)
# -----------------------------


class EmbeddingLookup:
    """
    Read-only access to the indexer's embedding cache
    (outputs/<brand>/<product>/cache/embeddings.sqlite). No API calls are made:
    coverage only reuses vectors the indexer already paid for.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._con: Optional[sqlite3.Connection] = None
        self._cache: Dict[tuple[str, str], Optional[np.ndarray]] = {}
        if db_path.exists():
            self._con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)

    @property
    def available(self) -> bool:
        return self._con is not None

    def vector_for(self, record: Any) -> Optional[np.ndarray]:
        key = str(getattr(record, "embedding_key", "") or "")
        model = str(getattr(record, "embedding_model", "") or "")
        if not self._con or not key or not model:
            return None
        cache_key = (key, model)
        if cache_key not in self._cache:
            row = self._con.execute(
                "SELECT vector FROM embeddings WHERE key=? AND model=?", (key, model)
            ).fetchone()
            vec: Optional[np.ndarray] = None
            if row:
                raw = row[0]
                if isinstance(raw, (bytes, bytearray, memoryview)):
                    arr = np.frombuffer(bytes(raw), dtype="<f4").astype(np.float32)
                else:  # legacy JSON-text rows
                    arr = np.asarray(json.loads(raw), dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                vec = arr / norm if norm > 0 else None
            self._cache[cache_key] = vec
        return self._cache[cache_key]

    def coverage_ratio(self, records: Iterable[Any]) -> float:
        records = list(records)
        if not records:
            return 0.0
        return sum(1 for r in records if self.vector_for(r) is not None) / len(records)

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None


def open_embedding_lookup(outputs_product_root: Path, *, no_embeddings: bool) -> Optional[EmbeddingLookup]:
    if no_embeddings:
        log.info("Semantic matching disabled (--no-embeddings).")
        return None
    db_path = outputs_product_root / "cache" / "embeddings.sqlite"
    lookup = EmbeddingLookup(db_path)
    if not lookup.available:
        log.warning(
            "Semantic matching unavailable: embedding cache not found at %s. Falling back to lexical only. "
            "Run cg-index in the same workspace to enable it.",
            db_path,
        )
        return None
    return lookup


def _semantic_guard_ok(baseline_topic: str, candidate_topic: str) -> bool:
    if conversion_conflict(baseline_topic, candidate_topic):
        return False
    return token_overlap(baseline_topic, candidate_topic) >= SEMANTIC_MIN_TOKEN_OVERLAP


def best_record_match(
    baseline_topic: str,
    baseline_record: Any,
    candidates: Sequence[Any],
    *,
    config: MatchConfig,
    embeddings: Optional[EmbeddingLookup] = None,
) -> MatchResult:
    """
    Two-stage matcher:
      1) graded lexical (strict/loose thresholds, top_k)
      2) if no strict lexical match and embeddings are available: cosine
         similarity over cached vectors, accepted at >= semantic_threshold when
         the pair also shares content tokens and has no conversion conflict.
    The higher-confidence result wins; a strict lexical match is returned as-is.
    """
    cfg = config.normalized()
    lexical = best_lexical_record_match(baseline_topic, candidates, config=cfg)
    if lexical.matched and lexical.match_band == "strict":
        return lexical
    if cfg.no_embeddings or embeddings is None:
        return lexical

    base_vec = embeddings.vector_for(baseline_record)
    if base_vec is None:
        return lexical

    best: Optional[tuple[float, Any]] = None
    for candidate in candidates:
        vec = embeddings.vector_for(candidate)
        if vec is None:
            continue
        cos = float(np.dot(base_vec, vec))
        if cos < cfg.semantic_threshold:
            continue
        if not _semantic_guard_ok(baseline_topic, _candidate_text(candidate)):
            continue
        if best is None or cos > best[0]:
            best = (cos, candidate)

    if best is None:
        return lexical
    cos, candidate = best
    if lexical.matched and lexical.score >= cos:
        return lexical
    return _result_for(candidate, score=round(cos, 4), rank=1, match_type="semantic", band="semantic")
