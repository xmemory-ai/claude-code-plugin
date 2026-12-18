#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "beautifulsoup4>=4.12,<5",
#     "lxml>=5,<7",
#     "markdown-it-py>=3,<5",
#     "markdownify>=0.13,<2",
# ]
# ///
"""Documentation ingestion for the xmemory ingest-docs skill.

The agent running the skill never reads a corpus into its own context. This script does the
bulk work instead: it finds the pages a source offers, normalises them to Markdown, splits them
into section-sized chunks that carry their page, section and source URL, and writes those chunks
to xmemory instances through ``xmemcli`` - resumably, so a rerun skips what already landed.

Python 3.9+. Markdown is read by markdown-it-py, a pure-Python CommonMark parser, and HTML pages by
the other locked dependencies declared at the top of this file; ``uv run`` installs them on first
use, and without uv, Markdown sources need only markdown-it-py installed.
Every call to xmemory goes through ``xmemcli``, so the credential stays with the CLI and never
passes through this script.

    uv run ingest.py discover SOURCE... --run DIR [--include TEXT]... [--exclude TEXT]...
    uv run ingest.py prepare --run DIR [--max-chars N] [--refresh]
    uv run ingest.py sample --run DIR --questions FILE [--per-question N]
    uv run ingest.py write --run DIR --instance ID [--instance ID]... (--chunks IDS | --all) [--sync]
    uv run ingest.py status --run DIR
    uv run ingest.py ask --run DIR --instance ID [--instance ID]... --questions FILE

Each command prints one JSON document on stdout; progress goes to stderr.
"""

from __future__ import annotations

import argparse
import bisect
import concurrent.futures
import functools
import hashlib
import html
import http.client
import itertools
import json
import math
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Container, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, NamedTuple

MAX_CHARS_DEFAULT = 6000
# A single code block is never split below this multiple of --max-chars.
HARD_MAX_FACTOR = 3
# Windows caps a whole command line at 32,767 characters, and a chunk travels as one argument.
WINDOWS_ARG_LIMIT = 30000
# How a failed write that may nevertheless have been stored is reported, logged and counted.
MAY_HAVE_LANDED = "it may have landed - check whether it is stored, then --mark-stored or --resend-unknown"
# How a refused write's error starts on its way out of `submit`; the rest is the server's message.
REFUSED = "refused: "
# How a chunk whose file no longer holds the text its manifest row describes is reported: it is not sent.
CHUNK_CHANGED = "the chunk's file no longer matches the manifest, so nothing was sent"
# What to do about a refused chunk; the report carries it when there is one.
REFUSED_NEXT = (
    "nothing of a refused chunk was stored. For each record its refusal names: if the chunk's text states the "
    "missing key part or field, change the instance's description so extraction states it, then rerun with "
    "--resend-refused; if the text does not state it, change the description so extraction leaves such a record "
    "out, then rerun with --resend-refused to store the chunk's other records, and to store that record too, ask "
    "the user for what is missing and write it by its whole key with `xmemcli --json --instance-id <id> write "
    "--mutations-file <file>`; if a record would clear a required field, change the description so extraction "
    "gives that field a value or leaves it out to keep the stored one, then rerun with --resend-refused"
)
# What to do about a chunk held for a repeated heading path; the report carries it when there is one.
REPEATED_PATH_NEXT = (
    "these chunks hold a heading path their page uses for more than one section, which a key on its section cannot "
    "tell apart: written as they are, those sections' records would share one key. Key every type keyed on its "
    "section on a value its records state as well, such as the thing's name, marked required (check the change "
    "with `xmemcli schema dry-run` first), checking every page and path prepare's repeated_paths_file lists, then "
    "pass --repeated-paths-keyed on the write that sends them. Nothing is "
    "remembered: it releases them for that write alone, so pass it on a later write only while the instance's keys "
    "still allow for repeated paths"
)
# What to do about a chunk held for a size cut that changes its section; the report carries it when there is one.
CUT_CHANGED_NEXT = (
    "these chunks are parts of a section too long for one chunk, and cutting it changes what the parser reads in it "
    "(a table's rows, inline code, a code block or a heading, as for code inside a list inside a quote, text read as "
    "a heading once a cut starts a line with it, or a list item's heading a cut leaves outside the item), or a "
    "boundary cuts them off from raw HTML an earlier chunk opens (a textarea or a comment running on past a "
    "section's end), so they would read a heading tag that HTML holds as a heading: sent, they would store that "
    "content changed. Split the section on its page under headings of its own, close such an element in the section "
    "that opens it, or raise --max-chars so the text fits one chunk, then prepare again; no flag releases them as "
    "they are"
)
# What to do about a chunk held for a source it shares with another page; the report carries it when there is one.
SHARED_SOURCE_NEXT = (
    "these chunks come from pages whose Source: lines xmemory may read as one (prepare's shared_sources_file lists "
    "every such collision). If two are one page, leave all but one out with --exclude =URL, its exact URL, repeating "
    "the run's earlier excludes with it since a new --exclude replaces them, and prepare again; that alone ends the "
    "hold when the run never wrote the page left out, and when it did, its records are the same page's, so pass "
    "--shared-sources-keyed on the write that sends the kept page. Otherwise key every "
    "type keyed on the source, a page record keyed on its URL included, on a value its records state as well, or "
    "make the description leave such records out, then pass --shared-sources-keyed on the write that sends them. "
    "Nothing is remembered: it releases every such chunk that write sends, for that write alone, so check each "
    "collision the file lists before passing it, on a later write too"
)
# Why a chunk is held for a shared source when the page it collides with is compared only because of a write logged
# by its chunk alone, which no record of the run traces to a page: the hold says so, as `prepare` does.
UNTRACED_SOURCE = (
    "a write this run logged by its chunk alone, under an id no record of the run traces to a page, may have stored "
    "records under any page's source, so every page discovered is compared, and this collision is with one only that "
    "comparison brings in (prepare's shared_sources_untraced lists them)"
)
# What to settle before writing a run an earlier version prepared and wrote; prepare's report carries it then.
EARLIER_VERSION_NEXT = (
    "an earlier version of this script prepared this run, and this one writes each section's `Section path:` line "
    "into its chunks, so every chunk reads as changed and the next `write --all` sends each written one again. A "
    "rewrite does not take back what the earlier version stored, so records of a type keyed on nothing they state "
    "would be stored twice: key every such type on values its records state, or leave its records out (SKILL.md, "
    "Keys), before that write"
)
# Pause before asking again for a finished write's report, times the attempt.
REPORT_RETRY_SECONDS = 5
USER_AGENT = "xmemory-ingest-docs/1.0 (+https://xmemory.ai)"
FETCH_TIMEOUT = 30
FETCH_CONCURRENCY = 8
MAX_FETCH_BYTES = 50 * 1024 * 1024
MAX_CHILD_SITEMAPS = 100

TEXT_EXTS = {".md", ".mdx", ".markdown", ".txt"}
# Formats that carry documentation but need converting to Markdown first; discovery reports them.
DOCUMENT_EXTS = {
    ".pdf", ".docx", ".doc", ".pptx", ".ppt", ".odt", ".rtf", ".epub", ".rst", ".adoc", ".asciidoc",
    ".tex", ".org", ".ipynb", ".json", ".yaml", ".yml", ".xlsx", ".csv",
}
# Characters that render as nothing and would only split words and headings.
INVISIBLE = re.compile("[\u200b\u2060\ufeff]")
HTML_EXTS = {".html", ".htm"}
SKIP_EXTS = {
    ".pdf", ".zip", ".gz", ".tar", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
    ".css", ".js", ".mjs", ".map", ".woff", ".woff2", ".ttf", ".mp4", ".mp3", ".json", ".yaml",
    ".yml", ".csv", ".docx", ".pptx", ".xlsx",
}
SKIP_EXTS |= DOCUMENT_EXTS

# xmemcli exit codes (see `xmemcli help`).
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_HTTP = 3
EXIT_AUTH = 4
EXIT_TIMEOUT = 5
EXIT_QUOTA = 6
EXIT_STILL_PROCESSING = 8
LOCAL_TIMEOUT = 124
LOCAL_SPAWN_ERROR = 126

TERMINAL_WRITE_STATES = {"completed", "failed", "not_found"}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class UsageError(Exception):
    """A problem the caller has to fix; reported as {"error": ...} with exit 2."""


def emit(doc: Any) -> None:
    json.dump(doc, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()


def progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def short_hash(text: str, length: int = 12) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:length]


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


# --------------------------------------------------------------------------------------------
# The run directory
# --------------------------------------------------------------------------------------------


class Run:
    """Everything one ingestion keeps on disk. Safe to delete; nothing else reads it."""

    def __init__(self, root: str) -> None:
        self.root = Path(root)
        self.config = self.root / "run.json"
        # The mark of a `prepare` that has not yet published its manifest. A file of its own, not a key of the config:
        # `discover` saves the config without the run's lock, from a copy it may have read before the prepare began.
        self.preparing = self.root / "preparing"
        self.pages = self.root / "pages.jsonl"
        self.skipped_file = self.root / "skipped.jsonl"
        self.page_dir = self.root / "pages"
        self.chunk_dir = self.root / "chunks"
        self.manifest = self.root / "manifest.jsonl"
        # Every chunk id a `prepare` of the run gave, with its page's source, kept after the page leaves the manifest: a
        # write an older version logged by its chunk alone is traced to its page through it.
        self.chunk_pages = self.root / "chunk_pages.json"
        self.state = self.root / "state.jsonl"
        # Each instance a `write` named (`WriteLog`).
        self.instance_log = self.root / "instances.jsonl"
        # Every collision of sources `prepare` found, each with every page: its report shows the first 20.
        self.shared_sources = self.root / "shared_sources.json"
        # Every page `prepare` found repeating a heading path, each with every such path: its report shows the first 20.
        self.repeated_paths = self.root / "repeated_paths.json"
        self.pilot_dir = self.root / "pilot"
        self.answers = self.root / "answers.jsonl"

    def ensure(self) -> None:
        for d in (self.root, self.page_dir, self.chunk_dir, self.pilot_dir):
            d.mkdir(parents=True, exist_ok=True)

    def load_config(self) -> dict[str, Any]:
        if not self.config.exists():
            return {}
        return json.loads(self.config.read_text(encoding="utf-8"))

    def load_chunk_pages(self) -> dict[str, str]:
        if not self.chunk_pages.exists():
            return {}
        return json.loads(self.chunk_pages.read_text(encoding="utf-8"))

    def save_config(self, config: dict[str, Any]) -> None:
        write_atomic(self.config, json.dumps(config, indent=2, ensure_ascii=False) + "\n")

    def load_manifest(self) -> list[dict[str, Any]]:
        if not self.manifest.exists():
            raise UsageError(f"no manifest in {self.root}; run `prepare` first")
        return read_jsonl(self.manifest)


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    if not path.exists():
        return rows
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                # A line cut short when a run was stopped mid-append; every complete line before it stands.
                continue
    return rows


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    write_atomic(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


# --------------------------------------------------------------------------------------------
# URLs and fetching
# --------------------------------------------------------------------------------------------


def is_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def canonical_key(location: str) -> str:
    """One key per page, whichever of its renderings (HTML, .md, index.html.md) was linked."""
    if not is_url(location):
        return os.path.normpath(location)
    parts = urllib.parse.urlsplit(location)
    path = parts.path
    for suffix in ("/index.html.md", "/index.md", "/index.html", ".html.md", ".md", ".mdx", ".html"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    path = path.rstrip("/") or "/"
    # The query stays: on some sites (a wiki's index.php?title=...) it is what names the page.
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))


def extension(location: str) -> str:
    path = urllib.parse.urlsplit(location).path if is_url(location) else location
    return os.path.splitext(path)[1].lower()


@dataclass
class Response:
    status: int
    content_type: str
    text: str
    url: str
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200

    @property
    def media_type(self) -> str:
        return self.content_type.split(";")[0].strip().lower()


def looks_like_html(text: str) -> bool:
    head = text.lstrip()[:300].lower()
    return head.startswith(("<!doctype html", "<html", "<head")) or "<body" in head


