"""Replicate a hand-made optimization from one language version of a blog
post to another (used by blog_replicate_optimization.yml).

The dashboard's Recovery page shows "Persian optimized" on the other language
versions of a post; its "Replicate" button stores a job in Redis and
dispatches this workflow. We:

  1. read the source commit's before/after of the source language file and
     the target language file's current version from the blog repo,
  2. split all three into sections by their "## " headings (anchors such as
     {#Reduce-Excel-File-Size-using-cURL-Commands} are the same in every
     language, so sections line up),
  3. for every section the source commit changed, ask the LLM to make the
     same change to the target's section, in the target language - code is
     copied exactly (only comments translated), untouched sections are never
     sent to the LLM,
  4. apply tag changes directly (tags are the same English list in every
     language file), and title/description only when asked,
  5. check the result (code identical to the source, headings kept, no text
     left in the source language, links that exist), then open a PR on the
     blog repo for review. Nothing is merged.

Redis key  replicate:<request_id>  (JSON, written by the dashboard's
lib/replicate.ts):
  in : {status: "queued", brand, owner, repo, sourceUrl, sourceLang, sourceFile,
        commitSha, targetUrl, targetLang, targetFile, options, requestedBy}
  out: {status: "running" | "success" | "nothing" | "error", message, prUrl?,
        sections?, warnings?}

Local test without Redis or a PR (prints the result):
  python .github/scripts/replicate_optimization.py --dry-run \
      --owner aspose-cloud --repo aspose-cloud-blog --commit fa256d1 \
      --source-file content/.../index.fa.md --target-file content/.../index.tr.md \
      --brand aspose.cloud --source-lang fa --target-lang tr --out /tmp/out.md
"""

import argparse
import ast
import base64
import difflib
import json
import os
import re
import sys
import time

import requests

GENERATOR_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "agent_engine", "blog_generator"))
sys.path.insert(0, GENERATOR_DIR)

TTL_SECONDS = 7 * 24 * 60 * 60
GH = "https://api.github.com"

LANG_NAMES = {
    "en": "English", "fa": "Persian (Farsi)", "th": "Thai", "ru": "Russian", "id": "Indonesian", "pt": "Portuguese",
    "vi": "Vietnamese", "fr": "French", "de": "German", "es": "Spanish", "it": "Italian", "ja": "Japanese",
    "ko": "Korean", "zh": "Simplified Chinese", "zh-hant": "Traditional Chinese", "zh-tw": "Traditional Chinese",
    "tr": "Turkish", "ar": "Arabic", "pl": "Polish", "uk": "Ukrainian", "el": "Greek", "he": "Hebrew",
    "nl": "Dutch", "sv": "Swedish", "cs": "Czech", "da": "Danish", "ka": "Georgian", "hi": "Hindi", "ms": "Malay",
    "hu": "Hungarian", "sk": "Slovak", "ro": "Romanian", "fi": "Finnish", "no": "Norwegian", "bg": "Bulgarian",
}
# Script of each language that doesn't use Latin letters, to catch text left
# in the source language (e.g. Persian sentences in a Portuguese file).
SCRIPTS = {
    "arabic": (r"[؀-ۿ]", {"fa", "ar"}),
    "hebrew": (r"[֐-׿]", {"he"}),
    "cyrillic": (r"[Ѐ-ӿ]", {"ru", "uk", "bg"}),
    "greek": (r"[Ͱ-Ͽ]", {"el"}),
    "thai": (r"[฀-๿]", {"th"}),
    "georgian": (r"[Ⴀ-ჿ]", {"ka"}),
    "devanagari": (r"[ऀ-ॿ]", {"hi"}),
    "hangul": (r"[가-힯]", {"ko"}),
    "kana": (r"[぀-ヿ]", {"ja"}),
}


# ------------------------------------------------------------------ io

