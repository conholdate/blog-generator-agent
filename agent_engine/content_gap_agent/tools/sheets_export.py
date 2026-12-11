from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from .logging_utils import get_logger
from .normalization import canonical_topic_key, normalize_topic_display

log = get_logger("cg-cover.sheets")

# Write modes understood by integrations/*.gs. "upsert" (script version >= 2)
# matches rows on KEY_HEADER_KEYS and refreshes only the platform columns, so
# re-running a product neither duplicates topics nor resets their Status.
SHEET_WRITE_MODES = ("upsert", "append", "replace")
DEFAULT_SHEET_WRITE_MODE = "upsert"
KEY_HEADER_KEYS = ["brand_key", "product_name", "baseline_platform", "topic"]

BASE_HEADER_KEYS = [
    "brand_key",
    "product_name",
    "baseline_platform",
    "category",
    "sub_category",
    "topic",
    "status",
]

HEADER_LABELS = {
    "brand_key": "Brand",
    "product_name": "Product",
    "baseline_platform": "Baseline Platform",
    "category": "Category",
    "sub_category": "Sub Category",
    "topic": "Topic",
    "status": "Status",
}

PLATFORM_COLUMNS = [
    "NET",
    "JAVA",
    "CPP",
    "PHP",
    "SHAREPOINT",
    "JASPERREPORTS",
    "REPORTING SERVICES",
    "JAVASCRIPT",
    "GO",
    "RUST",
    "NODEJS",
    "PYTHON",
    "ANDROID",
    "GENERAL",
]

DEFAULT_SHEETS_POST_TIMEOUT_SECONDS = 180.0

BRAND_DISPLAY_NAMES = {
    "aspose": "Aspose",
    "groupdocs": "GroupDocs",
    "conholdate": "Conholdate",
    "aspose_cloud": "Aspose.Cloud",
    "groupdocs_cloud": "GroupDocs.Cloud",
    "conholdate_cloud": "Conholdate.Cloud",
}

PLATFORM_HEADER_ALIASES = {
    "net": "NET",
    ".net": "NET",
    "java": "JAVA",
    "cpp": "CPP",
    "c++": "CPP",
    "php": "PHP",
    "sharepoint": "SHAREPOINT",
    "jasperreports": "JASPERREPORTS",
    "reporting services": "REPORTING SERVICES",
    "reporting_services": "REPORTING SERVICES",
    "javascript via c++": "JAVASCRIPT",
    "javascript_cpp": "JAVASCRIPT",
    "go via c++": "GO",
    "go_cpp": "GO",
    "rust via c++": "RUST",
    "rust_cpp": "RUST",
    "nodejs": "NODEJS",
    "node.js": "NODEJS",
    "node.js via c++": "NODEJS",
    "nodejs via c++": "NODEJS",
    "nodejs_cpp": "NODEJS",
    "node.js via java": "NODEJS",
    "nodejs via java": "NODEJS",
    "nodejs_java": "NODEJS",
    "node.js via .net": "NODEJS",
    "nodejs via .net": "NODEJS",
    "nodejs_net": "NODEJS",
    "php via java": "PHP",
    "php_java": "PHP",
    "python": "PYTHON",
    "python via .net": "PYTHON",
    "python via java": "PYTHON",
    "python_net": "PYTHON",
    "python_java": "PYTHON",
    "android": "ANDROID",
    "android via java": "ANDROID",
    "android_java": "ANDROID",
    "general": "GENERAL",
}


def _sanitize_brand_key(brand_key: str) -> str:
    return str(brand_key or "").strip().lower()


def _brand_display_name(brand_key: str) -> str:
    normalized = _sanitize_brand_key(brand_key).replace(".", "_").replace("-", "_")
    return BRAND_DISPLAY_NAMES.get(normalized, str(brand_key or "").strip())


def _canonical_platform_header(platform: str) -> str:
    raw = str(platform or "").strip()
    if not raw:
        return ""
    lowered = raw.lower()
    if lowered in PLATFORM_HEADER_ALIASES:
        return PLATFORM_HEADER_ALIASES[lowered]
    return raw.upper()


def _default_output_json(brand_key: str) -> str:
    safe_brand = _sanitize_brand_key(brand_key) or "brand"
    return f"outputs/google_sheets/{safe_brand}_missing_topics.json"