def http_get(url: str, attempts: int = 3) -> Response:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/markdown, text/plain;q=0.9, text/html;q=0.8, */*;q=0.1",
    }
    last_error = ""
    for attempt in range(attempts):
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as resp:
                raw = resp.read(MAX_FETCH_BYTES + 1)
                if len(raw) > MAX_FETCH_BYTES:
                    return Response(0, "", "", url, f"larger than {MAX_FETCH_BYTES} bytes")
                charset = resp.headers.get_content_charset() or "utf-8"
                try:
                    text = raw.decode(charset, errors="replace")
                except LookupError:
                    text = raw.decode("utf-8", errors="replace")
                return Response(resp.status, resp.headers.get("Content-Type", ""), text, resp.geturl())
        except ValueError as exc:
            return Response(0, "", "", url, f"not a fetchable URL: {exc}")
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = int(retry_after) if retry_after and retry_after.isdigit() else 2 ** (attempt + 1)
                time.sleep(min(delay, 60))
                continue
            return Response(exc.code, "", "", url, last_error)
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError, OSError) as exc:
            last_error = str(getattr(exc, "reason", exc)) or exc.__class__.__name__
            if attempt + 1 < attempts:
                time.sleep(2 ** (attempt + 1))
                continue
    return Response(0, "", "", url, last_error or "request failed")


def is_markdown_response(resp: Response) -> bool:
    if not resp.ok or not resp.text.strip() or looks_like_html(resp.text):
        return False
    return resp.media_type in ("text/markdown", "text/x-markdown", "text/plain", "")


class Fetcher:
    """Fetches a page as Markdown, preferring the site's own Markdown rendering.

    Many documentation sites serve every page as Markdown at a sibling URL (``page.md``, or
    ``page/index.html.md`` per the llms.txt convention). The first page on a host finds which
    one works; later pages go straight to it. Sites without one are converted from HTML.
    """

    VARIANTS = ("llmstxt", "md", "dir_index")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._variant: dict[str, str] = {}
        self._misses: dict[str, int] = {}

    @staticmethod
    def variant_url(url: str, variant: str) -> str:
        parts = urllib.parse.urlsplit(url)
        path = parts.path or "/"
        if variant == "llmstxt":
            new = path + "index.html.md" if path.endswith("/") else path + ".md"
        elif variant == "md":
            stripped = path.rstrip("/")
            new = stripped + ".md" if stripped else "/index.md"
        else:
            new = path.rstrip("/") + "/index.html.md"
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, new, "", ""))

    def fetch(self, url: str) -> tuple[str, str]:
        """Return (markdown, html_title) or raise RuntimeError with the reason."""
        if extension(url) in TEXT_EXTS:
            resp = http_get(url)
            if not resp.ok:
                raise RuntimeError(resp.error or f"HTTP {resp.status}")
            if looks_like_html(resp.text):
                return html_to_markdown(resp.text)
            return resp.text, ""
        host = urllib.parse.urlsplit(url).netloc.lower()
        with self._lock:
            known = self._variant.get(host)
            misses = self._misses.get(host, 0)
        if urllib.parse.urlsplit(url).query:
            candidates: tuple[str, ...] = ()  # the query may select the page; a sibling .md would not
        elif known:
            candidates = (known,)
        elif misses < 3:
            candidates = self.VARIANTS
        else:
            candidates = ()
        tried = set()
        for variant in candidates:
            candidate = self.variant_url(url, variant)
            if candidate in tried:
                continue
            tried.add(candidate)
            resp = http_get(candidate, attempts=2)
            if is_markdown_response(resp):
                with self._lock:
                    self._variant.setdefault(host, variant)
                return resp.text, ""
        if not known and candidates:
            with self._lock:
                self._misses[host] = self._misses.get(host, 0) + 1
        resp = http_get(url)
        if not resp.ok:
            raise RuntimeError(resp.error or f"HTTP {resp.status}")
        if is_markdown_response(resp):
            return resp.text, ""
        if resp.media_type not in ("text/html", "application/xhtml+xml", "") and not looks_like_html(resp.text):
            raise RuntimeError(f"unsupported content type {resp.media_type or 'unknown'}")
        return html_to_markdown(resp.text)


# --------------------------------------------------------------------------------------------
# HTML to Markdown
# --------------------------------------------------------------------------------------------

# Page chrome, dropped wherever it sits. A <header> stays when the main content is found: inside
# <main> or <article> it usually holds the page title.
CHROME_TAGS = [
    "script", "style", "noscript", "svg", "template", "iframe", "button", "form", "select", "canvas",
    "dialog", "nav", "aside", "footer",
]
CHROME_ROLES = ["navigation", "search", "banner", "contentinfo", "complementary"]


def code_language(element: Any) -> str:
    """The language a <pre> block declares on itself or its <code>, as `language-x` or `lang-x`."""
    for node in (element, element.find("code")):
        for name in (node.get("class") or []) if node is not None else []:
            match = re.match(r"(?:language|lang)-([\w+#.-]+)$", name)
            if match:
                return match.group(1)
    return ""


def tidy_prose(markdown: str) -> str:
    """Clean up converted prose - permalink marks, invisible characters, trailing spaces, runs of
    blank lines - and leave fenced code exactly as rendered, where any of them can be content."""
    out: list[str] = []
    fence: str | None = None
    blank = 0
    for line in markdown.split("\n"):
        if fence is not None:
            out.append(line)
            if re.match(r"^\s*" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*$", line):
                fence = None
            continue
        opener = FENCE_OPEN.match(line)
        if opener:
            fence = opener.group(1)
            out.append(line.rstrip())
            blank = 0
            continue
        # Doc generators end headings and API signatures with a permalink mark.
        line = re.sub(r"[ \t]*\u00b6[ \t]*$", "", INVISIBLE.sub("", line)).rstrip(" \t")
        blank = blank + 1 if not line else 0
        if blank < 2:
            out.append(line)
    return "\n".join(out).strip()


# A `<` that opens a tag, an end tag, a comment or a declaration in HTML, or ends a piece of text, where the piece an
# inline element holds next may go on with the name (`&lt;<span>h2</span>&gt;`).
TAG_OPENING = re.compile(r"<(?=[A-Za-z/!?]|$)")
# A run of backslashes before such a `<`, or ending a piece of text, where the next piece may start with one: each is
# doubled, so the run stays text and never escapes the backslash that keeps the `<` text.
BACKSLASHES_BEFORE_TAG = re.compile(r"\\+(?=<|$)")

# The version of the Markdown a fetched page converts to (`html_to_markdown`, `tidy_prose`), in the name of each page a
# run keeps (`load_page_body`). Raise it with any change to what a page converts to.
CONVERSION_VERSION = 3


def html_to_markdown(document: str) -> tuple[str, str]:
    """Convert an HTML page to Markdown, keeping the main content: (markdown, <title>).

    Parsing is left to lxml through BeautifulSoup, which closes elements the way browsers do (HTML
    lets many end tags be left out), and rendering to markdownify. Both are the script's locked
    dependencies, installed by `uv run`; a corpus that is all Markdown never needs them.
    """
    try:
        from bs4 import BeautifulSoup
        from markdownify import MarkdownConverter
    except ImportError as exc:
        raise RuntimeError("HTML pages need the script's parser libraries: run the script with `uv run`") from exc
    soup = BeautifulSoup(document, "lxml")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for element in soup.find_all(CHROME_TAGS) + soup.find_all(attrs={"role": CHROME_ROLES}):
        element.decompose()
    main = soup.find("main") or soup.find("article") or soup.find(attrs={"role": "main"})
    if main is None or len(main.get_text(strip=True)) < 200:
        # No main region, or one too thin to be the content: take the whole page without its header.
        main = soup.body or soup
        for element in main.find_all("header"):
            element.decompose()
    for anchor in main.find_all("a", class_="headerlink"):
        anchor.decompose()
    # A browser shows an element named like a heading beyond the six HTML defines (`<h0>`, `<h7>`) as its text alone,
    # where markdownify would write a heading: it is its text alone here too.
    for element in main.find_all(re.compile(r"^h\d+$")):
        if not re.fullmatch(r"h[1-6]", element.name):
            element.unwrap()
    # Markdown has no heading inside a table cell: one the page writes there stays a heading element in the cell, which
    # holds its section (`html_headings`), rather than becoming the cell's text under the section around the table. It
    # is carried through the conversion as a `cellheading` element; one the page itself names so is its text alone.
    for element in main.find_all("cellheading"):
        element.unwrap()
    for heading in main.find_all(re.compile(r"^h[1-6]$")):
        if heading.find_parent(["td", "th"]) is not None:
            heading["data-heading"] = heading.name
            heading.name = "cellheading"
    class Converter(MarkdownConverter):  # type: ignore[misc, valid-type]
        """markdownify, with `|` escaped inside table cells so `string | null` stays one cell."""

        def escape(self, text: str, *args: Any, **kwargs: Any) -> str:
            # Text the page escapes (`&lt;h2&gt;`) stays text: a `<` that would open a tag or a comment is escaped, so
            # the Markdown opens no element the page does not hold, and text that would read as a heading (`## Other`,
            # or a line of `=` or `-` under a line break) is escaped, so it opens no section the page does not hold.
            # Each piece of text is escaped alone, so a `<` or a heading mark ending one is escaped too, as the piece
            # after it may complete the tag or the heading, and backslashes before a `<` are kept as text. Invisible
            # characters are dropped first, as `tidy_prose` drops them from the Markdown, so none hides such text from
            # the check. Code keeps its text as written.
            escaped = super().escape(INVISIBLE.sub("", text), *args, **kwargs)
            escaped = BACKSLASHES_BEFORE_TAG.sub(lambda run: run.group(0) * 2, escaped)
            escaped = TAG_OPENING.sub(r"\\<", escaped)
            return HEADING_LOOKALIKE.sub(r"\1\\\2", escaped)

        def convert_cellheading(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            tag = el.get("data-heading", "h2")
            return f"<{tag}>{text.strip()}</{tag}>"

        def convert_td(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            return super().convert_td(el, text.replace("|", "\\|"), *args, **kwargs)

        def convert_th(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            return super().convert_th(el, text.replace("|", "\\|"), *args, **kwargs)

        def convert_pre(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
            # A sample that itself contains a ``` line would close a three-backtick fence early,
            # so the fence is made longer than any backtick run inside the code.
            rendered = super().convert_pre(el, text, *args, **kwargs)
            longest = max((len(run) for run in re.findall(r"`{3,}", text)), default=0)
            if not longest:
                return rendered
            fence = "`" * (longest + 1)
            match = re.match(r"(\s*)```([^\n]*\n)(.*\n)```(\s*)$", rendered, re.S)
            return f"{match.group(1)}{fence}{match.group(2)}{match.group(3)}{fence}{match.group(4)}" if match else rendered

    converter = Converter(
        # Link targets are mostly site-relative paths and permalink anchors: noise to extraction,
        # and tokens on every write. Their text stays; images carry nothing to extract.
        strip=["a", "img"],
        heading_style="ATX",
        bullets="-",
        escape_underscores=False,
        escape_asterisks=False,
        escape_misc=False,
        code_language_callback=code_language,
    )
    markdown = tidy_prose(converter.convert_soup(main))
    if not markdown:
        raise RuntimeError("no readable text in the HTML (a JavaScript-rendered page?)")
    return markdown + "\n", title


# --------------------------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------------------------

LLMS_FULL_MARKER = re.compile(r"^# (?P<title>[^\n]+)\n(?:Source|URL|Canonical page): *(?P<url>\S+)[ \t]*$", re.M)
LLMS_LINK = re.compile(r"^\s*[-*+]\s*\[(?P<title>[^\]]+)\]\((?P<url>[^)\s]+)\)")
SITEMAP_LOC = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.S | re.I)


def page_group(location: str, root: str | None = None) -> str:
    if is_url(location):
        segments = [s for s in urllib.parse.urlsplit(location).path.split("/") if s]
        if not segments:
            return "(root)"
        first = segments[0]
        return re.sub(r"\.(md|mdx|html?|txt)$", "", first) if len(segments) == 1 else first
    if root:
        rel = os.path.relpath(location, root)
        head = rel.split(os.sep)[0]
        return head if os.sep in rel else "(root)"
    return "(root)"


def looks_like_api_spec(path: str) -> bool:
    """Whether a JSON or YAML file is an OpenAPI / Swagger document rather than site config.

    A local file is judged by its opening lines. A linked one is not fetched while discovering, so
    only its file name can say so: `openapi3.json`, `swagger.yaml`, `api-docs.json`. The names of
    those judged otherwise are still reported, so a spec under another name is not lost silently.
    """
    if is_url(path):
        location = urllib.parse.urlsplit(path).path.lower()
        name = location.rsplit("/", 1)[-1]
        return "/.well-known/" not in location and re.search(
            r"(?:^|[._-])(?:openapi|swagger|apispec|oas|api-?docs|apis?)\d*(?:[._-]|$)", name
        ) is not None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    # `openapi: 3.1.0`, `"swagger": "2.0"`, minified or not: the key followed by its version.
    return re.search(r"""\b(openapi|swagger)["']?\s*:\s*["']?[23]\.""", head, re.I) is not None


def skippable(location: str) -> bool:
    ext = extension(location)
    name = location.rstrip("/").rsplit("/", 1)[-1].lower()
    return ext in SKIP_EXTS or name in ("llms.txt", "llms-full.txt")


class Discovery:
    def __init__(self, run: Run) -> None:
        self.run = run
        self.pages: list[dict[str, Any]] = []
        self.keys: set[str] = set()
        self.notes: list[dict[str, Any]] = []
        self.skipped = 0
        self.skipped_types: dict[str, int] = {}
        self.skipped_examples: dict[str, list[str]] = {}
        # Every skipped location, for the run's `skipped.jsonl`: the output shows only examples.
        self.skipped_all: list[dict[str, str]] = []
        self.skipped_keys: set[str] = set()

    def skip(self, location: str) -> None:
        key = canonical_key(location)
        if key in self.skipped_keys:
            return
        self.skipped_keys.add(key)
        self.skipped += 1
        kind = extension(location) or "(no extension)"
        if kind in (".json", ".yaml", ".yml") and not looks_like_api_spec(location):
            kind += " (not an API spec)"
        self.skipped_all.append({"location": location, "kind": kind})
        self.skipped_types[kind] = self.skipped_types.get(kind, 0) + 1
        examples = self.skipped_examples.setdefault(kind, [])
        if len(examples) < 3:
            examples.append(location)

    def add(self, url: str, title: str = "", group: str = "", body: str | None = None, local: bool = False) -> None:
        key = canonical_key(url)
        if key in self.keys:
            return
        if body is None and skippable(url):
            if not url.rstrip("/").lower().endswith(("llms.txt", "llms-full.txt")):
                self.skip(url)
            return
        self.keys.add(key)
        page: dict[str, Any] = {"url": url, "key": key, "title": title.strip(), "group": group or page_group(url)}
        if local:
            page["local"] = True
        if body is not None:
            body_file = f"pages/{short_hash(key)}.md"
            (self.run.root / body_file).write_text(body, encoding="utf-8")
            page["body_file"] = body_file
        self.pages.append(page)

    # -- index formats -------------------------------------------------------------------

    def from_llms_full(self, text: str, origin: str) -> bool:
        markers = list(LLMS_FULL_MARKER.finditer(text))
        if len(markers) < 2:
            return False
        for i, marker in enumerate(markers):
            end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
            body = f"# {marker.group('title')}\n\n" + text[marker.end() : end].strip() + "\n"
            url = marker.group("url")
            self.add(url, marker.group("title"), page_group(url), body=body)
        self.notes.append({"source": origin, "kind": "llms-full", "pages": len(markers)})
        return True

    def from_llms_index(self, text: str, origin: str) -> int:
        group = ""
        count = 0
        for line in text.splitlines():
            if line.startswith("## "):
                group = line[3:].strip()
                continue
            match = LLMS_LINK.match(line)
            if not match:
                continue
            link = match.group("url")
            if is_url(origin):
                url = urllib.parse.urljoin(origin, link)
                if not is_url(url):
                    # A published index must not pick files on the reader's machine.
                    self.skip(url)
                    continue
            elif is_url(link) or os.path.isabs(link):
                url = link
            else:
                url = os.path.join(os.path.dirname(origin), link)
            before = len(self.pages)
            self.add(url, match.group("title"), group or page_group(url), local=not is_url(url))
            count += len(self.pages) - before
        self.notes.append({"source": origin, "kind": "llms.txt", "pages": count})
        return count

    def from_sitemap(self, text: str, origin: str, depth: int = 0) -> int:
        locations = [html.unescape(u) for u in SITEMAP_LOC.findall(text)]
        count = 0
        if "<sitemapindex" in text.lower() and depth == 0:
            for child in [loc for loc in locations if is_url(loc)][:MAX_CHILD_SITEMAPS]:
                resp = http_get(child)
                if resp.ok:
                    count += self.from_sitemap(resp.text, child, depth + 1)
            if len(locations) > MAX_CHILD_SITEMAPS:
                self.notes.append({"source": origin, "warning": f"only the first {MAX_CHILD_SITEMAPS} child sitemaps were read"})
            return count
        for url in locations:
            if not is_url(url):
                self.skip(url)
                continue
            before = len(self.pages)
            self.add(url)
            count += len(self.pages) - before
        if depth == 0:
            self.notes.append({"source": origin, "kind": "sitemap", "pages": count})
        return count

    # -- sources -------------------------------------------------------------------------

    def source(self, value: str) -> None:
        if value.startswith("@"):
            listing = Path(value[1:])
            if not listing.exists():
                raise UsageError(f"list file not found: {listing}")
            for line in listing.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    self.source(line)
            return
        if is_url(value):
            self.url_source(value)
        else:
            self.path_source(Path(value))

    def url_source(self, url: str) -> None:
        path = urllib.parse.urlsplit(url).path
        name = path.rstrip("/").rsplit("/", 1)[-1].lower()
        if path in ("", "/"):
            self.site_root(url)
            return
        if name.endswith("llms-full.txt") or name == "llms.txt" or name.endswith(".xml") or "sitemap" in name:
            resp = http_get(url)
            if not resp.ok:
                raise UsageError(f"could not fetch {url}: {resp.error or resp.status}")
            self.index_text(resp.text, url, name)
            return
        before = len(self.pages)
        self.add(url)
        if len(self.pages) > before:
            self.notes.append({"source": url, "kind": "page", "pages": 1})

    def index_text(self, text: str, origin: str, name: str) -> None:
        if name.endswith("llms-full.txt"):
            if not self.from_llms_full(text, origin):
                title = first_heading(text) or name
                self.add(origin, title, "(root)", body=text)
                self.notes.append(
                    {"source": origin, "kind": "llms-full", "pages": 1, "note": "no page markers; treated as one page"}
                )
        elif name == "llms.txt":
            self.from_llms_index(text, origin)
        else:
            self.from_sitemap(text, origin)

    def site_root(self, url: str) -> None:
        base = url if url.endswith("/") else url + "/"
        full = http_get(urllib.parse.urljoin(base, "llms-full.txt"))
        if full.ok and not looks_like_html(full.text) and self.from_llms_full(full.text, full.url):
            return
        index = http_get(urllib.parse.urljoin(base, "llms.txt"))
        if index.ok and not looks_like_html(index.text) and self.from_llms_index(index.text, index.url):
            return
        sitemap = http_get(urllib.parse.urljoin(base, "sitemap.xml"))
        if sitemap.ok and "<loc>" in sitemap.text and self.from_sitemap(sitemap.text, sitemap.url):
            return
        self.add(url, group="(root)")
        self.notes.append({
            "source": url,
            "kind": "page",
            "pages": 1,
            "note": "no llms-full.txt, llms.txt or sitemap.xml at this root; pass page URLs or a list file instead",
        })

    def is_run_dir(self, directory: str) -> bool:
        """A run directory - this one, or another run's - whose pages and chunks are output, not docs."""
        real = os.path.realpath(directory)
        own = os.path.realpath(self.run.root)
        if real == own or real.startswith(own + os.sep):
            return True
        return os.path.exists(os.path.join(directory, "run.json")) and os.path.exists(os.path.join(directory, "pages.jsonl"))

    def path_source(self, path: Path) -> None:
        if not path.exists():
            raise UsageError(f"path not found: {path}")
        if path.is_dir():
            count = 0
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if not d.startswith(".") and d != "node_modules" and not self.is_run_dir(os.path.join(dirpath, d))
                )
                for filename in sorted(filenames):
                    if filename.startswith("."):
                        continue
                    file_path = os.path.join(dirpath, filename)
                    ext = os.path.splitext(filename)[1].lower()
                    if ext not in TEXT_EXTS and ext not in HTML_EXTS:
                        self.skip(file_path)
                        continue
                    before = len(self.pages)
                    self.add(file_path, "", page_group(file_path, str(path)), local=True)
                    count += len(self.pages) - before
            self.notes.append({"source": str(path), "kind": "directory", "pages": count})
            return
        name = path.name.lower()
        if name.endswith("llms-full.txt") or name == "llms.txt" or path.suffix.lower() == ".xml":
            self.index_text(path.read_text(encoding="utf-8", errors="replace"), str(path), name)
            return
        self.add(str(path), "", "(root)", local=True)
        self.notes.append({"source": str(path), "kind": "file", "pages": 1})


def first_heading(text: str) -> str:
    for block in parse_blocks(text):
        if block.kind == "heading":
            return block.title
    return ""


def matches(page: dict[str, Any], needles: list[str], exact_urls: bool = True) -> bool:
    """Whether a filter names the page: a text its URL, group or title holds, case aside, or `=URL`, the page at exactly
    that URL alone, so one of two pages whose URLs differ only in case can be named. A list saved before `=URL` meant
    that (`exact_urls` false) reads each filter as text, `=` included, as it was written to be read."""
    haystack = " ".join((page.get("url", ""), page.get("group", ""), page.get("title", ""))).lower()
    return any(
        n[1:] == page.get("url", "") if exact_urls and n.startswith("=") else n.lower() in haystack for n in needles
    )


def apply_scope(
    pages: list[dict[str, Any]], include: list[str], exclude: list[str], exact_urls: tuple[bool, bool] = (True, True)
) -> None:
    for page in pages:
        keep = matches(page, include, exact_urls[0]) if include else True
        if exclude and matches(page, exclude, exact_urls[1]):
            keep = False
        page["in_scope"] = keep


# The run's saved filter lists, by name, that read `=URL` as one exact page. A run an earlier version saved has no such
# record, and its lists read every filter as text, `=` included: each keeps that meaning on every refresh until a
# command replaces it, so a refresh never changes a saved scope.
EXACT_URL_LISTS = "filters_with_exact_urls"


def run_scope(
    config: dict[str, Any], given: dict[str, list[str] | None]
) -> tuple[list[str], list[str], tuple[bool, bool]]:
    """The include and exclude filters a command applies, each list as given or else as the run saved it, and whether
    each reads `=URL` as one exact page: a list given now does, and a saved one as the run recorded it."""
    saved_exact = config.get(EXACT_URL_LISTS)
    lists: dict[str, list[str]] = {}
    exact: dict[str, bool] = {}
    for name in ("include", "exclude"):
        value = given[name]
        if value is not None:
            lists[name], exact[name] = value, True
        else:
            lists[name] = config.get(name, [])
            exact[name] = name in saved_exact if saved_exact is not None else name not in config
    return lists["include"], lists["exclude"], (exact["include"], exact["exclude"])


def saved_scope(include: list[str], exclude: list[str], exact_urls: tuple[bool, bool]) -> dict[str, Any]:
    """The filters as the run saves them, with the lists that read `=URL` as one exact page."""
    named = [name for name, exact in zip(("include", "exclude"), exact_urls) if exact]
    return {"include": include, "exclude": exclude, EXACT_URL_LISTS: named}


def group_summary(pages: list[dict[str, Any]], limit: int = 60) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for page in pages:
        entry = groups.setdefault(page["group"], {"group": page["group"], "pages": 0, "in_scope": 0, "examples": []})
        entry["pages"] += 1
        entry["in_scope"] += 1 if page.get("in_scope", True) else 0
        if len(entry["examples"]) < 3:
            entry["examples"].append(page.get("title") or page["url"])
    summary = list(groups.values())
    if len(summary) > limit:
        rest = summary[limit:]
        summary = summary[:limit] + [{
            "group": f"... {len(rest)} more groups",
            "pages": sum(g["pages"] for g in rest),
            "in_scope": sum(g["in_scope"] for g in rest),
            "examples": [],
        }]
    return summary


def cmd_discover(args: argparse.Namespace) -> int:
    run = Run(args.run)
    run.ensure()
    discovery = Discovery(run)
    for value in args.sources:
        discovery.source(value)
    # The scope is part of the run: a rerun on the same sources keeps it unless it is replaced
    # (--include / --exclude) or cleared (--reset-scope), so refreshing never widens it silently.
    config = run.load_config()
    cleared: list[str] | None = [] if args.reset_scope else None
    include, exclude, exact_urls = run_scope(config, {
        "include": args.include if args.include is not None else cleared,
        "exclude": args.exclude if args.exclude is not None else cleared,
    })
    apply_scope(discovery.pages, include, exclude, exact_urls)
    write_jsonl(run.pages, discovery.pages)
    write_jsonl(run.skipped_file, discovery.skipped_all)
    config.update({"sources": args.sources, **saved_scope(include, exclude, exact_urls), "discovered_at": now_iso()})
    run.save_config(config)
    in_scope = [p for p in discovery.pages if p["in_scope"]]
    listed = 60
    emit({
        "run": str(run.root),
        "pages": len(discovery.pages),
        "in_scope": len(in_scope),
        "scope": {"include": include, "exclude": exclude},
        # Enough to check the scope against what the user meant; `pages_file` holds every page.
        "in_scope_pages": [f"{p['title']} | {p['url']}" if p.get("title") else p["url"] for p in in_scope[:listed]],
        **({"in_scope_not_listed": len(in_scope) - listed} if len(in_scope) > listed else {}),
        "skipped_documents": {k: v for k, v in sorted(discovery.skipped_types.items()) if k in DOCUMENT_EXTS},
        "skipped_examples": {k: v for k, v in sorted(discovery.skipped_examples.items()) if k in DOCUMENT_EXTS},
        "skipped_other": sum(v for k, v in discovery.skipped_types.items() if k not in DOCUMENT_EXTS),
        # JSON and YAML judged to be configuration, by name, so a spec named otherwise can be spotted.
        "skipped_config_examples": {
            k: v for k, v in sorted(discovery.skipped_examples.items()) if k.endswith("(not an API spec)")
        },
        "sources": discovery.notes,
        "groups": group_summary(discovery.pages),
        "pages_file": str(run.pages),
        "skipped_file": str(run.skipped_file),
    })
    return 0


# --------------------------------------------------------------------------------------------
# Markdown structure and chunking
# --------------------------------------------------------------------------------------------

FENCE_OPEN = re.compile(r"^\s*(`{3,}|~{3,})")
# MDX module lines: `import X from "pkg"`, `import "pkg"`, `export const ...`. The quotes keep an
# ordinary sentence that starts with "import ... from" out of it.
MDX_IMPORT = re.compile(
    r"""^(import\s+[\w{}*,\s]+\s+from\s+['"][^'"]+['"];?|import\s+['"][^'"]+['"];?|export\s+(const|let|default|function)\s.*)$"""
)


@dataclass
class Block:
    kind: str  # heading | fence | code (indented) | table | text
    text: str  # as the page writes it; a heading's line or lines have its path line written above them (`assign_paths`)
    level: int = 0
    title: str = ""
    # A heading's text as the page writes it, anchors and invisible marks aside: what its section is named by.
    source: str = ""
    # The heading path in force for this block, outermost first, every heading of the page counted and a heading's own
    # text last (`assign_paths`): the section the block belongs to.
    path: tuple[str, ...] = ()
    # Written by the chunker rather than taken from the page: the path line of the text before the first heading.
    generated: bool = False
    # A heading whose own lines hold what reads like a path line (`assign_paths`); other blocks are read per piece.
    quotes_path: bool = False
    # The code blocks a list or a quote holds: each one's first line, the line after its last, and its kind (fence or
    # code), counted in the block's own lines, so cutting the block never cuts them below the hard limit.
    code: tuple[tuple[int, int, str], ...] = ()
    # The tables a list or a quote holds, by their first line and the line after their last, in the block's own lines:
    # a cut after a path line never falls inside one (`cut_at_quoted_lines`).
    tables: tuple[tuple[int, int], ...] = ()
    # A list or a quote holding a heading, or a block holding an HTML heading element (`<h2>`): sections the path line
    # cannot name, so its section counts as repeated.
    nested_heading: bool = False
    # The list items a list or a quote holds: each one's first line and the line after its last, in the block's own
    # lines, and the columns its marker and its content start at (`list_items`); in a piece cut from the block, an item
    # opened above the piece has a first line below 0, and the piece's lines it holds are set out of it (`set_out`).
    items: tuple[tuple[int, int, int, int], ...] = ()
    # Its place among its page's blocks (`chunk_page`), which a piece cut from it keeps (`expand_oversize`): a chunk is
    # read back against how its page reads the blocks it holds (`chunks_read_otherwise`).
    page_at: int = -1

    @property
    def opens(self) -> bool:
        """It introduces the text after it, a heading or the generated path line, so no part ends with it."""
        return self.kind == "heading" or self.generated


def source_heading(raw: str) -> str:
    """A heading's text as written, so inline code and the like (`` `GET /projects/<project-id>` ``) stay whole, inner
    spaces included; only a trailing anchor (`{#id}`), a pilcrow and invisible marks go.
    The lines of a heading written over several are joined as the parser reads them: inside inline code (`code_spans`)
    a line's end is a space beside the spaces around it, the next line's indent included, and elsewhere the spaces
    around a line's end go and it is one."""
    text = INVISIBLE.sub("", raw)
    spans = code_spans(text)
    parts: list[str] = []
    indent = False
    for at, char in enumerate(text):
        if indent and char in " \t":
            continue
        indent = False
        if char != "\n":
            parts.append(char)
        elif any(start < at < end for start, end in spans):
            parts.append(" ")
        else:
            while parts and parts[-1] in " \t":
                parts.pop()
            parts.append(" ")
            indent = True
    joined = "".join(parts)
    return re.sub(r"\{#[^}]*\}\s*$", "", re.sub(r"\s*\u00b6\s*$", "", joined)).strip()


def clean_heading(raw: str) -> str:
    text = re.sub(r"\{#[^}]*\}\s*$", "", re.sub(r"\s*\u00b6\s*$", "", INVISIBLE.sub("", raw)))
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("`", "").replace("\\", "")
    return re.sub(r"\s+", " ", text).strip()


@functools.lru_cache(maxsize=1)
def markdown_parser() -> Any:
    """CommonMark with GitHub's tables (markdown-it-py, a locked dependency `uv run` installs)."""
    try:
        from markdown_it import MarkdownIt
    except ImportError as exc:
        raise RuntimeError(
            "Markdown pages need the script's parser library: run the script with `uv run`, or install the library "
            "with `pip install 'markdown-it-py>=3,<5'`"
        ) from exc
    return MarkdownIt("commonmark").enable("table")


# The kind of block each CommonMark block is to chunking; any other top-level one (a paragraph, list, quote, rule or
# HTML) is text, but for an HTML `<pre>` block, which is code.
BLOCK_KINDS = {"heading_open": "heading", "fence": "fence", "code_block": "code", "table_open": "table"}
PRE_BLOCK = re.compile(r"\s*<pre[\s>]", re.I)


# Text of a page that Markdown would read as a heading: an ATX opener at a line's start, or a line of `=` or `-` alone,
# which underlines the line before it.
HEADING_LOOKALIKE = re.compile(r"^([ \t]*)(#{1,6}(?=[ \t]|$)|[=-]+[ \t]*$)", re.M)

# Elements whose content a browser reads as text up to their end tag, never as markup.
INERT_ELEMENTS = frozenset({"iframe", "noembed", "noframes", "script", "style", "textarea", "title", "xmp"})


class HeadingFinder(HTMLParser):
    """Where HTML opens a heading element (`<h2>`, `<H3 class="x">`) as a browser reads its markup, by each tag's
    offset in ``text``: a heading tag in a comment, an attribute's value or the text of an inert element
    (INERT_ELEMENTS) opens none. ``text`` is read in one call, so every Python release reads all of it at once."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.text = text
        self.line_starts = [0, *(match.end() for match in re.finditer("\n", text))]
        self.headings: list[tuple[int, str]] = []
        self.inert_at = 0
        self.feed(text)

    def position(self) -> int:
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in INERT_ELEMENTS:
            # Its text is read as raw text up to its end tag, a comment opener in it included, as a browser reads it,
            # on every Python release (the parser's own list of such elements differs between them).
            self.inert_at = self.position()
            self.set_cdata_mode(tag)
        elif re.fullmatch(r"h[1-6]", tag):
            self.headings.append((self.position(), self.get_starttag_text() or tag))

    def parse_comment(self, i: int, report: bool = True) -> int:
        # An empty comment (`<!-->`, `<!--->`) ends where it starts, as a browser and Python 3.14 read it: earlier
        # releases look for a later `-->` first and read everything up to it as the comment.
        empty = re.compile(r"<!---?>").match(self.rawdata, i)
        return empty.end() if empty else super().parse_comment(i, report)

    def left_open(self) -> int | None:
        """The offset of what ``text`` opens and never closes (an inert element, a comment or a tag), or None."""
        if self.cdata_elem is not None:
            return self.inert_at
        return len(self.text) - len(self.rawdata) if self.rawdata else None


def html_headings(tokens: list[Any]) -> list[tuple[int, str]]:
    """The heading elements raw HTML holds, in order, each by the `id` of its token and its start tag: one renders as
    a heading but opens no section of the page's path; a tag in code is code, not HTML. The page's raw HTML is read in
    order by one reader, so an inert element's text runs on to its end tag across the blank lines that cut it into
    several blocks, and a heading tag inside an inline textarea is its text. An inert element, a comment or a tag the
    page never closes (prose naming `<textarea>` or `<script>`) carries nothing past the HTML that opens it: the rest
    is read again without it."""
    fragments = html_fragments(tokens)
    return [(fragments[k][0], tag) for k, _, tag in heading_tags(fragments)]


def html_fragments(tokens: list[Any]) -> list[tuple[int, str]]:
    """The raw HTML ``tokens`` hold, in order, each piece by the `id` of its token: a tag in code is code, not HTML."""
    return [
        (id(token), fragment)
        for token in tokens
        for fragment in (
            [token.content]
            if token.type == "html_block"
            else [child.content for child in token.children or [] if child.type == "html_inline"]
            if token.type == "inline"
            else []
        )
    ]


def heading_tags(fragments: list[tuple[int, str]]) -> list[tuple[int, int, str]]:
    """The heading elements the raw HTML ``fragments`` open, read in order by one reader (`html_headings`), each by the
    index of its fragment, its offset in that fragment and its start tag."""
    found: list[tuple[int, int, str]] = []
    start = 0
    while start < len(fragments):
        rest = fragments[start:]
        # Where each fragment ends in the HTML read: a tag is in the first fragment that ends past its offset.
        ends = list(itertools.accumulate(len(fragment) for _, fragment in rest))
        finder = HeadingFinder("".join(fragment for _, fragment in rest))
        for at, tag in finder.headings:
            k = bisect.bisect_right(ends, at)
            found.append((start + k, at - ends[k] + len(rest[k][1]), tag))
        opened = finder.left_open()
        if opened is None:
            break
        start += bisect.bisect_right(ends, opened) + 1
    return found


# A heading element's start tag in raw HTML, whether or not it opens one: its name ends as the HTML reader ends one.
HEADING_TAG = re.compile(r"<h[1-6](?=[\t\n\r\f />\x00]|$)", re.IGNORECASE)


def heading_tag_reads(tokens: list[Any]) -> list[tuple[int, str]]:
    """Every heading element's start tag the raw HTML in ``tokens`` holds, in order, each by the `id` of its token and
    the tag where the reader opens a heading there (`html_headings`), or '' where a comment, an attribute's value or an
    inert element's text holds it: so two readings that open as many headings, but at other tags, differ."""
    fragments = html_fragments(tokens)
    read = {(k, at): tag for k, at, tag in heading_tags(fragments)}
    tags = {
        (k, match.start()) for k, (_, fragment) in enumerate(fragments) for match in HEADING_TAG.finditer(fragment)
    }
    return [(fragments[k][0], read.get((k, at), "")) for k, at in sorted(tags | read.keys())]


def code_kind(token: Any) -> str:
    """`fence` or `code` for a block of code (fenced, indented, or an HTML `<pre>` block), else ''."""
    if token.type in ("fence", "code_block"):
        return BLOCK_KINDS[token.type]
    return "code" if token.type == "html_block" and PRE_BLOCK.match(token.content) else ""


def inner_tokens(tokens: list[Any], index: int) -> Iterator[Any]:
    """The tokens inside the top-level block opened at ``index``, walked by position so a page of many blocks is read
    in one pass."""
    position = index + 1
    while position < len(tokens) and tokens[position].level > 0:
        yield tokens[position]
        position += 1


def list_items(lines: list[str], opened: list[Any], start: int) -> tuple[tuple[int, int, int, int], ...]:
    """The list items the parser opened in a block of ``lines`` that starts at page line ``start``: each one's first
    line and the line after its last, in the block's own lines, and the columns its marker and its content start at,
    tabs read as stops of four as the parser reads them. Content starts after the marker's spaces, or one space after
    the marker when five or more follow it (they start indented code) or none does (an item opened on a blank line)."""
    items: list[tuple[int, int, int, int]] = []
    # The column after the last item opened on each line: an item opened in an item starts after it (`- 1. text`).
    after: dict[int, int] = {}
    for token in opened:
        first = token.map[0] - start
        line = lines[first].expandtabs(4) if 0 <= first < len(lines) else ""
        marker = (token.info or "") + token.markup
        found = re.compile(r"[ >]*(" + re.escape(marker) + ")").match(line, after.get(first, 0))
        if found is None:
            continue
        rest = line[found.end():]
        gap = len(rest) - len(rest.lstrip(" "))
        content = found.end() + (gap if rest.strip() and gap <= 4 else 1)
        after[first] = content
        items.append((first, min(token.map[1] - start, len(lines)), found.start(1), content))
    return tuple(items)


def parse_blocks(markdown: str) -> list[Block]:
    """Split Markdown into its top-level blocks as CommonMark reads them: headings (ATX and Setext), code (fenced,
    indented or `<pre>`), tables and text, a list or a quote noting the code blocks inside it. Each block is its
    source lines as the page writes them, so nothing a block holds is rewritten or dropped; a line no block takes (a
    link reference definition) stays as text where it stands."""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    tokens = markdown_parser().parse("\n".join(lines))
    blocks: list[Block] = []
    html_heading = {token for token, _ in html_headings(tokens)}

    def text_lines(start: int, end: int) -> None:
        run: list[str] = []
        for line in [*lines[start:end], ""]:
            if line.strip():
                run.append(line)
            elif run:
                blocks.append(Block("text", "\n".join(run)))
                run = []

    taken = 0
    for i, token in enumerate(tokens):
        if token.level != 0 or token.nesting == -1 or token.map is None:
            continue
        start, end = token.map
        text_lines(taken, start)
        taken = max(taken, end)
        source = lines[start:end]
        while source and not source[-1].strip():
            source.pop()
        if not source:
            continue
        kind = BLOCK_KINDS.get(token.type) or code_kind(token) or "text"
        if kind == "heading":
            inline = tokens[i + 1].content
            # An HTML heading element inside the heading opens a section its path line cannot name, as one anywhere
            # else does: the heading's own section counts as repeated (`assign_paths`).
            blocks.append(Block("heading", "\n".join(source), int(token.tag[1:]), clean_heading(inline),
                                source_heading(inline), nested_heading=id(tokens[i + 1]) in html_heading))
        else:
            inner = list(inner_tokens(tokens, i))
            code = tuple(
                (t.map[0] - start, min(t.map[1], start + len(source)) - start, code_kind(t))
                for t in inner if code_kind(t) and t.map is not None
            )
            tables = tuple(
                (t.map[0] - start, min(t.map[1], start + len(source)) - start)
                for t in inner if t.type == "table_open" and t.map is not None
            )
            nested = kind == "text"
            # A heading inside a list item or a quote, or an HTML heading element anywhere in a block, opens no section
            # of the page's path (`assign_paths`).
            heading = (nested and any(t.type == "heading_open" for t in inner)) or any(
                id(t) in html_heading for t in (token, *inner)
            )
            items = list_items(source, [t for t in inner if t.type == "list_item_open"], start) if nested else ()
            blocks.append(Block(kind, "\n".join(source), code=code if nested else (), tables=tables if nested else (),
                                nested_heading=heading, items=items))
    text_lines(taken, len(lines))
    return blocks


def strip_front_matter(markdown: str) -> tuple[str, str]:
    text = markdown.lstrip("﻿")
    if not text.startswith("---\n"):
        return text, ""
    end = text.find("\n---\n", 4)
    if end == -1 or end > 20000:
        return text, ""
    front = text[4:end]
    title = ""
    match = re.search(r"^title:\s*(.+)$", front, re.M)
    if match:
        title = match.group(1).strip().strip("'\"")
    return text[end + 5 :], title


def normalise(markdown: str) -> tuple[str, str]:
    """Drop front matter and MDX import/export lines; return (markdown, front-matter title)."""
    # Line endings first: a CRLF page must chunk the same as its LF copy, or a rerun that reads
    # the cached copy would see every chunk of it as changed.
    text, title = strip_front_matter(markdown.replace("\r\n", "\n").replace("\r", "\n"))
    kept = []
    fence: str | None = None
    blank = 0
    for line in text.split("\n"):
        opener = FENCE_OPEN.match(line)
        if fence is None and opener:
            fence = opener.group(1)
        elif fence is not None and re.match(r"^\s*" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*$", line):
            fence = None
        elif fence is not None:
            kept.append(line)  # code is content: its blank lines and imports stay
            continue
        elif MDX_IMPORT.match(line.strip()):
            continue
        # Runs of blank lines in prose collapse to one.
        blank = blank + 1 if not line.strip() else 0
        if blank < 2:
            kept.append(line)
    # Blank lines go from both ends; the first line keeps its indentation, so indented code opening a page stays code.
    return re.sub(r"\A(?:[ \t]*\n)+", "", "\n".join(kept)).rstrip() + "\n", title


def join_blocks(blocks: list[Block]) -> str:
    # A piece cut out of list items after a path line is sent set out of them (`set_out`); it is no longer than cut.
    return "\n\n".join("\n".join(set_out(b, b.text.split("\n"), 0)) if b.items else b.text for b in blocks)


def blocks_length(blocks: list[Block]) -> int:
    return sum(len(b.text) for b in blocks) + 2 * max(len(blocks) - 1, 0)


@dataclass
class Unit:
    path: list[str]
    blocks: list[Block]
    part: tuple[int, int] | None = None
    # For a part of a split section, the heading path of the block it starts with (`split_unit`).
    trail: list[str] | None = None
    # A size cut of its section changes what the parser reads in it (`split_unit`): every write holds it.
    cut_changed: bool = False

    @property
    def length(self) -> int:
        return blocks_length(self.blocks)


def split_on(blocks: list[Block], level: int) -> list[tuple[Block | None, list[Block]]]:
    """Group blocks at headings of `level` or shallower: [(heading or None, blocks...)]."""
    groups: list[tuple[Block | None, list[Block]]] = []
    current: list[Block] = []
    head: Block | None = None
    for block in blocks:
        if block.kind == "heading" and block.level <= level:
            if current:
                groups.append((head, current))
            head, current = block, [block]
        else:
            current.append(block)
    if current:
        groups.append((head, current))
    return groups


def slices(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def expand_oversize(blocks: list[Block], max_chars: int) -> list[Block]:
    """Break single blocks that cannot fit.

    A table is cut between rows with its header repeated. A code block stays whole up to
    HARD_MAX_FACTOR x max_chars and is cut between lines beyond that, a fenced one with its fence
    lines around each piece; so does a code block inside a list or a quote, which is cut around
    the code it holds. A single row or line longer than that is cut mid-line: the last resort that
    keeps every write a sendable size. Each piece keeps the heading path of the block it was cut
    from.
    """
    hard_max = max_chars * HARD_MAX_FACTOR
    out: list[Block] = []
    for block in blocks:
        if len(block.text) <= max_chars:
            out.append(block)
        elif block.kind == "table":
            lines = block.text.split("\n")
            # The parser opens a table only on its header row and the delimiter row below it, whatever their dashes.
            header = lines[:2]
            body: list[str] = []
            for row in lines[len(header):]:
                body.extend(slices(row, max_chars) if len(row) > max_chars else [row])
            piece: list[str] = []
            for row in body:
                if piece and len("\n".join(header + piece + [row])) > max_chars:
                    out.append(replace(block, text="\n".join(header + piece)))
                    piece = []
                piece.append(row)
            if piece or not body:
                out.append(replace(block, text="\n".join(header + piece)))
        elif block.kind == "fence":
            if len(block.text) <= hard_max:
                out.append(block)
                continue
            lines = block.text.split("\n")
            opener, closer, code_lines = fence_parts(lines)
            inner: list[str] = []
            for code_line in code_lines:
                inner.extend(slices(code_line, hard_max // 2) if len(code_line) > hard_max // 2 else [code_line])
            piece = []
            for code_line in inner:
                if piece and len("\n".join([opener] + piece + [code_line, closer])) > hard_max:
                    out.append(replace(block, text="\n".join([opener] + piece + [closer])))
                    piece = []
                piece.append(code_line)
            out.append(replace(block, text="\n".join([opener] + piece + [closer])))
        elif block.kind == "code":
            out.extend(replace(block, text=t) for t in split_text(block.text, hard_max))
        elif block.kind == "text" and (block.code or block.tables or block.items):
            out.extend(expand_oversize(around_code(block, max_chars), max_chars))
        elif block.kind == "text":
            out.extend(replace(block, text=t) for t in split_text(block.text, max_chars))
        else:
            out.append(block)
    return out


def fence_parts(lines: list[str]) -> tuple[str, str, list[str]]:
    """A fenced code block's opening line, closing line and code lines. A fence the page never closes, which runs to the
    end of its list item or quote, has no closing line of its own: its pieces close with the opening fence's marks,
    after the same prefix, so no line of its code is taken for the closing one."""
    opener = lines[0]
    # The prefix may hold the list marker of the item the fence opens on (`- ```bash`).
    fence = re.match(r"^((?:[ \t>]|[-*+][ \t]|\d{1,9}[.)][ \t])*)(`{3,}|~{3,})", opener)
    if fence is None:
        return opener, lines[-1] if len(lines) > 1 else opener, lines[1:-1]
    marks = fence.group(2)
    closing = r"[\s>]*" + re.escape(marks[0]) + "{" + str(len(marks)) + r",}\s*"
    closes = len(lines) > 1 and re.fullmatch(closing, lines[-1])
    # A closing line stands inside the item, as indented as its text: a list marker reads as spaces of its width.
    indent = re.sub(r"[-*+]|\d{1,9}[.)]", lambda m: " " * len(m.group()), fence.group(1))
    return (opener, lines[-1], lines[1:-1]) if closes else (opener, indent + marks, lines[1:])


def around_code(block: Block, max_chars: int) -> list[Block]:
    """A list or a quote too long for one chunk, as the code blocks and tables it holds, each a block of its own kind,
    and the stretches of text between them, cut between lines to fit (`text_pieces`); each piece set out of the list
    items it was cut from (`set_out`). A stretch with nothing but blank or quote-marker lines is left out."""
    lines = block.text.split("\n")
    units = sorted([*block.code, *((start, end, "table") for start, end in block.tables)])
    pieces: list[Block] = []
    at = 0
    for start, end, kind in [*units, (len(lines), len(lines), "")]:
        pieces.extend(text_pieces(block, lines, at, start, max_chars))
        if kind:
            text = "\n".join(set_out(block, lines[start:end], start))
            pieces.append(replace(block, kind=kind, text=text, code=(), tables=(), items=()))
        at = max(at, end)
    return pieces


def text_pieces(block: Block, lines: list[str], begin: int, end: int, max_chars: int) -> list[Block]:
    """Lines ``begin`` to ``end`` of a list or a quote, blank and quote-marker lines at either end left out, cut
    between lines into pieces that fit, each set out of the list items it was cut from (`set_out`); a line too long
    for a piece alone is cut as text is (`split_text`)."""
    while begin < end and re.fullmatch(r"[\s>]*", lines[begin]):
        begin += 1
    while end > begin and re.fullmatch(r"[\s>]*", lines[end - 1]):
        end -= 1
    spans: list[tuple[int, int]] = []
    first, size = begin, -1
    for n in range(begin, end):
        if n > first and size + 1 + len(lines[n]) > max_chars:
            spans.append((first, n))
            first, size = n, -1
        size += 1 + len(lines[n])
    if begin < end:
        spans.append((first, end))
    return [
        replace(block, text=text, code=(), tables=(), items=())
        for a, b in spans
        for text in split_text("\n".join(set_out(block, lines[a:b], a)), max_chars)
    ]


def set_out(block: Block, lines: list[str], at: int) -> list[str]:
    """Lines of a list or a quote from its line ``at`` on, taken out of the list items opened above ``at`` that hold
    it, to read on their own as they read in those items: each line such an item holds loses the blank columns from
    the outermost item's marker to the content of the innermost item that holds the line, so what an item indents (a
    table, a quote, text, the indented code it holds as code) keeps its own indentation and no more, and a line past
    those items is left as it is. A line that leaves an item the text line above it is in comes after a blank line (a
    quote's marker kept), so a later item still reads as one rather than as more of that text."""
    held = sorted((item for item in block.items if item[0] < at < item[1]), key=lambda item: item[2])
    if not held:
        return lines
    out: list[str] = []
    above: list[tuple[int, int, int, int]] = held
    for n, line in enumerate(lines, at):
        inner = [item for item in held if n < item[1]]
        if len(inner) < len(above) and out and out[-1].strip(" \t>"):
            lead = re.match(r"[ \t>]*", line)
            out.append((lead.group().expandtabs(4)[: held[0][2]] if lead else "").rstrip())
        out.append(set_back(line, held[0][2], inner[-1][3]) if inner else line)
        above = inner
    return out


def set_back(line: str, start: int, stop: int) -> str:
    """``line`` with the blank columns it has from ``start`` up to ``stop`` taken out, tabs read as stops of four;
    a quote's marker before ``start`` stays."""
    lead = re.match(r"[ \t>]*", line)
    wide = lead.group().expandtabs(4) if lead else ""
    blank = len(wide[start:]) - len(wide[start:].lstrip(" "))
    drop = min(blank, stop - start)
    return wide[:start] + wide[start + drop :] + line[len(lead.group()) :] if lead and drop > 0 else line


def split_text(text: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    current = ""
    units = text.split("\n")
    if len(units) == 1:
        units = re.split(r"(?<=[.!?])\s+", text)
    for unit in units:
        while len(unit) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(unit[:max_chars])
            unit = unit[max_chars:]
        candidate = f"{current}\n{unit}" if current else unit
        if len(candidate) > max_chars and current:
            pieces.append(current)
            current = unit
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces


def pack_blocks(blocks: list[Block], max_chars: int) -> list[list[Block]]:
    parts: list[list[Block]] = []
    current: list[Block] = []
    for block in expand_oversize(blocks, max_chars):
        only_headings = all(b.opens for b in current)
        if current and not only_headings and blocks_length(current + [block]) > max_chars:
            carry: list[Block] = []
            # A heading, or a path line, never ends a part: it moves on with the text it introduces.
            while len(current) > 1 and current[-1].opens:
                carry.insert(0, current.pop())
            parts.append(current)
            current = carry
        current.append(block)
    if current:
        parts.append(current)
    return parts


def page_units(blocks: list[Block], max_chars: int) -> list[Unit]:
    """The page's sections as units: a section that fits is one, one that does not is split at the next heading level
    below it, and one with no heading below it is cut into parts (`split_unit`)."""

    def units_of(section: list[Block], path: list[str], levels: list[int]) -> list[Unit]:
        unit = Unit(path, section)
        if unit.length <= max_chars or not levels:
            return split_unit(unit, max_chars)
        return [
            piece
            for head, group in split_on(section, levels[0])
            for piece in units_of(group, list(head.path) if head is not None else path, levels[1:])
        ]

    units = units_of(blocks, [], sorted({b.level for b in blocks if b.kind == "heading"}))
    # A section that is only its heading (its content all sits in subsections) rides along with
    # the next unit rather than becoming a chunk of its own.
    merged: list[Unit] = []
    pending: list[Block] = []
    for unit in units:
        if all(b.opens for b in unit.blocks):
            pending.extend(unit.blocks)
            continue
        if pending:
            unit = replace(unit, blocks=pending + unit.blocks)
            pending = []
        merged.append(unit)
    if pending and merged:
        last = merged[-1]
        merged[-1] = replace(last, blocks=last.blocks + pending)
    elif pending:
        merged.append(Unit([], pending))
    return merged


def split_unit(unit: Unit, max_chars: int) -> list[Unit]:
    if unit.length <= max_chars:
        return [unit]
    parts = pack_blocks(unit.blocks, max_chars)
    # Each part is read back as it is sent, a later one that starts inside its section under the section's path line
    # (`chunk_page`): a cut that leaves the parser reading other table rows, inline code, code or headings (a list
    # item's heading left outside the item, or a heading tag an element's text holds read as a heading, included) in
    # the parts than in the section holds every part (`Unit.cut_changed`) rather than send it changed.
    markers = [
        f"{SECTION_PATH}{path_of(part[0])}" if n and part[0].kind != "heading" and not part[0].generated else ""
        for n, part in enumerate(parts)
    ]
    changed = reads_otherwise(parsed_values(unit.blocks), parts, markers=markers, code_cut=True)
    if len(parts) == 1:
        return [Unit(unit.path, parts[0], cut_changed=changed)]
    # Each part's breadcrumb is the heading path of the block it starts with.
    return [Unit(unit.path, part, (i + 1, len(parts)), list(part[0].path), changed) for i, part in enumerate(parts)]


def section_label(units: list[Unit]) -> str:
    if len(units) == 1 and units[0].part is not None and units[0].part[0] > 1:
        # A later part starts inside its section: its breadcrumb is the whole path of headings above its first
        # block, which its text may not repeat.
        k, n = units[0].part
        trail = units[0].trail if units[0].trail is not None else units[0].path
        return f"{' > '.join(trail)} (part {k} of {n})".strip()
    if not units[0].path:
        # Text before the page's first heading is under no heading, whatever section is packed after it: the
        # breadcrumb names none, its path line names it (INTRO_PATH), and each section after it names its own.
        return f"(part {units[0].part[0]} of {units[0].part[1]})" if len(units) == 1 and units[0].part else ""
    paths = [u.path for u in units if u.path]
    if not paths:
        label = ""
    else:
        prefix = paths[0]
        for p in paths[1:]:
            common = 0
            while common < min(len(prefix), len(p)) and prefix[common] == p[common]:
                common += 1
            prefix = prefix[:common]
        rest: list[str] = []
        for p in paths:
            tail = p[len(prefix):]
            if tail and tail[0] not in rest:
                rest.append(tail[0])
        label = " > ".join(prefix)
        if rest:
            listed = "; ".join(rest[:4]) + ("; ..." if len(rest) > 4 else "")
            label = f"{label} > {listed}" if label else listed
    if len(units) == 1 and units[0].part is not None:
        k, n = units[0].part
        label = f"{label} (part {k} of {n})".strip()
    return label


def ends_a_group(unit: Unit) -> bool:
    """Whether packing always closes the chunk after this unit.

    The answer depends only on the unit's own heading path, never on sizes, so the boundaries it
    places stay where they are when a section grows or shrinks. Packing purely by size would let
    one edited section shift every chunk after it on the page, and each shifted chunk would be
    extracted again. With these fixed boundaries an edit rewrites the chunk holding the section,
    and at most the few sections between two boundaries when the edit makes that chunk overflow.
    """
    key = " > ".join(unit.path)
    return int(hashlib.sha1(key.encode("utf-8")).hexdigest()[:8], 16) % 3 == 0


def pack_units(units: list[Unit], max_chars: int) -> list[list[Unit]]:
    """Join consecutive small units of one page while they fit; split parts stay alone."""
    groups: list[list[Unit]] = []
    current: list[Unit] = []
    size = 0
    for unit in units:
        if unit.part is not None:
            if current:
                groups.append(current)
            groups.append([unit])
            current, size = [], 0
            continue
        added = unit.length + (2 if current else 0)
        if current and size + added > max_chars:
            groups.append(current)
            current, size = [], 0
            added = unit.length
        current.append(unit)
        size += added
        if ends_a_group(unit):
            groups.append(current)
            current, size = [], 0
    if current:
        groups.append(current)
    return groups


# A Latin letter Unicode decomposition leaves whole (with a stroke or a hook, a small capital, a ligature) is read as
# the letters its name gives: `LATIN SMALL LETTER L WITH STROKE` as `l`, `LATIN CAPITAL LETTER AE` as `ae`.
LATIN_LETTER = re.compile(
    r"LATIN (?:SMALL |CAPITAL )?(?:LETTER|LIGATURE) (?:SMALL CAPITAL |CAPITAL |SMALL )?"
    r"(?:(?:DOTLESS|TURNED|REVERSED|OPEN|SCRIPT|INSULAR|BROKEN|BARRED|CLOSED|LONG|SIDEWAYS|STRETCHED|TAILLESS|VOICED"
    r"|MIDDLE-WELSH|VISIGOTHIC|DOUBLE|LENIS|FLATTENED) )*([A-Z]{1,2})(?= |$)"
)
# The letters and signs xmemory's key matching reads as other letters where neither decomposition nor the name says so
# (`Þ` as `th`, `©` as `(C)`), from PostgreSQL's unaccent rules.
MATCH_LETTERS = {
    "©": "c", "®": "r", "Ð": "d", "Þ": "th", "ð": "d", "þ": "th", "ĸ": "q",
    "Ŋ": "n", "ŋ": "n", "Ɖ": "d", "Ɩ": "i", "Ʀ": "r", "ɧ": "h", "ᴆ": "d", "ᵻ": "i",
    "ᵾ": "u", "₠": "ce", "₢": "cr", "₣": "fr", "₤": "l", "₧": "pts", "₹": "rs",
    "₺": "tl", "℗": "p", "℘": "p", "℞": "rx", "Ꝥ": "th", "ꝥ": "th",
    "Ꝧ": "th", "ꝧ": "th", "ꝱ": "d", "ꝲ": "l", "ꝳ": "m", "ꝴ": "n", "ꝵ": "r",
    "ꝶ": "r", "ꝷ": "t", "꟱": "s", "ꟲ": "c", "ꟳ": "f", "ꟴ": "q", "\U000107a5": "q",
}


def _letters(char: str) -> str:
    """The letters a character stands for: MATCH_LETTERS's, those its Latin letter name gives, or the character."""
    if char in MATCH_LETTERS:
        return MATCH_LETTERS[char]
    named = LATIN_LETTER.match(unicodedata.name(char, ""))
    return named.group(1).lower() if named else char


@functools.lru_cache(maxsize=None)
def _match_letters(char: str) -> str:
    """One character as `match_key` reads it: its letters and digits, casefolded, with no mark, space or punctuation.
    The letters a character stands for are looked up both before casefolding and after, so a capital and its small
    letter fold alike whichever of the two has the name or the entry."""
    out: list[str] = []
    for part in unicodedata.normalize("NFKD", char):
        if unicodedata.combining(part):
            continue  # dropped before casefolding, which would read a Greek iota subscript as a letter
        for folded in unicodedata.normalize("NFKD", _letters(part).casefold()):
            for c in unicodedata.normalize("NFKD", _letters(folded)):
                category = unicodedata.category(c)
                if category[0] == "N":
                    value = unicodedata.numeric(c, None)
                    out.append(str(int(value)) if value is not None and value == int(value) else c)
                elif category[0] == "L" and category != "Lm" and not unicodedata.combining(c):
                    out.append(c)
    return "".join(out)


def match_key(text: str) -> str:
    """A section name folded more loosely than xmemory's key matching reads one, `lower(trim(unaccent(name)))`:
    case, accents and other marks, spacing and punctuation all count for nothing, and a letter counts as the letters
    its name gives (`Łódź` reads `lodz`, `Timeout½` and `Timeout 1/2` both `timeout12`). Two names xmemory matches as
    one key fold alike here on PostgreSQL 18 and later; releases before 18 also read the black-letter capital H as
    `x`, which this reads as `h`. The price is that some names xmemory tells apart (`rate limits`, `rate-limits`) fold
    alike too."""
    return "".join(_match_letters(char) for char in text)


def source_key(source: str) -> str:
    """A page's `Source:` line folded at least as loosely as xmemory's key matching reads it,
    `lower(trim(unaccent(value)))`: by `match_key`, so case, accents, spaces and punctuation count for nothing, the
    dashes, curly quotes and other signs unaccent rewrites included (`/rate–limits` and `/rate-limits`,
    `/what’s-new` and `/what's-new`). Sources that differ in punctuation alone (`/v1.10`, `/v11.0`) read alike too,
    which holds a few pages xmemory would tell apart: the safe side."""
    return match_key(source)


# The line the chunker writes above every heading, at the start of the text before the page's first heading, and at the
# start of a part that begins inside a section: the section's full heading path, which a heading line alone may not
# give. A record's section is the path on the nearest such line above it.
SECTION_PATH = "Section path: "
# The path of the text before the page's first heading: the same whatever the page's title or headings become.
INTRO_PATH = "(before any heading)"
# Written after the path line of each section whose path the page uses more than once: the path does not tell those
# sections apart.
REPEATED_PATH_NOTE = "(This heading path appears more than once on this page.)"
# The name a heading with no text of its own (`#`, `# {#anchor}`) has in a path.
UNTITLED = "(untitled heading)"
# The path line's label wherever the page's own text holds it (`readings`), as a phrase of its own: not inside a word
# (`intersection path:`, `cross-section path:`, `section_path:`), with the rest of its line, or of its cell in a table
# row (`quoted_paths`): the path it names.
QUOTED_PATH = re.compile(r"(?<![\w-])section\s+path\s*:([^\n]*)", re.I)
# How much of a quoted path a report shows: the page's own text, which may run on, is not the agent's to read.
QUOTED_PATH_SHOWN = 200


def readings(text: str) -> tuple[str, str]:
    """Text as a reader of the write may see its words, two ways: as written, with character references decoded,
    compatibility forms folded (NFKC: a full-width colon reads as a colon), Unicode spaces (a non-breaking one) as
    spaces and format characters (a zero-width space) dropped; and the same with its markup gone too (emphasis, code
    ticks, escapes, HTML tags, a link read as its text). Both are read, since an HTML-like stretch (`n <= 3 ... >`)
    may hide the label once tags are dropped."""
    text = unicodedata.normalize("NFKC", html.unescape(text))
    text = "".join(" " if unicodedata.category(c) == "Zs" else c for c in text if unicodedata.category(c) != "Cf")
    plain = re.sub(r"\[([^\]\n]*)\]\([^)\n]*\)", r"\1", text)
    return text, re.sub(r"<[^<>\n]*>|[*_~`\\]", "", plain)


def table_cells(line: str) -> list[str]:
    """A table row's cells as the parser splits them: at each pipe a backslash does not escape, an escaped pipe kept in
    its cell as a pipe.
    A character reference (`&#124;`) is read only after the split, so it splits nothing."""
    cells: list[str] = []
    current, last = "", 0
    for at, char in enumerate(line):
        if char != "|":
            continue
        if at and line[at - 1] == "\\":
            current += line[last : at - 1]
            last = at
        else:
            cells.append(current + line[last:at])
            current, last = "", at + 1
    cells.append(current + line[last:])
    return cells


def quoted_paths(text: str, rows: Container[int] = ()) -> list[str]:
    """The paths a piece of the page's own text names in what reads like a path line, the label read case aside and
    under any markup (`readings`): in a list, a quote, a table cell or a heading's text alike, and wherever in a line
    it stands, since a piece cut from a long line or paragraph can start right before it.
    On a row of a table, as the parse reads one (`rows`, the lines of `text` by index: `table_rows`), each cell is read
    on its own, as the parser splits the row (`table_cells`), so a path ends with its cell; anywhere else a pipe is part
    of the path, one in the prose before the label included."""
    found: dict[str, str] = {}
    lines = text.split("\n")
    prose = [readings("" if n in rows else line) for n, line in enumerate(lines)]
    cells = [readings(cell) for n, line in enumerate(lines) if n in rows for cell in table_cells(line)]
    for way in range(2):
        # The prose is read line by line, so a label written over two lines is read; each cell is read on its own.
        reading = "\n".join(line[way].replace("\n", " ") for line in prose)
        for piece in (reading, *(cell[way].replace("\n", " ") for cell in cells)):
            for m in QUOTED_PATH.finditer(piece):
                found.setdefault(match_key(m.group(1)), m.group(1).strip())
    return list(found.values())


def table_rows(block: Block) -> Container[int]:
    """The lines of a block, by index, that the parse reads as rows of a table: each line of a table, and the lines of
    each table a list or a quote holds."""
    if block.kind == "table":
        return range(block.text.count("\n") + 1)
    return {n for start, end in block.tables for n in range(start, end)}


def shown_path(path: str) -> str:
    """A path as a report shows it: at most QUOTED_PATH_SHOWN characters."""
    return path if len(path) <= QUOTED_PATH_SHOWN else path[:QUOTED_PATH_SHOWN].rstrip() + "..."


def path_of(block: Block) -> str:
    """The section a block belongs to, as its path line gives it."""
    return " > ".join(block.path) if block.path else INTRO_PATH


def quotes_a_path(block: Block) -> bool:
    """Whether this block, a piece of one included, holds what reads like a path line of the page's own text."""
    if block.generated:
        return False
    return block.quotes_path if block.kind == "heading" else bool(quoted_paths(block.text, table_rows(block)))


# An HTML line break, which a reader of the write may take for the end of a line.
LINE_BREAK = re.compile(r"<br\s*/?>", re.I)