class Job:
    def __init__(self, key: str | None):
        self.key = key
        if key:
            self.base = os.environ["KV_REST_API_URL"].rstrip("/")
            self.headers = {"Authorization": f"Bearer {os.environ['KV_REST_API_TOKEN']}"}

    def _redis(self, *command):
        r = requests.post(self.base, headers=self.headers, json=list(command), timeout=20)
        r.raise_for_status()
        return r.json().get("result")

    def load(self) -> dict | None:
        raw = self._redis("GET", self.key)
        return json.loads(raw) if raw else None

    def save(self, record: dict) -> None:
        if self.key:
            self._redis("SET", self.key, json.dumps(record, ensure_ascii=False), "EX", str(TTL_SECONDS))


class Repo:
    def __init__(self, owner: str, repo: str, token: str | None):
        self.owner, self.repo = owner, repo
        self.h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            self.h["Authorization"] = f"Bearer {token}"

    def api(self, method: str, path: str, **kw):
        url = f"{GH}/repos/{self.owner}/{self.repo}" + (f"/{path}" if path else "")
        r = requests.request(method, url, headers=self.h, timeout=30, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"GitHub {method} {path}: {r.status_code} {r.text[:300]}")
        return r.json() if r.text else {}

    def file_at(self, path: str, ref: str) -> tuple[str, str]:
        """(text, blob sha) of a file at a ref."""
        d = self.api("GET", f"contents/{requests.utils.quote(path)}", params={"ref": ref})
        return base64.b64decode(d["content"]).decode("utf-8"), d["sha"]


# ------------------------------------------------------------------ markdown

def split_front_matter(text: str) -> tuple[str, str]:
    text = text.replace("\r\n", "\n")
    m = re.match(r"^---\n.*?\n---\n", text, re.S)
    return (m.group(0), text[m.end():]) if m else ("", text)


HEADING_RE = re.compile(r"^## (?!#)")
ANCHOR_RE = re.compile(r"\{#([^}]+)\}\s*$")


def sections(body: str) -> list[dict]:
    """Body split at "## " headings that are outside code fences.
    Each: {key, heading, text}. The part before the first heading is "_intro"."""
    out, cur, in_code = [], {"key": "_intro", "heading": "", "lines": []}, False
    for line in body.split("\n"):
        if line.lstrip().startswith("```"):
            in_code = not in_code
        if not in_code and HEADING_RE.match(line):
            out.append(cur)
            m = ANCHOR_RE.search(line)
            cur = {"key": m.group(1).lower() if m else None, "heading": line, "lines": [line]}
        else:
            cur["lines"].append(line)
    out.append(cur)
    for i, s in enumerate(out):
        s["text"] = "\n".join(s.pop("lines"))
        if s["key"] is None:
            s["key"] = f"_pos{i}"
    return out


def align(src: list[dict], tgt: list[dict]) -> dict[str, int]:
    """source section key -> index in target. By anchor first, then by position
    for sections without anchors (translations keep the same order)."""
    by_key = {s["key"]: i for i, s in enumerate(tgt)}
    out = {}
    for i, s in enumerate(src):
        if s["key"] in by_key:
            out[s["key"]] = by_key[s["key"]]
        elif len(src) == len(tgt):
            out[s["key"]] = i
    return out


def reorder_sections(texts: list[str], src_after: list[dict], where: dict[str, int]) -> tuple[list[str], bool]:
    """Put the target sections that match a source section into the source's new
    order. They swap among the slots they already occupy; unmatched target sections
    stay where they are. Each slot keeps its own surrounding blank lines, so a section
    moved off the end of the file still gets separated from the next one."""
    slots = sorted(where[s["key"]] for s in src_after if s["key"] in where)
    order = [where[s["key"]] for s in src_after if s["key"] in where]
    if order == slots:
        return texts, False
    out = list(texts)
    for slot, i in zip(slots, order):
        lead = re.match(r"^\n*", texts[slot]).group(0)
        trail = re.search(r"\n*$", texts[slot]).group(0)
        out[slot] = lead + texts[i].strip("\n") + trail
    return out, True


