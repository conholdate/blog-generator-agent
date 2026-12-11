from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Tuple

import openai
from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError

from .retry import call_with_retries
from .usage import UsageAccumulator

log = logging.getLogger(__name__)

class BlogClassifyOut(BaseModel):
    topic: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    sub_category: str = Field(..., min_length=1)
    platforms: List[str] = Field(default_factory=list)


# OpenAI strict structured outputs require every property to be listed in
# `required` and `additionalProperties: false`. The Pydantic schema leaves
# `platforms` optional, which strict mode rejects, so the schema is explicit.
STRICT_BLOG_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "topic": {"type": "string"},
        "category": {"type": "string"},
        "sub_category": {"type": "string"},
        "platforms": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["topic", "category", "sub_category", "platforms"],
    "additionalProperties": False,
}

# Provider capability memo: once a response format is rejected by the endpoint
# it is not retried for every post (each rejected attempt was a wasted call).
_UNSUPPORTED_FORMATS: set[str] = set()


def _temperature() -> float:
    try:
        return float(os.getenv("LLM_TEMPERATURE", "0") or 0)
    except ValueError:
        return 0.0


def _message_content(resp: Any) -> str:
    """Text of a Chat Completions response (the previous code read Responses-API fields here)."""
    choices = getattr(resp, "choices", None) or []
    if not choices:
        raise ValueError("Chat completion has no choices")
    content = getattr(getattr(choices[0], "message", None), "content", None)
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Chat completion message has no content")
    return content.strip()


def _parse(raw: str) -> BlogClassifyOut:
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{") :] if "{" in text else text
    return BlogClassifyOut.model_validate(json.loads(text))


def _is_format_rejection(exc: Exception) -> bool:
    return isinstance(exc, (openai.BadRequestError, openai.NotFoundError, openai.UnprocessableEntityError))


def _complete(client: OpenAI, *, model: str, messages: list, response_format: dict, usage: UsageAccumulator | None) -> Any:
    resp = call_with_retries(
        lambda: client.chat.completions.create(
            model=model,
            messages=messages,
            response_format=response_format,
            temperature=_temperature(),
        ),
        what=f"LLM classify ({response_format.get('type')})",
    )
    if usage is not None:
        usage.record_response(resp)
    return resp


def classify_blog_with_llm(
    *,
    client: OpenAI,
    model: str,
    title: str,
    excerpt: str,
    url: str | None,
    seo_title: str | None,
    allowed_platforms: List[str],
    inferred_platforms: List[str],
    usage: UsageAccumulator | None = None,
) -> Tuple[str, str, str, List[str]]:
    """
    Returns: (topic, category, sub_category, platforms)

    One Chat Completions call per post in the normal case:
      1) response_format=json_schema (strict) - skipped once the endpoint rejects it
      2) response_format=json_object, only if (1) is unsupported or returns unparsable output
      3) heuristic fallback (title, General/General, inferred platforms) - no hard fail
    Transient errors (429/5xx/timeouts) are retried with backoff; temperature defaults to 0
    so re-indexing produces stable topics.
    """
    sys_prompt = (
        "You are a taxonomy normalizer for product blog posts.\n"
        "Return a concise platform-agnostic topic (<= 12 words), category, sub_category, and platform list.\n"
        "The topic must be a short plain-language summary of what the blog is about.\n"
        "Use simple sentence case with spaces, not kebab-case or underscores.\n"
        "Do not include platform qualifier sections like 'using C#', 'in Java', 'with Python', or 'for .NET'.\n"
        "Ignore platform/runtime names such as C#, Java, Python, .NET, Node.js, Android, PHP, Ruby, Go, Swift, Kotlin, and Online.\n"
        "Keep file formats uppercase when they are central to the topic, for example 'XLSX to PDF'.\n"
        f"Allowed platforms: {allowed_platforms}\n"
        f"Inferred platforms (soft hint): {inferred_platforms}\n"
        "If no platform applies, return platforms=['general'].\n"
        "Use title case for category and sub_category.\n"
        "Respond with a JSON object with keys: topic, category, sub_category, platforms."
    )
    user = (
        f"TITLE:\n{title}\n\n"
        f"SEO TITLE:\n{seo_title or ''}\n\n"
        f"URL:\n{url or ''}\n\n"
        f"EXCERPT:\n{excerpt}"
    )
    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user},
    ]

    formats: list[tuple[str, dict]] = [
        (
            "json_schema",
            {
                "type": "json_schema",
                "json_schema": {"name": "blog_classification", "strict": True, "schema": STRICT_BLOG_SCHEMA},
            },
        ),
        ("json_object", {"type": "json_object"}),
    ]

    last_raw = ""
    for name, response_format in formats:
        if name in _UNSUPPORTED_FORMATS:
            continue
        try:
            resp = _complete(client, model=model, messages=messages, response_format=response_format, usage=usage)
        except Exception as exc:
            if _is_format_rejection(exc):
                log.info("LLM endpoint rejected response_format=%s; not using it again this run. err=%s", name, exc)
                _UNSUPPORTED_FORMATS.add(name)
                continue
            raise
        try:
            last_raw = _message_content(resp)
            parsed = _parse(last_raw)
        except (ValueError, json.JSONDecodeError, ValidationError) as exc:
            log.debug("Unparsable %s output; trying next format. err=%s raw=%r", name, exc, last_raw[:200])
            continue
        return parsed.topic, parsed.category, parsed.sub_category, (parsed.platforms or ["general"])

    log.warning("Could not obtain structured classification; using fallback. raw=%r", last_raw[:400])
    return title[:200], "General", "General", (inferred_platforms or ["general"])