# Outside inline code, a backslash before an ASCII punctuation character escapes it (CommonMark), and a backtick run.
CODE_TOKEN = re.compile(r"\\[!-/:-@\[-`{-~]|`+")


def code_spans(text: str) -> list[tuple[int, int]]:
    """The inline code spans of a paragraph's text, as CommonMark opens and closes them: a run of backticks no backslash
    escapes, up to the next whole run of the same length, across the paragraph's line breaks too; inside one a
    backslash is literal, and a run that no run closes is literal text. What one holds is code, an HTML line break and a
    line's end included."""
    starts_by_size: dict[int, list[int]] = {}
    for m in re.finditer(r"`+", text):
        starts_by_size.setdefault(m.end() - m.start(), []).append(m.start())
    spans: list[tuple[int, int]] = []
    at = 0
    while (token := CODE_TOKEN.search(text, at)) is not None:
        at = token.end()
        if token.group().startswith("\\"):
            continue
        # The opening run: the rest of a run whose first backtick was escaped, or a whole one.
        size = token.end() - token.start()
        starts = starts_by_size.get(size, [])
        k = bisect.bisect_left(starts, token.end())
        if k < len(starts):
            spans.append((token.start(), starts[k] + size))
            at = starts[k] + size
    return spans


def line_code_spans(lines: list[str], apart: set[int], opening: set[int]) -> dict[int, list[tuple[int, int]]]:
    """Each line's stretches of inline code, by column, a span that runs on past the line's end covering its end
    (column ``len(line)``). Backtick runs are paired within a paragraph, as CommonMark pairs them: the lines between two
    of ``apart`` (blank lines and code, which no span crosses), each line of ``opening`` (one opening a list item)
    starting a new one."""
    paragraphs: list[list[int]] = []
    for n, line in enumerate(lines):
        if n in apart or not re.sub(r"[\s>]", "", line):
            paragraphs.append([])
        elif n in opening or not paragraphs:
            paragraphs.append([n])
        else:
            paragraphs[-1].append(n)
    spans: dict[int, list[tuple[int, int]]] = {}
    for paragraph in paragraphs:
        starts, at = [], 0
        for n in paragraph:
            starts.append(at)
            at += len(lines[n]) + 1
        for begin, end in code_spans("\n".join(lines[n] for n in paragraph)):
            # Only the lines the span covers are visited: from the one it opens on to the one it closes on.
            j = bisect.bisect_right(starts, begin) - 1
            while j < len(paragraph) and starts[j] < end:
                n, start = paragraph[j], starts[j]
                # The line's own columns, its end included, that the span covers.
                first, last = max(begin, start), min(end, start + len(lines[n]) + 1)
                if first < last:
                    spans.setdefault(n, []).append((first - start, last - start))
                j += 1
    return spans