def norm(t: str) -> str:
    return "\n".join(l.rstrip() for l in t.strip().split("\n"))


LINK_LINE_RE = re.compile(r"\]\(https?://|\]\[\d+\]|^\s*\[\d+\]:\s*https?://|^\s*[*-]\s*\[")


def section_kind(before: str, after: str) -> str:
    """"links" when every changed line is a link line, else "content"."""
    changed = [l[1:] for l in difflib.unified_diff(before.split("\n"), after.split("\n"), lineterm="", n=0)
               if l[:1] in "+-" and not l.startswith(("+++", "---"))]
    changed = [l for l in changed if l.strip() and l.strip() != ">"]
    return "links" if changed and all(LINK_LINE_RE.search(l) for l in changed) else "content"


FENCE_RE = re.compile(r"^```.*?$\n(.*?)^```", re.S | re.M)


def code_blocks(text: str) -> list[str]:
    return FENCE_RE.findall(text)


def strip_comments(code: str) -> str:
    """Code with comments and blank lines removed - what must match exactly."""
    out = []
    for line in code.split("\n"):
        line = re.sub(r"(^|\s)//.*$", "", line)
        line = re.sub(r"(^|\s)#(\s.*)?$", "", line)
        if line.strip():
            out.append(line.rstrip())
    return "\n".join(out)


# ------------------------------------------------------------------ front matter

# Hugo front matter writes tags either inline - tags: ['a', 'b'] - or as a
# YAML block list (one "- a" line per tag, optionally quoted/indented).
TAGS_INLINE_RE = re.compile(r"^tags:[ \t]*(\[.*\])[ \t]*$", re.M)
TAGS_BLOCK_RE = re.compile(r"^tags:[ \t]*\n((?:[ \t]*-[ \t]+.*(?:\n|$))+)", re.M)


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return v


def _find_tags(fm: str):
    """(tags, match, style) or (None, None, None)."""
    m = TAGS_INLINE_RE.search(fm)
    if m:
        try:
            v = ast.literal_eval(m.group(1))
            if isinstance(v, list):
                return [str(x) for x in v], m, "inline"
        except (ValueError, SyntaxError):
            return None, None, None
    m = TAGS_BLOCK_RE.search(fm)
    if m:
        items = [_unquote(re.sub(r"^[ \t]*-[ \t]+", "", l)) for l in m.group(1).split("\n") if l.strip()]
        return items, m, "block"
    return None, None, None


def parse_tags(fm: str) -> list[str] | None:
    return _find_tags(fm)[0]


def apply_tags(src_before: str, src_after: str, tgt: str) -> tuple[str, str | None]:
    b, a = parse_tags(src_before), parse_tags(src_after)
    t, m, style = _find_tags(tgt)
    if b is None or a is None or b == a:
        return tgt, None
    if t is None:
        return tgt, "Tags not changed: the target file's tags couldn't be read."
    removed = {x.lower() for x in b} - {x.lower() for x in a}
    added = [x for x in a if x.lower() not in {y.lower() for y in b}]
    new = [x for x in t if x.lower() not in removed]
    new += [x for x in added if x.lower() not in {y.lower() for y in new}]
    if new == t:
        return tgt, None
    if style == "inline":
        block = "tags: [" + ", ".join(repr(x) for x in new) + "]"
        return tgt[: m.start()] + block + tgt[m.end():], None
    # Keep the target's own list layout (indent, quoting) for the lines.
    first = next(l for l in m.group(1).split("\n") if l.strip())
    indent = re.match(r"^([ \t]*)-", first).group(1)
    quote = '"' if re.match(r'^[ \t]*-[ \t]+"', first) else ""
    lines = "".join(f"{indent}- {quote}{x}{quote}\n" for x in new)
    if not m.group(1).endswith("\n"):
        lines = lines.rstrip("\n")
    return tgt[: m.start(1)] + lines + tgt[m.end(1):], None


