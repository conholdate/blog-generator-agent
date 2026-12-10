"""
Deterministic title rules for generated topics (audit C1).

Moved verbatim out of KeywordResearchAgent.generate_topics, where they were
nested closures, so each rule can be tested on its own. Values the closures
used to capture (platform label, product, seed topic) are now explicit
parameters. Behaviour is unchanged.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional

from .normalization import (
    KeywordRefiner,
    contains_platform_variant,
    normalize_product_short_name,
    platform_base_display,
    platform_variant_pattern,
)
from .rule_stats import tracks_changes


refiner = KeywordRefiner()


@tracks_changes
def rewrite_nested_platform_phrase(text: str, platform_label: Optional[str]) -> str:
    out = " ".join((text or "").strip().split())
    pl = (platform_label or "").strip()
    if not out or not pl:
        return out

    platform_pattern = platform_variant_pattern(pl) or re.escape(pl)
    out = re.sub(
        rf"(?i)\bin\s+([^,:;()]+?)\s+in\s+{platform_pattern}\b",
        lambda m: f"in {m.group(1).strip()} using {pl}",
        out,
    )
    return re.sub(r"\s{2,}", " ", out).strip(" -,:;")


def platform_suffix_phrase(text: str, platform_label: Optional[str]) -> str:
    pl = (platform_label or "").strip()
    if not pl:
        return ""

    base = " ".join((text or "").strip().split())
    if not base:
        return f"in {pl}"

    nested_candidate = f"{base} in {pl}"
    rewritten = rewrite_nested_platform_phrase(nested_candidate, pl)
    if rewritten != nested_candidate and rewritten.startswith(base):
        suffix = rewritten[len(base):].strip()
        if suffix:
            return suffix
    return f"in {pl}"


def dedupe_keep_order(items: Iterable[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        value = " ".join((item or "").strip().split())
        key = value.lower()
        if not value or key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def product_variants(product: str) -> List[str]:
    """
    Generate common textual variants of a product name for matching/removal.
    Example: "Aspose.Cells Cloud" -> ["Aspose.Cells Cloud", "Aspose Cells Cloud",
    "Aspose.Cells", "Aspose Cells", "aspose.cells", ...]

    Only the full and the short product name count. The bare last token
    ("Cells", "PDF", "HTML", "Cloud", "Total") used to count as well, which
    made every keyword mentioning that word look like a product mention: for
    Aspose.PDF all keywords containing "pdf" were dropped, and for any
    "... Cloud" product all keywords containing "cloud".
    """
    p = (product or "").strip()
    if not p:
        return []

    variants = set()
    for name in {p, normalize_product_short_name(p)}:
        name = (name or "").strip()
        if not name:
            continue
        variants.add(name)
        # Normalize separators: dot <-> space
        variants.add(name.replace(".", " "))
        variants.add(name.replace(" ", "."))

    # Add lowercase variants as well (for matching)
    out = set()
    for v in variants:
        v = v.strip()
        if not v:
            continue
        out.add(v)
        out.add(v.lower())

    # Prefer longer variants first for removal (avoid removing "Cells" too early)
    return sorted(out, key=len, reverse=True)


def safe_product_title_variants(prod: str) -> List[str]:
    """
    Only variants that represent the full product name, not the last token.
    Example: Aspose.HTML -> ['Aspose.HTML', 'Aspose HTML', lowercase variants]
    """
    p = (prod or "").strip()
    if not p:
        return []
    base = {p, p.replace(".", " "), p.replace(" ", ".")}
    out = set()
    for v in base:
        if v.strip():
            out.add(v.strip())
            out.add(v.strip().lower())
    return sorted(out, key=len, reverse=True)


def contains_product(title: str, product_variants: List[str]) -> bool:
    t = (title or "").strip()
    if not t:
        return False
    for v in product_variants:
        if not v:
            continue
        # word-boundary-ish match, but allow dots
        pat = rf"(?i)(?<!\w){re.escape(v)}(?!\w)"
        if re.search(pat, t):
            return True
    return False


def keyword_intent_key(text: str) -> str:
    s = " ".join((text or "").strip().split()).lower()
    s = re.sub(r"(?i)^(tutorial|guide|example|examples|code sample|sample)\s*:\s*", "", s)
    s = re.sub(r"(?i)\b(how to|tutorial|guide|example|examples|code sample|sample)\b", " ", s)
    s = re.sub(r"[^a-z0-9.+#]+", " ", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


@tracks_changes
def ensure_product_in_title(title: str, product: str) -> str:
    """
    Ensure product appears in title. If missing, append 'with <product>'.
    (Avoid parentheses because they blow up title length and look spammy.)
    """
    t = (title or "").strip()
    p = (product or "").strip()
    if not t or not p:
        return t

    variants = product_variants(p)
    if contains_product(t, variants):
        return t

    return f"{t} with {p}"


@tracks_changes
def remove_product_safely(title: str, prod: str) -> str:
    t = (title or "").strip()
    if not t or not prod:
        return t
    variants = safe_product_title_variants(prod)
    out = t
    for v in variants:
        # Remove "with/using/via <product>" together, so "Convert HTML with
        # Aspose.HTML" doesn't end up as "Convert HTML with".
        pat = rf"(?i)(?:\b(?:with|using|via)\s+)?(?<!\w){re.escape(v)}(?!\w)"
        out = re.sub(pat, "", out)
    out = re.sub(r"\(\s*\)", "", out)
    out = re.sub(r"\[\s*\]", "", out)
    out = re.sub(r"\s{2,}", " ", out).strip()
    out = out.strip(" -ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â,:;")
    return out


@tracks_changes
def collapse_duplicate_platform_phrases(text: str, platform_value: Optional[str]) -> str:
    s = " ".join((text or "").strip().split())
    if not s or not platform_value:
        return s

    canonical = platform_value.strip()
    canonical_pattern = platform_variant_pattern(canonical) or re.escape(canonical)
    base = platform_base_display(canonical)
    prep = r"(?:with|via|using|for|in)"

    s = re.sub(
        rf"(?i)\b{prep}\s+{canonical_pattern}\s+{prep}\s+{canonical_pattern}\b",
        f"in {canonical}",
        s,
    )
    if base and base != canonical:
        s = re.sub(
            rf"(?i)\b{prep}\s+{re.escape(base)}\s+{prep}\s+{re.escape(canonical)}\b",
            f"in {canonical}",
            s,
        )
        s = re.sub(
            rf"(?i)\b{prep}\s+{re.escape(base)}\b(?=.*\b(?:in|via)\s+{re.escape(canonical)}\b)",
            "",
            s,
            count=1,
        )

    s = re.sub(r"\s{2,}", " ", s).strip(" -,:;")
    return s


def stable_idx(cluster_id: object, kw: str) -> int:
    seed = f"{cluster_id}::{kw}"
    h = 0
    for ch in seed:
        h = (h * 33 + ord(ch)) % 10_000_000
    return h % 3


def build_title_from_primary(primary_keyword: str, cluster_id: object, platform_label: Optional[str]) -> str:
    MIN_LEN = 40
    MAX_LEN = 60

    kw = " ".join((primary_keyword or "").strip().split())
    if not kw:
        return ""

    kw_low = kw.lower()
    kw_has_platform = contains_platform_variant(kw, platform_label)
    idx = stable_idx(cluster_id, kw)

    def _clean(s: str) -> str:
        s = re.sub(r"\s{2,}", " ", (s or "").strip())
        return s.strip(" -ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â,:;")

    def _in_range(s: str) -> bool:
        return MIN_LEN <= len(s) <= MAX_LEN

    def _action_title_candidates(keyword: str, has_platform: bool) -> List[str]:
        if platform_label:
            platform_suffix = platform_suffix_phrase(keyword, platform_label)
            if has_platform:
                return [
                    f"How to {keyword}",
                    f"{keyword}: A Complete Tutorial",
                    keyword,
                ]
            return [
                f"How to {keyword} {platform_suffix}",
                f"{keyword}: A Complete Tutorial {platform_suffix}",
                f"{keyword} {platform_suffix}",
            ]
        return [
            f"How to {keyword}",
            f"{keyword}: A Complete Tutorial",
            keyword,
        ]

    # Detect if keyword is already phrased as an action ("Convert ...", "Create ...", etc.)
    verb_prefixes = (
        "convert ", "create ", "generate ", "merge ", "split ", "compress ",
        "extract ", "edit ", "render ", "export ", "import ", "watermark ",
        "sign ", "ocr ",
    )
    action_intent_re = re.compile(
        r"(?i)\b(convert|create|generate|merge|split|compress|extract|edit|render|export|import|watermark|sign|ocr|update|delete|remove|add|insert|replace|modify)\b"
    )
    if platform_label:
        if kw_low.startswith("how to "):
            platform_suffix = platform_suffix_phrase(kw, platform_label)
            candidates = [
                kw if kw_has_platform else f"{kw} {platform_suffix}",
                f"{kw}: A Complete Tutorial" if kw_has_platform else f"{kw}: A Complete Tutorial {platform_suffix}",
                f"{kw} Guide" if kw_has_platform else f"{kw} Guide {platform_suffix}",
            ]
        elif kw_low.startswith(verb_prefixes):
            candidates = _action_title_candidates(kw, kw_has_platform)
        else:
            if action_intent_re.search(kw):
                candidates = _action_title_candidates(kw, kw_has_platform)
            else:
                # Noun phrase keywords like "HTML to PDF Converter"
                platform_suffix = platform_suffix_phrase(kw, platform_label)
                candidates = [
                    kw if kw_has_platform else f"{kw} {platform_suffix}",
                    f"{kw}: A Complete Tutorial" if kw_has_platform else f"{kw}: A Complete Tutorial {platform_suffix}",
                    f"How to Convert {kw}" if kw_has_platform else f"How to Convert {kw} {platform_suffix}",
                ]
    else:
        if kw_low.startswith("how to "):
            candidates = [
                kw,
                f"{kw}: A Complete Tutorial",
                f"{kw} Guide",
            ]
        elif kw_low.startswith(verb_prefixes):
            candidates = _action_title_candidates(kw, False)
        else:
            if action_intent_re.search(kw):
                candidates = _action_title_candidates(kw, False)
            else:
                candidates = [
                    kw,
                    f"{kw}: A Complete Tutorial",
                    f"How to Convert {kw}",
                ]
    candidates = [_clean(c) for c in candidates]

    preferred = candidates[idx]
    if _in_range(preferred) and kw in preferred:
        return preferred

    in_range = [c for c in candidates if _in_range(c) and kw in c]
    if in_range:
        target = (MIN_LEN + MAX_LEN) // 2
        return min(in_range, key=lambda x: abs(len(x) - target))

    # Fallback shortening while preserving kw verbatim
    title = preferred
    title = re.sub(r"(?i)\s*:?\s*a\s+complete\s+tutorial\b", "", title)
    title = re.sub(r"(?i)\s*:?\s*tutorial\b", "", title)
    title = re.sub(r"(?i)\s*:?\s*guide\b", "", title)
    title = _clean(title)

    if len(title) > MAX_LEN:
        title = candidates[0]

    if len(title) > MAX_LEN:
        title = kw if kw_has_platform else (_clean(f"{kw} {platform_suffix_phrase(kw, platform_label)}") if platform_label else kw)

    if len(title) < MIN_LEN:
        pad = " Guide"
        if len(title) + len(pad) <= MAX_LEN:
            title = _clean(title + pad)

    if kw not in title:
        title = kw if kw_has_platform else (_clean(f"{kw} {platform_suffix_phrase(kw, platform_label)}") if platform_label else kw)

    return title


@tracks_changes
def normalize_title(
        title: str,
        primary_keyword: str,
        platform_label: Optional[str],
        product: str,
        include_product_in_title: bool,
        min_len: Optional[int] = None,
        max_len: Optional[int] = None
) -> str:
    t = " ".join((title or "").strip().split())
    kw = " ".join((primary_keyword or "").strip().split())
    pl = (platform_label or "").strip()
    prod = (product or "").strip()

    if not t:
        return t

    # 1) Fix spacing: "JPG:a" -> "JPG: a"
    t = re.sub(r"\s*:\s*", ": ", t)
    # Normalize Step-by-Step variations in TITLES too (not only outlines)
    t = re.sub(r"(?i)\bstep\s*-\s*by\s*-\s*step\b", "Step-by-Step", t)
    t = re.sub(r"(?i)\bstep\s+by\s+step\b", "Step-by-Step", t)

    # Ban "Libraries" phrasing in titles (preferred: "Using C#")
    t = re.sub(r"(?i)\busing\s+c#\s+libraries\b", "Using C#", t)
    t = re.sub(r"(?i)\bc#\s+libraries\b", "C#", t)

    # 2) Remove any parenthetical suffixes like "(GroupDocs.Conversion Cloud)"
    # (keeps the left part, which typically contains keyword)
    t = re.sub(r"\s*\([^)]*\)\s*$", "", t).strip()
    t = collapse_duplicate_platform_phrases(t, pl)

    # Clean malformed platform/preposition fragments like ".NET with in .NET"
    if pl:
        platform_token_pattern = platform_variant_pattern(pl) or re.escape(pl)
        platform_base = platform_base_display(pl)
        if platform_base and platform_base != pl:
            t = re.sub(
                rf"(?i)\b(?:with|via|using|for|in)\s+{re.escape(platform_base)}\s+(?:in|via)\s+{re.escape(pl)}\b",
                f"in {pl}",
                t,
            ).strip()
            t = re.sub(
                rf"(?i)\b{re.escape(platform_base)}\s+(?:in|via)\s+{re.escape(pl)}\b",
                pl,
                t,
            ).strip()

        t = re.sub(
            rf"(?i)\s+{platform_token_pattern}\s+(?:with|via|using|for|in)\s+in\s+{re.escape(pl)}\b",
            f" in {pl}",
            t,
        ).strip()
        t = re.sub(
            rf"(?i)\b(?:with|via|using|for)\s+in\s+{re.escape(pl)}\b",
            f"in {pl}",
            t,
        ).strip()
        t = re.sub(
            rf"(?i)\s+{platform_token_pattern}\s+(?:with|via|using|for|in)\b",
            "",
            t,
        ).strip()
        t = re.sub(r"\s{2,}", " ", t).strip(" -â€“â€”,:; ")

    # 3) Enforce platform label, with a .NET/C# exception:
    # If title already specifies C#, prefer "Using C#" (no trailing "in .NET").
    if pl:
        has_csharp = bool(re.search(r"(?i)\bC#\b", t))
        has_platform_already = contains_platform_variant(t, pl)
        platform_suffix = platform_suffix_phrase(t, pl)

        if pl == ".NET" and has_csharp:
            # Remove a trailing "in .NET" if present
            t = re.sub(r"(?i)\s*\bin\s+\.net\s*$", "", t).strip()
        else:
            # Normal enforcement for other cases/platforms
            t = re.sub(rf"(?i)\s+(?:in|via)\s+{re.escape(pl)}\s+(?:in|via)\s+{re.escape(pl)}\b", f" in {pl}", t).strip()
            t = re.sub(r"(?i)\bin\s+[A-Za-z0-9\.\+#/ ]+$", f"in {pl}", t).strip()
            t = rewrite_nested_platform_phrase(t, pl)
            if not has_platform_already and not contains_platform_variant(t, pl):
                t = f"{t} {platform_suffix}".strip()

    # 4) Product mode (title only)
    if not include_product_in_title and prod:
        # Remove only the full product name variants, not tokens like "HTML"
        variants = {prod, prod.replace(".", " "), prod.replace(" ", ".")}
        for v in sorted(variants, key=len, reverse=True):
            t = re.sub(rf"(?i)(?:\b(?:with|using|via)\s+)?(?<!\w){re.escape(v)}(?!\w)", "", t)
        t = re.sub(r"\s{2,}", " ", t).strip(" -ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â,:; ")
    elif prod:
        variants = safe_product_title_variants(prod)
        for v in variants:
            t = re.sub(
                rf"(?i)(?<!\w){re.escape(v)}(?!\w)",
                prod,
                t,
            )
            t = re.sub(rf"(?i)([A-Za-z0-9])(?={re.escape(v)})", r"\1 ", t)
            if pl:
                t = re.sub(
                    rf"(?i)\s+{re.escape(v)}\s+in\s+{re.escape(pl)}$",
                    f" in {pl}",
                    t,
                )
            t = re.sub(
                rf"(?i)(?<!\w){re.escape(v)}(?!\w)\s+(?<!\w){re.escape(v)}(?!\w)",
                prod,
                t,
            )
        t = collapse_duplicate_platform_phrases(t, pl)

    # 5) Length clamp (40ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“60): remove filler first, keep kw verbatim
    def _clean(x: str) -> str:
        return re.sub(r"\s{2,}", " ", x).strip(" -ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â,:; ")

    if pl:
        platform_suffix = platform_suffix_phrase(kw, pl) if kw else f"in {pl}"
        t = re.sub(
            rf"(?i)\b(?:in|for|via|using|with)\s+{re.escape(pl)}\s+"
            rf"(?:in|for|via|using|with)\s+{re.escape(pl)}\b",
            f"in {pl}",
            t,
        ).strip()
        t = rewrite_nested_platform_phrase(t, pl)

    action_lead_re = re.compile(
        r"(?i)^(convert|create|generate|merge|split|compress|extract|edit|render|export|import|watermark|sign|ocr|update|delete|remove|add|insert|replace|modify)\b"
    )
    if kw and action_lead_re.search(kw):
        simple_title = kw if (not pl or contains_platform_variant(kw, pl)) else _clean(f"{kw} {platform_suffix}")
        if re.search(r"(?i)\b(how to|guide|tutorial)\b", t):
            t = simple_title
        elif not include_product_in_title and prod and contains_product(t, product_variants(prod)):
            t = simple_title

    t = refiner.to_title_case(t)
    t = _clean(t)

    # If too long, drop "A Complete Tutorial" phrase (case-insensitive)
    if len(t) > max_len:
        t2 = re.sub(r"(?i):?\s*a\s+complete\s+tutorial\b", "", t).strip()
        t2 = _clean(t2)
        # keep only if it still contains kw verbatim (if kw is expected)
        if (not kw) or (kw and kw in t2):
            t = t2

    # If still too long, prefer shortest core: "<kw> in <pl>"
    if len(t) > max_len and kw and pl:
        core = _clean(f"{kw} {platform_suffix}")
        t = core

    # If still too long (very long kw), last resort: keep kw + platform even if > max
    if max_len is not None and len(t) > max_len:
        if len(t) > max_len and kw:
            t = _clean(f"{kw} {platform_suffix}") if pl else kw

    # If too short, add a short suffix (if room)
    if min_len is not None and len(t) < min_len:
        if len(t) < min_len:
            if kw and action_lead_re.search(kw):
                action_fallback = kw if (not pl or contains_platform_variant(kw, pl)) else _clean(f"{kw} {platform_suffix}")
                if not re.search(r"(?i)^how to\b", action_fallback):
                    how_to_title = _clean(f"How to {action_fallback}")
                    if len(how_to_title) <= max_len:
                        t = how_to_title
            if len(t) < min_len:
                suffix = " Guide"
                if len(t) + len(suffix) <= max_len:
                    t = _clean(t + suffix)

    return t