MarkdownValues = tuple[
    list[tuple[str, ...]], set[tuple[str, ...]], list[str], list[str], list[tuple[str, str, bool]]
]
ParsedValues = tuple[
    list[tuple[str, ...]],
    set[tuple[str, ...]],
    list[str],
    list[str],
    list[tuple[str, str, bool]],
    list[tuple[int, str]],
    set[tuple[tuple[int, str], ...]],
]


# An HTML `<pre>` element opening: code the parser leaves as raw HTML.
PRE_TAG = re.compile(r"<pre[\s>]", re.IGNORECASE)


def block_owners(tokens: list[Any], texts: list[str], first: int = 0) -> dict[int, int]:
    """Each token's block among ``texts``, joined by one blank line (`join_blocks`) from line ``first`` of what was
    parsed, by the token's `id`: a token inside a block, or one closing it, belongs to the block whose top-level token
    opened last, and one above line ``first`` to none (-1)."""
    # Each block's first line in what was parsed.
    starts = list(itertools.accumulate((len(text.split("\n")) + 1 for text in texts), initial=first))
    owner: dict[int, int] = {}
    at = 0
    for token in tokens:
        if token.level == 0 and token.map is not None:
            at = bisect.bisect_right(starts, token.map[0]) - 1
        owner[id(token)] = at
    return owner


def header_rows(tokens: list[Any]) -> dict[int, int]:
    """The `id` of each inline token in a table's header row among ``tokens``, to that row's number among them."""
    rows: dict[int, int] = {}
    in_head = False
    row = 0
    for token in tokens:
        if token.type in ("thead_open", "thead_close"):
            in_head = token.type == "thead_open"
        elif in_head and token.type == "tr_open":
            row += 1
        elif in_head and token.type == "inline":
            rows[id(token)] = row
    return rows


def heading_tag_values(
    tokens: list[Any], owner: dict[int, int], blocks: list[Block]
) -> tuple[list[list[tuple[int, str]]], list[set[tuple[tuple[int, str], ...]]]]:
    """Each heading element's start tag the raw HTML in ``tokens`` holds (`heading_tag_reads`), as the `Block.page_at`
    of the block of ``blocks`` that holds it (``owner``, from `block_owners`; a tag of none is left out) and the tag a
    browser reads there, by that block: in order, but for those of a table's header rows, each row's in order and the
    rows as a set, as `token_values` reads a header, since each part of a table a cut makes repeats its header."""
    rows = header_rows(tokens)
    tags: list[list[tuple[int, str]]] = [[] for _ in blocks]
    heads: list[dict[int, list[tuple[int, str]]]] = [{} for _ in blocks]
    for token_id, tag in heading_tag_reads(tokens):
        n = owner[token_id]
        if n < 0:
            continue
        pair = (blocks[n].page_at, tag)
        if token_id in rows:
            heads[n].setdefault(rows[token_id], []).append(pair)
        else:
            tags[n].append(pair)
    return tags, [{tuple(pairs) for pairs in head.values()} for head in heads]


def parsed_values(blocks: list[Block], marker: str = "") -> ParsedValues:
    """What the parser reads in ``blocks``, sent together (`join_blocks`), that a cut must leave as it is: its tables'
    body rows in order, their header rows, the inline code outside them, its code blocks, an HTML `<pre>` block among
    them, each by content and ending in a line break, as a fence the page leaves open at its end is read too, and its
    headings by tag, text and whether a list or a quote holds them, so text a cut would start a line with is still read
    as text, and a heading a list item holds stays in it, never a heading of the page that the page does not hold, and
    every heading element's start tag its raw HTML holds (`heading_tag_reads`), by its block (`Block.page_at`) and
    whether a browser reads a heading there after ``marker``, the section path line sent above the text, which may open
    or close an element whose content is text: so a heading tag an element or a comment holds as its text stays text,
    and no other tag is read as a heading in its place. The marker's own tags are left out. A header row's inline code
    is its header's, and its heading tags are read by row, the rows as a set, as its cells are: each part of a table a
    cut makes repeats the header."""
    texts = [join_blocks([block]) for block in blocks]
    text = "\n\n".join(texts)
    tokens = markdown_parser().parse(text)
    html_tokens = markdown_parser().parse(f"{marker}\n\n{text}") if marker else tokens
    # The marker's lines and the blank line below them come first in what is read: what they hold is no block's.
    owner = block_owners(html_tokens, texts, len(marker.split("\n")) + 1 if marker else 0)
    tags, heads = heading_tag_values(html_tokens, owner, blocks)
    body, head, spans, code, headings = token_values(tokens)
    html = [pair for pairs in tags for pair in pairs]
    return body, head, spans, code, headings, html, {row for rows in heads for row in rows}


def token_values(tokens: list[Any]) -> MarkdownValues:
    """What the parser reads in ``tokens`` that a cut must leave as it is (`parsed_values`), raw HTML's heading
    elements aside."""
    body: list[tuple[str, ...]] = []
    head: set[tuple[str, ...]] = set()
    spans: list[str] = []
    code: list[str] = []
    headings: list[tuple[str, str, bool]] = []
    in_head = False
    row: list[str] | None = None
    for n, token in enumerate(tokens):
        if token.type == "heading_open":
            # A heading's text is the inline token right after its opening one.
            headings.append((token.tag, tokens[n + 1].content, token.level > 0))
        elif token.type in ("thead_open", "thead_close"):
            in_head = token.type == "thead_open"
        elif token.type == "tr_open":
            row = []
        elif token.type == "tr_close" and row is not None:
            if in_head:
                head.add(tuple(row))
            else:
                body.append(tuple(row))
            row = None
        elif token.type == "inline":
            if row is not None:
                row.append(token.content)
            if not in_head:
                spans.extend(child.content for child in token.children or [] if child.type == "code_inline")
        elif token.type in ("fence", "code_block") or (token.type == "html_block" and PRE_TAG.search(token.content)):
            code.append(token.content if token.content.endswith("\n") else token.content + "\n")
    return body, head, spans, code, headings


def reads_otherwise(
    whole: ParsedValues, parts: list[list[Block]], *, markers: list[str], code_cut: bool = False
) -> bool:
    """Whether ``parts``, each read as it is sent (`join_blocks`) under the section path line ``markers`` gives it
    (none when empty), give the parser other table body rows, header rows, inline code, code or headings, raw HTML's
    heading elements included, than ``whole``, what it reads in the blocks they were cut from (`parsed_values`).
    With ``code_cut``, code cut between its lines into consecutive blocks (`expand_oversize`) reads as the code it
    was cut from, by its text in order."""
    body, head, spans, code, headings, html, html_head = whole
    read = [parsed_values(part, marker) for part, marker in zip(parts, markers)]
    codes = [c for _, _, _, cs, *_ in read for c in cs]
    return (
        [row for rows, *_ in read for row in rows] != body
        or set().union(*(h for _, h, *_ in read)) != head
        or [s for _, _, ss, *_ in read for s in ss] != spans
        or ("".join(codes) != "".join(code) if code_cut else codes != code)
        or [h for _, _, _, _, hs, *_ in read for h in hs] != headings
        or [t for *_, ts, _ in read for t in ts] != html
        or {row for *_, rows in read for row in rows} != html_head
    )


def chunks_read_otherwise(page: list[Block], sent: list[tuple[list[Block], str]]) -> list[bool]:
    """Whether each chunk, given by its blocks and the section path line sent above them (none when empty), reads as it
    is sent otherwise than its page reads the same blocks (`reads_otherwise`). Markdown is read in the blocks the chunk
    holds, as a section a size cut breaks is. The page's raw HTML is read whole and in order (`Block.page_at`), as one
    reader reads it, so an inert element or a comment an earlier block opens holds the heading tags after it as its
    text up to its end, in whichever chunk they fall: a chunk a boundary cuts off from the element's opening would read
    them as headings, or other tags in their place. Chunks that share a block a size cut broke into pieces are read
    back together, against the blocks they hold between them."""
    texts = [join_blocks([block]) for block in page]
    tokens = markdown_parser().parse("\n\n".join(texts))
    tags, heads = heading_tag_values(tokens, block_owners(tokens, texts), page)
    runs: list[list[int]] = []
    for k, (blocks, _) in enumerate(sent):
        if runs and blocks[0].page_at == sent[k - 1][0][-1].page_at:
            runs[-1].append(k)
        else:
            runs.append([k])
    otherwise = [False] * len(sent)
    for run in runs:
        held = range(sent[run[0]][0][0].page_at, sent[run[-1]][0][-1].page_at + 1)
        # Read whole, the page can give a block's Markdown what follows it: a fence a list item leaves open at a
        # chunk's end takes in the blank line after it there, and only there.
        body, head, spans, code, headings = token_values(markdown_parser().parse("\n\n".join(texts[n] for n in held)))
        html = [pair for n in held for pair in tags[n]]
        whole = (body, head, spans, code, headings, html, {row for n in held for row in heads[n]})
        changed = reads_otherwise(
            whole, [sent[k][0] for k in run], markers=[sent[k][1] for k in run], code_cut=len(run) > 1
        )
        for k in run:
            otherwise[k] = changed
    return otherwise


def cut_at_quoted_lines(block: Block, marker: str) -> list[Block]:
    """A paragraph, list, quote or table cut right after each of its lines, or each HTML line break, that ends what
    reads like a path line (`quoted_paths`, a label written over two lines included) when more of its text follows, so
    the section's own path line can be written between them (`assign_paths`). The code it holds is never cut: a label
    there is code. A table is never cut inside its header, and each later piece of it starts with the header again, its
    separator line included, so no data row is taken for one. Each piece keeps its section, and the code it holds by its
    own lines. Each piece after the first is sent under ``marker``, the section's path line written above it."""
    if not quoted_paths(block.text, table_rows(block)):
        return [block]
    lines = block.text.split("\n")
    # Code and the tables a list or a quote holds are cut as a whole: never inside, only after one that holds a label.
    units = [(start, end) for start, end, _ in block.code] + list(block.tables)
    in_code = {n for start, end in units for n in range(start, end)}
    # A table's header row and delimiter row, as the parser opened the table on them.
    header = lines[:2] if block.kind == "table" else []

    def has_text(text: str) -> bool:
        return not re.fullmatch(r"[\s>]*", text)

    # The block's text as (line, text) segments: each line, cut after a line break that follows a label in it when more
    # text follows on the line, but for a table's row, which is cut only whole; each such break is a cut below, so no
    # piece holds two segments of one line.
    segments: list[tuple[int, str]] = []
    # Inline code, a span across a line break included: a line break or a line's end inside it is code, never a cut.
    in_line_code = line_code_spans(lines, in_code, {s for s, *_ in block.items})
    for n, line in enumerate(lines):
        rest = line
        spans = in_line_code.get(n, [])

        def in_span(m: re.Match[str], rest: str = rest, line: str = line) -> bool:
            at = len(line) - len(rest) + m.start()
            return any(start <= at < end for start, end in spans)

        while n not in in_code and block.kind != "table" and (brk := next(
            (
                m for m in LINE_BREAK.finditer(rest)
                if not in_span(m, rest) and has_text(rest[m.end():]) and quoted_paths(rest[: m.start()])
            ),
            None,
        )):
            segments.append((n, rest[: brk.end()]))
            rest = rest[brk.end():]
        segments.append((n, rest))
    # The last segment with text: a cut needs text after it, not only blank or quote-marker lines.
    last = max((k for k, (_, text) in enumerate(segments) if has_text(text)), default=-1)
    # The last line of each code block or nested table that holds what reads like a path line: the cut comes after it.
    code_quoting = {end - 1 for start, end in units if quoted_paths("\n".join(lines[start:end]))}
    cuts: list[int] = []
    for k, (n, text) in enumerate(segments[: max(last, 0)]):
        prior = segments[k - 1][1] if k else ""
        if segments[k + 1][0] != n and any(start <= len(lines[n]) < end for start, end in in_line_code.get(n, [])):
            # The line ends inside inline code: no cut.
            continue
        if n in in_code:
            ends_a_label = n in code_quoting
        else:
            ends_a_label = bool(quoted_paths(text)) or (
                bool(quoted_paths(f"{prior}\n{text}")) and not quoted_paths(prior)
            )
        if ends_a_label and n >= len(header):
            cuts.append(k + 1)
    if not cuts:
        return [block]
    pieces: list[Block] = []
    for begin, end in zip([0, *cuts], [*cuts, len(segments)]):
        part = segments[begin:end]
        first = part[0][0]
        text = "\n".join([*(header if begin else []), *(t for _, t in part)])
        code = tuple((s - first, e - first, k) for s, e, k in block.code if first <= s and e - first <= len(part))
        tables = tuple((s - first, e - first) for s, e in block.tables if first <= s and e - first <= len(part))
        # The list items the piece's lines are in, by its own lines: one opened above it, or on its first line when that
        # is the rest of a line cut after a line break, is set out of when the piece is sent (`set_out`).
        rest = begin > 0 and segments[begin - 1][0] == first
        items = tuple(
            (s - first - (rest and s == first), e - first, marker, content)
            for s, e, marker, content in block.items if e > first and s < first + len(part)
        )
        pieces.append(replace(block, text=text, code=code, tables=tables, items=items))
    # The pieces are read back as each is sent (`join_blocks`): a cut that would change what the parser reads as a
    # table's cells, inline code, a code block or a heading (a table that a piece leaves out of the lists and quotes
    # holding it, a backtick inside raw HTML taken to open code, heading syntax a piece would start a line with, a list
    # item's heading a piece leaves outside the item) is not made, and the section's path line follows the whole block.
    if reads_otherwise(
        parsed_values([block]), [[piece] for piece in pieces], markers=[""] + [marker] * (len(pieces) - 1)
    ):
        return [block]
    return pieces


def assign_paths(blocks: list[Block]) -> list[str]:
    """Give every block the heading path in force for it, every heading of the page counted, H1s included, and write
    each path on a line of its own (SECTION_PATH) above its heading, the heading line left as the page writes it, and
    above the text before the first heading (INTRO_PATH): a write's text names the full path of each section it
    holds, however the page is chunked, a record a heading itself introduces sits under its own path, and a heading
    put above or below a section that takes no heading under it leaves its path as it was. One put between a section
    and the heading above it, at a level that takes the section under it, gives it a new path, as any edit of its
    heading path does: a refresh writes its records under the new key, and those under the old one stay.

    A path the page uses for more than one section, compared by `match_key`, keeps its own text and is never numbered,
    since a number moves when the page changes; each such section carries REPEATED_PATH_NOTE instead. Text of the page
    that reads like a path line (`quoted_paths`), a heading's own text included, could be taken for one, so the path it
    names counts as repeated even alone. Returns the repeated paths as the page first writes them."""
    stack: list[tuple[int, str]] = []
    for block in blocks:
        if block.kind == "heading":
            while stack and stack[-1][0] >= block.level:
                stack.pop()
            stack.append((block.level, block.source or block.title or UNTITLED))
        block.path = tuple(name for _, name in stack)
    if blocks and blocks[0].kind != "heading":
        blocks.insert(0, Block("text", "", generated=True))
    # Each block's paths in page order, each with how often it counts: a section's own once, and each path the page's
    # text quotes twice, since no section of the page has it alone.
    named: list[tuple[Block, list[tuple[str, int]]]] = []
    for block in blocks:
        quotes = [] if block.generated else quoted_paths(block.text, table_rows(block))
        if block.kind == "heading":
            block.quotes_path = bool(quotes)
        own = [(path_of(block), 1)] if block.opens else []
        # Headings inside a list or a quote, and HTML heading elements, open sections its path line cannot name: its
        # section counts as repeated.
        nested = [(path_of(block), 2)] if block.nested_heading else []
        named.append((block, own + nested + [(path, 2) for path in quotes]))
    counts: dict[str, int] = {}
    for _, paths in named:
        for path, weight in paths:
            counts[match_key(path)] = counts.get(match_key(path), 0) + weight
    repeated: dict[str, str] = {}

    def path_line(block: Block) -> str:
        line = f"{SECTION_PATH}{path_of(block)}"
        return f"{line}\n{REPEATED_PATH_NOTE}" if counts[match_key(path_of(block))] > 1 else line

    for block, paths in named:
        for path, _ in paths:
            if counts[match_key(path)] > 1:
                repeated.setdefault(match_key(path), path)
        if block.opens:
            line = path_line(block)
            block.text = f"{line}\n\n{block.text}" if block.text else line
    # After the page's own text that reads like a path line, a heading's own included, the section's path line is
    # written again when more of the section follows, so the nearest path line above that text is the section's own
    # and a record there keeps its section once the chunk is sent. Text of a paragraph, list, quote or table after such
    # a line within it is cut off first (`cut_at_quoted_lines`), so it gets the line too. It is written after the paths
    # were counted: being the section's own line again, it repeats nothing.
    blocks[:] = [
        piece
        for block in blocks
        for piece in (
            cut_at_quoted_lines(block, path_line(block))
            if block.kind in ("text", "table") and not block.generated
            else [block]
        )
    ]
    position = 0
    while position < len(blocks) - 1:
        block = blocks[position]
        if quotes_a_path(block) and not blocks[position + 1].opens:
            blocks.insert(position + 1, Block("text", path_line(block), path=block.path, generated=True))
            position += 1
        position += 1
    return list(repeated.values())


class Chunk(NamedTuple):
    label: str  # its `Section:` breadcrumb
    body: str
    # It holds a section whose heading path its page uses more than once (`assign_paths`): `write` holds such a chunk
    # until the instance's keys are said to allow for that.
    repeated: bool = False
    # It holds part of a section a size cut changes (`Unit.cut_changed`), or it reads, as it is sent, otherwise than its
    # page reads the blocks it holds (`chunks_read_otherwise`): every write holds it.
    cut_changed: bool = False