def set_lastmod(fm: str, day: str) -> str:
    """lastmod = day: replace an existing lastmod, else add it after date:."""
    if re.search(r"^lastmod:.*$", fm, re.M):
        return re.sub(r"^lastmod:.*$", f"lastmod: {day}", fm, count=1, flags=re.M)
    if re.search(r"^date:.*$", fm, re.M):
        return re.sub(r"^(date:.*)$", rf"\1\nlastmod: {day}", fm, count=1, flags=re.M)
    return re.sub(r"\n---\n$", f"\nlastmod: {day}\n---\n", fm)


def check_refs(result: str, src_after: str, tgt_before: str, src_before: str, warnings: list[str]) -> None:
    """Whole-file check of reference links against the source."""
    uses, defs = set(ref_uses(result)), ref_defs(result)
    missing = sorted(uses - set(defs), key=int)
    if missing:
        warnings.append(f"Reference links used but not defined: {', '.join('[' + n + ']' for n in missing)}")
    if sorted(ref_uses(tgt_before)) == sorted(ref_uses(src_before)) and sorted(ref_uses(result)) != sorted(ref_uses(src_after)):
        warnings.append("Reference links [n] differ from the source's - check for a sentence the source deleted "
                        "that is still here (its link would now point to the wrong URL).")


META_KEYS = ("title", "seoTitle", "description", "summary")


def meta_value(fm: str, key: str) -> str | None:
    m = re.search(rf"^{key}:\s*(.*)$", fm, re.M)
    return m.group(1).strip() if m else None


# ------------------------------------------------------------------ llm

SYSTEM = """You update one section of a translated technical blog post (Hugo markdown) so it gets the same edits that were made to another language version of the same post.

You get:
- SOURCE BEFORE / SOURCE AFTER: the section in the source language before and after a human editor improved it.
- TARGET: the same section in the target language, as it is now.

Produce the TARGET section with the same edits applied. Rules:
1. Change only what changed between SOURCE BEFORE and SOURCE AFTER. Everything else in TARGET stays exactly as it is, word for word, and in the same place.
   - Whatever was DELETED in SOURCE AFTER (sentences, paragraphs, list items, images, links) must be deleted from TARGET too - find its translation in TARGET and remove it. Never keep it, never move it elsewhere.
   - Whatever was ADDED goes in the same position as in SOURCE AFTER. Whatever was MOVED moves the same way.
   - Reference-style links ([text][n]): use exactly the same reference numbers, in the same places, as SOURCE AFTER - the numbers may have been renumbered.
2. New or changed prose must be written in natural, fluent {target_name}. Never leave text in {source_name}.
3. Code blocks: copy the code from SOURCE AFTER exactly - same lines, identifiers, strings, URLs, flags, indentation. Only translate the text of code comments into {target_name}. Copy the ``` fence lines exactly as in SOURCE AFTER (don't add or remove a language name).
4. Keep the TARGET's own heading line (the line starting with "## ") exactly as it is.
5. Links to blog.{brand}: where SOURCE AFTER links to /{source_prefix}..., link to the same page under /{target_prefix}... instead. Translate the link text. Other links: copy as in SOURCE AFTER.
6. Images and figure shortcodes: keep src, width and height as in SOURCE AFTER; translate alt and caption text.
7. Keep markdown structure (lists, blockquotes, shortcodes, anchors like {{#...}}) as in SOURCE AFTER.

Return only the finished TARGET section between the lines <<<SECTION and SECTION>>>, nothing else."""


def llm_client():
    from openai import OpenAI
    from config import settings
    return OpenAI(base_url=settings.PROFESSIONALIZE_BASE_URL, api_key=settings.PROFESSIONALIZE_API_KEY_2, timeout=300, max_retries=1), settings.PROFESSIONALIZE_LLM_MODEL


