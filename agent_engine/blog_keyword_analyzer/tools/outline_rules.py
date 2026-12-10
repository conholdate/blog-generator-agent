"""
Deterministic outline rules for generated topics (audit C1).

Moved verbatim out of KeywordResearchAgent.generate_topics, where they were
nested closures. Values the closures used to capture (library name,
platform label, product) are now explicit parameters. Behaviour is unchanged.
"""

from __future__ import annotations

import re
from typing import Any, List, Optional

from .normalization import KeywordRefiner, contains_platform_variant, platform_variant_pattern
from .title_rules import (
    collapse_duplicate_platform_phrases,
    platform_suffix_phrase,
    rewrite_nested_platform_phrase,
    safe_product_title_variants,
)
from .rule_stats import tracks_changes


refiner = KeywordRefiner()


@tracks_changes
def collapse_duplicate_words(text: str) -> str:
    parts = " ".join((text or "").strip().split()).split(" ")
    if not parts:
        return ""
    out: List[str] = []
    for part in parts:
        if out and out[-1].lower() == part.lower():
            continue
        out.append(part)
    return " ".join(out).strip()


@tracks_changes
def dedupe_outline_product_mentions(text: str, library_name: str) -> str:
    s = " ".join((text or "").strip().split())
    if not s or not library_name:
        return s

    full_variants = safe_product_title_variants(library_name)
    reduced_variants = set()
    for v in full_variants:
        candidates = {
            re.sub(r"(?i)\s+(sdk|api)\s*$", "", v).strip(),
            re.sub(r"(?i)\s+(cloud\s+sdk|cloud\s+api)\s*$", "", v).strip(),
        }
        for candidate in candidates:
            if candidate and candidate.lower() != library_name.lower():
                reduced_variants.add(candidate)

    for full in full_variants:
        pat = rf"(?i)(?<!\w){re.escape(full)}(?!\w)\s+(?<!\w){re.escape(full)}(?!\w)"
        s = re.sub(pat, library_name, s)

    for reduced in sorted(reduced_variants, key=len, reverse=True):
        pat = rf"(?i)(?<!\w){re.escape(reduced)}(?!\w)\s+(?<!\w){re.escape(library_name)}(?!\w)"
        s = re.sub(pat, library_name, s)

    return re.sub(r"\s{2,}", " ", s).strip()


def outline_semantic_key(text: str, library_name: str, platform_label: Optional[str]) -> str:
    s = " ".join((text or "").strip().split()).lower()
    if not s:
        return ""
    for token in sorted(safe_product_title_variants(library_name), key=len, reverse=True):
        s = re.sub(rf"(?i)(?<!\w){re.escape(token)}(?!\w)", " ", s)
    if platform_label:
        pattern = platform_variant_pattern(platform_label)
        if pattern:
            s = re.sub(rf"(?i)\b(?:in|for|with|via|using)\s+{pattern}\b", " ", s)
            s = re.sub(rf"(?i)\b{pattern}\b", " ", s)
    s = re.sub(r"(?i)\bstep\s*-\s*by\s*-\s*step\b", "implementation", s)
    s = re.sub(r"(?i)\bfeatures?\b", "feature", s)
    s = re.sub(r"(?i)\bsetup\b", "installation", s)
    s = re.sub(r"(?i)\busing\b", "use", s)
    s = re.sub(r"(?i)\bimplementation\b", "implement", s)
    s = re.sub(r"(?i)\bfor this task\b", " ", s)
    s = re.sub(r"[^a-z0-9+#]+", " ", s)
    stop = {
        "a", "an", "and", "for", "in", "of", "the", "to", "with", "via", "using",
        "use", "that", "this", "task",
    }
    tokens = [tok for tok in s.split() if tok and tok not in stop]
    return " ".join(tokens)