def chunk_page(
    markdown: str, title_hint: str, max_chars: int, repeated: list[str] | None = None
) -> tuple[str, list[Chunk]]:
    """Return the page title and its chunks. The heading paths the page repeats (`assign_paths`) are added to
    ``repeated`` when one is given: a section's path whole, so two sharing a long breadcrumb stay apart, and a path
    only the page's text quotes, which may run on, cut as a report shows it (`shown_path`)."""
    text, front_title = normalise(markdown)
    blocks = parse_blocks(text)
    # A page with one H1 is titled by it, and one with several by the title it is given, its front matter's, or its
    # first H1's. Every H1 line stays where it is: each heads its own section and opens the path of each heading below
    # it, so a heading added that takes no section under it leaves every other section's path as it was.
    h1s = [b for b in blocks if b.kind == "heading" and b.level == 1]
    title = (h1s[0].source or h1s[0].title) if h1s else ""
    if len(h1s) > 1:
        title = title_hint or front_title or title
    title = title or title_hint or front_title
    if not blocks:
        return title, []
    repeats = assign_paths(blocks)
    for at, block in enumerate(blocks):
        block.page_at = at
    repeated_keys = {match_key(path) for path in repeats}
    section_keys = {match_key(path_of(b)) for b in blocks if b.kind == "heading"}

    def listed(path: str) -> str:
        return path if match_key(path) in section_keys else shown_path(path)

    def holds_repeat(held: list[Block]) -> bool:
        # Read per piece: a chunk is held for a quoted path line only when one of its own pieces holds that line.
        return any(quotes_a_path(b) or match_key(path_of(b)) in repeated_keys for b in held)

    if blocks_length(blocks) <= max_chars:
        if repeated is not None:
            repeated.extend(listed(path) for path in repeats)
        return title, [Chunk("", join_blocks(blocks), holds_repeat(blocks))]
    sent: list[tuple[list[Unit], list[Block], str]] = []
    for group in pack_units(page_units(blocks, max_chars), max_chars):
        held = [b for unit in group for b in unit.blocks]
        # A cut through a long line can start a piece with what reads as the label though the page glued it to a word:
        # that piece holds a quoted path line too, which the report names beside the page's own.
        # A piece of a quote the page holds shows a prefix of it: only a path no reported one starts with is new.
        for path in (p for b in held if not b.opens for p in quoted_paths(b.text, table_rows(b))):
            if not any(match_key(r).startswith(match_key(path)) for r in repeats):
                repeats.append(path)
        lead = held[0]
        opening = ""
        if group[0].part is not None and group[0].part[0] > 1 and lead.kind != "heading" and not lead.generated:
            # A later part starts inside its section, under no path line: it opens with that section's path line, and
            # the note when the path repeats.
            opening = f"{SECTION_PATH}{path_of(lead)}"
            if match_key(path_of(lead)) in repeated_keys:
                opening += f"\n{REPEATED_PATH_NOTE}"
        sent.append((group, held, opening))
    # Each chunk is read back as it is sent against how its page reads the blocks it holds: one that reads otherwise,
    # such as one a boundary cuts off from an element an earlier chunk opens, whose heading tags it would read as
    # headings, is held as a section a size cut changes is.
    otherwise = chunks_read_otherwise(blocks, [(held, opening) for _, held, opening in sent])
    chunks = [
        Chunk(
            section_label(group),
            f"{opening}\n\n{join_blocks(held)}" if opening else join_blocks(held),
            holds_repeat(held),
            changed or any(u.cut_changed for u in group),
        )
        for (group, held, opening), changed in zip(sent, otherwise)
    ]
    if repeated is not None:
        repeated.extend(listed(path) for path in repeats)
    return title, chunks


def render_chunk(title: str, section: str, source: str, body: str) -> str:
    head = f"Page: {title}" + (f" > Section: {section}" if section else "")
    return f"{head}\nSource: {source}\n\n{body.strip()}\n"


# --------------------------------------------------------------------------------------------
# prepare
# --------------------------------------------------------------------------------------------


def fallback_title(location: str) -> str:
    if is_url(location):
        segments = [s for s in urllib.parse.urlsplit(location).path.split("/") if s]
        name = segments[-1] if segments else urllib.parse.urlsplit(location).netloc
    else:
        name = os.path.basename(location)
    name = re.sub(r"(\.html)?\.(md|mdx|markdown|txt|html?)$", "", name)
    return name.replace("-", " ").replace("_", " ").strip() or location


def load_page_body(run: Run, page: dict[str, Any], fetcher: Fetcher, refresh: bool) -> tuple[str, str]:
    """(markdown, html title) for one page, from the run cache, the disk, or the web."""
    if page.get("body_file"):
        return (run.root / page["body_file"]).read_text(encoding="utf-8"), ""
    location = page["url"]
    if page.get("local"):
        raw = Path(location).read_text(encoding="utf-8", errors="replace")
        if extension(location) in HTML_EXTS or looks_like_html(raw):
            return html_to_markdown(raw)
        return raw, ""
    # The name carries the conversion's version: a page an earlier release kept, converted as that release did, is
    # fetched and converted again rather than read as it was.
    stem = f"{short_hash(page['key'])}.c{CONVERSION_VERSION}"
    cache = run.page_dir / f"{stem}.md"
    meta = run.page_dir / f"{stem}.title"
    if cache.exists() and not refresh:
        return cache.read_text(encoding="utf-8"), meta.read_text(encoding="utf-8") if meta.exists() else ""
    markdown, html_title = fetcher.fetch(location)
    cache.write_text(markdown, encoding="utf-8")
    meta.write_text(html_title, encoding="utf-8")
    return markdown, html_title


def cmd_prepare(args: argparse.Namespace) -> int:
    run = Run(args.run)
    run.ensure()
    # A running `write` reads the chunk files this rewrites, so the two never overlap.
    with RunLock(run):
        return prepare_locked(run, args)


def prepare_locked(run: Run, args: argparse.Namespace) -> int:
    if not run.pages.exists():
        raise UsageError(f"no pages in {run.root}; run `discover` first")
    pages = read_jsonl(run.pages)
    config = run.load_config()
    if args.include is not None or args.exclude is not None:
        include, exclude, exact_urls = run_scope(config, {"include": args.include, "exclude": args.exclude})
        apply_scope(pages, include, exclude, exact_urls)
        write_jsonl(run.pages, pages)
        config.update(saved_scope(include, exclude, exact_urls))
    max_chars = args.max_chars or config.get("max_chars") or MAX_CHARS_DEFAULT
    if max_chars < 500:
        raise UsageError("--max-chars below 500 leaves no room for a section")
    config["max_chars"] = max_chars
    # The run is marked until the manifest is published: what this rewrites before it (the chunk files and the lists of
    # repeated paths and shared sources) describes the new manifest, not the one in place, should it stop first.
    write_atomic(run.preparing, now_iso() + "\n")
    scoped = [p for p in pages if p.get("in_scope", True)]
    fetcher = Fetcher()
    bodies: dict[str, tuple[str, str]] = {}
    failures: list[dict[str, str]] = []
    done = 0

    def load(page: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, str] | None, str]:
        try:
            return page, load_page_body(run, page, fetcher, args.refresh), ""
        except Exception as exc:  # one unreadable page must not cost the rest of the corpus
            return page, None, f"{exc.__class__.__name__}: {exc}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.fetch_concurrency) as pool:
        for page, body, error in pool.map(load, scoped):
            done += 1
            if body is None:
                failures.append({"url": page["url"], "error": error})
            else:
                bodies[page["key"]] = body
            if done % 25 == 0 or done == len(scoped):
                progress(f"[prepare] {done}/{len(scoped)} pages loaded, {len(failures)} failed")

    manifest: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    too_long: list[str] = []
    repeated_pages: list[dict[str, Any]] = []
    # Every page and every path, for `repeated_paths_file`: what a write passing --repeated-paths-keyed sends.
    repeated_in_full: list[dict[str, Any]] = []
    empty_pages = 0
    for page in scoped:
        if page["key"] not in bodies:
            continue
        markdown, html_title = bodies[page["key"]]
        repeats: list[str] = []
        title, sections = chunk_page(markdown, page.get("title") or html_title, max_chars, repeated=repeats)
        title = title or html_title or fallback_title(page["url"])
        if repeats:
            # The report shows each path shortened; the run file keeps a section's whole, so two that share a long
            # breadcrumb can still be told apart.
            repeated_pages.append({
                "url": page["url"],
                "paths": [shown_path(path) for path in repeats[:10]],
                "more_paths": max(0, len(repeats) - 10),
            })
            repeated_in_full.append({"url": page["url"], "paths": repeats})
        if not sections:
            empty_pages += 1
            continue
        for section, body, repeated_path, cut_changed in sections:
            chunk_id = short_hash(f"{page['key']}\n{section}")
            suffix = 2
            while chunk_id in used_ids:
                chunk_id = short_hash(f"{page['key']}\n{section}\n{suffix}")
                suffix += 1
            used_ids.add(chunk_id)
            text = render_chunk(title, section, page["url"], body)
            # Sent as one argument, a chunk must leave room on a Windows command line for the rest of it.
            if len(subprocess.list2cmdline(["--", text])) > WINDOWS_ARG_LIMIT - 1000:
                too_long.append(chunk_id)
            (run.chunk_dir / f"{chunk_id}.md").write_text(text, encoding="utf-8")
            manifest.append({
                "id": chunk_id,
                "page": page["key"],
                "url": page["url"],
                "group": page.get("group", ""),
                "title": title,
                "section": section,
                "chars": len(text),
                "hash": content_hash(text),
                "file": f"chunks/{chunk_id}.md",
                "oversize": len(text) > max_chars + 500,
                # Holds a heading path its page repeats, as the chunker found it: `write` holds it unless that write
                # is told the instance's keys allow for that.
                "repeated": repeated_path,
                # Part of a section a size cut changes, as the chunker found it: every write holds it.
                "cut_changed": cut_changed,
            })
    # Two pages whose `Source:` lines xmemory reads as one give a key on `[source_url, section]` the same value for two
    # sections of one path: every chunk of such pages is held unless its write is told such pages are keyed apart
    # (--shared-sources-keyed), and `shared_sources_file` lists every collision, so all can be checked. The
    # sources compared are the pages in scope, one that failed to load included, and every source a write of this run
    # may have stored records under, though its page has left the scope since.
    listed = list(dict.fromkeys([*(row["url"] for row in manifest), *(page["url"] for page in scoped)]))
    # A write an older version logged by its chunk alone is traced to its page through the chunk ids every prepare of
    # the run gave, the manifest this one replaces included (a run an older version prepared has no other record).
    # A run with a manifest and no such record was prepared by an earlier version, which wrote no `Section path:` lines.
    earlier_version = run.manifest.exists() and not run.chunk_pages.exists()
    chunk_pages = run.load_chunk_pages()
    for row in [*read_jsonl(run.manifest), *manifest]:
        chunk_pages.setdefault(row["id"], row["url"])
    write_atomic(run.chunk_pages, json.dumps(chunk_pages, ensure_ascii=False, indent=1) + "\n")
    # Each attempt by its newest outcome: one refused, or failed before anything was stored, stored nothing.
    held = [
        attempt.url or chunk_pages.get(chunk, "")
        for (_, chunk), attempts in WriteLog(run).attempts.items()
        for attempt in attempts
        if attempt.status in MAY_HOLD
    ]
    traced = set(filter(None, held))
    # One whose page no record of the run names may have stored records under any page's source: every page discovered
    # is compared, in scope or not. A collision with a page only that comparison brings in says so.
    untraced = {page["url"] for page in pages} - set(listed) - traced if not all(held) else set()
    written = traced | untraced
    sources = [*listed, *sorted(written - set(listed))]
    by_source: dict[str, dict[str, str]] = {}
    for url in sources:
        by_source.setdefault(source_key(url), {}).setdefault(canonical_key(url), url)
    shared = {key: list(pages.values()) for key, pages in by_source.items() if len(pages) > 1}
    shared_untraced = {key for key, urls in shared.items() if untraced.intersection(urls)}
    for row in manifest:
        if source_key(row["url"]) in shared:
            row["shared_source"] = True
            if source_key(row["url"]) in shared_untraced:
                row["shared_source_untraced"] = True
    run.shared_sources.write_text(json.dumps(list(shared.values()), ensure_ascii=False, indent=1) + "\n")
    run.repeated_paths.write_text(json.dumps(repeated_in_full, ensure_ascii=False, indent=1) + "\n")
    for stale in run.chunk_dir.glob("*.md"):
        if stale.stem not in used_ids:
            stale.unlink()
    write_jsonl(run.manifest, manifest)
    run.preparing.unlink(missing_ok=True)
    config["prepared_at"] = now_iso()
    run.save_config(config)
    # Each section a size cut changes, by its page and its parts' breadcrumb without the part.
    cut_sections = list(dict.fromkeys(
        (row["url"], re.sub(r" \(part \d+ of \d+\)$", "", row["section"])) for row in manifest if row["cut_changed"]
    ))
    sizes = sorted(row["chars"] for row in manifest)
    emit({
        "run": str(run.root),
        "pages_in_scope": len(scoped),
        "pages_loaded": len(bodies),
        "pages_failed": failures[:50],
        "pages_failed_count": len(failures),
        "pages_without_text": empty_pages,
        "chunks": len(manifest),
        "chars_total": sum(sizes),
        "chunk_chars": {
            "min": sizes[0] if sizes else 0,
            "median": sizes[len(sizes) // 2] if sizes else 0,
            "max": sizes[-1] if sizes else 0,
        },
        "oversize_chunks": [row["id"] for row in manifest if row["oversize"]][:20],
        "too_long_for_windows": too_long[:20],
        # Pages that use one heading path for more than one section: a type keyed on its section needs a value its
        # records state there (SKILL.md, "Keys: settle them in the pilot").
        "pages_repeating_a_heading_path": len(repeated_pages),
        "repeated_heading_paths": repeated_pages[:20],
        # Every such page with every such path, which a write passing --repeated-paths-keyed sends: check them all.
        "repeated_paths_file": str(run.repeated_paths),
        # Pages here whose `Source:` lines xmemory may read as another listed source's (`source_key`): held until
        # --shared-sources-keyed (SKILL.md, Keys); the groups name every such source, earlier ones included, and the
        # file lists every group with every page.
        "pages_sharing_a_source": len({row["page"] for row in manifest if row.get("shared_source")}),
        "shared_sources": [urls[:10] for urls in shared.values()][:20],
        "shared_sources_file": str(run.shared_sources),
        # Of those, the groups with a page compared only because a write the run logged by its chunk alone names no
        # page (`UNTRACED_SOURCE`).
        **({"shared_sources_untraced": [urls[:10] for key, urls in shared.items() if key in shared_untraced][:20]}
           if shared_untraced else {}),
        # Sections too long for one chunk whose cut changes a table's rows or code: `write` holds their chunks, whatever
        # it is told, until the page splits the section or it fits one chunk (SKILL.md, step 3).
        "sections_a_cut_would_change": [{"page": url, "section": section} for url, section in cut_sections][:20],
        "sections_a_cut_would_change_count": len(cut_sections),
        # The writes of a run an earlier version prepared that may have stored records: every chunk now reads as
        # changed, so the next `write --all` sends them all again (SKILL.md, Finish).
        **(
            {"earlier_version_writes": len(held), "earlier_version_writes_next": EARLIER_VERSION_NEXT}
            if earlier_version and held
            else {}
        ),
        "max_chars": max_chars,
        "manifest": str(run.manifest),
    })
    return 0


# --------------------------------------------------------------------------------------------
# sample
# --------------------------------------------------------------------------------------------

WORD = re.compile(r"[a-z0-9][a-z0-9_\-./]*[a-z0-9]|[a-z0-9]")
STOPWORDS = set(
    "the and for are but not you all any can had her was one our out has him his how its may new "
    "now old see two who did get let say she too use what when where which while with would could "
    "should there their them then than this that these those from into over under about after "
    "before does done doing have having here just more most other some such only own same very "
    "will your yours been being each few much many also why whom whose ever both either neither "
    "page section source".split()
)


def terms(text: str) -> list[str]:
    return [w for w in WORD.findall(text.lower()) if len(w) > 2 and w not in STOPWORDS]


def read_questions(path: str) -> list[str]:
    file_path = Path(path)
    if not file_path.exists():
        raise UsageError(f"questions file not found: {path}")
    questions = []
    for line in file_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        questions.append(re.sub(r"^(\d+[.)]|[-*+])\s+", "", line))
    if not questions:
        raise UsageError(f"no questions in {path}")
    return questions


def rank_chunks(run: Run, manifest: list[dict[str, Any]], questions: list[str]) -> list[list[tuple[float, int]]]:
    """BM25 ranking of every chunk for every question: per question, [(score, index)] best first."""
    docs = []
    for row in manifest:
        text = (run.root / row["file"]).read_text(encoding="utf-8")
        counts: dict[str, int] = {}
        for word in terms(text):
            counts[word] = counts.get(word, 0) + 1
        docs.append((counts, sum(counts.values())))
    total = len(docs)
    average = (sum(length for _, length in docs) / total) if total else 1.0
    frequency: dict[str, int] = {}
    for counts, _ in docs:
        for word in counts:
            frequency[word] = frequency.get(word, 0) + 1
    rankings = []
    for question in questions:
        wanted = set(terms(question))
        scored = []
        for index, (counts, length) in enumerate(docs):
            score = 0.0
            for word in wanted:
                tf = counts.get(word, 0)
                if not tf:
                    continue
                idf = math.log(1 + (total - frequency[word] + 0.5) / (frequency[word] + 0.5))
                score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / (average or 1.0)))
            if score > 0:
                scored.append((score, index))
        scored.sort(key=lambda item: (-item[0], item[1]))
        rankings.append(scored)
    return rankings


def cmd_sample(args: argparse.Namespace) -> int:
    run = Run(args.run)
    manifest = run.load_manifest()
    questions = read_questions(args.questions)
    rankings = rank_chunks(run, manifest, questions)
    picked: set[int] = set()
    picks = []
    unmatched = []
    for question, ranking in zip(questions, rankings):
        taken = 0
        for score, index in ranking:
            if taken >= args.per_question:
                break
            if index in picked and not args.allow_repeats:
                continue
            picked.add(index)
            taken += 1
            row = manifest[index]
            picks.append({
                "question": question,
                "chunk": row["id"],
                "title": row["title"],
                "section": row["section"],
                "url": row["url"],
                "chars": row["chars"],
                "score": round(score, 2),
                "file": str(run.root / row["file"]),
            })
        if not taken:
            unmatched.append(question)
    emit({"picks": picks, "unmatched_questions": unmatched, "chunk_ids": ",".join(p["chunk"] for p in picks)})
    return 0


# --------------------------------------------------------------------------------------------
# xmemcli
# --------------------------------------------------------------------------------------------


@dataclass
class CliResult:
    code: int
    doc: Any
    stderr: str

    @property
    def error(self) -> str:
        if isinstance(self.doc, dict) and self.doc.get("error"):
            return str(self.doc["error"])
        return (self.stderr or "").strip().splitlines()[-1] if (self.stderr or "").strip() else f"exit {self.code}"

    @property
    def http_status(self) -> int | None:
        if isinstance(self.doc, dict):
            status = self.doc.get("status") or self.doc.get("http_status")
            if isinstance(status, int):
                return status
        return None