def ask(client, model, system: str, user: str) -> str:
    last = None
    for attempt in range(3):
        try:
            r = client.chat.completions.create(model=model, temperature=0.2, max_tokens=12000,
                                               messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
            text = r.choices[0].message.content or ""
            if text.strip():
                return text
            last = "empty response"
        except Exception as e:  # the self-hosted endpoint drops long requests now and then
            last = f"{type(e).__name__}: {e}"
        print(f"   LLM attempt {attempt + 1} failed: {last}")
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"LLM failed 3 times: {last}")


def extract(text: str) -> str | None:
    m = re.search(r"<<<SECTION\n?(.*?)\n?SECTION>>>", text, re.S)
    if not m:
        return None
    # The model sometimes echoes the input's wrapper lines - drop them.
    # Includes broken markers like ">>" or "SECTION>>" (a lone ">" is a real blockquote line).
    junk = re.compile(r"^\s*(<{2,}|>{2,}|<*SECTION>*|</?[A-Za-z]*|\[/?[A-Z][A-Z ]*\])\s*$")
    lines = [l for l in m.group(1).split("\n") if not junk.match(l) or not l.strip()]
    return "\n".join(lines).strip("\n")


REF_USE_RE = re.compile(r"\]\[(\d+)\]")
REF_DEF_RE = re.compile(r"^\s*\[(\d+)\]:\s*(\S+)", re.M)


def ref_uses(text: str) -> list[str]:
    """Reference-link numbers used in the prose, in order ([text][n])."""
    return REF_USE_RE.findall(FENCE_RE.sub("", text))


def ref_defs(text: str) -> dict[str, str]:
    return dict(REF_DEF_RE.findall(text))


def check_section(out: str, src_after: str, tgt_heading: str, source_lang: str, target_lang: str, tgt_before: str,
                  src_before: str = "") -> str | None:
    """Problem with the LLM's section, or None."""
    if out.count("```") % 2:
        return "unbalanced ``` code fences"
    want, got = code_blocks(src_after), code_blocks(out)
    if len(want) != len(got):
        return f"{len(got)} code blocks instead of {len(want)} as in the source"
    for i, (w, g) in enumerate(zip(want, got), 1):
        if strip_comments(w) != strip_comments(g):
            diff = list(difflib.unified_diff(strip_comments(w).split("\n"), strip_comments(g).split("\n"), lineterm="", n=0))
            return f"code block {i} differs from the source: {' | '.join(diff[2:6])[:300]}"
    if tgt_heading and out.split("\n", 1)[0].strip() != tgt_heading.strip():
        return "heading line was changed"
    # When the target used the same reference links as the source did, it must
    # end up with the same ones as the source now has (a sentence the source
    # deleted, kept in the target, shows up here as a stale [n]).
    if src_before and sorted(ref_uses(tgt_before)) == sorted(ref_uses(src_before)):
        want_refs, got_refs = sorted(ref_uses(src_after)), sorted(ref_uses(out))
        if want_refs != got_refs:
            return (f"reference links [n] used are {got_refs} but the source now uses {want_refs} - "
                    "delete what the source deleted and use the source's numbers")
    prose = FENCE_RE.sub("", out)
    for pattern, langs in SCRIPTS.values():
        if source_lang in langs and target_lang not in langs:
            left = len(re.findall(pattern, prose)) - len(re.findall(pattern, FENCE_RE.sub("", tgt_before)))
            if left > 15:
                return f"about {left} characters are still in {LANG_NAMES.get(source_lang, source_lang)}"
    return None


