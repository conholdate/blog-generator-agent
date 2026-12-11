from __future__ import annotations

import re

from ..io import IndexRecord

# Release/update posts are announcements, not topics to port across platforms.
#
# The previous filter matched any dotted number or the words beta/rc/ga anywhere,
# which also dropped real tutorials such as "Work with OAuth 2.0" or
# "Use Python 3.12 features". Detection now needs an explicit release signal.

# Taxonomy assigned by the indexer's LLM classifier (category / sub_category).
_RELEASE_TAXONOMY_RE = re.compile(
    r"\b(release\s*notes?|product\s*updates?|product\s*releases?|new\s*releases?|version\s*updates?|what'?s\s*new)\b",
    re.IGNORECASE,
)
# Phrases in title/topic that mark a release post on their own.
_RELEASE_PHRASE_RE = re.compile(
    r"\b(release\s*notes?|product\s*updates?|product\s*release(s)?|version\s*updates?|what'?s\s*new|new\s*release|"
    r"(is|are|has\s+been|have\s+been|now)\s+released|released!?$)",
    re.IGNORECASE,
)
# A product version: three or more components (4.8.0, 1.5.2.0) or v-prefixed (v1.5).
# Two-component numbers (OAuth 2.0, Python 3.12, HTML 5.0) are not versions of *our* product.
_PRODUCT_VERSION_RE = re.compile(r"\b(v\d+(\.\d+){1,3}|\d+\.\d+\.\d+(\.\d+)?)\b", re.IGNORECASE)
# Words that turn any version-like number into a release signal ("Aspose.Cells 24.1 released").
_RELEASE_WORD_RE = re.compile(r"\b(release[sd]?|releasing|version|update[sd]?|hotfix|beta|rc|ga)\b", re.IGNORECASE)
_ANY_VERSION_RE = re.compile(r"\b\d+\.\d+(\.\d+){0,2}\b")
# "Aspose.Cells for .NET 18.1", "GroupDocs.Viewer 24.3": our own product followed by a
# version number is the blog's release-cycle convention.
_BRAND_VERSION_RE = re.compile(
    r"\b(aspose|groupdocs|conholdate)(\.[a-z0-9]+)+(\s+for\s+[a-z0-9.#+ ]{1,40}?)?\s+v?\d+\.\d+",
    re.IGNORECASE,
)
# URL / source path segments used for release sections.
_RELEASE_PATH_RE = re.compile(r"(^|[/_-])(release-?notes?|releases?|product-updates?|whats-new)([/_-]|$)", re.IGNORECASE)


def is_release_update_record(record: IndexRecord) -> bool:
    taxonomy = " ".join([record.category or "", record.sub_category or ""])
    if _RELEASE_TAXONOMY_RE.search(taxonomy):
        return True

    for text in (record.title or "", record.topic or ""):
        if _RELEASE_PHRASE_RE.search(text):
            return True
        if _PRODUCT_VERSION_RE.search(text) or _BRAND_VERSION_RE.search(text):
            return True
        if _ANY_VERSION_RE.search(text) and _RELEASE_WORD_RE.search(text):
            return True

    for path in (record.url or "", record.source_path or ""):
        if _RELEASE_PATH_RE.search(path):
            return True
    return False