class XmemCli:
    def __init__(self, binary: str) -> None:
        resolved = shutil.which(binary) or (binary if os.path.exists(binary) else None)
        if resolved is None:
            raise UsageError(
                f"`{binary}` not found; install it with `uv tool install --upgrade xmemcli` and sign in with "
                '`xmemcli auth login --rc-dir "$HOME" --email <address>`'
            )
        self.binary = resolved

    def run(self, args: list[str], timeout: float) -> CliResult:
        # xmemcli is Python too: UTF-8 mode keeps non-ASCII text intact through the pipe on
        # Windows, where the default code page would mangle or refuse it.
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        # Its own process group, so Ctrl-C stops this script from sending more without also killing
        # a write already on its way: that one finishes and is logged, rather than lost and resent.
        isolation: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        )
        try:
            proc = subprocess.run(
                [self.binary, "--json", *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                **isolation,
            )
        except subprocess.TimeoutExpired:
            return CliResult(LOCAL_TIMEOUT, None, f"xmemcli did not answer within {int(timeout)}s")
        except OSError as exc:
            # E2BIG and its Windows equivalent: the chunk is too long to pass as an argument.
            return CliResult(LOCAL_SPAWN_ERROR, {"error": f"could not start xmemcli: {exc}"}, "")
        doc: Any = None
        out = proc.stdout.strip()
        if out:
            try:
                doc = json.loads(out)
            except json.JSONDecodeError:
                doc = {"raw": out[-2000:]}
        return CliResult(proc.returncode, doc, proc.stderr)


def retry_delay(result: CliResult, attempt: int) -> float:
    match = re.search(r"retry[_ -]after[\":= ]+(\d+)", json.dumps(result.doc) if result.doc else result.stderr, re.I)
    if match:
        return min(float(match.group(1)), 600.0) + random.uniform(0, 2)
    return min(5.0 * (3 ** attempt), 180.0) + random.uniform(0, 3)


def retryable(result: CliResult) -> bool:
    """Whether sending the same write again right away is safe: only when the server refused it.

    A 429 means the server did not take the write. When anything else interrupts a write after the
    request left, it may already be stored, and sending it again could store it twice; those are
    reported as `unknown` instead.
    """
    return result.code == EXIT_HTTP and result.http_status == 429


def rejected(result: CliResult) -> bool:
    """Whether a failed write was certainly not stored: never sent, or refused by the server.

    Only these are safe to send again on a later run. Any other outcome the script cannot confirm,
    such as an interrupted connection, may already be stored, so it defaults to `unknown` rather
    than to a resend: an unconfirmed outcome becomes a question for the user, never a duplicate.
    """
    if result.code == LOCAL_SPAWN_ERROR:
        return True
    status = result.http_status if result.code == EXIT_HTTP else None
    return status is not None and 400 <= status < 500 and status != 408


def write_refusal(doc: Any) -> tuple[str, dict[str, Any]] | None:
    """A refused write's message and rejection, or None.

    The server refuses a write that leaves out a key part or a required field, or would clear a
    required field, and stores nothing of it: its error message gives one line per incomplete
    record with its fix, and its `rejection` holds the same facts as fields. A refused write is held:
    it is not sent again while its text is unchanged, unless --resend-refused or --force asks, since
    an unchanged text is likely refused again (a would-clear refusal also depends on what the
    instance holds). The rejection sits
    in the error's `details`, on an HTTP error and on a write's status alike, and beside the message
    in an error document.
    """
    if not isinstance(doc, dict):
        return None
    error = doc.get("error")
    holders = [doc]
    if isinstance(error, dict):
        holders.append(error)
        if isinstance(error.get("details"), dict):
            holders.append(error["details"])
    for holder in holders:
        rejection = holder.get("rejection")
        if isinstance(rejection, dict):
            message = error.get("message") if isinstance(error, dict) else error
            return str(message or "the write was refused"), rejection
    return None


# --------------------------------------------------------------------------------------------
# write
# --------------------------------------------------------------------------------------------


@dataclass
class Task:
    chunk: dict[str, Any]
    instance: str
    resume_write_id: str | None = None
    rejection: dict[str, Any] | None = None  # the server's, once it refused the write
    # A write followed by its id whose chunk is held, the hold's report bucket (`HELD_BY`): no fresh copy of it is
    # sent.
    fresh_held: str = ""
    # Set once this run logs the chunk's `sending` row: a failure logged before it sent nothing (`preflight`).
    sent: bool = False
    # The followed write is of an earlier text of the chunk: `chunk` carries that text's hash, so its outcome is logged
    # under the text it sent, never the current one, and `current` is the chunk as the manifest has it now, which is
    # sent once the followed write has ended.
    follows_earlier: bool = False
    current: dict[str, Any] | None = None
    # A write of a page's text a later prepare no longer gives (`WriteLog.page_writes`), only followed: its outcome
    # is logged under that id, and the page's chunks are decided once it has ended.
    renamed: bool = False


@dataclass
class Outcome:
    task: Task
    status: str  # completed | failed | refused | pending | stopped | skipped
    write_id: str | None = None
    error: str = ""
    pilot: dict[str, Any] | None = None
    rejection: dict[str, Any] | None = None
    # A followed write's fresh copy that was not sent, by the hold that kept it (`Task.fresh_held`), beside the
    # followed write's own outcome.
    held_fresh: str = ""
    # The page's earlier writes that still hold the chunk, by their chunk ids (`page_hold`).
    earlier_writes: tuple[str, ...] = ()
    # The followed write's own end, refused or failed, when the page's hold is what the outcome reports
    # (`Writer.page_still_holds`): reported beside it, with the records a refusal names.
    followed: "Outcome | None" = None
    # Whether a hold kept the chunk's current text back once a followed write had ended (`decide_after_follow`): a
    # refusal of that text that still stands, a write of it in flight, or one that may have landed.
    held: bool = False


class Writer:
    def __init__(self, run: Run, cli: XmemCli, args: argparse.Namespace) -> None:
        self.run = run
        self.cli = cli
        self.sync = args.sync
        self.force = args.force
        # The run's acknowledgements, for the decision on a chunk's current text once a followed write of an earlier
        # text has ended (`Writer.decide_after_follow`).
        self.resend_refused = args.resend_refused
        self.resend_unknown = args.resend_unknown
        # The rows the log held when this write began: a write found `unknown` past them is not covered by
        # --resend-unknown (`found_unknown_now`).
        self.since: int | None = None
        self.repeats_keyed = args.repeated_paths_keyed
        self.shared_keyed = args.shared_sources_keyed
        self.status_timeout = args.status_timeout
        # The manifest's text by chunk id and every id a prepare gave, for the page's writes of other text.
        self.current = {row["id"]: row["hash"] for row in run.load_manifest()}
        self.pages = run.load_chunk_pages()
        self.stop = threading.Event()
        self.stop_reason = ""
        self.lock = threading.Lock()
        self.pk_cache: dict[str, dict[str, list[str]]] = {}

    def log(
        self, task: Task, status: str, write_id: str | None = None, error: str = "",
        rejection: dict[str, Any] | None = None, *, preflight: bool = False,
    ) -> None:
        row: dict[str, Any] = {
            "at": now_iso(),
            "instance": task.instance,
            "chunk": task.chunk["id"],
            "hash": task.chunk["hash"],
            # The page's source, so `prepare` knows which sources may have records stored under them.
            "url": task.chunk.get("url", ""),
            "status": status,
        }
        if status == "sending":
            task.sent = True
        # A failure with no write id before this run logged the chunk as sending, as a chunk too long for the Windows
        # command line or an error the write raised first, sent nothing: an earlier text's unknown hold stands past it.
        if preflight or (status == "failed" and not write_id and not task.sent):
            row["preflight"] = True
        if write_id:
            row["write_id"] = write_id
        if error:
            row["error"] = error[:2000]
        if rejection is not None:
            row["rejection"] = rejection
        with self.lock:
            append_log(self.run.state, [row])

    def decide_after_follow(self, task: Task) -> Outcome | None:
        """The current text's decision once a followed write of an earlier text has ended and its outcome is logged, as
        a write that names the chunk decides it (`WriteLog.state`, `next_step`): None to send it, or the outcome that
        reports why it is not sent, such as a refusal of this very text that still stands (until --resend-refused or
        --force) or a write of it already landed."""
        chunk = task.chunk
        with self.lock:
            log = WriteLog(self.run)
            earlier = log.page_writes_of(self.current, self.pages)(task.instance, chunk)
            state = log.state(task.instance, chunk["id"], chunk["hash"], earlier)
        found_now = self.resend_unknown and found_unknown_now(state, self.since)
        step = next_step(
            state, bool(chunk.get("repeated")), self.repeats_keyed, force=self.force,
            resend_refused=self.resend_refused, resend_unknown=self.resend_unknown and not found_now,
            shared_held=bool(chunk.get("shared_source")) and not self.shared_keyed,
            cut_held=bool(chunk.get("cut_changed")),
        )
        row = state.attempt.row if state.attempt is not None else {}
        if step == "send" or step in HELD_BY:
            return None
        if step == "skip":
            return Outcome(task, "already_written", row.get("write_id"))
        if step == "hold_refused":
            error = row.get("error") or REFUSED
            return Outcome(task, "refused", row.get("write_id"), error, rejection=row.get("rejection"), held=True)
        if step == "follow":
            return Outcome(task, "pending", row.get("write_id"), "a write of this text is still in flight", held=True)
        reason, ids = page_hold(state.earlier) if state.earlier else ("", [])
        if not state.earlier:
            reason = row.get("error") or f"{MAY_HAVE_LANDED}: the run stopped while this write was being sent"
        if found_now:
            reason = f"{reason}; {FOUND_NOW}"
        return Outcome(task, "unknown", row.get("write_id"), reason, earlier_writes=tuple(ids), held=True)

    def page_still_holds(self, task: Task, held_fresh: str) -> Outcome | None:
        """Once a write followed under its page's hold has ended, the page's earlier writes that still hold the
        chunk's current text, reported as a write naming the chunk reports them, by their ids (`decide_after_follow`),
        beside the followed write's fresh copy held, by its hold (``held_fresh``, `Task.fresh_held`), or None when none
        does."""
        if task.current is None or task.renamed:
            return None
        settled = self.decide_after_follow(replace(task, chunk=dict(task.current)))
        return replace(settled, held_fresh=held_fresh) if settled is not None and settled.earlier_writes else None

    def halt(self, reason: str) -> None:
        with self.lock:
            if not self.stop_reason:
                self.stop_reason = reason
        self.stop.set()

    def fatal(self, result: CliResult) -> bool:
        if result.code == EXIT_QUOTA:
            self.halt(f"quota exhausted: {result.error}")
            return True
        if result.code == EXIT_AUTH:
            self.halt(f"xmemcli is not signed in or the key was refused: {result.error}")
            return True
        if result.code == EXIT_USAGE:
            self.halt(
                f"xmemcli refused the command or could not start ({result.error}); check that it is 1.5.1 or "
                "newer and that the network is up, then rerun the same command"
            )
            return True
        return False

    def wait(self, task: Task, write_id: str) -> tuple[str, str]:
        """Poll one async write to a terminal state: (completed|failed|refused|pending|stopped, error)."""
        deadline = time.monotonic() + self.status_timeout
        errors = 0
        while True:
            if self.stop.is_set():
                # Already sent: the log keeps its write_id, and the next run checks it instead of
                # sending it again.
                return "pending", "the run stopped before this write finished; the next run checks it"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "pending", "still in flight when the status wait ran out"
            poll = min(60, max(5, int(remaining)))
            asked = time.monotonic()
            result = self.cli.run(
                ["--instance-id", task.instance, "write-status", write_id, "--timeout", str(poll)],
                timeout=poll + 60,
            )
            if self.fatal(result):
                return "stopped", result.error
            doc = result.doc if isinstance(result.doc, dict) else {}
            state = doc.get("write_status")
            if state == "completed":
                return "completed", ""
            if state == "failed":
                refusal = write_refusal(doc)
                if refusal is not None:
                    task.rejection = refusal[1]
                    return "refused", refusal[0]
                return "failed", str(doc.get("error_detail") or doc.get("error") or state)
            if state == "not_found":
                return "not_found", "this write's status is not available"
            # A write still in flight when --timeout runs out comes back with its current state
            # and exit 5: that is an answer, so poll again. Only a poll that says nothing counts
            # against the write.
            if result.code in (EXIT_OK, EXIT_TIMEOUT) and isinstance(state, str) and state not in ("error", "unknown"):
                errors = 0
                if time.monotonic() - asked < 2:
                    self.stop.wait(2)  # a CLI that answers at once must not turn this into a busy loop
                continue
            errors += 1
            if errors >= 5:
                return "pending", f"write-status gave no answer after 5 attempts: {doc.get('error') or result.error}"
            self.stop.wait(min(5 * errors, 30))

    def not_sent(self, task: Task, attempts: int) -> str:
        """Stop before the write could land: every attempt so far was refused (quota, sign-in, 429)."""
        if attempts:
            self.log(task, "not_sent")
        return "stopped"

    def submit(self, task: Task, text: str) -> tuple[CliResult | None, str]:
        """Queue one write, retrying what is safe to retry. (result, error) - result None on failure.

        Pilot writes are queued too: the write id is logged before any waiting starts, so a write
        still processing when the wait ends is followed by its id, never left unknown and sent again.
        """
        base = ["--verbose", "--instance-id", task.instance, "write", "--no-wait"]
        if os.name == "nt" and len(subprocess.list2cmdline(base + ["--", text])) > WINDOWS_ARG_LIMIT:
            return None, (
                "too long for the Windows command line; shorten that section in the source and run `prepare` "
                "again (a lower --max-chars re-chunks every page, and `write --all` would then send them all again)"
            )
        for attempt in range(5):
            if self.stop.is_set():
                return None, self.not_sent(task, attempt)
            if attempt == 0:
                # Logged before the write leaves: if the run is killed before its answer is logged,
                # the next run reads this row as `unknown` instead of sending the chunk again.
                self.log(task, "sending")
            result = self.cli.run(base + ["--", text], timeout=90)
            if result.code == LOCAL_SPAWN_ERROR:
                # xmemcli did not start, so this write sent nothing: its sending attempt ends unsent, and the failure
                # is then logged as one before sending (`preflight`), which leaves an earlier text's unknown hold.
                self.log(task, "not_sent")
                task.sent = False
                return None, result.error
            # Exit 8: accepted and still being processed; the answer carries the id to follow.
            if result.code in (EXIT_OK, EXIT_STILL_PROCESSING):
                return result, ""
            if self.fatal(result):
                return None, self.not_sent(task, attempt + 1)
            refusal = write_refusal(result.doc)
            if refusal is not None:
                task.rejection = refusal[1]
                return None, REFUSED + refusal[0]
            if retryable(result) and attempt < 4:
                delay = retry_delay(result, attempt)
                progress(f"[write] {task.chunk['id']} -> {task.instance[:8]}: {result.error}; retrying in {int(delay)}s")
                if self.stop.wait(delay):
                    return None, self.not_sent(task, attempt + 1)
                continue
            if not rejected(result):
                status = result.http_status
                if result.code in (EXIT_HTTP, LOCAL_TIMEOUT) and (status is None or status >= 500):
                    # No answer, or a server error: the following writes would likely get the same
                    # result, each left unknown. Stop, so only those already in flight are.
                    self.halt(f"xmemory could not be reached or did not answer ({result.error}); "
                              "rerun the same command once it is back")
                return None, f"{MAY_HAVE_LANDED}: {result.error}"
            return None, result.error
        return None, "gave up after 5 attempts"

    def perform(self, task: Task) -> Outcome:
        if self.stop.is_set():
            return Outcome(task, "stopped")
        followed_end: Outcome | None = None
        if task.resume_write_id:
            write_id = task.resume_write_id
            state, error = self.wait(task, write_id)
            if state in ("pending", "stopped"):
                self.log(task, "pending" if state == "pending" else "queued", write_id, error)
                return Outcome(task, state, write_id, error)
            # Under --force the earlier copy is only waited for, so two never run at once; the
            # chunk is then sent again below, and the report is the new write's. So is a followed write of an earlier
            # text of the chunk once it has ended (`Task.follows_earlier`): its outcome is that text's, and the current
            # text is sent below. A fresh copy of a chunk held for a repeated path or a shared source
            # (`Task.fresh_held`) is not sent: the report is the followed write's, with the copy held beside it.
            held = task.fresh_held
            resend = (self.force or task.follows_earlier) and not task.renamed
            if state == "completed":
                self.log(task, "completed", write_id)
                if (still := self.page_still_holds(task, held if resend else "")) is not None:
                    return still
                if not resend or held:
                    pilot = (
                        self.report(task, functools.partial(self.completed_write, task, write_id))
                        if self.sync and not task.renamed
                        else None
                    )
                    return Outcome(task, "completed", write_id, pilot=pilot, held_fresh=held if resend else "")
            elif state == "refused":
                # Nothing of it was stored, and it is held: sent again only under --force or
                # --resend-refused, once what the rejection names is fixed.
                self.log(task, "refused", write_id, error, task.rejection)
                if (still := self.page_still_holds(task, held if resend else "")) is not None:
                    return replace(still, followed=Outcome(task, "refused", write_id, error, rejection=task.rejection))
                if not resend or held:
                    return Outcome(task, "refused", write_id, error, rejection=task.rejection,
                                   held_fresh=held if resend else "")
                followed_end = Outcome(replace(task), "refused", write_id, error, rejection=task.rejection)
            elif state == "not_found":
                # A write's status can be looked up for a limited time, so one sent long ago whose status is gone has
                # most likely landed. Sending it again would be a second copy; --force sends it anyway. Either way its
                # end is logged under the text it sent, so no later decision reads it as still in flight.
                if self.force and not held:
                    error = (
                        "this write of an earlier text of the chunk is too old to look up; it most likely landed, "
                        "and --force sends the new text"
                        if task.follows_earlier or task.renamed
                        else "this write is too old to look up; it most likely landed, and --force sends it again"
                    )
                    self.log(task, "unknown", write_id, error)
                    # Only followed: the page's chunks are decided, and sent under --force, once it has ended.
                    if task.renamed:
                        return Outcome(task, "unknown", write_id, error)
                else:
                    error = (
                        "this write of an earlier text of the chunk is too old to look up; it most likely landed "
                        "(check whether it is stored: if it is, --mark-stored records it and the next write sends "
                        "the new text; if not, --resend-unknown sends the new text)"
                        if task.follows_earlier or task.renamed
                        else "this write is too old to look up; it most likely landed "
                        "(check whether it is stored, then --mark-stored or --resend-unknown)"
                    )
                    self.log(task, "unknown", write_id, error)
                    return self.page_still_holds(task, held if self.force else "") or Outcome(
                        task, "unknown", write_id, error, held_fresh=held if self.force else ""
                    )
            else:
                self.log(task, "failed", write_id, error)
                if held or task.renamed:
                    failed = Outcome(task, "failed", write_id, error, held_fresh=held)
                    still = self.page_still_holds(task, held)
                    return failed if still is None else replace(still, followed=replace(failed, held_fresh=""))
                followed_end = Outcome(replace(task), "failed", write_id, error)
        if task.current is not None:
            # The followed write of an earlier text has ended: what is sent now is the current text, as the manifest
            # has it, decided as any write decides it once that outcome is logged. Where a hold keeps it back, a
            # refusal or failure the followed write ended in is reported beside the hold; where the text is sent or
            # already stored, that end concerns text the chunk no longer gives and is only logged.
            task.chunk = dict(task.current)
            settled = self.decide_after_follow(task)
            if settled is not None:
                return settled if followed_end is None or not settled.held else replace(settled, followed=followed_end)
        try:
            text = (self.run.root / task.chunk["file"]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            # Nothing was sent: an attempt of its own, so what an earlier one wrote or was refused still stands.
            error = f"could not read the chunk: {exc}"
            self.log(task, "failed", error=error, preflight=True)
            return Outcome(task, "failed", error=error)
        if content_hash(text) != task.chunk["hash"]:
            # Every hold was decided on the chunk's manifest row, so a file holding other text, as a refresh that
            # rewrote it and then failed to publish its manifest leaves it, is sent by no write until a `prepare`
            # publishes the manifest that describes it. Nothing was sent, as above.
            error = f"{CHUNK_CHANGED}: run `prepare` again, then write"
            self.log(task, "failed", error=error, preflight=True)
            return Outcome(task, "failed", error=error)
        last_error = ""
        for round_ in range(2):
            result, error = self.submit(task, text)
            if result is None:
                if error == "stopped":
                    return Outcome(task, "stopped")
                if error.startswith(MAY_HAVE_LANDED):
                    self.log(task, "unknown", error=error)
                    return Outcome(task, "unknown", error=error)
                if error.startswith(REFUSED):
                    error = error[len(REFUSED):]
                    self.log(task, "refused", error=error, rejection=task.rejection)
                    return Outcome(task, "refused", error=error, rejection=task.rejection)
                last_error = error
                break
            doc = result.doc if isinstance(result.doc, dict) else {}
            write_id = doc.get("write_id")
            if not write_id:
                match = UUID_RE.search(json.dumps(doc))
                write_id = match.group(0) if match else None
            if not write_id:
                # Accepted, but without an id to follow it by: it may well land, so it is not resent.
                error = f"{MAY_HAVE_LANDED}: no write_id in the xmemcli answer"
                self.log(task, "unknown", error=error)
                return Outcome(task, "unknown", error=error)
            self.log(task, "queued", write_id)
            state, error = self.wait(task, write_id)
            if state == "completed":
                self.log(task, "completed", write_id)
                pilot = self.report(task, functools.partial(self.completed_write, task, write_id)) if self.sync else None
                return Outcome(task, "completed", write_id, pilot=pilot)
            if state == "pending":
                self.log(task, "pending", write_id, error)
                return Outcome(task, "pending", write_id, error)
            if state == "stopped":
                return Outcome(task, "stopped", write_id)
            if state == "refused":
                # Held: not sent again while its text is unchanged, unless asked to.
                self.log(task, "refused", write_id, error, task.rejection)
                return Outcome(task, "refused", write_id, error, rejection=task.rejection)
            self.log(task, "failed", write_id, error)
            last_error = error
            if round_ == 0:
                progress(f"[write] {task.chunk['id']} -> {task.instance[:8]} failed ({error}); retrying once")
        self.log(task, "failed", error=last_error)
        return Outcome(task, "failed", error=last_error)

    # -- pilot ---------------------------------------------------------------------------

    def primary_keys(self, instance: str) -> dict[str, list[str]]:
        with self.lock:
            if instance in self.pk_cache:
                return self.pk_cache[instance]
        keys: dict[str, list[str]] = {}
        result = self.cli.run(["schema", "get", instance], timeout=60)
        schema: Any = result.doc if isinstance(result.doc, dict) else {}
        schema = schema.get("data_schema", schema)
        objects = schema.get("objects") if isinstance(schema, dict) else None
        for name, obj in (objects.items() if isinstance(objects, dict) else []):
            if isinstance(obj, dict) and isinstance(obj.get("primary_key"), list):
                keys[name] = [str(k) for k in obj["primary_key"]]
        with self.lock:
            self.pk_cache[instance] = keys
        return keys

    def tokens_used(self, trace_id: str) -> tuple[float | None, str]:
        """The xmemory tokens one write used, from its trace: (tokens, error).

        Only the token count is read from the trace; what the write stored comes from its own
        `changes`. A trace may not be available right away, so an empty one is asked for again
        before it is reported as missing.
        """
        error = ""
        for attempt in range(8):
            if attempt:
                time.sleep(min(2 * attempt, 10))
            result = self.cli.run(["trace", "get", trace_id, "--trace-type", "write"], timeout=120)
            if result.code != EXIT_OK or not isinstance(result.doc, dict):
                error = result.error
                if result.code in (EXIT_USAGE, EXIT_AUTH):
                    break
                continue
            tokens = result.doc.get("xmemory_tokens_used")
            if result.doc.get("found") is not False and isinstance(tokens, (int, float)):
                return float(tokens), ""
            error = "the write's trace is not available yet"
        return None, error

    def completed_write(self, task: Task, write_id: str) -> dict[str, Any]:
        """A finished write's own report: its status, which carries its `changes` and trace.

        An answer that is not that report raises, so the pilot record says the report is missing
        rather than showing an empty extraction, which would read as a description too narrow.
        """
        error = ""
        for attempt in range(3):
            result = self.cli.run(
                ["--verbose", "--instance-id", task.instance, "write-status", write_id, "--timeout", "10"], timeout=70
            )
            doc = result.doc if isinstance(result.doc, dict) else {}
            if result.code == EXIT_OK and doc.get("write_status") == "completed":
                return doc
            error = str(doc.get("error") or result.error or f"write status {doc.get('write_status')}")
            if attempt < 2:
                self.stop.wait(REPORT_RETRY_SECONDS * (attempt + 1))
        raise RuntimeError(f"could not read the report of write {write_id} ({error}); the write itself landed")

    def report(self, task: Task, write_doc: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """The pilot record of a write that landed.

        Building it reads the write's report and saves a file; if that fails, the write still
        landed and stays logged as completed - the error goes into the record instead.
        """
        try:
            return self.pilot_record(task, write_doc())
        except Exception as exc:
            return {
                "chunk": task.chunk["id"],
                "instance": task.instance,
                "section": " > ".join(x for x in (task.chunk["title"], task.chunk["section"]) if x),
                "url": task.chunk["url"],
                "objects": [],
                "warnings": [],
                "report_error": f"{exc.__class__.__name__}: {exc}",
            }

    def pilot_record(self, task: Task, write_doc: dict[str, Any]) -> dict[str, Any]:
        record: dict[str, Any] = {
            "chunk": task.chunk["id"],
            "instance": task.instance,
            "section": " > ".join(x for x in (task.chunk["title"], task.chunk["section"]) if x),
            "url": task.chunk["url"],
            "console_url": write_doc.get("console_url"),
            # What the write changed, not all it extracted: a record extracted exactly as already
            # stored is not listed.
            "changed_records": stored_tags(write_doc.get("changes")),
        }
        record.update(summarise_changes(write_doc.get("changes"), self.primary_keys(task.instance)))
        trace_id = write_doc.get("trace_id")
        if trace_id:
            record["tokens"], error = self.tokens_used(str(trace_id))
            if error:
                record["tokens_error"] = error
        # One file per write, not per chunk: a rewrite must not erase what an earlier round created.
        write_id = str(write_doc.get("write_id") or "")
        record["write_id"] = write_id or None
        suffix = f"__{write_id[:8]}" if write_id else ""
        path = self.run.pilot_dir / f"{task.chunk['id']}__{task.instance[:8]}{suffix}.json"
        write_atomic(path, json.dumps(record, indent=2, ensure_ascii=False) + "\n")
        record["file"] = str(path)
        return record


def scalar(value: Any) -> Any:
    """A `{"string_value": "x"}`-style field value as the plain value."""
    if isinstance(value, dict) and len(value) == 1 and next(iter(value)).endswith("_value"):
        return next(iter(value.values()))
    return value


# A change entry's identifier names a record by its key, `code='a', region='b'`. A record whose
# key came back empty is named by its position instead, `#1`, as a record of a keyless type is.
KEY_PART = re.compile(r"""(\w+)=('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|[^,\s]+)""")


def missing_key_fields(identifier: str, keys: list[str]) -> list[str]:
    """The key fields a record of a keyed type came out without, judged from its identifier."""
    identifier = identifier.strip()
    if not keys or not identifier:
        return []  # a keyless type, or a record the server could not name: nothing to judge
    if identifier.startswith("#"):
        return list(keys)
    present = dict(KEY_PART.findall(identifier))
    return [k for k in keys if present.get(k, "None") in ("None", "''", '""', "null")]


# Server notes that bear on the key decision, and what each means for the pilot.
KEY_NOTES = {
    "merged_field_conflicts": "the server merged records whose values disagree; the key may be too coarse",
}


def stored_tags(changes: Any) -> list[str]:
    """`Type(key)` tags of the records a write created or updated, from its `changes` block."""
    tags = []
    for bucket in ("created", "updated"):
        value = changes.get(bucket) if isinstance(changes, dict) else None
        entries = value.get("objects") if isinstance(value, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("name"):
                identifier = entry.get("identifier")
                tags.append(f"{entry['name']}({identifier})" if identifier else str(entry["name"]))
    return tags


def summarise_changes(changes: Any, primary_keys: dict[str, list[str]]) -> dict[str, Any]:
    """What one pilot write did, from the `changes` block the write returns (xmemcli 1.5.1+).

    `created` and `updated` hold records as `{name, identifier, fields}`; an updated field carries
    `old_value` and `new_value`. Any other bucket (advisory notes, skipped records) is counted and
    kept as it came.
    """
    created: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    relations: list[Any] = []
    deleted = 0
    notes: dict[str, Any] = {}
    for bucket, value in (changes.items() if isinstance(changes, dict) else []):
        members = value if isinstance(value, dict) else {"objects": value} if isinstance(value, list) else {}
        for member, entries in members.items():
            entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
            if bucket == "created" and member == "objects":
                created.extend(entries)
            elif bucket == "created" and member == "relations":
                relations.extend(entries)
            elif bucket == "updated" and member == "objects":
                updated.extend(entries)
            elif bucket == "deleted":
                # Relations a write re-points are unlinked on the way; only records count here.
                deleted += len(entries) if member == "objects" else 0
            elif entries:
                notes[bucket] = notes.get(bucket, []) + entries
    objects = [
        {
            "type": entry.get("name"),
            "key": entry.get("identifier") or "",
            "fields": {f.get("name"): scalar(f.get("value")) for f in entry.get("fields") or [] if isinstance(f, dict)},
        }
        for entry in created
    ]
    overwrote: list[dict[str, Any]] = []
    # Fields an earlier write left empty and this one filled: no warning, but shown, because a
    # value appearing on an existing record is often what a schema fix was for.
    filled: list[dict[str, Any]] = []
    for entry in updated:
        for field in entry.get("fields") or []:
            if not isinstance(field, dict):
                continue
            change = {
                "type": entry.get("name"),
                "record": entry.get("identifier") or "",
                "field": field.get("name"),
                "old": scalar(field.get("old_value")),
                "new": scalar(field.get("new_value")),
            }
            if "old_value" not in field:
                # An empty value is reported as null; one not reported at all may have held
                # something, so it counts as an overwrite.
                if change["new"] not in (None, ""):
                    overwrote.append({**change, "old_reported": False})
            elif change["old"] in (None, ""):
                if change["new"] not in (None, ""):
                    filled.append(change)
            elif change["old"] != change["new"]:
                overwrote.append(change)
    warnings: list[str] = []
    keyless: dict[str, set[str]] = {}
    for entry in created + updated:
        missing = missing_key_fields(str(entry.get("identifier") or ""), primary_keys.get(str(entry.get("name")), []))
        if missing:
            keyless.setdefault(str(entry.get("name")), set()).update(missing)
    for type_name, missing in sorted(keyless.items()):
        warnings.append(
            f"{type_name} came out without its key field(s) {', '.join(sorted(missing))}: "
            "it would be matched with every other record stored without them"
        )
    for bucket, meaning in KEY_NOTES.items():
        if notes.get(bucket):
            warnings.append(f"{bucket} ({len(notes[bucket])}): {meaning}; see the pilot file")
    if overwrote:
        fields = sorted({f"{c['type']}.{c['field']}" for c in overwrote})
        warnings.append(
            f"overwrote {len(overwrote)} value(s) of records written earlier ({', '.join(fields)}); "
            "fine when it is the same thing described again, a key that is too coarse when it is not"
        )
    if deleted:
        warnings.append(f"deleted {deleted} record(s): unexpected when loading documentation, check which description led to it")
    return {
        "objects": objects,
        "relations": relations,
        "updated": updated,
        "overwrote_existing": overwrote,
        "filled_existing": filled,
        "server_notes": notes,
        "warnings": warnings,
    }


# The outcomes after which a write may be stored, or is: the newest attempt with one of them is what the instance holds.
MAY_HOLD = ("completed", "queued", "pending", "sending", "unknown")
# The rows of the instance log (`Run.instance_log`): each `write` logs every instance it names, so `status` lists it.
# Nothing else is read from it: an acknowledgement holds for its own write alone, and rows an earlier version logged
# for one name only their instance.
NAMED = "named"


@dataclass(eq=False)
class Attempt:
    """One send of one text of a chunk to one instance, from the row logged as it left to the newest row about it."""

    hash: str
    row: dict[str, Any]
    write_id: str | None = None
    # The page's source, as the row that sent it named it: kept whatever later rows carry.
    url: str = ""
    # Where the row that started it stands in the log, so attempts at different chunks are ordered, and where its
    # newest row does, so a later send is known to have left after all that is known of it.
    seq: int = 0
    last: int = 0

    @property
    def status(self) -> str:
        return self.row["status"]


@dataclass
class ChunkState:
    """Where one instance stands with the current text of one chunk (`WriteLog.state`)."""

    name: str  # completed | pending | unknown | refused | failed | outdated | not_written
    attempt: Attempt | None = None  # the attempt that decides it
    refused_since: bool = False  # completed, then a rewrite of the same text was refused
    # The page's writes of text a later prepare no longer gives that hold it (`WriteLog.page_writes`), `attempt`
    # among them unless it is the chunk's own write in flight, followed first.
    earlier: tuple[Attempt, ...] = ()


class WriteLog:
    """The run's logs read back, for `write`, `status` and `--mark-stored` alike: each instance's attempts at each
    chunk, in the order they were sent (`Run.state`), and the instances a `write` named (`Run.instance_log`).

    A row belongs to the attempt that sent its write: one with a write id to the attempt with that id, or to the newest
    attempt of its text still being sent; one without to the newest attempt of its text. Anything else starts one.
    """

    def __init__(self, run: Run) -> None:
        self.attempts: dict[tuple[str, str], list[Attempt]] = {}
        self.instances: list[str] = []
        self.rows = 0
        # An instance id is read in one spelling, so rows a run logged under another are the same instance's.
        for row in read_jsonl(run.instance_log):
            self.name(row["instance"].lower())
        for row in read_jsonl(run.state):
            self.add({**row, "instance": row["instance"].lower()})

    def name(self, instance: str) -> None:
        if instance not in self.instances:
            self.instances.append(instance)

    def add(self, row: dict[str, Any]) -> None:
        self.name(row["instance"])
        self.rows += 1
        attempts = self.attempts.setdefault((row["instance"], row["chunk"]), [])
        # A failure before anything was sent (`preflight`) is an attempt of its own, so it ends none that was sent.
        attempt = None if row["status"] == "sending" or row.get("preflight") else self._attempt_of(attempts, row)
        if attempt is None:
            attempts.append(
                Attempt(row["hash"], row, row.get("write_id"), str(row.get("url") or ""), self.rows, self.rows)
            )
            return
        attempt.row = row
        attempt.last = self.rows
        attempt.write_id = row.get("write_id") or attempt.write_id
        attempt.url = attempt.url or str(row.get("url") or "")

    @staticmethod
    def _attempt_of(attempts: list[Attempt], row: dict[str, Any]) -> Attempt | None:
        # A row naming the attempt it records (`--mark-stored`) by the log row that started it is that attempt's,
        # whatever later send of the same text there is.
        started = row.get("attempt_row")
        if isinstance(started, int) and not isinstance(started, bool):
            return next((a for a in attempts if a.seq == started), None)
        write_id = row.get("write_id")
        if write_id:
            known = next((a for a in reversed(attempts) if a.write_id == write_id), None)
            if known is not None:
                return known
        newest = next((a for a in reversed(attempts) if a.hash == row["hash"]), None)
        if write_id and newest is not None and (newest.write_id is not None or newest.status != "sending"):
            return None  # an id no attempt of this text was given as it left
        return newest

    def page_writes(self, current: dict[str, str], pages: dict[str, str]) -> dict[tuple[str, str], tuple[Attempt, ...]]:
        """Per instance and page, by its source's `canonical_key`, the writes that may still land of the page's text
        that the manifest (`current`, each chunk id's text by hash) no longer gives: under an id it no longer gives, as
        after a release that names a page's chunks otherwise, or under one it kept for other text, as after a refresh
        or a release that cuts the page otherwise, where lines such a write held may now be a sibling's. Each such
        write still in flight by its id counts, one behind a later write under the same id included, and so does a
        chunk's newest attempt that may hold, while it is of such text and not completed. Its page is the source its
        row named, else the one a `prepare` gave its id (`Run.chunk_pages`)."""
        found: dict[tuple[str, str], list[Attempt]] = {}
        for (instance, chunk), attempts in self.attempts.items():
            held = next((a for a in reversed(attempts) if a.status in MAY_HOLD), None)
            for attempt in attempts:
                in_flight = attempt.status in ("queued", "pending") and attempt.write_id
                url = attempt.url or pages.get(chunk, "")
                if attempt.hash != current.get(chunk) and url and (
                    in_flight or (attempt is held and attempt.status != "completed")
                ):
                    found.setdefault((instance, canonical_key(url)), []).append(attempt)
        return {key: tuple(attempts) for key, attempts in found.items()}

    def page_writes_of(
        self, current: dict[str, str], pages: dict[str, str]
    ) -> Callable[[str, dict[str, Any]], tuple[Attempt, ...]]:
        """The page's earlier writes (`page_writes`) that hold an instance's chunk, by the chunk's page."""
        found = self.page_writes(current, pages)
        return lambda instance, chunk: found.get((instance, canonical_key(chunk.get("url") or "")), ())

    def state(self, instance: str, chunk: str, text_hash: str, earlier: tuple[Attempt, ...] = ()) -> ChunkState:
        """Where `instance` stands with the text `text_hash` of `chunk`, the newest attempt deciding.

        The newest attempt that may have been stored is what the instance holds: this text (`completed`, `pending` while
        in flight, `unknown` when it may have landed), or another, so this text is due, once a write of another text
        still in flight by its id has been followed (`pending`). A write that certainly did not
        land, failed, refused or never sent, leaves the instance holding what it held. A failed attempt says nothing of
        the text either, so a refusal of it before still stands: the text is `refused` until it is sent again.
        A write of the chunk's page of text a later prepare no longer gives (`earlier`, `page_writes`), under another
        chunk's id, holds the chunk as
        one of its own would: one still in flight by its id until it is followed to its end, whatever the chunk's own
        writes did since, and one that may have landed until a write of the chunk that may hold leaves after the
        newest row about it, such as a follow that found it too old to look up (a failed or refused one holds nothing).
        So does one under the chunk's own id still in flight by its id, behind a later write of the chunk's included;
        its own others are its own attempts, which decide below.
        """
        earlier = tuple(
            a for a in earlier if a.row["chunk"] != chunk or (a.status in ("queued", "pending") and a.write_id)
        )
        tried = [a for a in self.attempts.get((instance, chunk), []) if a.status != "not_sent"]
        holding = [a for a in tried if not a.row.get("preflight") and a.status in MAY_HOLD]
        gating = tuple(
            a for a in earlier
            if (a.status in ("queued", "pending") and a.write_id) or not holding or a.last > holding[-1].seq
        )
        followed = next((a for a in gating if a.status in ("queued", "pending") and a.write_id), None)
        if followed is not None:
            return ChunkState("pending", followed, earlier=gating)
        held = next((a for a in reversed(tried) if a.status in MAY_HOLD), None)
        # The chunk's own write in flight by its id is followed before the page's hold decides it, under an
        # override too, since a copy sent beside it would land with its id lost; the hold decides once it has ended.
        if gating and held is not None and held.status in ("queued", "pending") and held.write_id:
            return ChunkState("pending", held, earlier=gating)
        mine = [a for a in tried if a.hash == text_hash]
        sent_mine = [a for a in mine if not a.row.get("preflight")]
        # The chunk's own write that may have landed, of this text or an earlier one, unless this text was sent after
        # it (an attempt that never reached sending, `preflight`, sent nothing and leaves it standing).
        own = (
            held
            if held is not None
            and held.status != "completed"
            and not (sent_mine and tried.index(sent_mine[-1]) > tried.index(held))
            else None
        )
        if gating:
            # Listed beside the page's writes that hold the chunk, so a check settles each by its id and a resend
            # after it never sends this chunk past its own write unchecked.
            listed = gating if own is None or any(a is own for a in gating) else (*gating, own)
            return ChunkState("unknown", gating[0], earlier=tuple(sorted(listed, key=lambda a: a.seq)))
        if held is not None and held.hash == text_hash:
            if held.status == "completed":
                later = mine[mine.index(held) + 1 :]
                return ChunkState("completed", held, refused_since=any(a.status == "refused" for a in later))
            return ChunkState("pending" if held.status in ("queued", "pending") and held.write_id else "unknown", held)
        # A write of an earlier text of the chunk still in flight by its id, as after a refresh, or after a release that
        # writes every chunk differently, while it was queued: it is followed before this text is sent, so two writes of
        # one chunk never run at once.
        if held is not None and held.status in ("queued", "pending") and held.write_id:
            return ChunkState("pending", held)
        # One that may still land and cannot be followed, sent with no id back (a run stopped after sending it) or
        # unknown since: the chunk waits on a check as one of its own text would (`unknown`), so no second write goes
        # out beside it; --mark-stored then records that attempt, of its own text, as stored. Once this text was sent
        # after it (--resend-unknown), this text's own outcome decides, below; an attempt that never reached sending (a
        # local read failure, `preflight`) sent nothing, and leaves the hold as it was.
        if own is not None:
            return ChunkState("unknown", own)
        news = [a for a in mine if a.status != "failed"]
        if news and news[-1].status == "refused":
            return ChunkState("refused", news[-1])
        if mine and mine[-1].status == "failed":
            return ChunkState("failed", mine[-1])
        return ChunkState("outdated" if tried else "not_written")


def page_hold(earlier: tuple[Attempt, ...]) -> tuple[str, list[str]]:
    """Why the page's earlier writes that may have landed hold a chunk (`ChunkState.earlier`), and their chunk ids,
    each once, as a check needs them."""
    ids = list(dict.fromkeys(a.row["chunk"] for a in earlier))
    reason = (
        f"{MAY_HAVE_LANDED}: writes of this page under chunk ids {', '.join(ids)} may have landed, of text a later "
        "`prepare` no longer gives or the chunk's own write (check whether each is stored: --mark-stored naming the "
        "ones found by those ids records them; if none is, --resend-unknown sends the page's chunks)"
    )
    return reason, ids


def next_step(
    state: ChunkState, repeated: bool, repeats_keyed: bool, *, force: bool = False, resend_refused: bool = False,
    resend_unknown: bool = False, shared_held: bool = False, cut_held: bool = False,
) -> str:
    """What `write` does with a chunk for one instance, and what `status` counts it as (asked with no flags):

    `follow` its write in flight by its id, even under --force, since a second copy beside it would land with its id
    lost; `skip` it, already written; hold it, `hold_refused` until --resend-refused or --force, `hold_unknown` until a
    check (--mark-stored, --resend-unknown or --force), `hold_repeated` while its page repeats a heading path and the
    write is not told the keys allow for that (`repeats_keyed`, --repeated-paths-keyed), `hold_shared` while its page
    shares its source with another and the write is not told the keys keep such pages apart (`shared_held`,
    --shared-sources-keyed); `hold_cut`, whatever it is told, while a size cut changes what its section reads
    (`cut_held`); or `send` it.
    """
    if state.name == "pending":
        return "follow"
    if state.name == "completed" and not force and not (resend_refused and state.refused_since):
        return "skip"
    if state.name == "refused" and not (force or resend_refused):
        return "hold_refused"
    if state.name == "unknown" and not (force or resend_unknown):
        return "hold_unknown"
    if cut_held:
        return "hold_cut"
    if repeated and not repeats_keyed:
        return "hold_repeated"
    if shared_held:
        return "hold_shared"
    return "send"


def found_unknown_now(state: ChunkState, since: int | None) -> bool:
    """Whether this write found a write that holds the chunk `unknown` (its newest row was logged past `since`, the
    rows the log held when this write began), as a followed write whose status can no longer be looked up. The
    --resend-unknown given to this write was given for writes checked before it, so it does not cover one found now:
    that one is reported and held until a check of its own (--force sends anyway)."""
    if since is None or state.name != "unknown":
        return False
    return any(a.last > since for a in (*state.earlier, *(() if state.attempt is None else (state.attempt,))))


FOUND_NOW = (
    "this write found it so: --resend-unknown covers only the writes checked before it ran, so check this one "
    "too, then run the same command again"
)


# Each hold `next_step` gives, by the report bucket that counts it.
HELD_BY = {"hold_repeated": "held_repeated_path", "hold_shared": "held_shared_source", "hold_cut": "held_cut_changed"}


def append_log(path: Path, rows: list[dict[str, Any]]) -> None:
    """Append rows to a log, one JSON line each, and sync it. A last line a stopped run cut short is ended first, so
    the first row appended stays a line of its own rather than joining the broken one, which `read_jsonl` skips."""
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    with path.open("a+b") as handle:
        if handle.seek(0, os.SEEK_END):
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                text = "\n" + text
        handle.write(text.encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())


def state_by_instance(run: Run) -> dict[str, dict[str, dict[str, Any]]]:
    """Per instance and chunk, the log row that says what the instance holds of it: the newest attempt that may have
    been stored when it completed, else the newest attempt (`WriteLog`)."""
    latest: dict[str, dict[str, dict[str, Any]]] = {}
    for (instance, chunk), attempts in WriteLog(run).attempts.items():
        tried = [a for a in attempts if a.status != "not_sent"]
        held = next((a for a in reversed(tried) if a.status in MAY_HOLD), None)
        if tried:
            stands = held if held is not None and held.status == "completed" else tried[-1]
            latest.setdefault(instance, {})[chunk] = stands.row
    return latest


def select_chunks(manifest: list[dict[str, Any]], args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.all:
        return manifest
    # Each chunk once, however often it is named: a chunk named twice would be sent twice.
    wanted = list(dict.fromkeys(c.strip() for c in args.chunks.split(",") if c.strip()))
    by_id = {row["id"]: row for row in manifest}
    unknown = [c for c in wanted if c not in by_id]
    if unknown:
        raise UsageError(f"unknown chunk ids: {', '.join(unknown)}")
    return [by_id[c] for c in wanted]


def cmd_write(args: argparse.Namespace) -> int:
    run = Run(args.run)
    run.ensure()
    # One spelling per instance: the log keys every row by it, so `A`'s rows and `a`'s are one instance's.
    instances = list(dict.fromkeys(instance.lower() for instance in args.instance))
    for instance in instances:
        if not UUID_RE.fullmatch(instance):
            raise UsageError(f"not an instance id: {instance}")
    # The manifest and the log are read under the lock, so no other `write` or `prepare` can change
    # them between reading what is due and sending it.
    if args.mark_stored:
        if not args.chunks:
            raise UsageError("--mark-stored needs --chunks: name the chunks a check found stored")
        if len(instances) != 1:
            raise UsageError("--mark-stored takes one --instance: the one where the check found the chunks")
        with RunLock(run):
            return mark_stored(run, instances, args)  # sends nothing, so it needs no xmemcli
    cli = XmemCli(args.xmemcli)
    with RunLock(run):
        return write_locked(run, cli, instances, args)


def mark_stored(run: Run, instances: list[str], args: argparse.Namespace) -> int:
    """Record as stored each write a check found in the instance, as `--chunks` names it: the write that left a chunk
    of the manifest `unknown`, of its current text or an earlier one (whose new text the next write then sends), or a
    write of a page's text a later `prepare` no longer gives, by its id, as the report lists it (`earlier_writes`).
    A chunk such earlier writes hold marks none of them, since only the check knows which it found: the answer lists
    them under `earlier_writes_to_name`, and the exit code is 1. Where the chunk's own write is listed among them, under
    its own id, naming the chunk marks that write alone.
    Nothing is sent: this closes the question so a later `--resend-unknown` does not store them a second time.
    """
    [instance] = instances
    log = WriteLog(run)
    manifest = run.load_manifest()
    current = {row["id"]: row["hash"] for row in manifest}
    pages = run.load_chunk_pages()
    page_writes = log.page_writes_of(current, pages)
    # The page writes of other text that may have landed and cannot be followed, by the id each was sent under.
    earlier: dict[str, tuple[Attempt, str]] = {
        attempt.row["chunk"]: (attempt, attempt.url or pages.get(attempt.row["chunk"], ""))
        for (owner, _), attempts in log.page_writes(current, pages).items()
        if owner == instance
        for attempt in attempts
        if not (attempt.status in ("queued", "pending") and attempt.write_id)
    }
    by_id = {row["id"]: row for row in manifest}
    # Each id once, however often it is named: a write recorded twice would read as two.
    wanted = list(dict.fromkeys(c.strip() for c in args.chunks.split(",") if c.strip()))
    unknown = [c for c in wanted if c not in by_id and c not in earlier]
    if unknown:
        raise UsageError(
            f"unknown chunk ids: {', '.join(unknown)} (name chunks of the manifest, or the earlier writes a report "
            "lists under `earlier_writes` that are still unsettled)"
        )
    marked, left, to_name, rows = [], [], [], []
    for name in wanted:
        entry = {"chunk": name, "instance": instance}
        if name in earlier:
            attempt, url = earlier[name]
        else:
            chunk = by_id[name]
            state = log.state(instance, name, chunk["hash"], page_writes(instance, chunk))
            if state.name != "unknown" or state.attempt is None:
                left.append({**entry, "status": state.name})
                continue
            # The chunk's own write, listed under its own id beside the page's earlier writes, is the one named; the
            # page's others are not, since only the check knows which of them it found.
            own = next((a for a in state.earlier if a.row["chunk"] == name), None)
            if state.earlier and own is None:
                to_name.append({**entry, "earlier_writes": list(dict.fromkeys(a.row["chunk"] for a in state.earlier))})
                continue
            attempt, url = own or state.attempt, chunk.get("url", "")
        # The attempt that may have landed is what is marked, of the current text or an earlier one, with its page's
        # source, so `prepare` knows records may be stored under it. The row names that attempt by the log row that
        # started it, and by the server's id where it has one, so it is recorded on that send and never on a later
        # send of the same text, such as a refused rewrite.
        rows.append({"at": now_iso(), **entry, "chunk": attempt.row["chunk"], "hash": attempt.hash,
                     "url": attempt.url or url, "status": "completed", "note": "marked stored after a check",
                     "attempt_row": attempt.seq, **({"write_id": attempt.write_id} if attempt.write_id else {})})
        marked.append(entry)
    append_log(run.state, rows)
    emit({"run": str(run.root), "marked_stored": marked, "not_unknown": left, "earlier_writes_to_name": to_name})
    return 1 if to_name else EXIT_OK


def refused_entry(chunk: str, instance: str, row: dict[str, Any]) -> dict[str, Any]:
    """A refused write as the report lists it: the server's message, which gives one line per
    incomplete record with its fix, and those records from the rejection. The whole rejection is in
    the log."""
    rejection = row.get("rejection") or {}
    records = rejection.get("records") if isinstance(rejection.get("records"), list) else []
    entry = {
        "chunk": chunk,
        "instance": instance,
        "error": row.get("error", ""),
        "records_to_fix": [r for r in records if isinstance(r, dict) and r.get("status") == "incomplete"],
    }
    # The server lists a bounded number of incomplete records per write and counts the rest; the count is kept, so a
    # dense chunk's report says how many records it does not show.
    more = rejection.get("more_incomplete_records")
    if isinstance(more, int) and not isinstance(more, bool) and more > 0:
        entry["more_incomplete_records"] = more
    return entry


def write_locked(run: Run, cli: XmemCli, instances: list[str], args: argparse.Namespace) -> int:
    if (args.repeated_paths_keyed or args.shared_sources_keyed) and run.preparing.exists():
        # Each acknowledgment is given against the lists `prepare` publishes, which a prepare that stopped before it
        # published the manifest leaves describing another manifest than the one every hold is read from.
        raise UsageError(
            "the last `prepare` stopped before it finished, so the lists of repeated paths and shared sources may not "
            "describe the manifest: run `prepare` again, check them, then write with --repeated-paths-keyed or "
            "--shared-sources-keyed"
        )
    manifest = run.load_manifest()
    chunks = select_chunks(manifest, args)
    writer = Writer(run, cli, args)
    # Each instance this write names is logged, so `status` lists it even when nothing is sent to it.
    append_log(run.instance_log, [{"at": now_iso(), "instance": i, "status": NAMED} for i in instances])
    log = WriteLog(run)
    writer.since = log.rows
    tasks: list[Task] = []
    buckets = ("completed", "already_written", "failed", "refused", "pending", "unknown", "not_attempted",
               "held_repeated_path", "held_shared_source", "held_cut_changed")
    counts: dict[str, dict[str, int]] = {i: dict.fromkeys(buckets, 0) for i in instances}
    held: list[dict[str, Any]] = []  # unknown from earlier runs: listed, so each can be checked
    held_by_page: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}  # of those, a page's earlier writes, once
    held_refused: list[dict[str, Any]] = []  # refused in an earlier run: never sent again as it is
    # A chunk with a heading path its page repeats is sent only by a write told that every instance it names keys
    # every section-keyed type on a value its records state as well (--repeated-paths-keyed), and a chunk of a page
    # sharing its source with another only by one told they keep such pages apart (--shared-sources-keyed). Nothing is
    # remembered, so a refresh that brings a repeat, or a description or keys changed since, stops here rather than
    # merging two sections' records, until its own write is told so.
    repeats_keyed, shared_keyed = args.repeated_paths_keyed, args.shared_sources_keyed
    held_repeated: list[dict[str, Any]] = []
    held_shared: list[dict[str, Any]] = []
    held_cut: list[dict[str, Any]] = []
    held_lists = {"held_repeated_path": held_repeated, "held_shared_source": held_shared, "held_cut_changed": held_cut}

    def perform(task: Task) -> Outcome:
        try:
            return writer.perform(task)
        except Exception as exc:  # one broken chunk must not cost the report for the rest
            error = f"{exc.__class__.__name__}: {exc}"
            try:
                writer.log(task, "failed", error=error)
            except OSError:
                pass
            return Outcome(task, "failed", error=error)

    # A release or a refresh that cuts a page otherwise leaves the page's writes of text the manifest no longer gives
    # in the log, under ids it replaced or kept: each still in flight by its id is followed first, its outcome logged
    # under its own id and text, and the page's chunks are then decided on what it left, so none is sent beside a
    # write of the page that may still land (`WriteLog.state`).
    pages = {canonical_key(chunk["url"]) for chunk in chunks}
    follows = [
        Task({"id": attempt.row["chunk"], "hash": attempt.hash, "url": attempt.url or writer.pages.get(
            attempt.row["chunk"], "")}, instance, attempt.write_id, renamed=True)
        for (instance, page), attempts in log.page_writes(writer.current, writer.pages).items()
        if instance in instances and page in pages
        for attempt in attempts
        if attempt.status in ("queued", "pending") and attempt.write_id
    ]
    interrupted = False
    # What those follows ended in that no chunk's hold reports, a refusal with the records it names or a failure: listed
    # beside a hold this run keeps a chunk of the page back by, and only logged where none does.
    followed_first: list[Outcome] = []
    if follows:
        progress(f"[write] following {len(follows)} writes of page text a later `prepare` no longer gives, "
                 "under ids it replaced or kept")
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as first:
            try:
                followed_first = [o for o in first.map(perform, follows) if o.status in ("refused", "failed")]
            except KeyboardInterrupt:
                interrupted = True
                writer.halt("interrupted; rerun the same command to resume")
        log = WriteLog(run)
    page_writes = log.page_writes_of(writer.current, writer.pages)
    followed = {task.resume_write_id for task in follows}
    # Each instance's pages a hold kept a chunk of back in this run: a followed write's end above is reported beside
    # such a hold, and where every chunk of its page was sent or is stored, that end concerns text no chunk gives now.
    held_pages: set[tuple[str, str]] = set()

    def hold(instance: str, chunk: dict[str, Any]) -> None:
        held_pages.add((instance, canonical_key(chunk.get("url") or "")))

    for chunk in chunks:
        for instance in instances:
            state = log.state(instance, chunk["id"], chunk["hash"], page_writes(instance, chunk))
            row = state.attempt.row if state.attempt is not None else {}
            # An unknown write this write found, following it above, waits on a check of its own.
            found_now = args.resend_unknown and found_unknown_now(state, writer.since)
            step = next_step(
                state, bool(chunk.get("repeated")), repeats_keyed, force=args.force,
                resend_refused=args.resend_refused, resend_unknown=args.resend_unknown and not found_now,
                shared_held=bool(chunk.get("shared_source")) and not shared_keyed,
                cut_held=bool(chunk.get("cut_changed")),
            )
            if step in ("hold_refused", "hold_unknown", *HELD_BY) or (
                step == "follow" and state.attempt is not None and state.attempt.write_id in followed
            ):
                hold(instance, chunk)
            if step == "skip":
                counts[instance]["already_written"] += 1
            elif step == "hold_refused":
                counts[instance]["refused"] += 1
                held_refused.append(refused_entry(chunk["id"], instance, row))
            elif step == "follow" and state.attempt is not None and state.attempt.write_id in followed:
                # Followed above and still in flight: the chunk waits for it.
                counts[instance]["pending"] += 1
            elif step == "hold_unknown":
                counts[instance]["unknown"] += 1
                # Every write of the page that holds the chunk is listed, so a check settles each by its own id.
                reason, earlier_writes = page_hold(state.earlier)
                if not state.earlier:
                    reason = row.get("error") or f"{MAY_HAVE_LANDED}: the run stopped while this write was being sent"
                if found_now:
                    reason = f"{reason}; {FOUND_NOW}"
                # Writes of the page under earlier ids hold each of its chunks: they are listed once per instance and
                # set of earlier writes, with how many chunks they hold, so a page cut into many chunks hides no other
                # page's writes; a page whose chunks are held by different sets (a chunk that kept its id and was sent
                # after some of them) is listed once per set.
                page_key = (instance, tuple(earlier_writes))
                if not earlier_writes:
                    held.append({"chunk": chunk["id"], "instance": instance, "error": reason})
                elif page_key in held_by_page:
                    held_by_page[page_key]["chunks_held"] += 1
                else:
                    held_by_page[page_key] = {"chunk": chunk["id"], "instance": instance, "error": reason,
                                              "earlier_writes": earlier_writes, "chunks_held": 1}
                    held.append(held_by_page[page_key])
            elif step in HELD_BY:
                counts[instance][HELD_BY[step]] += 1
                held_lists[HELD_BY[step]].append(held_entry(chunk, instance, HELD_BY[step]))
            else:
                resume = state.attempt.write_id if step == "follow" and state.attempt is not None else None
                fresh_held = (
                    "held_cut_changed" if chunk.get("cut_changed")
                    else "held_repeated_path" if chunk.get("repeated") and not repeats_keyed
                    else "held_shared_source" if chunk.get("shared_source") and not shared_keyed
                    else ""
                )
                attempt = state.attempt
                earlier = resume is not None and attempt is not None and attempt.hash != chunk["hash"]
                sent = dict(chunk, hash=attempt.hash, url=attempt.url or chunk.get("url", "")) if earlier else chunk
                # Under the page's hold, the chunk is decided again once its own followed write has ended.
                tasks.append(Task(sent, instance, resume, fresh_held=fresh_held, follows_earlier=earlier,
                                  current=chunk if earlier or state.earlier else None))
    total = len(tasks)
    progress(f"[write] {total} writes to send ({'pilot' if args.sync else 'bulk'}, {args.concurrency} at a time)")
    started = time.monotonic()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.concurrency))
    futures = [pool.submit(perform, task) for task in tasks]
    try:
        done = 0
        for future in concurrent.futures.as_completed(futures):
            outcome = future.result()
            done += 1
            if outcome.status != "stopped":
                elapsed = time.monotonic() - started
                progress(
                    f"[write] {done}/{total} {outcome.status:9} {outcome.task.chunk['id']} -> {outcome.task.instance[:8]}"
                    + (f" ({outcome.error[:160]})" if outcome.error else "")
                    + f"  [{int(elapsed)}s]"
                )
    except KeyboardInterrupt:
        interrupted = True
        writer.halt("interrupted; rerun the same command to resume")
        for future in futures:
            future.cancel()
        progress("[write] interrupted: sending nothing more; writes already on their way finish and are logged")
    finally:
        pool.shutdown(wait=True)
    outcomes = [f.result() for f in futures if f.done() and not f.cancelled()]
    failures = []
    unknown: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    pilot = []
    for task in (t for t, f in zip(tasks, futures) if f.cancelled()):
        counts[task.instance]["not_attempted"] += 1

    def report_followed(end: Outcome) -> None:
        # A followed write's refusal, with the records it names, or its failure, reported beside the hold that decides
        # its chunk now, so neither hides the other.
        counts[end.task.instance][end.status] += 1
        if end.status == "refused":
            row = {"error": end.error, "rejection": end.rejection}
            refused.append(refused_entry(end.task.chunk["id"], end.task.instance, row))
        else:
            failures.append({"chunk": end.task.chunk["id"], "instance": end.task.instance, "error": end.error})

    for outcome in outcomes:
        # A chunk's own write followed and still in flight holds its page back; a copy sent in this run and still in
        # flight is the chunk's current text on its way, and holds nothing back.
        own_in_flight = outcome.status == "pending" and outcome.write_id is not None and (
            outcome.write_id == outcome.task.resume_write_id
        )
        if outcome.held or outcome.held_fresh or own_in_flight:
            hold(outcome.task.instance, outcome.task.chunk)
        if outcome.followed is not None:
            report_followed(outcome.followed)
        bucket = counts[outcome.task.instance]
        reported = ("completed", "failed", "refused", "pending", "unknown", "already_written")
        key = outcome.status if outcome.status in reported else "not_attempted"
        bucket[key] += 1
        # A followed write's fresh copy a hold kept back is reported beside that write's own outcome.
        if outcome.held_fresh:
            bucket[outcome.held_fresh] += 1
            entry = held_entry(outcome.task.chunk, outcome.task.instance, outcome.held_fresh)
            held_lists[outcome.held_fresh].append(entry)
        if outcome.status == "refused":
            row = {"error": outcome.error, "rejection": outcome.rejection}
            refused.append(refused_entry(outcome.task.chunk["id"], outcome.task.instance, row))
        if outcome.status == "failed":
            failures.append({"chunk": outcome.task.chunk["id"], "instance": outcome.task.instance, "error": outcome.error})
        if outcome.status == "unknown":
            entry = {"chunk": outcome.task.chunk["id"], "instance": outcome.task.instance, "error": outcome.error}
            if outcome.earlier_writes:
                entry["earlier_writes"] = list(outcome.earlier_writes)
            unknown.append(entry)
        if outcome.pilot is not None:
            pilot.append(outcome.pilot)
    for end in followed_first:
        if (end.task.instance, canonical_key(end.task.chunk.get("url") or "")) in held_pages:
            report_followed(end)
    report: dict[str, Any] = {
        "run": str(run.root),
        "mode": "pilot" if args.sync else "bulk",
        "chunks_selected": len(chunks),
        "instances": counts,
        "stopped": writer.stop_reason or None,
        "failures": failures[:50],
        "failures_count": len(failures),
        # This run's unknown writes, then those held back from earlier runs, each with its reason; a page's writes
        # under earlier ids once, with the chunks they hold.
        "unknown": (unknown + held)[:50],
        "unknown_count": len(unknown) + len(held),
        # Refused writes stored nothing, and are not sent again as they are: this run's, then those
        # held from earlier runs, each with the server's message and the records it names.
        "refused": (refused + held_refused)[:20],
        "refused_count": len(refused) + len(held_refused),
        **({"refused_next": REFUSED_NEXT} if refused or held_refused else {}),
        "held_repeated_path": held_repeated[:20],
        "held_repeated_path_count": len(held_repeated),
        **({"held_repeated_path_next": REPEATED_PATH_NEXT} if held_repeated else {}),
        "held_shared_source": held_shared[:20],
        "held_shared_source_count": len(held_shared),
        **({"held_shared_source_next": SHARED_SOURCE_NEXT} if held_shared else {}),
        "held_cut_changed": held_cut[:20],
        "held_cut_changed_count": len(held_cut),
        **({"held_cut_changed_next": CUT_CHANGED_NEXT} if held_cut else {}),
        "seconds": int(time.monotonic() - started),
        "log": str(run.state),
    }
    if args.sync:
        pilot.sort(key=lambda r: (r["chunk"], r["instance"]))
        report["pilot"] = [compact_pilot(r) for r in pilot]
        report.update(estimate(run, manifest, pilot, instances))
    emit(report)
    if interrupted:
        return 130
    if writer.stop_reason:
        return 3
    return 1 if failures or unknown or refused or held_refused or held_repeated or held_shared or held_cut else 0


def held_entry(chunk: dict[str, Any], instance: str, held_by: str) -> dict[str, Any]:
    """A held chunk as the report lists it under ``held_by``: for a shared source that only a write logged by its chunk
    alone brings in, with that cause (`UNTRACED_SOURCE`)."""
    entry = {"chunk": chunk["id"], "instance": instance, "page": chunk["url"], "section": chunk["section"]}
    if held_by == "held_shared_source" and chunk.get("shared_source_untraced"):
        entry["cause"] = UNTRACED_SOURCE
    return entry


class RunLock:
    """One `write` or `prepare` per run directory at a time: two writers would send the same chunks
    twice, and a `prepare` would rewrite the chunks a `write` is sending."""

    def __init__(self, run: Run) -> None:
        self.path = run.root / "run.lock"

    def __enter__(self) -> RunLock:
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._stale():
                    self.path.unlink()
                    continue
                raise UsageError(self._held_message()) from None
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid(), "host": socket.gethostname(), "since": now_iso()}, handle)
            return self
        raise UsageError(self._held_message())

    def __exit__(self, *exc_info: object) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass

    def _info(self) -> dict[str, Any]:
        try:
            info = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return info if isinstance(info, dict) else {}

    def _stale(self) -> bool:
        """True only when the holder is provably gone: same host, POSIX, no such process."""
        info = self._info()
        if os.name == "nt" or info.get("host") != socket.gethostname():
            return False  # on Windows os.kill(pid, 0) would terminate the process, not probe it
        try:
            os.kill(int(info["pid"]), 0)
        except ProcessLookupError:
            return True
        except (KeyError, TypeError, ValueError, OSError):
            return False
        return False

    def _held_message(self) -> str:
        info = self._info()
        return (
            f"another `write` or `prepare` is using {self.path.parent} (pid {info.get('pid', '?')} on {info.get('host', '?')} "
            f"since {info.get('since', '?')}); wait for it to finish, or delete {self.path} if it is no longer running"
        )