def _normalize_sheet_config(brand_key: str, raw_cfg: dict[str, Any] | None) -> dict[str, str]:
    cfg = {str(k): str(v).strip() for k, v in (raw_cfg or {}).items() if v is not None and str(v).strip()}
    if not cfg:
        return {}

    cfg.setdefault("sheet_name", "All Missing Topics")
    cfg.setdefault("output_json", _default_output_json(brand_key))
    return cfg


def _legacy_sheet_config(settings: Any, brand_key: str) -> dict[str, str]:
    attr_prefixes = {
        "aspose": "TOPICS_ASPOSE_COM",
        "groupdocs": "TOPICS_GROUPDOCS_COM",
        "conholdate": "TOPICS_CONHOLDATE_COM",
        "aspose_cloud": "TOPICS_ASPOSE_CLOUD",
        "groupdocs_cloud": "TOPICS_GROUPDOCS_CLOUD",
        "conholdate_cloud": "TOPICS_CONHOLDATE_CLOUD",
    }
    prefix = attr_prefixes.get(_sanitize_brand_key(brand_key))
    if not prefix:
        return {}

    raw_cfg = {
        "webhook_url": str(getattr(settings, f"{prefix}_WEBHOOK_URL", "") or "").strip(),
        "token": str(
            getattr(settings, "TOPICS_SHEETS_TOKEN", None)
            or getattr(settings, f"{prefix}_TOKEN", "")
            or ""
        ).strip(),
        "coverage_json": str(getattr(settings, f"{prefix}_COVERAGE_JSON", "") or "").strip(),
    }
    return {key: value for key, value in raw_cfg.items() if value}


def resolve_sheet_config(settings: Any, brand_key: str) -> dict[str, str]:
    normalized_brand = _sanitize_brand_key(brand_key)
    sheets = getattr(settings, "TOPICS_SHEETS", {}) or {}
    brand_cfg: dict[str, Any] = {}
    if isinstance(sheets, dict):
        for key, value in sheets.items():
            if _sanitize_brand_key(str(key)) == normalized_brand:
                if isinstance(value, dict):
                    brand_cfg = value
                break

    legacy_cfg = _legacy_sheet_config(settings, normalized_brand)
    if brand_cfg or legacy_cfg:
        return _normalize_sheet_config(normalized_brand, {**brand_cfg, **legacy_cfg})

    return {}


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _sheet_hyperlink(url: str, label: str) -> str:
    safe_url = str(url or "").replace('"', '""')
    safe_label = str(label or "").replace('"', '""')
    if not safe_url:
        return label
    return f'=HYPERLINK("{safe_url}","{safe_label}")'


def _collect_platforms(payload: dict[str, Any], rows: list[dict[str, Any]]) -> list[str]:
    return list(PLATFORM_COLUMNS)


def _is_generic_missing_topic(product_key: str, topic: str) -> bool:
    topic_key = canonical_topic_key(topic)
    if str(product_key or "").strip().lower() == "omr" and topic_key == "omr":
        return True
    if str(product_key or "").strip().lower() == "barcode":
        if topic_key in {"barcode", "aspose barcode", "launch of aspose barcode"}:
            return True
        if "solution for all your barcode needs" in topic_key:
            return True
    return False


