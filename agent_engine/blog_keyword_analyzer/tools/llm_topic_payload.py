"""
Schema validation for the topic-generation LLM response (audit L3).

The LLM returns {"topics": [...]}. Each item is validated here, before the
post-processing in base_topic_agent touches it, so type mistakes are fixed or
rejected in one place instead of failing deep inside the repair code. The most
common one: a list field returned as a single string, which `list(value)`
would otherwise split into characters.

Validation is deliberately lenient: it coerces obvious shape mistakes, keeps
unknown keys (the agent may use them), and rejects an item only when it is
unusable (not an object, or a field of a type that can't be coerced). A
missing title is allowed: the agent builds one from the primary keyword.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator


def _as_str_list(value: Any, *, split_commas: bool) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[\n,;]" if split_commas else r"\n", value)
        return [p.strip(" -*\t") for p in parts if p.strip(" -*\t")]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                if item.strip():
                    out.append(item.strip())
            elif isinstance(item, dict):
                # e.g. outline items as {"heading": "..."} / {"title": "..."}
                text = next(
                    (v for k in ("heading", "title", "text", "keyword") if isinstance(v := item.get(k), str)),
                    "",
                )
                if text.strip():
                    out.append(text.strip())
            elif isinstance(item, (int, float)) and not isinstance(item, bool):
                out.append(str(item))
        return out
    raise ValueError(f"expected a list or string, got {type(value).__name__}")


class LLMTopicItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    title: str = ""
    cluster_id: str = ""
    primary_keyword: str = ""
    angle: str | None = None
    target_persona: str | None = None
    outline: list[str] = []
    supporting_keywords: list[str] = []
    editorial_notes: list[str] = []
    keyword_groups: dict[str, Any] = {}

    @field_validator("title", mode="before")
    @classmethod
    def _title_to_str(cls, value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("title must be a string")
        return " ".join(value.split())

    @field_validator("cluster_id", mode="before")
    @classmethod
    def _cluster_id_to_str(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()

    @field_validator("primary_keyword", mode="before")
    @classmethod
    def _primary_keyword_to_str(cls, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, list):
            value = next((v for v in value if isinstance(v, str) and v.strip()), "")
        if not isinstance(value, str):
            raise ValueError("primary_keyword must be a string")
        return value

    @field_validator("angle", "target_persona", mode="before")
    @classmethod
    def _optional_text(cls, value: Any) -> Any:
        if value is None or isinstance(value, str):
            return value
        return None

    @field_validator("supporting_keywords", mode="before")
    @classmethod
    def _supporting_keywords(cls, value: Any) -> list[str]:
        return _as_str_list(value, split_commas=True)

    @field_validator("outline", "editorial_notes", mode="before")
    @classmethod
    def _text_lists(cls, value: Any) -> list[str]:
        return _as_str_list(value, split_commas=False)

    @field_validator("keyword_groups", mode="before")
    @classmethod
    def _keyword_groups(cls, value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}


def validate_topic_items(raw_items: list[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Validate raw LLM topic items.

    Returns (valid_items, rejection_reasons). Valid items are plain dicts with
    only the keys the LLM actually sent (coerced to the right types), plus any
    extra keys, so downstream `.get()` defaults behave as before.
    """
    valid: list[dict[str, Any]] = []
    rejected: list[str] = []
    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            rejected.append(f"item {index}: not an object ({type(item).__name__})")
            continue
        try:
            model = LLMTopicItem.model_validate(item)
        except ValidationError as exc:
            reasons = "; ".join(
                f"{'.'.join(str(p) for p in err['loc']) or 'item'}: {err['msg']}" for err in exc.errors()
            )
            rejected.append(f"item {index}: {reasons}")
            continue
        valid.append(model.model_dump(exclude_unset=True))
    return valid, rejected