@tracks_changes
def normalize_outline_items(items: Any, library_name: str, platform_label: Optional[str]) -> List[str]:
    if not isinstance(items, list):
        return []
    fixed: List[str] = []
    for s in items:
        if not isinstance(s, str):
            continue
        s2 = " ".join(s.strip().split())
        s2 = re.sub(r"(?i)\bthe\s+sdk\b", library_name, s2)
        s2 = re.sub(r"(?i)\bsdk\b", library_name, s2)
        s2 = re.sub(r"(?i)\bthe\s+library\b", library_name, s2)
        s2 = re.sub(r"(?i)\bthis\s+library\b", library_name, s2)
        s2 = re.sub(r"(?i)\bstep\s*-\s*by\s*-\s*step\b", "Step-by-Step", s2)
        s2 = re.sub(r"(?i)\bstep\s*by\s*step\b", "Step-by-Step", s2)
        s2 = re.sub(
            rf"(?i)^Using\s+{re.escape(library_name)}\s+in\s+{re.escape(platform_label or '')}$",
            f"Using {library_name} with {platform_label}" if platform_label else f"Using {library_name}",
            s2,
        )

        # NEW: enforce spacing after colon (fixes "Step-by-Step:Save" -> "Step-by-Step: Save")
        s2 = re.sub(r"\s*:\s*", ": ", s2)
        s2 = dedupe_outline_product_mentions(s2, library_name)
        s2 = collapse_duplicate_platform_phrases(s2, platform_label)
        s2 = rewrite_nested_platform_phrase(s2, platform_label)
        s2 = collapse_duplicate_words(s2)

        # NEW: collapse any double spaces introduced
        s2 = re.sub(r"\s{2,}", " ", s2).strip()
        if re.search(r"(?i)\buse\s+cases?\b", s2):
            continue
        fixed.append(s2)
    return fixed


def outline_topic_lead(primary_kw: str, library_name: str, platform_label: Optional[str]) -> str:
    kw = " ".join((primary_kw or "").strip().split())
    if not kw:
        return (
            f"Using {library_name} with {platform_label}"
            if platform_label
            else f"Using {library_name}"
        )

    lead = kw
    if platform_label and not contains_platform_variant(lead, platform_label):
        lead = f"{lead} {platform_suffix_phrase(lead, platform_label)}".strip()
    lead = rewrite_nested_platform_phrase(lead, platform_label)
    lead = f"{lead} with {library_name}".strip()
    lead = collapse_duplicate_words(lead)
    return refiner.to_sentence_case(lead)


def force_first4_outline(
        outline: List[str],
        primary_kw: str,
        library_name: str,
        platform_label: Optional[str],
) -> List[str]:
    if platform_label:
        base = [
            outline_topic_lead(primary_kw, library_name, platform_label),
            f"{library_name} features that matter for this task",
            f"Installation and Setup in {platform_label}",
            f"Step-by-Step Implementation in {platform_label}",
        ]
    else:
        base = [
            outline_topic_lead(primary_kw, library_name, platform_label),
            f"{library_name} features that matter for this task",
            "Installation and Setup",
            "Step-by-Step Implementation",
        ]
    base = [collapse_duplicate_words(s) for s in base]
    base_keys = {outline_semantic_key(s, library_name, platform_label) for s in base}
    rest = outline[4:] if len(outline) > 4 else []
    filtered_rest: List[str] = []
    seen_keys = set(base_keys)
    for item in rest:
        cleaned = collapse_duplicate_words(item)
        key = outline_semantic_key(cleaned, library_name, platform_label)
        if not cleaned or not key or key in seen_keys:
            continue
        filtered_rest.append(cleaned)
        seen_keys.add(key)
    outline2 = base + filtered_rest

    fillers = [
        "Configuration options and output quality",
        "Handling CSS, fonts, images, and layout fidelity",
        "Pagination, headers, footers, and page size control",
        "Batch processing and performance tuning",
        "Working with URLs, local files, and streams",
        "Error handling and troubleshooting",
        "Testing, validation, and regression checks",
        "Security, sandboxing, and safe inputs",
    ]
    seen = set(x.lower() for x in outline2)
    for f in fillers:
        if len(outline2) >= 6:
            break
        if f.lower() not in seen:
            outline2.append(f)
            seen.add(f.lower())

    return outline2[:10]


def default_target_persona(platform_label: Optional[str]) -> str:
    if platform_label:
        return f"{platform_label} developers"
    return "Software developers"


def default_angle(primary_kw: str, product: str, platform_label: Optional[str]) -> str:
    kw = " ".join((primary_kw or "").strip().split())
    if not kw:
        return f"Practical developer guide for {product}"
    if platform_label:
        return f"How to {kw.lower()} with {product} in {platform_label}"
    return f"How to {kw.lower()} with {product}"
