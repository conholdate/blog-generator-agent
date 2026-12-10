from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, ClassVar, Dict, List, Optional

from openai import BadRequestError, OpenAI

from ..config import llm_client_kwargs, settings
from ..prompt_loader import render_prompt
from agent_engine.blog_keyword_analyzer.tools.normalization import (
    KeywordRefiner,
    canonical_platform_label,
    contains_platform_variant,
    platform_variant_pattern,
    seo_platform_label,
    strip_platform_mentions,
)
from ..schemas import Cluster, TopicIdea
from ..tools.metrics import RunMetrics
from ..tools.keyword_analysis import analyze_keywords
from ..tools import keyword_rules, outline_rules, title_rules
from ..tools.llm_topic_payload import validate_topic_items
from ..tools.rule_stats import collect_rule_stats
from ..tools.rule_stats import summarize as summarize_rule_stats
from ..tools.seo_title_polisher import SeoTitlePolishRequest, polish_title
from ..tools.topic_acceptance import finalize_topic_acceptance, optimize_primary_keyword

logger = logging.getLogger(__name__)
refiner = KeywordRefiner()


class KeywordResearchAgent:
    """
    Agent responsible for turning scored clusters into topic ideas via LLM.

    Responsibilities:
      - Take clustered + scored keyword data
      - Apply platform / language constraints
      - Respect existing topics to avoid duplication
      - Call LLM and parse a strict JSON response into TopicIdea objects
    """

    def __init__(
            self,
            model: str | None = None,
            prompt_name: str = "keyword_research_system.txt",
    ) -> None:
        """
        Initialize the agent and choose which model / backend to use.
        """
        self.model = (model or "").strip() or settings.PROFESSIONALIZE_LLM_MODEL
        self.prompt_name = prompt_name

        client_kwargs = llm_client_kwargs()
        logger.info(
            "Initializing KeywordResearchAgent with custom LLM backend: "
            "base_url=%s model=%s timeout=%ss max_retries=%s",
            client_kwargs["base_url"],
            self.model,
            client_kwargs["timeout"],
            client_kwargs["max_retries"],
        )

        try:
            self.client = OpenAI(**client_kwargs)
        except Exception as e:
            # Fail here with the real cause instead of a later, misleading
            # AttributeError on self.client at the first LLM call.
            logger.error("Failed to initialize LLM client: %s", e)
            raise RuntimeError(f"Failed to initialize LLM client: {e}") from e

        self._last_finish_reason: Optional[str] = None

    # (base_url, model) pairs whose gateway rejected or mishandled JSON mode in
    # this process. Shared across instances so one probe covers the whole run.
    _json_mode_unsupported: ClassVar[set[tuple[str, str]]] = set()

    def _json_mode_key(self) -> tuple[str, str]:
        return (str(getattr(self.client, "base_url", "") or ""), self.model)

    def _json_mode_setting(self) -> str:
        mode = str(settings.LLM_JSON_MODE or "auto").strip().lower()
        return mode if mode in {"auto", "on", "off"} else "auto"

    def _json_mode_enabled(self) -> bool:
        mode = self._json_mode_setting()
        if mode == "off":
            return False
        if mode == "on":
            return True
        return self._json_mode_key() not in self._json_mode_unsupported

    def _disable_json_mode(self, reason: str, metrics: Optional[RunMetrics]) -> None:
        if self._json_mode_setting() != "auto":
            return
        self._json_mode_unsupported.add(self._json_mode_key())
        logger.warning("Disabling LLM JSON mode for model=%s for the rest of this run: %s", self.model, reason)
        if metrics is not None:
            metrics.add_event("llm_json_mode_disabled", reason, model=self.model)

    def _render_system_prompt(
            self,
            *,
            seed_topic_clean: str,
            platform_label: Optional[str],
            include_product_in_title: bool,
            product: str,
            outline_library_name: str,
    ) -> str:
        seed_topic_rules = ""
        if seed_topic_clean:
            seed_topic_rules = (
                "SEED TOPIC RULES\n"
                f"- Seed topic is '{seed_topic_clean}'.\n"
                "- Return EXACTLY 1 topic.\n"
                "- Keep the topic tightly aligned to the seed topic, not an adjacent or broader area.\n"
                "- Choose the most relevant primary_keyword for the seed topic.\n"
                "- Supporting keywords must be directly relevant variations of the same seed topic.\n"
                "- Do NOT narrow a multi-action seed topic into a single-action subtopic.\n"
                "- Do NOT introduce extra scope like batch, bulk, multiple sheets, or automation unless the seed topic explicitly asks for it.\n"
            )

        platform_rules = "- No platform constraint.\n"
        if platform_label:
            platform_rules = (
                f"- Target platform is '{platform_label}'.\n"
                f"- '{platform_label}' MUST appear in EVERY title.\n"
                "- Do NOT mention other platforms.\n"
                f"- If a title or heading already contains an 'in <target>' phrase like 'in Excel', express the platform as 'using {platform_label}' or 'with {platform_label}', not a second 'in {platform_label}'.\n"
            )

        if include_product_in_title:
            product_title_rule = f"- The product name '{product}' MUST appear in EVERY title."
        else:
            product_title_rule = f"- The product name '{product}' MUST NOT appear in ANY title."

        if platform_label:
            outline_structure = (
                "- Outline MUST be 6-10 items.\n"
                "- First 4 items MUST follow this structure:\n"
                f"  1) A topic-led H2 based on the primary keyword, with the library mentioned naturally, e.g. '<primary keyword> with {outline_library_name}'\n"
                f"  2) '{outline_library_name} features that matter for this task'\n"
                f"  3) 'Installation and setup in {platform_label}'\n"
                f"  4) 'Step-by-step implementation in {platform_label}'\n"
                "- Then append 2-6 practical SEO sections (config, performance, troubleshooting, etc.)."
            )
        else:
            outline_structure = (
                "- Outline MUST be 6-10 items.\n"
                "- First 4 items MUST follow this structure:\n"
                f"  1) A topic-led H2 based on the primary keyword, with the library mentioned naturally, e.g. '<primary keyword> with {outline_library_name}'\n"
                f"  2) '{outline_library_name} features that matter for this task'\n"
                "  3) 'Installation and setup'\n"
                "  4) 'Step-by-step implementation'\n"
                "- Then append 2-6 practical SEO sections."
            )

        return render_prompt(
            self.prompt_name,
            seed_topic_rules=seed_topic_rules,
            platform_rules=platform_rules,
            product_title_rule=product_title_rule,
            outline_library_name=outline_library_name,
            outline_structure=outline_structure,
        )

    @staticmethod
    def _extract_json_block(text: str) -> str | None:
        """
        Try to rescue a JSON object from a response that may contain
        extra text or markdown fences.

        This is used as a fallback when direct json.loads() fails.
        """
        text = text.strip()

        # Remove common markdown fences like ```json ... ```
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z0-9]*\s*", "", text)
            text = text.rstrip("`").strip()

        # Greedy match the first {...} block
        match = re.search(r"\{[\s\S]*\}", text)
        if match:
            return match.group(0)
        return None

    @staticmethod
    def _preview_llm_output(text: str, limit: int = 500) -> str:
        preview = re.sub(r"\s+", " ", (text or "").strip())
        if len(preview) > limit:
            return preview[:limit] + "..."
        return preview

    @staticmethod
    def _parse_topics_payload(text: str) -> Dict[str, Any] | None:
        """
        Parse the topic-generation response into the expected top-level object.

        Some OpenAI-compatible backends ignore JSON-only instructions on the
        first pass. Accept the normal object shape, fenced JSON, JSON embedded
        in prose, and a bare topics array as a conservative fallback.
        """
        txt = (text or "").strip()
        if not txt:
            return None

        if txt.startswith("```"):
            txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
            txt = re.sub(r"\s*```$", "", txt).strip()

        candidates = [txt]
        json_block = KeywordResearchAgent._extract_json_block(txt)
        if json_block and json_block not in candidates:
            candidates.append(json_block)

        list_match = re.search(r"\[[\s\S]*\]", txt)
        if list_match:
            list_block = list_match.group(0).strip()
            if list_block not in candidates:
                candidates.append(list_block)

        for candidate in candidates:
            try:
                parsed: Any = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"topics": parsed}
        return None

    def _call_topic_llm(
            self,
            request_kwargs: Dict[str, Any],
            *,
            metrics: Optional[RunMetrics],
            attempt_label: str,
    ) -> str:
        logger.info("Calling LLM to generate topics%s...", attempt_label)
        t0 = time.perf_counter()
        try:
            resp = self.client.chat.completions.create(**request_kwargs)
        except BadRequestError as exc:
            # Gateways that don't implement response_format answer 400. In
            # auto mode, remember that and repeat the call without it.
            if "response_format" not in request_kwargs or self._json_mode_setting() != "auto":
                raise
            self._disable_json_mode(f"gateway rejected response_format: {exc}", metrics)
            request_kwargs = {k: v for k, v in request_kwargs.items() if k != "response_format"}
            t0 = time.perf_counter()
            resp = self.client.chat.completions.create(**request_kwargs)
        dt = time.perf_counter() - t0
        logger.info("LLM call%s completed in %.3f seconds", attempt_label, dt)

        usage = getattr(resp, "usage", None)
        if metrics is not None:
            metrics.record_llm_usage(
                duration_seconds=dt,
                prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                requests=1,
            )

        choice = resp.choices[0]
        self._last_finish_reason = getattr(choice, "finish_reason", None)
        if self._last_finish_reason == "length":
            logger.warning(
                "LLM response%s hit max_tokens=%s and was cut off; raise LLM_TOPIC_MAX_TOKENS/"
                "LLM_SEED_TOPIC_MAX_TOKENS if this repeats.",
                attempt_label,
                request_kwargs.get("max_tokens"),
            )
            if metrics is not None:
                metrics.llm_truncated_responses += 1

        txt = choice.message.content or ""
        logger.debug("Raw LLM response%s (truncated to 1200 chars): %s", attempt_label, txt[:1200])
        return txt

    _rewrite_nested_platform_phrase = staticmethod(title_rules.rewrite_nested_platform_phrase)

    def _platform_suffix_phrase(self, text: str, platform_label: Optional[str]) -> str:
        return title_rules.platform_suffix_phrase(text, platform_label)

    @staticmethod
    def _platform_label(fw: Optional[str]) -> Optional[str]:
        return seo_platform_label(fw) or canonical_platform_label(fw) or None

    @staticmethod
    def _cluster_is_serp_derived(cluster: Cluster) -> bool:
        return any((m.source or "").lower() == "serpapi" for m in cluster.members)

    _dedupe_keep_order = staticmethod(title_rules.dedupe_keep_order)


    _product_variants = staticmethod(title_rules.product_variants)

    _full_product_variants = staticmethod(title_rules.safe_product_title_variants)

    @staticmethod
    def _brand_variants(brand: str) -> List[str]:
        b = (brand or "").strip()
        if not b:
            return []
        variants = {b, b.replace(".", " "), b.replace(" ", ".")}
        tokens = [t for t in re.split(r"[.\s/\\_-]+", b) if t]
        if tokens:
            variants.add(tokens[-1])
        out = set()
        for v in variants:
            if v.strip():
                out.add(v.strip())
                out.add(v.strip().lower())
        return sorted(out, key=len, reverse=True)

    def _analyze_serp_keyword(
            self,
            keyword: str,
            *,
            brand: str,
            product: str,
            platform_label: Optional[str],
    ) -> str:
        s = " ".join((keyword or "").strip().split())
        if not s:
            return ""

        def _strip_platform_tokens(text: str, pl: Optional[str]) -> str:
            return strip_platform_mentions(text, pl)

        out = s
        removable_terms = self._full_product_variants(product) + self._brand_variants(brand)
        for term in removable_terms:
            out = re.sub(rf"(?i)(?<!\w){re.escape(term)}(?!\w)", " ", out)

        replacements = [
            (r"(?i)\bcloud\s+sdk\b", " "),
            (r"(?i)\bsdk\b", " "),
            (r"(?i)\bcloud\b", " "),
            (r"(?i)\bapi\b", " "),
            (r"(?i)\b(code\s+sample|sample|example|examples|tutorial|guide)\b", " "),
            (r"(?i)\bhow\s+to\b", " "),
            (r"(?i)\busing\b", " "),
            (r"(?i)\bvia\b", " "),
            (r"(?i)\bwith\b", " "),
            (r"(?i)\bfor\s+developers\b", " "),
            (r"(?i)\bdevelopers?\b", " "),
            (r"(?i)\bafter\s+update\b", "after editing"),
            (r"(?i)\bsave\s+changes\s+to\b", "save edited"),
            (r"(?i)\brender\s+(pptx|ppt)\s+slides\s+after\s+editing\b", r"render \1 slide previews after editing"),
            (r"(?i)\bediting\s+powerpoint\b", "edit PowerPoint presentations"),
            (r"(?i)\bedit\s+powerpoint\b", "edit PowerPoint presentations"),
            (r"(?i)\bnotes\s+section\b", "speaker notes"),
            (r"(?i)\bonedrive\b", "OneDrive"),
        ]
        for pattern, repl in replacements:
            out = re.sub(pattern, repl, out)

        out = _strip_platform_tokens(out, platform_label)

        for src, dst in {
            "editing": "edit",
            "saving": "save",
            "rendering": "render",
            "converting": "convert",
            "exporting": "export",
            "updating": "update",
            "replacing": "replace",
            "creating": "create",
            "managing": "manage",
        }.items():
            out = re.sub(rf"(?i)\b{src}\b", dst, out)

        out = re.sub(r"(?i)\btext replace\b", "replace text", out)
        out = re.sub(r"(?i)\bslide add\b", "add slide", out)
        out = re.sub(r"(?i)\bslides add\b", "add slides", out)
        out = re.sub(r"(?i)\bfile update\b", "update file", out)
        out = re.sub(r"(?i)\bpptx update\b", "update PPTX", out)
        out = re.sub(r"(?i)\bpptx edit\b", "edit PPTX", out)
        out = re.sub(r"\s*[:,-]\s*", " ", out)
        out = re.sub(r"(?i)\b(with|via|using|for|in)\s*$", "", out).strip()
        out = re.sub(r"\s{2,}", " ", out).strip(" -,:;")
        out = refiner.to_sentence_case(out)

        out = re.sub(r"(?i)\b(with|via|using|for|in)\s*$", "", out).strip()
        if platform_label and not self._contains_platform_variant(out, platform_label):
            out = f"{out} in {platform_label}".strip()
        out = re.sub(r"(?i)\b(in|via)\s+\.net\s+(in|via)\s+\.net\b", "in .NET", out)
        out = re.sub(r"(?i)\s{2,}", " ", out).strip(" -,:;")

        return refiner.refine(out)

    def _normalize_primary_keyword_phrase(
        self,
        keyword: str,
        platform_label: Optional[str],
    ) -> str:
        out = " ".join((keyword or "").strip().split())
        if not out:
            return ""

        had_platform = self._contains_platform_variant(out, platform_label)
        platform_token_pattern = platform_variant_pattern(platform_label)

        out = re.sub(r"(?i)\s*:\s*", ": ", out)
        out = re.sub(r"(?i)\bprogrammatically\s+", "", out)
        out = re.sub(r"(?i)\b(with|via|using|for)\s+in\s+", " in ", out)

        if platform_token_pattern:
            out = re.sub(
                rf"(?i)\s+{platform_token_pattern}\s+(?:with|via|using|for|in)\s+in\s+{re.escape(platform_label)}\b",
                f" in {platform_label}",
                out,
            )
            out = re.sub(
                rf"(?i)\s+{platform_token_pattern}\s+(?:with|via|using|for|in)\b",
                "",
                out,
            )
            out = re.sub(
                rf"(?i)\b(?:with|via|using|for|in)\s+{platform_token_pattern}\b",
                f"in {platform_label}",
                out,
            )
            out = re.sub(rf"(?i)\b(in|via)\s+{re.escape(platform_label)}\s+(in|via)\s+{re.escape(platform_label)}\b", f"in {platform_label}", out)

        out = re.sub(r"(?i)\b(with|via|using|for|in)\s*$", "", out).strip()
        out = re.sub(r"(?i)\b([a-z0-9.+#]+)(?:\s+\1\b)+", r"\1", out)
        out = re.sub(r"\s{2,}", " ", out).strip(" -,:;")
        if platform_label:
            canonical_pattern = platform_variant_pattern(platform_label) or re.escape(platform_label)
            prep = r"(?:with|via|using|for|in)"
            out = re.sub(
                rf"(?i)\b{prep}\s+{canonical_pattern}\s+{prep}\s+{canonical_pattern}\b",
                f"in {platform_label}",
                out,
            )
            out = self._rewrite_nested_platform_phrase(out, platform_label)

        if platform_label and had_platform and not self._contains_platform_variant(out, platform_label):
            out = f"{out} {self._platform_suffix_phrase(out, platform_label)}".strip()

        out = re.sub(r"\s{2,}", " ", out).strip(" -,:;")
        return refiner.refine(out)

    def _analyze_cluster_keywords(
            self,
            raw_keywords: List[str],
            *,
            brand: str,
            product: str,
            platform_label: Optional[str],
            limit: int = 12,
    ) -> List[str]:
        analyzed = [
            self._analyze_serp_keyword(
                kw,
                brand=brand,
                product=product,
                platform_label=platform_label,
            )
            for kw in raw_keywords
        ]
        analyzed = [kw for kw in analyzed if kw]
        return self._dedupe_keep_order(analyzed)[:limit]

    _contains_product = staticmethod(title_rules.contains_product)

    @staticmethod
    def _contains_platform_variant(text: str, platform_label: Optional[str]) -> bool:
        return contains_platform_variant(text, platform_label)

    _keyword_intent_key = staticmethod(title_rules.keyword_intent_key)

    _ensure_product_in_title = staticmethod(title_rules.ensure_product_in_title)

    @staticmethod
    def _remove_product_from_title(title: str, product: str) -> str:
        """
        Ensure product does NOT appear in title.
        Removes product variants and cleans leftover punctuation/whitespace.
        """
        t = (title or "").strip()
        p = (product or "").strip()
        if not t or not p:
            return t

        variants = KeywordResearchAgent._product_variants(p)
        out = t

        # Remove variants (longest first)
        for v in variants:
            if not v:
                continue
            pat = rf"(?i)(?<!\w){re.escape(v)}(?!\w)"
            out = re.sub(pat, "", out)

        # Clean up empty parentheses/brackets caused by removal
        out = re.sub(r"\(\s*\)", "", out)
        out = re.sub(r"\[\s*\]", "", out)

        # Clean up duplicated punctuation / separators
        out = re.sub(r"\s{2,}", " ", out).strip()
        out = re.sub(r"\s+([:,\-ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â])", r"\1", out)     # space before punctuation
        out = re.sub(r"([:,\-ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â])\s{2,}", r"\1 ", out) # too many spaces after punctuation

        # Remove leading/trailing separators
        out = out.strip(" -ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Â,:;")

        return out

    def generate_topics(
            self,
            brand: str,
            product: str,
            locale: str,
            clusters: List[Cluster],
            top_n: int = 10,
            seed_topic: Optional[str] = None,
            platform: Optional[str] = None,
            existing_topics: Optional[List[Dict[str, Any]]] = None,
            metrics: Optional[RunMetrics] = None,
            include_product_in_title: bool = True,
    ) -> List[TopicIdea]:
        # Count how often each deterministic rule fires during this call
        # (audit C1): rules that never fire are candidates for deletion,
        # rules that always fire point at a prompt problem.
        with collect_rule_stats() as rule_counter:
            topics = self._generate_topics_impl(
                brand=brand,
                product=product,
                locale=locale,
                clusters=clusters,
                top_n=top_n,
                seed_topic=seed_topic,
                platform=platform,
                existing_topics=existing_topics,
                metrics=metrics,
                include_product_in_title=include_product_in_title,
            )
        activity = summarize_rule_stats(rule_counter)
        if activity:
            logger.info(
                "Topic rule activity: %s",
                ", ".join(
                    f"{rule}={counts.get('changed', counts.get('rejected', 0))}/{counts.get('calls', 0)}"
                    for rule, counts in activity.items()
                ),
            )
        if metrics is not None:
            metrics.record_rule_activity(activity)
        return topics

    def _generate_topics_impl(
            self,
            brand: str,
            product: str,
            locale: str,
            clusters: List[Cluster],
            top_n: int = 10,
            seed_topic: Optional[str] = None,
            platform: Optional[str] = None,
            existing_topics: Optional[List[Dict[str, Any]]] = None,
            metrics: Optional[RunMetrics] = None,
            include_product_in_title: bool = True,
    ) -> List[TopicIdea]:
        if not clusters:
            logger.warning("generate_topics called with no clusters ÃƒÂ¢Ã¢â€šÂ¬Ã¢â‚¬Å“ returning empty list.")
            return []

        seed_topic_clean = " ".join((seed_topic or "").strip().split())
        if seed_topic_clean:
            chosen = sorted(
                clusters,
                key=lambda c: (keyword_rules.seed_relevance(c, seed_topic_clean), getattr(c.metrics, "score", 0.0)),
                reverse=True,
            )[:1]
        else:
            chosen = clusters[:top_n]
        logger.info(
            "Preparing to generate topics: brand=%s product=%s locale=%s clusters_used=%d "
            "top_n=%d platform=%s existing_topics=%d",
            brand,
            product,
            locale,
            len(chosen),
            top_n,
            platform,
            len(existing_topics or []),
        )

        fw_label = self._platform_label(platform)
        platform_label: Optional[str] = fw_label

        # Outline ALWAYS uses product name (independent of title mode)
        outline_library_name: str = product.strip() if (product or "").strip() else "the library"

        # Keyword, title and outline rules live in tools/keyword_rules.py,
        # tools/title_rules.py and tools/outline_rules.py (audit C1).

        # -------------------------
        # Build payload
        # -------------------------
        payload: Dict[str, Any] = {
            "brand": brand,
            "product": product,
            "locale": locale,
            "clusters": [],
        }

        for c in chosen:
            raw_keywords = [m.keyword for m in c.members]
            selected_keywords = keyword_rules.select_keywords_for_cluster(raw_keywords, limit=12)
            serp_derived = self._cluster_is_serp_derived(c)
            analyzed_keywords = (
                self._analyze_cluster_keywords(
                    selected_keywords,
                    brand=brand,
                    product=product,
                    platform_label=platform_label,
                    limit=12,
                )
                if serp_derived
                else []
            )
            payload["clusters"].append(
                {
                    "cluster_id": c.cluster_id,
                    "label": c.label,
                    "intent": c.metrics.intent,
                    "brand_fit": c.metrics.brand_fit,
                    "score": c.metrics.score,
                    "keywords": selected_keywords,
                    "keyword_strategy": "analyzed_serp" if serp_derived else "exact_cluster",
                    "analyzed_keywords": analyzed_keywords,
                }
            )

        if platform:
            payload["platform"] = platform
        if seed_topic_clean:
            payload["seed_topic"] = seed_topic_clean

        if existing_topics:
            payload["existing_topics"] = [
                {"title": e.get("title"), "url": e.get("url"), "slug": e.get("slug"), "platforms": e.get("platforms")}
                for e in existing_topics
            ]

        if settings.DEBUG:
            logger.debug("Payload sent to LLM (truncated): %s", json.dumps(payload, indent=2)[:2000])

        # Build cluster->keywords map for strict primary_keyword validation
        cluster_keywords_map: Dict[str, List[str]] = {
            str(c["cluster_id"]): [k for k in (c.get("keywords") or []) if isinstance(k, str)]
            for c in payload.get("clusters", [])
        }
        cluster_analyzed_keywords_map: Dict[str, List[str]] = {
            str(c["cluster_id"]): [k for k in (c.get("analyzed_keywords") or []) if isinstance(k, str)]
            for c in payload.get("clusters", [])
        }
        cluster_strategy_map: Dict[str, str] = {
            str(c["cluster_id"]): str(c.get("keyword_strategy") or "exact_cluster")
            for c in payload.get("clusters", [])
        }

        # -------------------------
        # Prompt
        # -------------------------

        system = self._render_system_prompt(
            seed_topic_clean=seed_topic_clean,
            platform_label=platform_label,
            include_product_in_title=include_product_in_title,
            product=product,
            outline_library_name=outline_library_name,
        )

        if settings.DEBUG:
            logger.debug("System prompt for LLM:\n%s", system)

        max_tokens = settings.LLM_SEED_TOPIC_MAX_TOKENS if seed_topic_clean else settings.LLM_TOPIC_MAX_TOKENS
        request_kwargs: Dict[str, Any] = {
            "model": self.model,
            "temperature": 0.2,
            "max_tokens": max(256, int(max_tokens)),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload)},
            ],
        }
        used_json_mode = self._json_mode_enabled()
        if used_json_mode:
            request_kwargs["response_format"] = {"type": "json_object"}

        txt = self._call_topic_llm(request_kwargs, metrics=metrics, attempt_label="")

        data_obj = self._parse_topics_payload(txt)
        if data_obj is None:
            logger.warning(
                "No JSON object found in LLM output; retrying once with a JSON-only repair prompt. "
                "response_preview=%r",
                self._preview_llm_output(txt),
            )
            if metrics is not None:
                metrics.llm_json_repair_retries += 1
            # Retry without response_format: if JSON mode produced this
            # unparseable output, a plain call is the better second attempt.
            repair_kwargs = {k: v for k, v in request_kwargs.items() if k != "response_format"}
            repair_messages = list(request_kwargs["messages"])
            repair_messages.extend(
                [
                    {"role": "assistant", "content": txt[:4000] or "<empty response>"},
                    {
                        "role": "user",
                        "content": (
                            "The previous response was invalid because it was not strict JSON. "
                            "Return ONLY one valid JSON object with top-level key \"topics\". "
                            "Do not include markdown fences, commentary, analysis, or prose. "
                            "Use the same topic constraints and payload."
                        ),
                    },
                ]
            )
            repair_kwargs["messages"] = repair_messages
            txt = self._call_topic_llm(repair_kwargs, metrics=metrics, attempt_label=" retry")
            data_obj = self._parse_topics_payload(txt)
            if data_obj is not None and used_json_mode and self._json_mode_enabled():
                self._disable_json_mode(
                    "JSON-mode output was unparseable but a plain retry succeeded", metrics
                )
            if data_obj is None:
                logger.error(
                    "No JSON object found in LLM output after retry; returning no topics. "
                    "response_preview=%r",
                    self._preview_llm_output(txt),
                )
                return []

        if not isinstance(data_obj, dict):
            logger.error("LLM JSON payload is not an object; returning no topics.")
            return []

        topics_raw = data_obj.get("topics", [])
        if not isinstance(topics_raw, list):
            logger.error("'topics' key missing or not a list; returning no topics.")
            return []
        topics_raw, rejected_items = validate_topic_items(topics_raw)
        if rejected_items:
            logger.warning(
                "Rejected %d LLM topic item(s) failing schema validation: %s",
                len(rejected_items),
                " | ".join(rejected_items[:5]),
            )
            if metrics is not None:
                metrics.llm_topic_items_rejected += len(rejected_items)
        if seed_topic_clean:
            topics_raw = topics_raw[:1]

        # -------------------------
        # Parse + HARD title enforcement
        # -------------------------
        out: List[TopicIdea] = []
        invalid_count = len(rejected_items)

        for t in topics_raw:
            if not isinstance(t, dict):
                invalid_count += 1
                continue

            cid = str(t.get("cluster_id", "")).strip()
            pk = " ".join((t.get("primary_keyword") or "").strip().split())

            strategy = cluster_strategy_map.get(cid, "exact_cluster")
            cluster_kws = cluster_keywords_map.get(cid, [])
            analyzed_kws = cluster_analyzed_keywords_map.get(cid, [])
            allowed_primary_keywords = analyzed_kws if strategy == "analyzed_serp" and analyzed_kws else cluster_kws

            # HARD: primary_keyword must be from the allowed keyword pool for that cluster
            if pk not in allowed_primary_keywords:
                pk = keyword_rules.best_allowed_primary_keyword(allowed_primary_keywords, seed_topic_clean)
                t["primary_keyword"] = pk
                if not pk:
                    invalid_count += 1
                    continue
            if not keyword_rules.kw_is_complete(pk):
                pk = keyword_rules.best_allowed_primary_keyword(allowed_primary_keywords, seed_topic_clean)
                t["primary_keyword"] = pk
                if not pk:
                    invalid_count += 1
                    continue
            pk = self._normalize_primary_keyword_phrase(pk, platform_label)
            t["primary_keyword"] = pk
            if not pk or not keyword_rules.kw_is_complete(pk):
                pk = self._normalize_primary_keyword_phrase(keyword_rules.best_allowed_primary_keyword(allowed_primary_keywords, seed_topic_clean), platform_label)
                t["primary_keyword"] = pk
                if not pk or not keyword_rules.kw_is_complete(pk):
                    invalid_count += 1
                    continue
            if keyword_rules.seed_topic_should_override_primary(seed_topic_clean, pk):
                seed_pk = self._normalize_primary_keyword_phrase(seed_topic_clean, platform_label)
                if seed_pk and keyword_rules.kw_is_complete(seed_pk):
                    pk = seed_pk
                    t["primary_keyword"] = pk

            accepted_pk = optimize_primary_keyword(pk, platform_label)
            if accepted_pk and accepted_pk != pk:
                pk = self._normalize_primary_keyword_phrase(accepted_pk, platform_label)
                t["primary_keyword"] = pk
            pk_intent_key = self._keyword_intent_key(pk)

            keyword_groups = t.get("keyword_groups") or {}
            if not isinstance(keyword_groups, dict):
                keyword_groups = {}
            product_variants = self._product_variants(product)
            for key in ("core_seo_keywords", "long_tail_keywords", "context_keywords"):
                vals = keyword_groups.get(key) or []
                if isinstance(vals, list):
                    refined_vals = [refiner.refine(keyword_rules.clean_keyword_text(v)) for v in vals if isinstance(v, str)]
                    refined_vals = [
                        v for v in refined_vals
                        if v and keyword_rules.kw_is_complete(v) and self._keyword_intent_key(v) != pk_intent_key and not self._contains_product(v, product_variants)
                    ]
                    keyword_groups[key] = self._dedupe_keep_order(refined_vals)
                else:
                    keyword_groups[key] = []
            t["keyword_groups"] = keyword_groups

            supporting_keywords = t.get("supporting_keywords") or []
            if not isinstance(supporting_keywords, list):
                supporting_keywords = []
            supporting_keywords = [
                refiner.refine(keyword_rules.clean_keyword_text(v)) for v in supporting_keywords if isinstance(v, str)
            ]
            supporting_keywords = [
                v for v in supporting_keywords
                if v and keyword_rules.kw_is_complete(v) and self._keyword_intent_key(v) != pk_intent_key and not self._contains_product(v, product_variants)
            ]
            supporting_keywords = self._dedupe_keep_order(supporting_keywords)
            if len(supporting_keywords) < 3:
                supporting_keywords = (
                    supporting_keywords
                    + keyword_groups.get("core_seo_keywords", [])
                    + keyword_groups.get("long_tail_keywords", [])
                )
                supporting_keywords = self._dedupe_keep_order(
                    [
                        v for v in supporting_keywords
                        if keyword_rules.kw_is_complete(v) and self._keyword_intent_key(v) != pk_intent_key and not self._contains_product(v, product_variants)
                    ]
                )
            if len(supporting_keywords) < 3:
                supporting_keywords = keyword_rules.fallback_supporting_keywords(
                    pk,
                    supporting_keywords + allowed_primary_keywords,
                    platform_label=platform_label,
                    seed_topic=seed_topic_clean,
                )
            t["supporting_keywords"] = supporting_keywords[:5]
            t["keyword_groups"] = keyword_rules.bucket_keyword_groups(
                pk,
                t["supporting_keywords"],
                keyword_groups,
                allowed_primary_keywords,
                product_variants,
                platform_label=platform_label,
            )
            analysis_pool = (
                [pk]
                + list(allowed_primary_keywords)
                + list(t["supporting_keywords"])
                + list(t["keyword_groups"].get("core_seo_keywords", []))
                + list(t["keyword_groups"].get("long_tail_keywords", []))
                + list(t["keyword_groups"].get("context_keywords", []))
            )
            topic_for_analysis = seed_topic_clean or pk
            keyword_analysis = analyze_keywords(
                topic=topic_for_analysis,
                candidate_keywords=analysis_pool,
                product=product,
                platform=platform,
                preferred_primary=pk,
            )
            t["keyword_analysis"] = keyword_analysis.model_dump()
            analyzed_core = [item.keyword for item in keyword_analysis.secondary_keywords[:5]]
            analyzed_long_tail = [item.keyword for item in keyword_analysis.long_tail_keywords[:5]]
            analyzed_context = list(keyword_analysis.semantic_keywords[:5])
            if keyword_analysis.secondary_keywords:
                t["supporting_keywords"] = analyzed_core
            if keyword_analysis.primary_keyword and keyword_analysis.primary_keyword.keyword:
                t["primary_keyword"] = keyword_analysis.primary_keyword.keyword
                pk = t["primary_keyword"]
                pk_intent_key = self._keyword_intent_key(pk)

            existing_groups = t.get("keyword_groups") or {}
            if not isinstance(existing_groups, dict):
                existing_groups = {}
            if not analyzed_core:
                analyzed_core = list(existing_groups.get("core_seo_keywords") or [])[:5]
            if not analyzed_core:
                analyzed_core = list(t.get("supporting_keywords") or [])[:2]
            if not analyzed_long_tail:
                analyzed_long_tail = list(existing_groups.get("long_tail_keywords") or [])[:5]
            if not analyzed_long_tail:
                core_keys = {self._keyword_intent_key(v) for v in analyzed_core}
                analyzed_long_tail = [
                    kw for kw in list(t.get("supporting_keywords") or [])
                    if self._keyword_intent_key(kw) not in core_keys
                ][:5]
            if not analyzed_context:
                analyzed_context = list(existing_groups.get("context_keywords") or [])[:5]
            t["keyword_groups"] = {
                "core_seo_keywords": analyzed_core[:5],
                "long_tail_keywords": analyzed_long_tail[:5],
                "context_keywords": analyzed_context[:5],
            }

            editorial_notes = t.get("editorial_notes") or []
            if isinstance(editorial_notes, list):
                t["editorial_notes"] = [
                    refiner.to_sentence_case(v)
                    for v in editorial_notes
                    if isinstance(v, str) and v.strip()
                ][:6]
            else:
                t["editorial_notes"] = []
            if keyword_analysis.question_keywords:
                t["editorial_notes"].append(
                    f"Answer questions such as {keyword_analysis.question_keywords[0]}"
                )
            if keyword_analysis.entities:
                t["editorial_notes"].append(
                    "Reference entities like " + ", ".join(keyword_analysis.entities[:3])
                )
            t["editorial_notes"] = self._dedupe_keep_order(t["editorial_notes"])[:6]

            angle = t.get("angle")
            if not isinstance(angle, str) or not angle.strip():
                t["angle"] = outline_rules.default_angle(pk, product, platform_label)
            else:
                t["angle"] = refiner.to_sentence_case(angle)

            persona = t.get("target_persona")
            if not isinstance(persona, str) or not persona.strip():
                t["target_persona"] = outline_rules.default_target_persona(platform_label)
            else:
                t["target_persona"] = " ".join(persona.strip().split())

            # HARD: build title from primary keyword (guarantees pk appears verbatim)
            # 1) HARD: build title from primary keyword
            t["title"] = title_rules.build_title_from_primary(pk, cid, platform_label)

            # 2) Apply product title mode (SAFE)
            if include_product_in_title:
                t["title"] = self._ensure_product_in_title(t["title"], product)
            else:
                t["title"] = title_rules.remove_product_safely(t["title"], product)

            # 3) FINAL: normalize AFTER all edits (fixes :a, removes any trailing (...), enforces platform + length)
            t["title"] = title_rules.normalize_title(
                title=t.get("title", ""),
                primary_keyword=t.get("primary_keyword", ""),
                platform_label=platform_label,
                product=product,
                include_product_in_title=include_product_in_title,
                min_len=40,
                max_len=100,
            )
            if include_product_in_title:
                t["title"] = self._ensure_product_in_title(t["title"], product)
            t["title"] = outline_rules.collapse_duplicate_words(t["title"])
            # 4) OPTIONAL: LLM second-pass polish (Agents SDK) with hard fallback
            polished = polish_title(
                SeoTitlePolishRequest(
                    raw_title=t["title"],
                    primary_keyword=pk,
                    supporting_keywords=list(t.get("supporting_keywords") or []),
                    platform_label=platform_label,
                    product=product,
                    include_product_in_title=include_product_in_title,
                    min_len=40,
                    max_len=60,
                ),
                metrics=metrics,
            )

            if polished:
                # Apply the polished title, then re-apply your deterministic normalizer
                t["title"] = polished

                # Re-apply safe product enforcement (keeps your existing behavior)
                if include_product_in_title:
                    t["title"] = self._ensure_product_in_title(t["title"], product)
                else:
                    t["title"] = title_rules.remove_product_safely(t["title"], product)

                # Re-normalize to enforce platform + length + colon spacing, etc.
                t["title"] = title_rules.normalize_title(
                    title=t.get("title", ""),
                    primary_keyword=t.get("primary_keyword", ""),
                    platform_label=platform_label,
                    product=product,
                    include_product_in_title=include_product_in_title,
                    min_len=0,
                    max_len=100,
                )
                if include_product_in_title:
                    t["title"] = self._ensure_product_in_title(t["title"], product)
                t["title"] = outline_rules.collapse_duplicate_words(t["title"])

            acceptance = finalize_topic_acceptance(
                title=t.get("title", ""),
                primary_keyword=t.get("primary_keyword", ""),
                platform=platform_label,
            )
            if acceptance.primary_keyword and acceptance.primary_keyword != t.get("primary_keyword"):
                t["primary_keyword"] = acceptance.primary_keyword
                pk = acceptance.primary_keyword
            if acceptance.title and acceptance.title != t.get("title"):
                t["title"] = title_rules.normalize_title(
                    title=acceptance.title,
                    primary_keyword=t.get("primary_keyword", ""),
                    platform_label=platform_label,
                    product=product,
                    include_product_in_title=include_product_in_title,
                    min_len=0,
                    max_len=100,
                )
                if include_product_in_title:
                    t["title"] = self._ensure_product_in_title(t["title"], product)
                else:
                    t["title"] = title_rules.remove_product_safely(t["title"], product)
                t["title"] = outline_rules.collapse_duplicate_words(t["title"])
            if acceptance.notes:
                t["editorial_notes"] = self._dedupe_keep_order(
                    list(t.get("editorial_notes") or []) + acceptance.notes
                )[:6]

            # Outline enforcement
            t["outline"] = outline_rules.force_first4_outline(
                outline_rules.normalize_outline_items(t.get("outline"), outline_library_name, platform_label),
                pk,
                outline_library_name,
                platform_label,
            )

            try:
                out.append(TopicIdea(**t))
            except Exception as e:
                invalid_count += 1
                logger.warning("Failed to parse TopicIdea for cluster_id=%s primary_keyword=%r: %s", cid, pk, e)
                logger.debug("Rejected topic payload: %r", t)

        logger.info(
            "Parsed %d valid topics from LLM (invalid_entries=%d, total=%d)",
            len(out),
            invalid_count,
            len(topics_raw) + len(rejected_items),
        )
        return out