def _extract_rows(coverage_path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    payload = _load_json(coverage_path)
    brand_key = str(payload.get("brand_key") or "").strip()
    product_key = str(payload.get("product_key") or "").strip()
    product_name = str(payload.get("product_name") or product_key).strip()
    baseline_platform = str(payload.get("baseline_platform") or "all").strip() or "all"
    rows = payload.get("rows") or []
    if not isinstance(rows, list):
        raise ValueError(f"Expected rows array in {coverage_path}")

    platform_keys = _collect_platforms(payload, rows)
    extracted_by_topic: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue

        coverage = row.get("coverage") or {}
        if not isinstance(coverage, dict):
            continue

        missing_platforms = sorted(
            platform
            for platform, cell in coverage.items()
            if not bool((cell or {}).get("matched"))
        )
        if not missing_platforms:
            continue

        raw_topic = normalize_topic_display(
            str(row.get("topic") or ""),
            key=str(row.get("key") or ""),
            product_key=product_key,
        )
        if not raw_topic:
            continue
        if _is_generic_missing_topic(product_key, raw_topic):
            continue

        matched_platforms: dict[str, str] = {}
        present_platforms: set[str] = set()
        for platform, cell in coverage.items():
            header = _canonical_platform_header(platform)
            if not header:
                continue
            present_platforms.add(header)
            if bool((cell or {}).get("matched")):
                matched_platforms[header] = str((cell or {}).get("url") or "")

        item = {
            "brand_key": _brand_display_name(brand_key),
            "product_name": product_name,
            "baseline_platform": baseline_platform,
            "category": row.get("category") or "",
            "sub_category": row.get("sub_category") or "",
            "topic": raw_topic,
            "status": "Queued",
        }
        for platform in platform_keys:
            if platform not in present_platforms:
                item[platform] = ""
                continue

            matched_url = matched_platforms.get(platform) or ""
            item[platform] = _sheet_hyperlink(matched_url, "YES") if matched_url else "NO"

        topic_key = canonical_topic_key(str(item.get("topic") or ""))
        if not topic_key:
            topic_key = str(item.get("topic") or "").strip().lower()

        existing = extracted_by_topic.get(topic_key)
        if existing is None:
            extracted_by_topic[topic_key] = item
            continue

        if not existing.get("category") and item.get("category"):
            existing["category"] = item["category"]
        if not existing.get("sub_category") and item.get("sub_category"):
            existing["sub_category"] = item["sub_category"]
        if len(str(item.get("topic") or "")) < len(str(existing.get("topic") or "")):
            existing["topic"] = item["topic"]

        for platform in platform_keys:
            current = str(existing.get(platform) or "")
            incoming = str(item.get(platform) or "")
            if current.startswith("=HYPERLINK("):
                continue
            if incoming.startswith("=HYPERLINK(") or (not current and incoming):
                existing[platform] = incoming

    return list(extracted_by_topic.values()), platform_keys


def resolve_write_mode(*, replace: bool = False, mode: str | None = None) -> str:
    if mode:
        normalized = str(mode).strip().lower()
        if normalized not in SHEET_WRITE_MODES:
            raise ValueError(f"Unsupported sheet write mode '{mode}'. Use one of: {', '.join(SHEET_WRITE_MODES)}")
        return normalized
    return "replace" if replace else DEFAULT_SHEET_WRITE_MODE


def build_payload(
    *,
    coverage_json: Path,
    sheet_name: str,
    replace: bool = False,
    mode: str | None = None,
) -> dict[str, Any]:
    all_rows, platform_keys = _extract_rows(coverage_json)
    sources = [str(coverage_json)]
    header_keys = BASE_HEADER_KEYS + [platform.upper() for platform in platform_keys]
    headers = [HEADER_LABELS.get(key, key) for key in header_keys]

    all_rows.sort(
        key=lambda row: (
            str(row["brand_key"]),
            str(row["product_name"]),
            str(row["topic"]),
        )
    )

    return {
        "sheet_name": sheet_name,
        "mode": resolve_write_mode(replace=replace, mode=mode),
        "headers": headers,
        "key_headers": [HEADER_LABELS[key] for key in KEY_HEADER_KEYS],
        "update_headers": [platform.upper() for platform in platform_keys],
        "rows": [[row.get(key, "") for key in header_keys] for row in all_rows],
        "meta": {
            "source_count": len(sources),
            "row_count": len(all_rows),
            "sources": sources,
        },
    }


def write_payload(payload: dict[str, Any], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def should_post_payload(payload: dict[str, Any]) -> tuple[bool, str]:
    mode = str(payload.get("mode") or "").strip().lower()
    meta = payload.get("meta") or {}
    row_count = int(meta.get("row_count") or 0)
    if mode in {"append", "upsert"} and row_count == 0:
        return False, f"Skipping POST for empty {mode} payload."
    return True, ""


def validate_sheets_webhook_url(url: str) -> tuple[bool, str]:
    raw = str(url or "").strip()
    if not raw:
        return False, "Missing Google Sheets webhook_url."

    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    path = parsed.path or ""
    if parsed.scheme.lower() != "https":
        return False, "Invalid Google Sheets webhook_url: expected an HTTPS Apps Script web app URL."
    if host in {"docs.google.com", "drive.google.com"} or host.endswith(".docs.google.com"):
        return (
            False,
            "Invalid Google Sheets webhook_url: this points to Google Docs/Drive. "
            "Use the Apps Script Web App URL ending in /exec, not the spreadsheet URL.",
        )
    if host != "script.google.com":
        return (
            False,
            "Invalid Google Sheets webhook_url: expected https://script.google.com/macros/s/<deployment-id>/exec.",
        )
    if not path.startswith("/macros/s/") or not path.rstrip("/").endswith("/exec"):
        return (
            False,
            "Invalid Google Sheets webhook_url: expected Apps Script Web App path /macros/s/<deployment-id>/exec.",
        )
    return True, ""


def is_successful_sheet_response(status: int, text: str) -> tuple[bool, str]:
    body = str(text or "").strip()
    lowered = body.lower()
    if status == 0 and body.startswith("Invalid Google Sheets webhook_url:"):
        return False, body
    if status == 404 and ("page not found" in lowered or "docs.google.com" in lowered):
        return (
            False,
            "Google Sheets webhook returned 404 Page Not Found. "
            "The configured Apps Script deployment URL is probably stale/deleted, inaccessible, "
            "or overridden by a Google Docs/Sheets URL. Redeploy the Apps Script as a Web App "
            "and update configs/topics_sheets.json or any TOPICS_*_WEBHOOK_URL override with the /exec URL.",
        )
    if status < 200 or status >= 300:
        return False, f"Google Sheets webhook returned status={status}: {body[:500]}"
    if "invalid token" in lowered or "unauthorized" in lowered:
        return False, f"Google Sheets webhook rejected token: {body[:500]}"
    if lowered.startswith("error:") or '"error"' in lowered:
        return False, f"Google Sheets webhook returned an error body: {body[:500]}"
    return True, ""


def _sheet_post_timeout_seconds() -> float:
    raw = str(os.getenv("TOPICS_SHEETS_TIMEOUT_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_SHEETS_POST_TIMEOUT_SECONDS
    try:
        timeout = float(raw)
    except ValueError:
        return DEFAULT_SHEETS_POST_TIMEOUT_SECONDS
    return max(1.0, timeout)


def fetch_webhook_modes(url: str, timeout_seconds: float = 30.0) -> list[str] | None:
    """Ask the Apps Script web app (doGet) which write modes it supports. None if unknown."""
    try:
        resp = requests.get(url, timeout=timeout_seconds, allow_redirects=True)
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None
    modes = data.get("modes") if isinstance(data, dict) else None
    if not isinstance(modes, list):
        return None
    return [str(m).strip().lower() for m in modes]


def negotiate_write_mode(payload: dict[str, Any], url: str) -> dict[str, Any]:
    """
    Older deployments (script version 1) do not know "upsert" and would
    overwrite rows from row 2 down. Only send "upsert" to a deployment that
    advertises it; otherwise fall back to "append" with a loud warning.
    """
    if str(payload.get("mode") or "").lower() != "upsert":
        return payload
    modes = fetch_webhook_modes(url)
    if modes is not None and "upsert" in modes:
        return payload
    log.warning(
        "Google Sheets web app does not advertise 'upsert' (modes=%s). Falling back to 'append', "
        "which DUPLICATES existing topics. Redeploy integrations/*.gs (script version 2) to enable upsert.",
        modes,
    )
    return {**payload, "mode": "append"}


def post_payload(payload: dict[str, Any], url: str, token: str | None, timeout_seconds: float | None = None) -> tuple[int, str]:
    valid_url, validation_error = validate_sheets_webhook_url(url)
    if not valid_url:
        return 0, validation_error

    payload = negotiate_write_mode(payload, url)
    log.info("Google Sheets write mode: %s", payload.get("mode"))

    query: dict[str, str] = {}
    if token:
        query["token"] = token

    print("[sheets] headers before POST:")
    print(json.dumps(payload.get("headers") or [], ensure_ascii=False, indent=2))

    timeout = timeout_seconds if timeout_seconds is not None else _sheet_post_timeout_seconds()
    print(f"[sheets] POST timeout: {timeout:g}s")

    try:
        resp = requests.post(
            url,
            params=query,
            json=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            timeout=timeout,
            allow_redirects=True,
        )
        return resp.status_code, resp.text
    except requests.RequestException as exc:
        response = getattr(exc, "response", None)
        if response is not None:
            return response.status_code, response.text
        return 0, str(exc)
