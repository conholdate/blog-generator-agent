"""
Delivery client for the shared Aspose agent metrics API.

Same wire contract as the other agents (blog-audit-agent, blog-generator-agent):
HTTP PUT of a normalized JSON payload to ``METRICS_API_URL`` with an
``X-Api-Key`` header. Kept in-repo so delivery does not depend on another
agent's package being importable.
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

DEFAULT_METRICS_ENDPOINT = "https://metrics-api.aspose.app/agents"
METRICS_TARGET = "aspose_metrics_api"
DEFAULT_METRICS_API_RETRIES = 2
DEFAULT_METRICS_API_TIMEOUT_SECONDS = 30.0

API_KEY_ENV_NAMES = ("MUZAMMIL_KHAN_METRICS_API_KEY", "METRICS_API_KEY", "ASPOSE_METRICS_API_KEY")
API_URL_ENV_NAMES = ("METRICS_API_URL", "METRICS_ENDPOINT", "ASPOSE_METRICS_API_URL")


def _env_first(*names: str) -> str:
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def metrics_api_url() -> str:
    return _env_first(*API_URL_ENV_NAMES) or DEFAULT_METRICS_ENDPOINT


def metrics_api_key() -> str:
    return _env_first(*API_KEY_ENV_NAMES)


def metrics_api_retries() -> int:
    raw = _env_first("METRICS_API_RETRIES")
    try:
        return max(0, int(raw)) if raw else DEFAULT_METRICS_API_RETRIES
    except ValueError:
        return DEFAULT_METRICS_API_RETRIES


def metrics_api_timeout_seconds() -> float:
    raw = _env_first("METRICS_API_TIMEOUT_SECONDS", "METRICS_TIMEOUT_S")
    try:
        return max(1.0, float(raw)) if raw else DEFAULT_METRICS_API_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_METRICS_API_TIMEOUT_SECONDS


def _nonempty_string(*values: Any, default: str) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return default


def _nonnegative_int(value: Any, default: int = 0) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    return max(0, int(number))


def _nonnegative_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    return max(0.0, number)


def normalized_metrics_payload(metrics: dict[str, Any]) -> dict[str, Any]:
    """Coerce a stage payload into the fixed schema the metrics API accepts."""
    items_discovered = _nonnegative_int(metrics.get("items_discovered"))
    items_failed = _nonnegative_int(metrics.get("items_failed"))
    items_succeeded = _nonnegative_int(
        metrics["items_succeeded"]
        if "items_succeeded" in metrics
        else max(items_discovered - items_failed, 0)
    )
    return {
        "timestamp": _nonempty_string(
            metrics.get("timestamp"), default=datetime.now(timezone.utc).isoformat()
        ),
        "agent_name": _nonempty_string(metrics.get("agent_name"), default="Keyword Analyzer"),
        "agent_owner": _nonempty_string(metrics.get("agent_owner"), default="unknown"),
        "job_type": _nonempty_string(metrics.get("job_type"), default="unknown"),
        "run_id": _nonempty_string(metrics.get("run_id"), default=str(uuid4())),
        "status": _nonempty_string(metrics.get("status"), default="success"),
        "product": _nonempty_string(metrics.get("product"), default="Unknown product"),
        "platform": _nonempty_string(metrics.get("platform"), default="All"),
        "website": _nonempty_string(metrics.get("website"), default="unknown"),
        "website_section": _nonempty_string(metrics.get("website_section"), default="Blog"),
        "item_name": _nonempty_string(metrics.get("item_name"), default="Keywords"),
        "items_discovered": items_discovered,
        "items_failed": items_failed,
        "items_succeeded": items_succeeded,
        "run_duration_ms": _nonnegative_float(metrics.get("run_duration_ms")),
        "token_usage": _nonnegative_int(metrics.get("token_usage")),
        "api_calls_count": _nonnegative_int(metrics.get("api_calls_count")),
    }


def _put_json(url: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Api-Key": api_key,
        },
        method="PUT",
    )
    retries = metrics_api_retries()
    timeout = metrics_api_timeout_seconds()
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return {
                    "status_code": int(getattr(response, "status", 200) or 200),
                    "response_body": response.read().decode("utf-8", errors="replace"),
                    "attempts": attempt + 1,
                }
        except urllib.error.HTTPError as exc:
            # 4xx/5xx from the API itself: retrying won't change the answer.
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code}: {body[:300]}") from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            last_error = exc
            if attempt >= retries:
                break
            time.sleep(min(2**attempt, 8))
    raise RuntimeError(
        f"Metrics API request failed after {retries + 1} attempt(s): {last_error}"
    ) from last_error


def _classify_response(response: dict[str, Any]) -> tuple[str, str]:
    status_code = int(response.get("status_code") or 0)
    body = str(response.get("response_body") or "").strip()
    if status_code < 200 or status_code >= 300:
        return "failed", f"http_status_{status_code}"
    if not body:
        return "success", ""
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        parsed_status = parsed.get("status")
        parsed_error = parsed.get("error") or parsed.get("message")
        # A 2xx response carrying an "id" is the stored record echoed back. Its
        # "status" field is the *agent run* status we submitted, not a delivery
        # status, so a failed run would otherwise be misread as a failed PUT.
        if parsed.get("id") is not None and not parsed_error:
            return "success", ""
        if isinstance(parsed_status, int) and parsed_status >= 400:
            return "failed", str(parsed_error or f"metrics_api_status_{parsed_status}")
        if str(parsed_status).lower() in {"error", "failed", "failure", "unauthorized", "forbidden"}:
            return "failed", str(parsed_error or parsed_status)
        if parsed_error:
            return "failed", str(parsed_error)
        return "success", ""
    lowered = body.lower()
    if lowered.startswith("error") or "unauthorized" in lowered or "forbidden" in lowered:
        return "failed", body[:300]
    return "success", ""


def send_metrics_api(metrics: dict[str, Any]) -> dict[str, Any]:
    """
    Deliver one stage payload. Never raises; returns a delivery record with
    ``status`` in {"success", "failed", "skipped"} and a ``reason``.
    """
    payload = normalized_metrics_payload(metrics)
    api_key = metrics_api_key()
    if not api_key:
        return {
            "target": METRICS_TARGET,
            "sent": False,
            "status": "skipped",
            "reason": f"missing_api_key (set {API_KEY_ENV_NAMES[0]})",
            "payload": payload,
        }
    try:
        response = _put_json(metrics_api_url(), api_key, payload)
    except Exception as exc:
        return {
            "target": METRICS_TARGET,
            "sent": False,
            "status": "failed",
            "reason": str(exc),
            "payload": payload,
        }
    status, reason = _classify_response(response)
    return {
        "target": METRICS_TARGET,
        "sent": True,
        "status": status,
        "reason": reason,
        "status_code": response["status_code"],
        "response_body": response["response_body"],
        "attempts": response.get("attempts", 1),
        "payload": payload,
    }
