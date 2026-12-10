"""
Deterministic keyword rules for generated topics (audit C1).

Moved verbatim out of KeywordResearchAgent.generate_topics, where they were
nested closures. Values the closures used to capture (platform label,
product, seed topic) are now explicit parameters. Behaviour is unchanged.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

from ..schemas import Cluster
from .normalization import KeywordRefiner
from .title_rules import contains_product, dedupe_keep_order, keyword_intent_key
from .rule_stats import tracks_rejections


refiner = KeywordRefiner()

SEED_STOPWORDS = {
    "a", "an", "and", "api", "best", "by", "file", "files", "for", "from", "guide",
    "how", "in", "into", "of", "on", "or", "the", "to", "tutorial", "using", "with",
}


def seed_anchor_tokens(text: str) -> set[str]:
    return {
        token for token in re.findall(r"[a-z0-9.+#]+", (text or "").lower())
        if len(token) > 1 and token not in SEED_STOPWORDS
    }


def multi_action_seed_topic(text: str) -> bool:
    tokens = re.findall(r"[a-z0-9.+#]+", (text or "").lower())
    action_verbs = {
        "add", "edit", "update", "delete", "remove", "insert", "replace",
        "modify", "convert", "export", "import", "merge", "split",
    }
    return len({tok for tok in tokens if tok in action_verbs}) >= 2


def seed_topic_should_override_primary(seed_text: str, primary_kw: str) -> bool:
    seed_norm = " ".join((seed_text or "").strip().split())
    pk_norm = " ".join((primary_kw or "").strip().split())
    if not seed_norm or not pk_norm or not multi_action_seed_topic(seed_norm):
        return False
    seed_tokens = seed_anchor_tokens(seed_norm)
    pk_tokens = seed_anchor_tokens(pk_norm)
    if not seed_tokens or not pk_tokens:
        return False
    overlap = len(seed_tokens.intersection(pk_tokens))
    return overlap >= max(2, min(len(seed_tokens), len(pk_tokens)) // 2)


def seed_relevance(cluster: Cluster, seed_topic: str) -> float:
    anchors = seed_anchor_tokens(seed_topic)
    if not anchors:
        return 0.0
    best_overlap = 0.0
    for member in cluster.members:
        member_tokens = set(re.findall(r"[a-z0-9.+#]+", (member.keyword or "").lower()))
        overlap = len(member_tokens.intersection(anchors))
        if overlap:
            best_overlap = max(best_overlap, overlap / max(len(anchors), 1))
    return best_overlap


@tracks_rejections
def kw_is_complete(kw: str) -> bool:
    """Reject fragments like 'to jpg', trailing 'to', etc."""
    if not kw or not isinstance(kw, str):
        return False
    s = " ".join(kw.strip().split())
    low = s.lower()

    if "..." in s or "…" in s:
        return False

    if low.startswith("to "):
        return False
    if low.endswith(" to") or re.search(r"\bto\s*$", low):
        return False
    if re.search(r"(?i)\b(with|via|using|for|in)\s*$", low):
        return False
    if low.startswith("how to "):
        return False

    # Reject "convert to jpg" missing source
    if re.search(r"\bconvert\s+to\s+\w+\b", low) and not re.search(
            r"\bconvert\s+\w+(\s+\w+){0,6}\s+to\s+\w+", low
    ):
        return False

    # Accept "x to y" and "convert x to y"
    return (" to " in low and len(low.split()) >= 3) or (len(low.split()) >= 3)


def clean_keyword_text(value: str) -> str:
    """Collapse whitespace and trim stray separators around an LLM keyword.

    This replaced repair_truncated_keyword, which also tried to rewrite a
    truncated brand stub ("Asp...", "Group...") into the short product name.
    That part never matched realistic input ("Asp... to PDF" stayed as-is and
    kw_is_complete rejected it for the ellipsis), and when it did match it
    garbled the keyword ("Asp...Words" -> "Aspose.WordsWords").
    """
    s = " ".join((value or "").strip().split())
    return re.sub(r"\s{2,}", " ", s).strip(" -,:;")


def best_allowed_primary_keyword(candidates: List[str], seed_topic: str) -> str:
    cleaned = [" ".join((x or "").strip().split()) for x in candidates if isinstance(x, str) and x.strip()]
    cleaned = [x for x in cleaned if kw_is_complete(x)]
    if not cleaned:
        return ""
    if seed_topic:
        anchors = {
            token for token in re.findall(r"[a-z0-9.+#]+", seed_topic.lower())
            if len(token) > 1 and token not in {"a", "an", "and", "api", "by", "for", "from", "how", "in", "of", "on", "or", "the", "to", "using", "with"}
        }
        if anchors:
            cleaned = sorted(
                cleaned,
                key=lambda x: (
                    len(set(re.findall(r"[a-z0-9.+#]+", x.lower())).intersection(anchors)),
                    len(x),
                ),
                reverse=True,
            )
    return cleaned[0]


def select_keywords_for_cluster(raw: List[str], limit: int = 12) -> List[str]:
    cleaned = [" ".join(k.strip().split()) for k in raw if isinstance(k, str) and k.strip()]
    if not cleaned:
        return []
    complete = [k for k in cleaned if kw_is_complete(k)]
    ordered = complete + [k for k in cleaned if k not in complete]
    return ordered[:limit]


def fallback_supporting_keywords(
        primary_kw: str,
        candidates: List[str],
        *,
        platform_label: Optional[str],
        seed_topic: str,
) -> List[str]:
    pk_key = keyword_intent_key(primary_kw)
    filtered = [
        refiner.refine(x) for x in candidates
        if isinstance(x, str) and x.strip() and keyword_intent_key(x) != pk_key
    ]
    filtered = [x for x in filtered if kw_is_complete(x)]
    filtered = dedupe_keep_order(filtered)
    if len(filtered) >= 3:
        return filtered[:5]

    low = primary_kw.lower()
    variants: List[str] = []
    action_swaps = {
        "update ": "edit ",
        "edit ": "modify ",
        "delete ": "remove ",
        "add ": "insert ",
        "convert ": "export ",
        "render ": "preview ",
    }
    for src, dst in action_swaps.items():
        if low.startswith(src):
            variants.append(refiner.refine(re.sub(rf"(?i)^{re.escape(src)}", dst, primary_kw, count=1)))
            break

    if platform_label:
        variants.extend([
            refiner.refine(f"{primary_kw} tutorial"),
            refiner.refine(f"{primary_kw} example"),
        ])

    if "pptx" in low:
        if platform_label:
            variants.extend([
                f"PPTX editing in {platform_label}",
                f"Edit PPTX files in {platform_label}",
                f"Update PowerPoint files in {platform_label}",
            ])
        else:
            variants.extend([
                "PPTX editing",
                "Edit PPTX files",
                "Update PowerPoint files",
            ])

    if seed_topic and keyword_intent_key(seed_topic) != pk_key:
        variants.append(refiner.refine(seed_topic))

    variants = filtered + [
        refiner.refine(v) for v in variants
        if v and keyword_intent_key(v) != pk_key
    ]
    return dedupe_keep_order(variants)[:5]


def bucket_keyword_groups(
        primary_kw: str,
        supporting_keywords: List[str],
        keyword_groups: Dict[str, List[str]],
        candidate_keywords: List[str],
        product_variants: List[str],
        *,
        platform_label: Optional[str],
) -> Dict[str, List[str]]:
    pk_key = keyword_intent_key(primary_kw)

    def _clean_items(values: List[str]) -> List[str]:
        cleaned = [refiner.refine(v) for v in values if isinstance(v, str) and v.strip()]
        cleaned = [
            v for v in cleaned
            if v
            and kw_is_complete(v)
            and keyword_intent_key(v) != pk_key
            and not contains_product(v, product_variants)
        ]
        return dedupe_keep_order(cleaned)

    core = _clean_items(list(keyword_groups.get("core_seo_keywords") or []))
    long_tail = _clean_items(list(keyword_groups.get("long_tail_keywords") or []))
    context = _clean_items(list(keyword_groups.get("context_keywords") or []))

    pool = _clean_items(list(supporting_keywords) + list(candidate_keywords))
    long_tail_markers = {"example", "examples", "tutorial", "guide", "using", "workflow", "automation"}

    short_pool = [v for v in pool if len(v.split()) <= 5]
    long_pool = [
        v for v in pool
        if len(v.split()) >= 5
        or any(marker in v.lower().split() for marker in long_tail_markers)
    ]
    context_pool = [v for v in pool if v not in core and v not in long_tail]

    if not core:
        core = short_pool[:5] or pool[:5]

    if not long_tail:
        long_tail = long_pool[:5]
    if not long_tail:
        synthesized_long_tail: List[str] = []
        if platform_label:
            synthesized_long_tail.extend([
                refiner.refine(f"{primary_kw} example in {platform_label}"),
                refiner.refine(f"{primary_kw} workflow in {platform_label}"),
            ])
        synthesized_long_tail.append(refiner.refine(f"{primary_kw} automation workflow"))
        long_tail = _clean_items(synthesized_long_tail)

    if not context:
        context = context_pool[:5]
    if not context:
        synthesized_context: List[str] = []
        if platform_label:
            synthesized_context.extend([
                refiner.refine(f"{primary_kw} {platform_label} integration"),
                refiner.refine(f"{primary_kw} {platform_label} processing"),
            ])
        synthesized_context.extend([
            refiner.refine(f"{primary_kw} document workflow"),
            refiner.refine(f"{primary_kw} file processing"),
        ])
        context = _clean_items(synthesized_context)

    if not core:
        core = _clean_items(long_tail + context)[:5]
    if not long_tail:
        long_tail = _clean_items(core + context)[:5]
    if not context:
        context = _clean_items(long_tail + core)[:5]

    return {
        "core_seo_keywords": core[:5],
        "long_tail_keywords": long_tail[:5],
        "context_keywords": context[:5],
    }