def replicate_section(client, model, ctx: dict, src_b: str, src_a: str, tgt: str, heading: str) -> str:
    user = (f"Source language: {ctx['source_name']}\nTarget language: {ctx['target_name']}\n\n"
            f"[SOURCE BEFORE]\n{src_b}\n[/SOURCE BEFORE]\n\n[SOURCE AFTER]\n{src_a}\n[/SOURCE AFTER]\n\n[TARGET]\n{tgt}\n[/TARGET]")
    system = SYSTEM.format(**ctx)
    problem = None
    for _ in range(2):
        raw = ask(client, model, system, user if not problem else
                  user + f"\n\nYour previous answer was rejected: {problem}. Fix that and answer again.")
        out = extract(raw)
        if out is None:
            problem = "the answer was not between <<<SECTION and SECTION>>>"
            continue
        if heading and not out.startswith("## "):
            out = heading + "\n" + out  # model dropped the heading: put the target's back
        problem = check_section(out, src_a, heading, ctx["source_lang"], ctx["target_lang"], tgt, src_b)
        if not problem:
            return out
        print(f"   check failed: {problem}")
    raise RuntimeError(f"Section \"{heading or 'intro'}\": {problem}")


def translate_meta(client, model, ctx: dict, key: str, before: str, after: str, current: str) -> str:
    raw = ask(client, model,
              f"You translate one front-matter field of a blog post into {ctx['target_name']}. Return only the new value between <<<SECTION and SECTION>>>, keeping the same quoting style as CURRENT.",
              f"Field: {key}\nSource ({ctx['source_name']}) before: {before}\nSource after: {after}\nCURRENT ({ctx['target_name']}): {current}\n\n"
              "Make the same change to CURRENT that was made to the source.")
    out = extract(raw)
    if not out or "\n" in out.strip():
        raise RuntimeError(f"Couldn't translate {key}")
    return out.strip()


# ------------------------------------------------------------------ links

def fix_links(text: str, before: str, brand: str, target_lang: str, warnings: list[str]) -> str:
    """New links to this blog that don't exist: fall back to the English page."""
    pat = re.compile(rf"https://blog\.{re.escape(brand)}/[^\s)\"'>\]]+")
    known = set(pat.findall(before))
    seen = {}
    for url in set(pat.findall(text)) - known:
        try:
            ok = requests.head(url, allow_redirects=True, timeout=15).status_code == 200
        except requests.RequestException:
            ok = True  # can't tell - leave it
        if ok:
            continue
        m = re.match(rf"(https://blog\.{re.escape(brand)}/)([a-z]{{2}}(?:-[a-z]+)?)/(.+)$", url)
        if m and m.group(2) == target_lang:
            en = m.group(1) + m.group(3)
            try:
                en_ok = requests.head(en, allow_redirects=True, timeout=15).status_code == 200
            except requests.RequestException:
                en_ok = False
            if en_ok:
                seen[url] = en
                warnings.append(f"{url} doesn't exist, linked the English page instead.")
                continue
        warnings.append(f"Link may be broken: {url}")
    for a, b in seen.items():
        text = text.replace(a, b)
    return text


# ------------------------------------------------------------------ main