def compact_pilot(record: dict[str, Any]) -> dict[str, Any]:
    objects = record.get("objects") or []
    rendered = []
    for obj in objects[:15]:
        fields = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)[:120]}" for k, v in (obj.get("fields") or {}).items())
        # `#N` numbers records within one write only; shown, two chunks' `#1` would read as one record.
        key = f"[{obj['key']}]" if obj.get("key") and not str(obj["key"]).startswith("#") else ""
        rendered.append(f"{obj.get('type')}{key}({fields})")
    for change in (record.get("overwrote_existing") or [])[:10]:
        old = "(not reported)" if change.get("old_reported") is False else json.dumps(change["old"], ensure_ascii=False)[:80]
        new = json.dumps(change["new"], ensure_ascii=False)[:80]
        rendered.append(f"{change['type']}[{change['record']}].{change['field']}: {old} -> {new}")
    for change in (record.get("filled_existing") or [])[:10]:
        new = json.dumps(change["new"], ensure_ascii=False)[:80]
        rendered.append(f"{change['type']}[{change['record']}].{change['field']}: (empty) -> {new}")
    return {
        "chunk": record["chunk"],
        "instance": record["instance"],
        "section": record["section"],
        "objects": rendered,
        "more_objects": max(0, len(objects) - 15),
        "updated_records": len(record.get("updated") or []),
        "changed_records": [re.sub(r"\(#\d+\)$", "", str(tag)) for tag in record.get("changed_records") or []],
        "relations": len(record.get("relations") or []),
        "server_notes": {bucket: len(entries) for bucket, entries in (record.get("server_notes") or {}).items()},
        "warnings": record.get("warnings") or [],
        **({"report_error": record["report_error"]} if record.get("report_error") else {}),
        "tokens": record.get("tokens"),
        "console_url": record.get("console_url"),
        "file": record.get("file"),
    }