def run(job: dict, repo: Repo, dry_out: str | None = None) -> dict:
    o = job.get("options") or {}
    want = {"content": o.get("content", True), "links": o.get("links", True),
            "tags": o.get("tags", True), "meta": o.get("meta", False)}
    commit = repo.api("GET", f"commits/{job['commitSha']}")
    parent = commit["parents"][0]["sha"]
    default = repo.api("GET", "")["default_branch"]
    src_before, _ = repo.file_at(job["sourceFile"], parent)
    src_after, _ = repo.file_at(job["sourceFile"], commit["sha"])
    tgt_text, tgt_sha = repo.file_at(job["targetFile"], default)

    fm_b, body_b = split_front_matter(src_before)
    fm_a, body_a = split_front_matter(src_after)
    fm_t, body_t = split_front_matter(tgt_text)
    sb, sa, st = sections(body_b), sections(body_a), sections(body_t)
    warnings: list[str] = []

    keys_b, keys_a = [s["key"] for s in sb], [s["key"] for s in sa]
    reordered = keys_b != keys_a
    # A pure reorder (same sections, new order) is replicated by moving the target's
    # sections; matched by anchor, so it works across languages. Sections without an
    # anchor get positional keys, so moving one shows up as add/remove and is refused.
    if reordered and (sorted(keys_b) != sorted(keys_a) or len(set(keys_a)) != len(keys_a)):
        raise RuntimeError("The source commit added or removed sections - replicate that by hand.")
    where = align(sa, st)
    ctx = {"source_lang": job["sourceLang"], "target_lang": job["targetLang"],
           "source_name": LANG_NAMES.get(job["sourceLang"], job["sourceLang"]),
           "target_name": LANG_NAMES.get(job["targetLang"], job["targetLang"]),
           "brand": job["brand"],
           "source_prefix": "" if job["sourceLang"] == "en" else job["sourceLang"] + "/",
           "target_prefix": "" if job["targetLang"] == "en" else job["targetLang"] + "/"}

    by_key_b = {s["key"]: s for s in sb}
    changed = [(by_key_b[a["key"]], a) for a in sa if norm(by_key_b[a["key"]]["text"]) != norm(a["text"])]
    todo, skipped = [], []
    for b, a in changed:
        kind = section_kind(b["text"], a["text"])
        heading = st[where[a["key"]]]["heading"] if a["key"] in where else a["heading"]
        label = heading[3:].split("{#")[0].strip() or "Intro"
        if not want[kind]:
            skipped.append(f"{label} ({kind}, option off)")
            continue
        if a["key"] not in where:
            warnings.append(f"Section \"{label}\" has no matching section in the target - skipped.")
            continue
        todo.append((b, a, where[a["key"]], label, kind))

    client = model = None
    if todo or (want["meta"] and any(meta_value(fm_b, k) != meta_value(fm_a, k) for k in META_KEYS)):
        client, model = llm_client()

    new_sections = [s["text"] for s in st]
    done = []
    for b, a, i, label, kind in todo:
        print(f"→ {label} ({kind})")
        sys.stdout.flush()
        out = replicate_section(client, model, ctx,
                                b["text"].strip("\n"), a["text"].strip("\n"), st[i]["text"].strip("\n"), st[i]["heading"])
        # keep the blank lines around the section as they were
        lead = re.match(r"^\n*", st[i]["text"]).group(0)
        trail = re.search(r"\n*$", st[i]["text"]).group(0)
        new_sections[i] = lead + out + trail
        done.append(label)

    if reordered:
        new_sections, moved = reorder_sections(new_sections, sa, where)
        if moved:
            done.append("Section order")
        elif sum(s["key"] in where for s in sa if not s["key"].startswith("_")) < 2:
            warnings.append("The source reordered sections but the target's sections could not be matched - order left as is.")

    new_fm = fm_t
    if want["tags"]:
        new_fm, w = apply_tags(fm_b, fm_a, new_fm)
        if w:
            warnings.append(w)
        elif new_fm != fm_t:
            done.append("Tags")
    if want["meta"]:
        for k in META_KEYS:
            vb, va, vt = meta_value(fm_b, k), meta_value(fm_a, k), meta_value(new_fm, k)
            if vb != va and va is not None and vt is not None:
                nv = translate_meta(client, model, ctx, k, vb or "", va, vt)
                new_fm = re.sub(rf"^{k}:.*$", lambda _m: f"{k}: {nv}", new_fm, count=1, flags=re.M)
                done.append(k)

    result_text = new_fm + "\n".join(new_sections)
    if want["links"] or want["content"]:
        result_text = fix_links(result_text, tgt_text, job["brand"], job["targetLang"], warnings)
    check_refs(result_text, src_after, tgt_text, src_before, warnings)

    if norm(result_text) == norm(tgt_text):
        return {"status": "nothing", "message": "The target already has these changes (or every changed part was switched off).",
                "skipped": skipped, "warnings": warnings}

    # The target is being optimized today: date it so, like the source was.
    today = time.strftime("%Y-%m-%d", time.gmtime())
    fm_r, body_r = split_front_matter(result_text)
    result_text = set_lastmod(fm_r, today) + body_r
    done.append(f"lastmod {today}")

    if dry_out:
        with open(dry_out, "w", encoding="utf-8") as f:
            f.write(result_text)
        return {"status": "success", "message": f"Dry run: wrote {dry_out}", "sections": done, "skipped": skipped, "warnings": warnings}

    # Branch + commit + PR on the blog repo. Never merged here.
    slug = job["targetUrl"].rstrip("/").split("/")[-1][:50]
    branch = f"replicate/{job['targetLang']}-{slug}-{job['id'][:8]}"
    head = repo.api("GET", f"git/ref/heads/{default}")["object"]["sha"]
    repo.api("POST", "git/refs", json={"ref": f"refs/heads/{branch}", "sha": head})
    src_lang_name, tgt_lang_name = ctx["source_name"], ctx["target_name"]
    repo.api("PUT", f"contents/{requests.utils.quote(job['targetFile'])}", json={
        "message": f"{slug} ({job['targetLang']}): replicate {job['sourceLang']} optimization {job['commitSha'][:7]}",
        "content": base64.b64encode(result_text.encode("utf-8")).decode(),
        "sha": tgt_sha, "branch": branch})
    body = "\n".join([
        f"Replicates the optimization of the **{src_lang_name}** version ({job['sourceUrl']}, commit {commit['html_url']}) "
        f"to the **{tgt_lang_name}** version ({job['targetUrl']}).",
        "",
        "**Changed:** " + (", ".join(done) or "-"),
        *([f"**Not replicated:** {', '.join(skipped)}"] if skipped else []),
        *(["", "**Check:**", *[f"- {w}" for w in warnings]] if warnings else []),
        "",
        "Code is identical to the source (only comments translated). Review the wording, merge, then mark the page Optimized on the Recovery page.",
        f"Requested by {job.get('requestedBy', '-')} from Blog Command Center.",
    ])
    pr = repo.api("POST", "pulls", json={"title": f"Replicate optimization to {tgt_lang_name}: {slug}",
                                         "head": branch, "base": default, "body": body})
    return {"status": "success", "message": f"PR #{pr['number']} opened", "prUrl": pr["html_url"],
            "sections": done, "skipped": skipped, "warnings": warnings}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    for a in ("owner", "repo", "commit", "source-file", "target-file", "brand", "source-lang", "target-lang", "out"):
        ap.add_argument(f"--{a}")
    args = ap.parse_args()

    if args.dry_run:
        job = {"id": "dryrun00", "brand": args.brand, "commitSha": args.commit, "sourceFile": args.source_file,
               "targetFile": args.target_file, "sourceLang": args.source_lang, "targetLang": args.target_lang,
               "sourceUrl": "-", "targetUrl": args.target_file, "options": {}}
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        res = run(job, Repo(args.owner, args.repo, token), dry_out=args.out)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["status"] != "error" else 1

    store = Job(f"replicate:{os.environ['REQUEST_ID']}")
    job = store.load()
    if not job:
        print("❌ job not found (expired?)")
        return 1
    store.save({**job, "status": "running", "message": "Replicating…"})
    try:
        res = run(job, Repo(job["owner"], job["repo"], os.environ["GH_TOKEN"]))
    except Exception as e:
        res = {"status": "error", "message": str(e)[:500]}
    store.save({**job, **res, "finishedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    print(f"Result: {res['status']} - {res['message']}")
    for w in res.get("warnings", []):
        print(f"  ⚠ {w}")
    return 0 if res["status"] != "error" else 1


if __name__ == "__main__":
    sys.exit(main())