def estimate(run: Run, manifest: list[dict[str, Any]], pilot: list[dict[str, Any]], instances: list[str]) -> dict[str, Any]:
    """Project the bulk write's token use from what the pilot writes cost per character."""
    chars = {row["id"]: row["chars"] for row in manifest}
    per_instance: dict[str, Any] = {}
    total_chars = sum(chars.values())
    for instance in instances:
        rows = [r for r in pilot if r["instance"] == instance and isinstance(r.get("tokens"), (int, float))]
        spent = sum(r["tokens"] for r in rows)
        sampled = sum(chars.get(r["chunk"], 0) for r in rows)
        if not rows or not sampled:
            continue
        per_instance[instance] = {
            "based_on_chunks": len(rows),
            "pilot_tokens": round(spent, 1),
            "tokens_per_1000_chars": round(1000 * spent / sampled, 1),
            "projected_tokens_all_chunks": int(spent / sampled * total_chars),
        }
    return {"token_estimate": per_instance} if per_instance else {}


# --------------------------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> int:
    run = Run(args.run)
    manifest = run.load_manifest()
    log = WriteLog(run)
    page_writes = log.page_writes_of({row["id"]: row["hash"] for row in manifest}, run.load_chunk_pages())
    # What a plain `write` would do with each chunk (`next_step`), counted: a held chunk under its reason, one it would
    # send under where it stands (`outdated`: an earlier text of it was written).
    counted = {"skip": "completed", "follow": "pending", "hold_refused": "refused", "hold_unknown": "unknown",
               **HELD_BY}
    report = {}
    for instance in log.instances:
        states: dict[str, int] = dict.fromkeys(
            ("completed", "failed", "refused", "pending", "unknown", "outdated", "not_written", "held_repeated_path",
             "held_shared_source", "held_cut_changed"),
            0,
        )
        for chunk in manifest:
            state = log.state(instance, chunk["id"], chunk["hash"], page_writes(instance, chunk))
            step = next_step(
                state, bool(chunk.get("repeated")), False, shared_held=bool(chunk.get("shared_source")),
                cut_held=bool(chunk.get("cut_changed")),
            )
            states[counted.get(step, state.name)] += 1
        report[instance] = states
    emit({"run": str(run.root), "chunks": len(manifest), "instances": report})
    return 0


# --------------------------------------------------------------------------------------------
# ask
# --------------------------------------------------------------------------------------------


def fields_shown(entry: dict[str, Any]) -> dict[str, Any]:
    """A record's or a link's fields as plain values, each long text shortened."""
    fields = {}
    for field in entry.get("fields") or []:
        value = scalar(field.get("value"))
        if isinstance(value, str) and len(value) > 200:
            value = value[:200] + " ..."
        fields[field.get("name")] = value
    return fields


def records_shown(answer: dict[str, Any], limit: int = 15, budget: int = 3000) -> dict[str, Any]:
    """An xresponse answer as the records and any links it carries: each record with its id and
    plain field values, each link with its ends and the values of the fields its relation declares.
    A read answers from rows, so a link's value usually comes back as a record with no type or id.

    The whole answer stays in answers.jsonl. The report keeps it valid JSON rather than cutting it
    mid-record, and small enough that a round of questions does not flood the agent's context:
    at most `limit` records and `limit` links within about `budget` characters, values shortened,
    the rest counted. The first record and the first link are always shown.
    """
    objects = answer["objects"]
    records: list[dict[str, Any]] = []
    used = 0
    for obj in objects[:limit]:
        # Fields sit apart from the object type: a schema may well have a field named `type`.
        record = {"type": obj.get("name"), "id": obj.get("identifier"), "fields": fields_shown(obj)}
        size = len(json.dumps(record, ensure_ascii=False))
        if records and used + size > budget:
            break
        records.append(record)
        used += size
    relations = answer.get("relations") or []
    links: list[dict[str, Any]] = []
    for relation in relations[:limit]:
        # Two ends may be of one type, so the ends are a list, each as the answer names it.
        ends = [{"type": end.get("object_name"), "id": end.get("identifier")}
                for end in relation.get("relations") or []]
        link = {"type": relation.get("name"), "id": relation.get("identifier"), "ends": ends,
                "fields": fields_shown(relation)}
        size = len(json.dumps(link, ensure_ascii=False))
        if links and used + size > budget:
            break
        links.append(link)
        used += size
    shown: dict[str, Any] = {"records": records}
    if len(objects) > len(records):
        shown["more_records"] = len(objects) - len(records)
    if links:
        shown["links"] = links
    if len(relations) > len(links):
        shown["more_links"] = len(relations) - len(links)
    return shown


def cmd_ask(args: argparse.Namespace) -> int:
    run = Run(args.run)
    run.ensure()
    questions = read_questions(args.questions)
    instances = list(dict.fromkeys(args.instance))
    cli = XmemCli(args.xmemcli)
    jobs = [(n, q, i) for n, q in enumerate(questions, 1) for i in instances]
    stop = threading.Event()

    def ask(job: tuple[int, str, str]) -> dict[str, Any]:
        number, question, instance = job
        entry: dict[str, Any] = {"n": number, "question": question, "instance": instance}
        if stop.is_set():
            entry["error"] = "not asked: an earlier read stopped the run"
            return entry
        for attempt in range(3):
            result = cli.run(
                ["--verbose", "--instance-id", instance, "read", "--read-mode", args.read_mode, "--", question],
                timeout=330,
            )
            if result.code == EXIT_OK and isinstance(result.doc, dict):
                doc = result.doc
                if "reader_result" in doc and doc["reader_result"] is None:
                    entry["answer"] = None
                    entry["note"] = "the schema cannot hold what was asked"
                elif args.read_mode == "single":
                    entry["answer"] = doc.get("answer", {k: v for k, v in doc.items() if k not in ("trace_id", "console_url")})
                else:
                    entry["answer"] = {k: v for k, v in doc.items() if k not in ("trace_id", "console_url")}
                if doc.get("unanswered_sub_queries"):
                    entry["unanswered_parts"] = doc["unanswered_sub_queries"]
                entry["console_url"] = doc.get("console_url")
                return entry
            if result.code in (EXIT_QUOTA, EXIT_AUTH, EXIT_USAGE):
                stop.set()
                entry["error"] = result.error
                return entry
            if retryable(result) and attempt < 2:
                time.sleep(retry_delay(result, attempt))
                continue
            entry["error"] = result.error
            return entry
        return entry

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        answers = list(pool.map(ask, jobs))
    # Appended, not replaced: a later run on one or two questions must not lose the full round.
    asked_at = now_iso()
    with run.answers.open("a", encoding="utf-8") as handle:
        handle.write("".join(json.dumps({**entry, "asked_at": asked_at}, ensure_ascii=False) + "\n" for entry in answers))
    shown = []
    for entry in answers:
        item = dict(entry)
        if isinstance(item.get("answer"), dict) and isinstance(item["answer"].get("objects"), list):
            item["answer"] = records_shown(item["answer"])
        elif isinstance(item.get("answer"), str) and len(item["answer"]) > 1200:
            item["answer"] = item["answer"][:1200] + " ..."
        elif item.get("answer") is not None and not isinstance(item.get("answer"), str):
            text = json.dumps(item["answer"], ensure_ascii=False)
            item["answer"] = text if len(text) <= 1200 else text[:1200] + " ..."
        shown.append(item)
    emit({"answers": shown, "file": str(run.answers)})
    return 0


# --------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ingest.py",
        description="Ingest a documentation corpus into xmemory instances, outside the agent's context.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def with_run(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run", required=True, help="Run directory: pages, chunks, manifest and the write log")

    def with_cli(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--xmemcli",
            default=os.environ.get("XMEMORY_INGEST_XMEMCLI", "xmemcli"),
            help="xmemcli executable (default: xmemcli on PATH)",
        )

    p = sub.add_parser("discover", help="List the pages a source offers")
    p.add_argument("sources", nargs="+", help="Directory, file, URL, site root, llms.txt, llms-full.txt, sitemap, or @list-file")
    with_run(p)
    p.add_argument(
        "--include", action="append", default=None,
        help="Keep pages whose URL, group or title contains TEXT, case aside, or with =URL the page at exactly "
             "that URL (replaces the run's saved includes)",
    )
    p.add_argument(
        "--exclude", action="append", default=None,
        help="Drop pages whose URL, group or title contains TEXT, case aside, or with =URL the page at exactly "
             "that URL (replaces the run's saved excludes)",
    )
    p.add_argument("--reset-scope", action="store_true", help="Forget the run's saved scope")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("prepare", help="Fetch, normalise and chunk the pages in scope")
    with_run(p)
    p.add_argument(
        "--include", action="append", default=None,
        help="Replace the scope's include filters (TEXT or =URL, as discover)",
    )
    p.add_argument(
        "--exclude", action="append", default=None,
        help="Replace the scope's exclude filters (TEXT or =URL, as discover)",
    )
    p.add_argument("--max-chars", type=int, default=None, help=f"Chunk size ceiling in characters (default {MAX_CHARS_DEFAULT})")
    p.add_argument("--refresh", action="store_true", help="Fetch web pages again instead of using the run's copies")
    p.add_argument("--fetch-concurrency", type=int, default=FETCH_CONCURRENCY)
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("sample", help="Pick the chunks that best match a list of questions")
    with_run(p)
    p.add_argument("--questions", required=True, help="File with one question per line")
    p.add_argument("--per-question", type=int, default=1)
    p.add_argument("--allow-repeats", action="store_true", help="Let one chunk answer several questions")
    p.set_defaults(func=cmd_sample)

    p = sub.add_parser("write", help="Write chunks to instances through xmemcli")
    with_run(p)
    with_cli(p)
    p.add_argument("--instance", action="append", required=True, help="Instance id (repeat for several)")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--chunks", help="Comma-separated chunk ids")
    which.add_argument("--all", action="store_true", help="Every chunk in the manifest")
    p.add_argument("--sync", action="store_true", help="Wait for each write and report what it stored (the pilot)")
    p.add_argument("--force", action="store_true", help="Write again even where this exact chunk already landed")
    p.add_argument(
        "--resend-unknown", action="store_true",
        help="Send again the chunks whose earlier write may or may not have landed (status unknown)",
    )
    p.add_argument(
        "--resend-refused", action="store_true",
        help="Send again the chunks whose earlier write was refused, once the instance's description makes "
             "extraction state what the refusal named",
    )
    p.add_argument(
        "--repeated-paths-keyed", action="store_true",
        help="Send, on this write, chunks with a heading path their page repeats: every type keyed on its section "
             "is keyed on a value its records state as well, in each --instance named. Nothing is remembered: a "
             "later write without it holds those chunks again",
    )
    p.add_argument(
        "--shared-sources-keyed", action="store_true",
        help="Send, on this write, chunks of pages whose sources xmemory may read as one (prepare's "
             "shared_sources_file lists them all): every type keyed on the source keeps them apart, in each "
             "--instance named. Nothing is remembered: a later write without it holds those chunks again",
    )
    p.add_argument(
        "--mark-stored", action="store_true",
        help="With --chunks and one --instance: record unknown chunks as written there, once a check found "
             "them stored; sends nothing",
    )
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--status-timeout", type=int, default=900, help="Seconds to wait for one write")
    p.set_defaults(func=cmd_write)

    p = sub.add_parser("status", help="What has been written, per instance")
    with_run(p)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("ask", help="Run questions through xmemcli read")
    with_run(p)
    with_cli(p)
    p.add_argument("--instance", action="append", required=True)
    p.add_argument("--questions", required=True)
    p.add_argument("--read-mode", choices=("single", "xresponse", "raw"), default="xresponse")
    p.add_argument("--concurrency", type=int, default=4)
    p.set_defaults(func=cmd_ask)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Page titles and answers are any language; a Windows pipe defaults to a legacy code page
    # that cannot encode them and would lose the whole report to one character.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except UsageError as exc:
        emit({"error": str(exc)})
        return 2
    except KeyboardInterrupt:
        emit({"error": "interrupted; rerun the same command to resume"})
        return 130
    except Exception as exc:
        traceback.print_exc()
        emit({"error": f"{exc.__class__.__name__}: {exc}", "note": "the run directory keeps everything done so far"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
