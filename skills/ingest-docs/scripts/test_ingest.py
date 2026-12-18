# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "beautifulsoup4>=4.12,<5",
#     "lxml>=5,<7",
#     "markdown-it-py>=3,<5",
#     "markdownify>=0.13,<2",
# ]
# ///
"""Offline tests for ingest.py: chunking, discovery formats, HTML conversion, and the write loop.

The write loop runs against a fake xmemcli written to a temporary directory, so no network and
no xmemory account are needed. The HTML tests use the same locked parser libraries as the script:

    uv run skills/ingest-docs/scripts/test_ingest.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import stat
import sys
import tempfile
import textwrap
import unicodedata
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ingest", HERE / "ingest.py")
assert spec is not None and spec.loader is not None
ingest = importlib.util.module_from_spec(spec)
sys.modules["ingest"] = ingest
spec.loader.exec_module(ingest)

INSTANCE = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"

FAKE_XMEMCLI = r'''
import json, os, sys, uuid
state = os.environ["FAKE_XMEMCLI_DIR"]
mode = os.environ.get("FAKE_XMEMCLI_MODE", "ok")
args = sys.argv[1:]
with open(os.path.join(state, "calls.jsonl"), "a") as log:
    log.write(json.dumps(args) + "\n")

def out(doc, code=0):
    print(json.dumps(doc))
    sys.exit(code)

def first(name):
    try:
        os.close(os.open(os.path.join(state, name), os.O_CREAT | os.O_EXCL))
        return True
    except FileExistsError:
        return False

# A write the server refuses: it leaves out a key part, so nothing of it is stored. The names are invented.
REFUSAL = "Nothing was stored. Incomplete records: 1 of 2. Person (first_name \"Lisevka\", city \"Quellby\"): " \
    "missing key field(s) last_name (a Person is identified by first_name and last_name). Fix: state Lisevka's " \
    "last name (a made-up short slug serves where the text gives none) and resend the whole write."
REJECTION = {"stored": False, "records_understood": 2, "records_to_fix": 1, "records": [
    {"type": "Person", "action": "create", "status": "incomplete", "mutation": None,
     "identified_by": ["first_name", "last_name"], "stated": {"first_name": "Lisevka", "city": "Quellby"},
     "missing": [{"field": "last_name", "kind": "key", "needed": "in every write that names a Person, since a "
                  "Person is identified by first_name and last_name"}],
     "would_clear": [],
     "fix": "State Lisevka's last name (a made-up short slug serves where the text gives none) and resend the "
            "whole write."},
    {"type": "Person", "action": "create", "status": "complete",
     "key": {"first_name": "Vaskelin", "last_name": "Tavost"}},
], "next_step": "Send the whole write again with these fixes. The complete records were not stored either, so keep them "
                "in it."}

def writes_so_far():
    with open(os.path.join(state, "calls.jsonl")) as log:
        return sum(1 for line in log if "write" in json.loads(line) and "write-status" not in json.loads(line))

rest = [a for a in args if a not in ("--json", "--verbose")]
if "--instance-id" in rest:
    i = rest.index("--instance-id")
    rest = rest[:i] + rest[i + 2:]
command = rest[0]
if command == "write":
    if mode.startswith("quota_after:") and writes_so_far() > int(mode.split(":")[1]):
        out({"error": "Daily token quota exceeded.", "status": 402, "stage": "quota"}, 6)
    if mode == "rate_limit_first" and first("rate_limited"):
        out({"error": "rate limited (retry_after: 0s)", "status": 429, "stage": "request"}, 3)
    if mode == "bad_request":
        out({"error": "text too long", "status": 400, "stage": "request"}, 3)
    if mode == "refused_at_once":
        out({"error": REFUSAL, "status": 400, "stage": "request", "rejection": REJECTION}, 3)
    if mode == "no_write_id" and "--no-wait" in rest:
        out({"queued": True})
    if mode == "unreadable_200":
        out({"error": "the response body is not valid JSON", "status": 200, "stage": "request"}, 3)
    if mode == "unexpected_exit":
        print("Traceback (most recent call last): ...", file=sys.stderr)
        sys.exit(1)
    if mode == "async_502_first" and "--no-wait" in rest and first("bad_gateway"):
        out({"error": "HTTP 502: bad gateway", "status": 502, "stage": "request"}, 3)
    if "--no-wait" not in rest:
        out({"error": "every write is queued; a waiting write is not expected", "status": None, "stage": "usage"}, 2)
    if mode == "still_processing":
        out({"write_id": str(uuid.uuid4()), "write_status": "extracting"}, 8)
    if mode == "network_down":
        out({"error": "Network error: connection refused", "status": None, "stage": "request"}, 3)
    out({"write_id": str(uuid.uuid4())})
if command == "write-status":
    write_id = rest[1]
    if mode == "fail_status_first" and first("failed_once"):
        out({"write_id": write_id, "write_status": "failed", "error_detail": "extraction failed"})
    if mode == "fail_status":
        out({"write_id": write_id, "write_status": "failed", "error_detail": "extraction failed"})
    if mode == "pending":
        out({"write_id": write_id, "write_status": "extracting", "timed_out": True}, 5)
    if mode == "refused":
        out({"write_id": write_id, "write_status": "failed", "error": {
            "code": "VALIDATION_ERROR", "message": REFUSAL, "details": {"rejection": REJECTION}}}, 3)
    if mode == "refused_would_clear":
        record = {**REJECTION["records"][0], "action": "update", "missing": [],
                  "would_clear": [{"field": "city", "kind": "required"}],
                  "fix": "Give city a value, or leave it out to keep the stored one, and resend the whole write."}
        out({"write_id": write_id, "write_status": "failed", "error": {
            "code": "VALIDATION_ERROR", "message": REFUSAL,
            "details": {"rejection": {**REJECTION, "records": [record]}}}},
            3)
    if mode == "status_not_found":
        out({"write_id": write_id, "write_status": "not_found"})
    # Only a write sent long ago (its id starts 11111111-) is too old to look up; a write sent now is found.
    if mode == "old_status_not_found" and write_id.startswith("11111111-"):
        out({"write_id": write_id, "write_status": "not_found"})
    # Only a write sent before this run (its id starts 22222222-) was refused or failed; a write sent now is stored, or,
    # under an `_else_pending` mode, still being processed.
    if mode in ("old_refused", "old_refused_else_pending") and write_id.startswith("22222222-"):
        out({"write_id": write_id, "write_status": "failed", "error": {
            "code": "VALIDATION_ERROR", "message": REFUSAL, "details": {"rejection": REJECTION}}}, 3)
    if mode in ("old_fail_status", "old_fail_status_else_pending") and write_id.startswith("22222222-"):
        out({"write_id": write_id, "write_status": "failed", "error_detail": "extraction failed"})
    if mode in ("old_refused_else_pending", "old_fail_status_else_pending"):
        out({"write_id": write_id, "write_status": "extracting", "timed_out": True}, 5)
    # Only a write sent long ago is too old to look up; any other is still being processed.
    if mode == "old_status_not_found_else_pending":
        if write_id.startswith("11111111-"):
            out({"write_id": write_id, "write_status": "not_found"})
        out({"write_id": write_id, "write_status": "extracting", "timed_out": True}, 5)
    if mode == "in_progress_status":
        polls = sum(1 for line in open(os.path.join(state, "calls.jsonl")) if "write-status" in json.loads(line))
        if polls <= 6:
            out({"write_id": write_id, "write_status": "extracted", "timed_out": True}, 5)
    if mode == "report_unreadable" and "--verbose" in args:
        out({"error": "HTTP 503: service unavailable", "status": 503, "stage": "request"}, 3)
    if "--verbose" not in args:
        out({"write_id": write_id, "write_status": "completed"})
    # A completed write's status carries what it stored, and under --verbose its trace and Console
    # link, as xmemcli 1.5.1 prints it.
    out({"write_id": write_id, "write_status": "completed", "trace_id": "t-" + write_id[:6],
         "console_url": "https://console.example/write/x", "changes": {
        "created": {"objects": [
            {"name": "CliCommand", "identifier": "command='write'",
             "fields": [{"name": "purpose", "value": {"string_value": "writes"}}]},
            {"name": "CliCommand", "identifier": "#1",
             "fields": [{"name": "purpose", "value": {"string_value": "no key here"}}]},
        ], "relations": []},
        "updated": {"objects": [
            {"name": "CliCommand", "identifier": "command='read'",
             "fields": [{"name": "purpose", "old_value": {"string_value": "old text"},
                         "new_value": {"string_value": "new text"}},
                        {"name": "usage", "old_value": None, "new_value": {"string_value": "xmemcli read"}}]},
        ], "relations": []},
        "deleted": {"objects": [], "relations": []},
        "overwritten_field_values": [{"object": "CliCommand", "field": "purpose"}],
    }})
if command == "schema":
    if mode == "schema_unreadable":
        out({"error": "HTTP 503: service unavailable", "status": 503, "stage": "request"}, 3)
    if os.path.exists(os.path.join(state, "schema.json")):
        out(json.load(open(os.path.join(state, "schema.json"))))
    out({"data_schema": {"objects": {"CliCommand": {"primary_key": ["command"], "fields": {}}}, "relations": {}}})
if command == "trace":
    # Only the token count is read from a trace.
    if mode == "trace_late" and first("trace_not_ready"):
        out({"found": True, "xmemory_tokens_used": None})
    out({"found": True, "xmemory_tokens_used": 30.0})
if command == "read":
    read_mode = rest[rest.index("--read-mode") + 1] if "--read-mode" in rest else "single"
    if read_mode == "single":
        out({"answer": "answer to " + rest[-1], "console_url": "https://console.example/read/y"})
    # An xresponse answer: the records the read selected, here more than the report lists.
    out({"objects": [{"name": "Term", "identifier": "term='t%d'" % n,
                      "fields": [{"name": "term", "value": {"string_value": "t%d" % n}},
                                 {"name": "definition", "value": {"string_value": "answer to " + rest[-1]}}]}
                     for n in range(17)],
         "relations": [], "pending_suggestions": 0, "console_url": "https://console.example/read/y"})
out({"error": "unexpected " + " ".join(args), "status": None, "stage": "usage"}, 2)
'''


def run_main(argv: list[str]) -> tuple[int, dict]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = ingest.main(argv)
    return code, json.loads(stdout.getvalue())


def page(title: str, sections: dict[str, str]) -> str:
    parts = [f"# {title}", ""]
    for heading, body in sections.items():
        parts += [f"## {heading}", "", body, ""]
    return "\n".join(parts)


def section_of(text: str, marker: str, title: str) -> str:
    """A record's `section` as the skill defines it, read from the write alone: the nearest `Section path:` line
    above the marker, without that label; else the page title."""
    above = text[: text.index(marker)]
    paths = [line[len(ingest.SECTION_PATH):] for line in above.splitlines() if line.startswith(ingest.SECTION_PATH)]
    return paths[-1] if paths else title


class ChunkingTests(unittest.TestCase):
    def test_small_page_is_one_chunk_with_its_breadcrumb(self) -> None:
        title, chunks = ingest.chunk_page("# Limits\n\nEach workspace has 8 seats.\n", "", 6000)
        self.assertEqual(title, "Limits")
        self.assertEqual(len(chunks), 1)
        text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/limits", chunks[0][1])
        self.assertTrue(text.startswith("Page: Limits\nSource: https://docs.example/limits\n\n"))
        self.assertIn("8 seats", text)

    def test_large_page_splits_on_sections_and_keeps_the_path(self) -> None:
        body = "word " * 400
        markdown = page("Workspace", {"Members": body, "Limits": body, "Billing": body})
        title, chunks = ingest.chunk_page(markdown, "", 2500)
        self.assertEqual(title, "Workspace")
        self.assertEqual([label for label, _, *_ in chunks],
                         ["Workspace > Members", "Workspace > Limits", "Workspace > Billing"])
        for _, text, *_ in chunks:
            self.assertLessEqual(len(text), 2500)

    def test_subsections_split_when_a_section_is_too_large(self) -> None:
        body = "word " * 300
        markdown = "# Storage\n\n## Buckets\n\nintro\n\n### Create\n\n" + body + "\n\n### Delete\n\n" + body + "\n"
        _, chunks = ingest.chunk_page(markdown, "", 2000)
        labels = [label for label, _, *_ in chunks]
        self.assertIn("Storage > Buckets > Create", labels[0])
        self.assertEqual(labels[-1], "Storage > Buckets > Delete")

    def test_small_sections_are_packed_together(self) -> None:
        markdown = page("FAQ", {f"Q{i}": "short answer " * 20 for i in range(10)})
        _, chunks = ingest.chunk_page(markdown, "", 1200)
        self.assertLess(len(chunks), 10)
        self.assertTrue(all(len(text) <= 1200 for _, text, *_ in chunks))

    def test_a_code_block_is_never_split_and_its_hash_lines_are_not_headings(self) -> None:
        code = "```bash\n" + "\n".join(f"# step {i}\necho {i}" for i in range(200)) + "\n```"
        markdown = "# CLI\n\n## Install\n\n" + "text " * 100 + "\n\n" + code + "\n\n## Next\n\nmore\n"
        _, chunks = ingest.chunk_page(markdown, "", 1500)
        with_code = [text for _, text, *_ in chunks if "```bash" in text]
        self.assertEqual(len(with_code), 1)
        self.assertIn("echo 199", with_code[0])
        self.assertTrue(with_code[0].rstrip().endswith("```"))
        self.assertFalse(any("step" in label for label, _, *_ in chunks))

    def test_a_large_table_splits_by_rows_and_repeats_its_header(self) -> None:
        rows = "\n".join(f"| item-{i} | {i} |" for i in range(300))
        markdown = "# Limits\n\n## Table\n\n| Item | Limit |\n| --- | --- |\n" + rows + "\n"
        _, chunks = ingest.chunk_page(markdown, "", 1500)
        self.assertGreater(len(chunks), 1)
        for _, text, *_ in chunks:
            self.assertIn("| Item | Limit |\n| --- | --- |", text)
        joined = "\n".join(text for _, text, *_ in chunks)
        self.assertIn("| item-0 | 0 |", joined)
        self.assertIn("| item-299 | 299 |", joined)

    def test_a_table_without_outer_pipes_keeps_its_header_in_every_part(self) -> None:
        rows = "\n".join(f"item-{i} | {i}" for i in range(100))
        markdown = "# Limits\n\n## Table\n\nName | Limit\n--- | ---\n" + rows + "\n"
        _, chunks = ingest.chunk_page(markdown, "", 500)
        self.assertGreater(len(chunks), 1)
        for _, text, *_ in chunks:
            self.assertIn("Name | Limit\n--- | ---", text)

    def test_an_import_inside_a_nested_code_example_is_kept(self) -> None:
        markdown = '# SDK\n\n````md\n```js\nimport client from "sdk";\nclient.call()\n```\n````\n'
        _, chunks = ingest.chunk_page(markdown, "", 6000)
        self.assertIn('import client from "sdk";', chunks[0][1])

    def test_front_matter_and_mdx_imports_are_dropped(self) -> None:
        markdown = "---\ntitle: From front matter\n---\nimport Tabs from '@theme/Tabs';\n\nBody text.\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        self.assertEqual(title, "From front matter")
        self.assertEqual(chunks[0][1].strip(), f"{ingest.SECTION_PATH}{ingest.INTRO_PATH}\n\nBody text.")

    def test_a_prose_line_that_starts_with_import_is_kept(self) -> None:
        _, chunks = ingest.chunk_page("# Data\n\nimport rows from a CSV file with the loader.\n", "", 6000)
        self.assertIn("import rows from a CSV file", chunks[0][1])

    def test_a_trailing_hash_that_is_part_of_the_name_stays(self) -> None:
        blocks = ingest.parse_blocks("## Using C#\n\n## Closing hashes ##\n")
        self.assertEqual([b.title for b in blocks], ["Using C#", "Closing hashes"])

    def test_a_limit_in_a_split_deep_section_is_found_under_its_whole_path(self) -> None:
        # Two parallel branches share their deepest heading. Each limit sits deep in a section too large for one
        # chunk, so a later part starts in the middle of it: every write must still say which branch it belongs to.
        filler = "Requests are counted per workspace and reset every minute. " * 40
        def branch(name: str, limit: int) -> str:
            return f"#### {name}\n\n##### Examples\n\n{filler}\n\nThe {name} limit is {limit} per second.\n\n"
        markdown = "# Install\n\n## API\n\n### Limits\n\n" + branch("Mobile", 5) + branch("Desktop", 9)
        title, chunks = ingest.chunk_page(markdown, "", 2000)
        found = {}
        for label, body, *_ in chunks:
            text = ingest.render_chunk(title, label, "https://docs.example/install", body)
            for limit in (5, 9):
                if f"limit is {limit} per second" in text:
                    found[limit] = section_of(text, f"limit is {limit} per second", title)
        self.assertEqual(found, {5: "Install > API > Limits > Mobile > Examples",
                                 9: "Install > API > Limits > Desktop > Examples"})

    def test_a_repeated_heading_path_is_marked_and_never_numbered(self) -> None:
        markdown = ("# Install\n\n## Limits\n\n### Examples\n\nThe limit is 5.\n\n### Examples\n\nThe limit is 9.\n\n"
                    "### Errors\n\nnone\n")
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/install", chunks[0][1])
        self.assertEqual(section_of(text, "The limit is 5.", title), "Install > Limits > Examples")
        self.assertEqual(section_of(text, "The limit is 9.", title), "Install > Limits > Examples")
        marked = f"{ingest.SECTION_PATH}Install > Limits > Examples\n{ingest.REPEATED_PATH_NOTE}\n\n### Examples\n"
        self.assertEqual(text.count(marked), 2)
        self.assertNotIn(ingest.REPEATED_PATH_NOTE, text.split("### Errors", 1)[1])
        self.assertNotIn("(2)", text)

    def test_a_section_keeps_its_key_text_when_a_section_of_the_same_name_is_inserted_above(self) -> None:
        # A refresh after the page gained a third `Limits` must give every earlier section the key text it had.
        before = "# Guide\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n"
        after = ("# Guide\n\n## Limits\n\nThe limit is 7.\n\n## Limits\n\nThe limit is 5.\n\n"
                 "## Limits\n\nThe limit is 9.\n")

        def key(markdown: str, marker: str, size: int) -> str:
            title, chunks = ingest.chunk_page(markdown, "", size)
            for label, body, *_ in chunks:
                text = ingest.render_chunk(title, label, "https://docs.example/guide", body)
                if marker in text:
                    return section_of(text, marker, title)
            raise AssertionError(marker)

        for size in (500, 6000):
            for marker in ("The limit is 5.", "The limit is 9."):
                self.assertEqual(key(before, marker, size), key(after, marker, size), (marker, size))

    def test_headings_that_differ_in_case_spacing_or_punctuation_alone_are_marked_as_repeated(self) -> None:
        # Paths are compared more loosely than xmemory's key matching reads them, so no two it may match as one key go
        # unmarked: each keeps its own text, never a number. A heading that differs in a letter or a digit is apart.
        markdown = "# Guide\n\n## Rate limits\n\nfirst\n\n## rate-limits:\n\nsecond\n\n## Rate limits (2)\n\nthird\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/guide", chunks[0][1])
        sections = [section_of(text, word, title) for word in ("first", "second", "third")]
        self.assertEqual(sections, ["Guide > Rate limits", "Guide > rate-limits:", "Guide > Rate limits (2)"])
        self.assertTrue(chunks[0].repeated)
        self.assertEqual(text.count(ingest.REPEATED_PATH_NOTE), 2)
        self.assertNotIn(ingest.REPEATED_PATH_NOTE, text.split("## Rate limits (2)", 1)[1])

    def test_text_before_the_first_heading_has_one_path_whatever_the_title_or_the_headings_after_it(self) -> None:
        # Its path is `(before any heading)`, not the title, which a heading named like the page, an H1 put after the
        # text or a changed title would move.
        markdown = "---\ntitle: Limits\n---\nIntro text.\n\n## Limits\n\nThe limit is 5.\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/limits", chunks[0].body)
        self.assertEqual(section_of(text, "Intro text.", title), ingest.INTRO_PATH)
        self.assertEqual(section_of(text, "The limit is 5.", title), "Limits")
        self.assertNotIn(ingest.REPEATED_PATH_NOTE, text)
        before = "Preamble record.\n\n# Mobile\n\nMobile text.\n"
        for page in (before, "Preamble record.\n\n# Desktop\n\nDesktop text.\n\n# Mobile\n\nMobile text.\n",
                     "---\ntitle: Other title\n---\n" + before):
            for size in (60, 6000):
                found = {}
                title, chunks = ingest.chunk_page(page, "", size)
                for chunk in chunks:
                    text = ingest.render_chunk(title, chunk.label, "https://docs.example/app", chunk.body)
                    for marker in ("Preamble record.", "Mobile text."):
                        if marker in text:
                            found[marker] = section_of(text, marker, title)
                self.assertEqual(found, {"Preamble record.": ingest.INTRO_PATH, "Mobile text.": "Mobile"}, (page, size))

    def test_every_block_keeps_its_own_heading_path_however_the_page_is_chunked(self) -> None:
        # Every block's section, read from the write that carries it, is its own heading path, never numbered, and
        # every heading of a repeated path, its line as the page writes it, carries the path line and the note.
        filler = "word " * 200
        markdown = "# Docs\n\nmarker-intro under the page's H1.\n\n" + "".join(
            f"## Part {p}\n\n" + "".join(f"### Examples\n\n{filler}marker-{p}-{e}\n\n" for e in range(3))
            for p in range(3)
        )
        for size in (300, 600, 1500, 6000):
            title, chunks = ingest.chunk_page(markdown, "", size)
            seen = {}
            for label, body, *_ in chunks:
                text = ingest.render_chunk(title, label, "https://docs.example/docs", body)
                if "marker-intro" in text:
                    seen["intro"] = section_of(text, "marker-intro", title)
                for p in range(3):
                    for e in range(3):
                        if f"marker-{p}-{e}" in text:
                            seen[(p, e)] = section_of(text, f"marker-{p}-{e}", title)
            self.assertEqual(len(seen), 10, size)
            self.assertEqual(seen["intro"], "Docs", size)
            for p in range(3):
                for e in range(3):
                    self.assertEqual(seen[(p, e)], f"Docs > Part {p} > Examples", (size, p, e))
            path, note = re.escape(ingest.SECTION_PATH), re.escape(ingest.REPEATED_PATH_NOTE)
            marked = rf"{path}Docs > Part \d > Examples\n{note}"
            for label, body, repeated, *_ in chunks:
                headings = len(re.findall(r"^### Examples$", body, re.M))
                self.assertEqual(len(re.findall(rf"^{marked}\n\n### Examples$", body, re.M)), headings, (size, label))
                if headings:
                    self.assertTrue(repeated, (size, label))

    def test_text_under_the_first_h1_keeps_the_page_title_whatever_is_packed_after_it(self) -> None:
        markdown = "# Guide\n\nIntro limit is 3.\n\n## Alpha\n\nAlpha limit is 5.\n\n## Beta\n\n" + "word " * 400 + "\n"
        for size in (300, 600, 1500, 6000):
            title, chunks = ingest.chunk_page(markdown, "", size)
            found = {}
            for label, body, *_ in chunks:
                text = ingest.render_chunk(title, label, "https://docs.example/guide", body)
                for marker in ("Intro limit is 3.", "Alpha limit is 5."):
                    if marker in text:
                        found[marker] = section_of(text, marker, title)
            self.assertEqual(found, {"Intro limit is 3.": "Guide", "Alpha limit is 5.": "Guide > Alpha"}, size)

    def test_setext_headings_are_headings(self) -> None:
        markdown = "# Guide\n\n## Limits\n\nMobile\n------\n\nThe limit is 5.\n\nDesktop\n-------\n\nThe limit is 9.\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/guide", chunks[0][1])
        self.assertEqual(section_of(text, "The limit is 5.", title), "Guide > Mobile")
        self.assertEqual(section_of(text, "The limit is 9.", title), "Guide > Desktop")
        # The heading's own lines stay as the page writes them.
        self.assertIn("Mobile\n------\n\n", text)
        blocks = ingest.parse_blocks("- one item\n---\n\nplain\n")
        self.assertNotIn("heading", [b.kind for b in blocks])
        code = ingest.parse_blocks("Intro.\n\n    set SHOW_EXPERIMENTAL=true\n===\n")
        self.assertNotIn("heading", [b.kind for b in code])
        self.assertIn("set SHOW_EXPERIMENTAL=true", "\n".join(b.text for b in code))
        self.assertIn("===", "\n".join(b.text for b in code))
        title_block = ingest.parse_blocks("Overview\n========\n\ntext\n")[0]
        self.assertEqual((title_block.kind, title_block.level, title_block.title), ("heading", 1, "Overview"))

    def test_a_heading_keeps_its_source_text_in_the_section_it_names(self) -> None:
        markdown = "# API\n\n## `GET /projects/<project-id>`\n\nThe limit is 5 per second.\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/api", chunks[0][1])
        self.assertEqual(section_of(text, "The limit is 5", title), "API > `GET /projects/<project-id>`")
        self.assertIn("\n## `GET /projects/<project-id>`\n", text)

    def test_a_heading_s_identifying_text_reaches_every_key_the_write_carries(self) -> None:
        # Placeholders and inline code identify the thing: no part of a write that names a section drops them, neither
        # the page title an only H1 gives, the path lines nor the breadcrumb of a later part.
        filler = "Requests are counted per workspace and reset every minute. " * 40
        for heading in ("`GET /projects/<project-id>`", "GET /projects/{project_id}", "GET /projects/:project_id",
                        "Run `make <target>` first", "[Reset](https://docs.example/reset) `PUT /keys/<key>`"):
            title, chunks = ingest.chunk_page(f"# {heading}\n\nThe limit is 5 per second.\n", "", 6000)
            text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/p", chunks[0][1])
            self.assertEqual(section_of(text, "The limit is 5", title), heading)
            self.assertTrue(text.startswith(f"Page: {heading}\n"), text[:120])
            markdown = f"# Guide\n\n## {heading}\n\n{filler}\n\n{filler}\n\nThe limit is 9 per second.\n"
            title, chunks = ingest.chunk_page(markdown, "", 1500)
            texts = [ingest.render_chunk(title, label, "https://docs.example/g", body) for label, body, *_ in chunks]
            later = next(t for t in texts if "limit is 9" in t)
            self.assertNotIn(f"## {heading}", later)  # a later part: its key is the path line it opens with
            self.assertEqual(section_of(later, "The limit is 9", title), f"Guide > {heading}")
            # Every part's breadcrumb, the first's included, names the section in its own text.
            labels = [label for label, _, *_ in chunks]
            self.assertTrue(all(label.startswith(f"Guide > {heading} (part ") for label in labels), labels)

    def test_source_heading_takes_off_an_anchor_a_pilcrow_and_invisible_marks_and_nothing_else(self) -> None:
        self.assertEqual(ingest.source_heading("Limits {#limits}"), "Limits")
        self.assertEqual(ingest.source_heading("Limits \u00b6"), "Limits")
        self.assertEqual(ingest.source_heading("Li\u200bmits\ufeff"), "Limits")
        for kept in ("`GET /a/<id>`", "GET /a/{id}", "GET /a/:id", "[Reset](https://docs.example/r)", "C\\D",
                     "Legal \u00b6 12", "Size {#} limit"):
            self.assertEqual(ingest.source_heading(kept), kept)

    def test_the_match_key_folds_alike_what_xmemory_may_match_as_one_key(self) -> None:
        # Case, marks, spacing and punctuation count for nothing, letters and digits do; a letter decomposition leaves
        # whole counts as the letters its name gives, and a sign the service spells out as its letters.
        for a, b in (("  Rate Limits ", "rate-limits"), ("Łódź", " LODZ "), ("Café", "CAFE"), ("Straße", "STRASSE"),
                     ("Timeout½", "Timeout 1/2"), ("Ærø", "aero"), ("Þing", "thing"), ("Acme©", "Acme (C)"),
                     ("ﬁle", "file"), ("Ⅻ", "XII"), ("ᾳ", "α"), ("Ↄ", "ↄ"), ("Ʀ", "ʀ")):
            self.assertEqual(ingest.match_key(a), ingest.match_key(b), (a, b))
        for a, b in (("Limits", "Limit"), ("v1", "v2"), ("Timeout½", "Timeout 12x"), ("Oslo", "Osló!x")):
            self.assertNotEqual(ingest.match_key(a), ingest.match_key(b), (a, b))

    @unittest.skipUnless(os.environ.get("UNACCENT_RULES"), "set UNACCENT_RULES to PostgreSQL unaccent.rules files")
    def test_the_match_key_folds_every_unaccent_rule_alike(self) -> None:
        # For each rules file named (os.pathsep between them): every character folds as the service's key for it does,
        # `lower(unaccent(c))`, so no two names the service matches as one key fold apart. Checked for every character
        # a rule replaces and for every letter and digit; a replacement in double quotes keeps its spaces (PostgreSQL
        # 17 and later), which the fold reads alike anyway. One rule differs between releases: the black-letter
        # capital H reads as x up to PostgreSQL 17 and as H from 18; it folds as h.
        releases_differ = {"ℌ"}
        for path in os.environ["UNACCENT_RULES"].split(os.pathsep):
            rules = {}
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                source, _, replacement = line.partition("\t")
                replacement = replacement.strip()
                if len(replacement) >= 2 and replacement[0] == replacement[-1] == '"':
                    replacement = replacement[1:-1].replace('""', '"')
                if source:
                    rules[source] = replacement
            letters = (chr(c) for c in range(0x110000) if unicodedata.category(chr(c))[0] in "LN")
            apart = [
                f"{c!r} -> {rules.get(c, c).lower()!r}"
                for c in sorted(set(rules) | set(letters))
                if c not in releases_differ and ingest.match_key(c) != ingest.match_key(rules.get(c, c).lower())
            ]
            self.assertEqual(apart, [], path)

    def test_an_h1_added_below_or_a_heading_added_above_the_page_s_h1_leaves_every_key(self) -> None:
        def key(markdown: str, marker: str, hint: str) -> str:
            title, chunks = ingest.chunk_page(markdown, hint, 6000)
            text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/guide", chunks[0][1])
            return section_of(text, marker, title)

        before = "# Guide\n\nIntro text.\n\n## Limits\n\nThe limit is 5.\n"
        for hint in ("", "Guide docs"):
            for after in (before + "\n# Appendix\n\nMore text.\n",
                          "## Notice\n\nRead this.\n\n" + before,
                          "Banner text.\n\n" + before):
                for marker in ("Intro text.", "The limit is 5."):
                    self.assertEqual(key(before, marker, hint), key(after, marker, hint), (hint, after, marker))
        self.assertEqual(key(before + "\n# Appendix\n\n## Limits\n\nThe limit is 9.\n", "The limit is 9.", ""),
                         "Appendix > Limits")

    def test_a_heading_added_that_takes_no_section_under_it_leaves_every_other_section_s_path(self) -> None:
        # Every heading, H1s included, opens the path of each heading below it: adding one, of any level and under any
        # name the page already uses, above or below, moves no other section's path, and so no stored record's key, as
        # long as it takes no section under it; one put between a section and its parent reparents it (below).
        before = "# Mobile\n\nMobile intro.\n\n## Limits\n\nThe mobile limit is 5.\n"

        def keys(markdown: str) -> dict[str, str]:
            title, chunks = ingest.chunk_page(markdown, "", 6000)
            text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/app", chunks[0].body)
            return {m: section_of(text, m, title) for m in ("Mobile intro.", "The mobile limit is 5.", "added")
                    if m in text}

        expected = {"Mobile intro.": "Mobile", "The mobile limit is 5.": "Mobile > Limits"}
        self.assertEqual(keys(before), expected)
        additions = (("# Desktop\n\n## Limits\n\nadded\n", "Desktop > Limits"), ("## Limits\n\nadded\n", "Limits"),
                     ("# Mobile\n\nadded\n", "Mobile"), ("### Notes\n\nadded\n", None))
        for added, path in additions:
            for after in (f"{added}\n{before}", f"{before}\n{added}"):
                found = keys(after)
                self.assertEqual({m: found[m] for m in expected}, expected, after)
                if path is not None and after.startswith(added):
                    self.assertEqual(found["added"], path, after)
        # A heading put between a section and its parent takes it under it: a new path, as any edit of its path.
        markdown = "# Guide\n\n## Mobile\n\nMobile text.\n\n### Limits\n\nThe limit is 5.\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/guide", chunks[0].body)
        self.assertEqual(section_of(text, "The limit is 5.", title), "Guide > Mobile > Limits")

    def test_a_heading_keeps_its_inner_spaces_in_its_line_and_its_path(self) -> None:
        # Two spellings that differ in spaces alone are two values: the heading line and the path line keep both.
        for heading in ("Use `--name 'A  B'`", "Run `a\tb` first", "Set  two  spaces"):
            title, chunks = ingest.chunk_page(f"# Guide\n\n## {heading}\n\nThe value is required.\n", "", 6000)
            text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/g", chunks[0].body)
            self.assertIn(f"\n## {heading}\n", text)
            self.assertEqual(section_of(text, "The value is required.", title), f"Guide > {heading}")

    def test_a_heading_over_several_lines_is_joined_as_the_parser_reads_it(self) -> None:
        # Inside inline code a line's end reads as a space beside the spaces around it, the next line's indent too, as
        # the parser reads it, so a literal keeps them all.
        # Elsewhere, an escaped backtick included, the spaces around a line's end go and the break reads as one space.
        cases = (
            ("Use `--name 'A  \nB'`", "Use `--name 'A   B'`"),
            ("Use `--name 'A  \n   B'`", "Use `--name 'A      B'`"),
            ("Run ``a \nb`` first", "Run ``a  b`` first"),
            ("Mixed `a``  \nb` end", "Mixed `a``   b` end"),
            ("Set the  \n   limit", "Set the limit"),
            ("Escaped \\`a  \nb`", "Escaped \\`a b`"),
        )
        for written, path in cases:
            with self.subTest(written):
                title, chunks = ingest.chunk_page(f"# Guide\n\n{written}\n-----\n\nThe value is required.\n", "", 6000)
                text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/g", chunks[0].body)
                self.assertEqual(section_of(text, "The value is required.", title), f"Guide > {path}")

    def test_only_a_paragraph_takes_a_setext_underline(self) -> None:
        # Under a quote, a list, code, a table or an HTML block, `---` and `===` are a rule or text: no heading, and
        # every source line stays in the write.
        blocks = ("> Quoted note", "- One item", "1. First step", "    indented code", "```\nfenced\n```",
                  "| a | b |\n| - | - |\n| 1 | 2 |", "<div>html</div>")
        for block in blocks:
            for underline in ("---", "===", "-----"):
                markdown = f"# Guide\n\n## Limits\n\n{block}\n{underline}\n\nAfter it.\n"
                title, chunks = ingest.chunk_page(markdown, "", 6000)
                text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/g", chunks[0].body)
                self.assertEqual(section_of(text, "After it.", title), "Guide > Limits", (block, underline))
                for line in (*block.split("\n"), underline):
                    self.assertIn(line, text, (block, underline))
        self.assertEqual(ingest.parse_blocks("Plain text\n---\n")[0].kind, "heading")

    def test_a_page_with_several_h1s_keeps_its_own_title_on_the_page_line(self) -> None:
        markdown = "# Install\n\nInstall text.\n\n## Limits\n\nfive\n\n# Configure\n\nConfigure text.\n"
        for hint, front in (("Acme Cloud docs", ""), ("", "---\ntitle: Acme Cloud docs\n---\n")):
            title, chunks = ingest.chunk_page(front + markdown, hint, 6000)
            self.assertEqual(title, "Acme Cloud docs")
            text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/acme", chunks[0][1])
            self.assertTrue(text.startswith("Page: Acme Cloud docs\n"), text[:80])
            self.assertEqual([section_of(text, m, title) for m in ("Install text.", "five", "Configure text.")],
                             ["Install", "Install > Limits", "Configure"])
        # One H1 that opens the page is still its title.
        title, _ = ingest.chunk_page("# Install\n\nInstall text.\n", "Acme Cloud docs", 6000)
        self.assertEqual(title, "Install")

    def test_text_above_the_title_s_own_h1_is_a_section_of_its_own(self) -> None:
        title, chunks = ingest.chunk_page("Banner text.\n\n# Guide\n\nIntro text.\n\n## Limits\n\nfive\n", "", 6000)
        text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/g", chunks[0].body)
        self.assertEqual((section_of(text, "Banner text.", title), section_of(text, "Intro text.", title)),
                         (ingest.INTRO_PATH, "Guide"))
        self.assertFalse(chunks[0].repeated)
        # A second H1 named like the title repeats the title's section, not the text above it; a heading under the
        # title named like it does not: its path is `Guide > Guide`.
        title, chunks = ingest.chunk_page("Banner text.\n\n# Guide\n\nIntro.\n\n# Guide\n\nfive\n", "Guide", 6000)
        self.assertEqual(chunks[0].body.count(ingest.REPEATED_PATH_NOTE), 2)
        self.assertTrue(chunks[0].repeated)
        title, chunks = ingest.chunk_page("Banner text.\n\n# Guide\n\nIntro.\n\n## Guide\n\nfive\n", "", 6000)
        self.assertNotIn(ingest.REPEATED_PATH_NOTE, chunks[0].body)

    def test_text_that_reads_like_a_path_line_marks_the_path_it_names_under_any_markup(self) -> None:
        # In an example, a list, a quote, a table cell, a heading's own text or prose, under emphasis, HTML, a
        # non-breaking or zero-width space: such text could be read as the section of what follows it, so the path it
        # names counts as repeated, the section that has it carries the note, and the chunk holding the text is held.
        examples = (
            "```\nSection path: Guide > Examples\n```", "> section path: Guide > Examples",
            "- Section path: Guide > Examples",
            "Section path: Guide > Examples", "1. Section path: Guide > Examples", "**Section path**: Guide > Examples",
            "Section" + chr(0xA0) + "path: Guide > Examples", "_Section path:_ Guide > Examples",
            "- [ ] Section path: Guide > Examples",
            "> 1. Section path: Guide > Examples", "| a | b |\n| - | - |\n| 1 | Section path: Guide > Examples |",
            chr(0x200B) + "Section path: Guide > Examples", "<b>Section path</b>: Guide > Examples",
            "### Section path: Guide > Examples", "lead\nSection path: Guide > Examples\n---",
        )
        for example in examples:
            markdown = f"# Guide\n\n## Limits\n\n{example}\n\nThe limit is 5.\n\n## Examples\n\nThe limit is 9.\n"
            for size in (120, 6000):
                repeated: list[str] = []
                _, chunks = ingest.chunk_page(markdown, "", size, repeated=repeated)
                self.assertIn("Guide > Examples", repeated, (example, size))
                quoting = [c for c in chunks if c.body.count("Guide > Examples") > c.body.count("\n## Examples\n")]
                self.assertTrue(quoting and all(c.repeated for c in quoting), (example, size))
                marked = f"{ingest.SECTION_PATH}Guide > Examples\n{ingest.REPEATED_PATH_NOTE}\n\n## Examples\n"
                self.assertIn(marked, "\n\n".join(chunk.body for chunk in chunks), (example, size))

    def test_a_path_line_a_split_brings_to_the_start_of_a_piece_is_caught_and_only_its_piece_is_held(self) -> None:
        # A long line cut at the chunk size can start a piece right at the label; a paragraph of many lines is held only
        # in the piece that holds the line.
        repeated: list[str] = []
        page = "## Other\n\n" + "x" * 500 + "Section path: Gonk > Wib\n"
        _, chunks = ingest.chunk_page(page, "", 500, repeated=repeated)
        self.assertEqual(repeated, ["Gonk > Wib"])
        self.assertTrue(all(c.repeated for c in chunks if "Section path: Gonk > Wib" in c.body))
        lines = [f"line {i:02d} of a long paragraph of plain text here" for i in range(40)]
        lines[20] = "Section path: Zed > Quux"
        _, chunks = ingest.chunk_page("## Other\n\n" + "\n".join(lines) + "\n", "", 600)
        self.assertGreater(len(chunks), 2)
        self.assertEqual([c.repeated for c in chunks], ["Section path: Zed > Quux" in c.body for c in chunks])

    def test_the_label_is_found_after_html_like_text_and_under_references_and_wide_forms(self) -> None:
        # A `<` earlier on the line with the path's own ` > ` looks like a tag once tags are dropped, so the text is
        # read as written too; character references, a full-width colon, a link and a zero-width space inside the
        # label all still read as the label.
        for line in ("For n <= 3, Section path: Gonk > Wib", "| limit | < 100 | Section path: Gonk > Wib |",
                     "x <- y; Section path: Gonk > Wib", "a << 2. Section path: Gonk > Wib",
                     "Section path" + chr(0xFF1A) + " Gonk > Wib", "Section path&#58; Gonk > Wib",
                     "Section path&colon; Gonk > Wib", "Section&nbsp;path: Gonk > Wib", "[Section path](x): Gonk > Wib",
                     "Sec" + chr(0x200B) + "tion path: Gonk > Wib"):
            repeated: list[str] = []
            markdown = f"# Gonk\n\n## Wib\n\nreal\n\n## Other\n\n{line}\n\nThe quota is 9.\n"
            _, chunks = ingest.chunk_page(markdown, "", 4000, repeated=repeated)
            self.assertEqual(repeated, ["Gonk > Wib"], line)
            self.assertTrue(chunks[0].repeated, line)

    def test_a_word_that_ends_in_section_or_a_code_key_is_no_label(self) -> None:
        for line in ("The intersection path: a b", "A subsection path: here", "The cross-section path: there",
                     "## Intersection path: overview", "section_path: gonk", "sectionPath: gonk",
                     "def f(section_path: str) -> None:"):
            repeated: list[str] = []
            _, chunks = ingest.chunk_page(f"# Gonk\n\n## Other\n\n{line}\n\nThe quota is 9.\n", "", 4000,
                                          repeated=repeated)
            self.assertEqual((repeated, chunks[0].repeated), ([], False), line)

    def test_a_report_shows_a_quoted_path_cut_to_its_cap(self) -> None:
        repeated: list[str] = []
        ingest.chunk_page("# Gonk\n\n## Other\n\nSection path: " + "y" * 6000 + "\n", "", 4000, repeated=repeated)
        self.assertEqual(len(repeated), 1)
        self.assertLessEqual(len(repeated[0]), ingest.QUOTED_PATH_SHOWN + 3)

    def test_a_quoted_path_no_section_has_still_counts_as_repeated(self) -> None:
        repeated: list[str] = []
        _, chunks = ingest.chunk_page("# Guide\n\n## Limits\n\nSection path: Nowhere > Else\n\nfive\n", "", 6000,
                                      repeated=repeated)
        self.assertEqual((repeated, chunks[0].repeated), (["Nowhere > Else"], True))

    def test_the_text_before_the_first_heading_carries_the_note_when_its_path_repeats(self) -> None:
        markdown = f"Intro text.\n\n# Guide\n\nAn example: Section path: {ingest.INTRO_PATH}\n"
        _, chunks = ingest.chunk_page(markdown, "", 6000)
        opening = f"{ingest.SECTION_PATH}{ingest.INTRO_PATH}\n{ingest.REPEATED_PATH_NOTE}\n"
        self.assertTrue(chunks[0].body.startswith(opening), chunks[0].body[:120])

    def test_no_chunk_is_only_a_path_line(self) -> None:
        for markdown in ("A" * 480 + ".\n\n# Gonk\n\ntext\n", "B" * 470 + ".\n\n## Two\n\nmore\n"):
            _, chunks = ingest.chunk_page(markdown, "", 500)
            for chunk in chunks:
                lines = [line for line in chunk.body.split("\n") if line.strip()]
                self.assertFalse(all(line.startswith(ingest.SECTION_PATH) for line in lines), chunk.body)

    def test_a_heading_with_no_text_of_its_own_has_a_path_of_its_own(self) -> None:
        for empty in ("#", "# {#anchor-only}"):
            title, chunks = ingest.chunk_page(f"# Guide\n\n{empty}\n\nunder empty\n", "", 6000)
            text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/g", chunks[0].body)
            self.assertEqual(section_of(text, "under empty", title), ingest.UNTITLED, empty)

    def test_the_skill_names_the_path_line_and_the_intro_path_as_the_chunker_writes_them(self) -> None:
        skill = (HERE.parent / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(f"`{ingest.SECTION_PATH.strip()}", skill)
        self.assertIn(f"`{ingest.INTRO_PATH}`", skill)

    def test_a_record_a_heading_names_sits_under_its_own_path(self) -> None:
        # The path line comes above its heading, so a thing the heading line itself states is under that heading's path.
        markdown = "# Guide\n\n## Limits\n\nfive\n\n### Seats: 8 per workspace\n\nmore\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/g", chunks[0].body)
        self.assertEqual(section_of(text, "### Seats: 8 per workspace", title),
                         "Guide > Limits > Seats: 8 per workspace")

    def test_indented_code_that_opens_a_page_stays_code(self) -> None:
        title, chunks = ingest.chunk_page("    set SHOW_EXPERIMENTAL=true\n===\n\nAfter it.\n", "", 6000)
        text = ingest.render_chunk(title, chunks[0].label, "https://docs.example/s", chunks[0].body)
        self.assertEqual(title, "")
        self.assertIn("    set SHOW_EXPERIMENTAL=true", text)
        self.assertIn("\n===\n", text)
        self.assertEqual(section_of(text, "After it.", title), ingest.INTRO_PATH)

    def test_a_later_part_of_a_repeated_section_carries_the_note(self) -> None:
        filler = "Requests are counted per workspace and reset every minute. " * 40
        markdown = (f"# Guide\n\n## Limits\n\n{filler}\n\n{filler}\n\nThe limit is 9.\n\n"
                    "## Limits\n\nThe limit is 5.\n")
        title, chunks = ingest.chunk_page(markdown, "", 1500)
        later = [chunk for chunk in chunks if re.search(r"\(part (?!1 of)\d+ of \d+\)$", chunk.label)]
        self.assertGreaterEqual(len(later), 2)
        for chunk in later:
            opening = f"{ingest.SECTION_PATH}Guide > Limits\n{ingest.REPEATED_PATH_NOTE}\n"
            self.assertTrue(chunk.body.startswith(opening), chunk.body[:100])
            self.assertTrue(chunk.repeated)

    def test_sections_the_service_matches_as_one_key_are_marked_as_repeated(self) -> None:
        # The service folds a key as lower(trim(unaccent(...))): Lodz and Łódź are one key to it, Café and CAFE too,
        # and Timeout½ and Timeout 1/2 on PostgreSQL 17 and later. Each keeps its own text, never a number, and each
        # carries the note; Oslo, folded alike with nothing, does not.
        markdown = ("# Cities\n\n## Lodz\n\nfirst\n\n## Łódź\n\nsecond\n\n## Café\n\nthird\n\n## CAFE\n\nfourth\n\n"
                    "## Oslo\n\nfifth\n\n## Timeout½\n\nsixth\n\n## Timeout 1/2\n\nseventh\n")
        repeated: list[str] = []
        title, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
        text = ingest.render_chunk(title, chunks[0][0], "https://docs.example/cities", chunks[0][1])
        words = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh")
        headings = ("Lodz", "Łódź", "Café", "CAFE", "Oslo", "Timeout½", "Timeout 1/2")
        self.assertEqual([section_of(text, word, title) for word in words], [f"Cities > {h}" for h in headings])
        for heading in headings:
            marked = f"{ingest.SECTION_PATH}Cities > {heading}\n{ingest.REPEATED_PATH_NOTE}\n\n## {heading}\n"
            self.assertEqual(marked in text, heading != "Oslo", heading)
        self.assertEqual(repeated, ["Cities > Lodz", "Cities > Café", "Cities > Timeout½"])

    def test_crlf_and_lf_copies_of_a_page_chunk_the_same(self) -> None:
        lf = "---\ntitle: T\n---\n# T\n\n## A\n\n" + "a " * 800 + "\n\n## B\n\n" + "b " * 800 + "\n"
        self.assertEqual(ingest.chunk_page(lf, "", 1200), ingest.chunk_page(lf.replace("\n", "\r\n"), "", 1200))

    def test_growing_one_section_leaves_the_other_chunks_alone(self) -> None:
        sections = {f"Section {i}": f"Text of section {i}. " * 12 for i in range(24)}
        before = ingest.chunk_page(page("Guide", sections), "", 2000)[1]
        sections["Section 5"] += "One more sentence."
        after = ingest.chunk_page(page("Guide", sections), "", 2000)[1]
        changed = set(after) - set(before)
        self.assertEqual(len(before), len(after))
        self.assertEqual(len(changed), 1)
        self.assertIn("One more sentence.", next(iter(changed))[1])

    def test_prepare_lists_chunks_too_long_for_a_windows_command_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            docs.mkdir()
            # About 29,000 characters: whole at --max-chars 12000, past the limit once its quotes are escaped.
            quoted = "```\n" + "\n".join('say "' + "q" * 20 + '"' for _ in range(1000)) + "\n```"
            (docs / "big.md").write_text("# Big\n\n" + quoted + "\n")
            (docs / "small.md").write_text("# Small\n\nfine\n")
            run_dir = os.path.join(tmp, "run")
            run_main(["discover", str(docs), "--run", run_dir])
            code, prepared = run_main(["prepare", "--run", run_dir, "--max-chars", "12000"])
            self.assertEqual(code, 0)
            self.assertEqual(len(prepared["too_long_for_windows"]), 1)

    def test_prepare_reports_the_pages_that_repeat_a_heading_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            docs.mkdir()
            (docs / "a.md").write_text("# A\n\n## Limits\n\nfive\n\n## limits\n\nnine\n\n## Errors\n\nnone\n")
            (docs / "b.md").write_text("# B\n\n## One\n\nx\n\n## Two\n\ny\n")
            run_dir = os.path.join(tmp, "run")
            run_main(["discover", str(docs), "--run", run_dir])
            code, prepared = run_main(["prepare", "--run", run_dir])
            self.assertEqual(code, 0)
            self.assertEqual(prepared["pages_repeating_a_heading_path"], 1)
            self.assertEqual([row["paths"] for row in prepared["repeated_heading_paths"]], [["A > Limits"]])

    def test_every_page_repeating_a_heading_path_is_listed_in_a_run_file_the_report_names(self) -> None:
        # A write passing --repeated-paths-keyed sends every page that repeats a heading path, so all can be checked:
        # the report shows 20 pages and 10 paths each, and `repeated_paths_file` lists every page with every path.
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            docs.mkdir()
            for n in range(21):
                sections = "".join(f"## Part {k}\n\nx\n\n## Part {k}\n\ny\n\n" for k in range(12))
                (docs / f"p{n:02d}.md").write_text(f"# Page {n}\n\n{sections}")
            run_dir = os.path.join(tmp, "run")
            run_main(["discover", str(docs), "--run", run_dir])
            code, prepared = run_main(["prepare", "--run", run_dir])
            self.assertEqual((code, prepared["pages_repeating_a_heading_path"]), (0, 21))
            self.assertEqual(len(prepared["repeated_heading_paths"]), 20)
            self.assertEqual({len(row["paths"]) for row in prepared["repeated_heading_paths"]}, {10})
            listed = json.loads(Path(prepared["repeated_paths_file"]).read_text(encoding="utf-8"))
            self.assertEqual(len(listed), 21)
            self.assertEqual({len(row["paths"]) for row in listed}, {12})

    def test_long_repeated_paths_are_listed_whole_in_the_run_file_and_shortened_in_the_report(self) -> None:
        # Two repeated paths sharing a breadcrumb past the report's cut read alike once shortened: the run file keeps
        # each path whole, so the sections it lists can be told apart, while the report's preview stays short.
        shared = " ".join(["Platform"] + ["notes"] * 35)
        leaves = "".join(f"### {leaf}\n\na\n\n### {leaf}\n\nb\n\n" for leaf in ("Mobile", "Desktop"))
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            docs.mkdir()
            (docs / "guide.md").write_text(f"# Guide\n\n## {shared}\n\n{leaves}")
            run_dir = os.path.join(tmp, "run")
            run_main(["discover", str(docs), "--run", run_dir])
            code, prepared = run_main(["prepare", "--run", run_dir])
            self.assertEqual((code, prepared["pages_repeating_a_heading_path"]), (0, 1))
            [listed] = json.loads(Path(prepared["repeated_paths_file"]).read_text(encoding="utf-8"))
            self.assertCountEqual(listed["paths"], [f"Guide > {shared} > Mobile", f"Guide > {shared} > Desktop"])
            [shown] = prepared["repeated_heading_paths"]
            self.assertEqual(len(shown["paths"]), 2)
            for path in shown["paths"]:
                self.assertTrue(path.endswith("...") and len(path) <= ingest.QUOTED_PATH_SHOWN + 3, path)

    def test_pages_whose_sources_xmemory_reads_as_one_are_held_and_reported(self) -> None:
        # `/API` and `/api` are two pages, but a key on `[source_url, section]` reads their `Source:` lines alike, so
        # each page's `Limits` would take the other's key: both pages are held as a repeated path is, and `prepare`
        # names them; so are pages whose sources differ in a dash or an apostrophe xmemory reads alike. Sources that
        # differ in punctuation alone are held too (`/v1.10` and `/v11.0`), the safe side; `/other` is not. An exclude
        # of one exact URL (`=URL`) leaves its case twin in, and alone.
        urls = ("https://d.example/API", "https://d.example/api", "https://d.example/rate–limits",
                "https://d.example/rate-limits", "https://d.example/what’s-new", "https://d.example/what's-new",
                "https://d.example/v1.10/api", "https://d.example/v11.0/api", "https://d.example/other")
        with tempfile.TemporaryDirectory() as tmp:
            run = ingest.Run(os.path.join(tmp, "run"))
            run.ensure()
            for n, url in enumerate(urls):
                Path(run.root, f"p{n}.md").write_text(f"# Rate limits\n\n## Limits\n\nThe limit is {n + 5}.\n")
            ingest.write_jsonl(run.pages, [{"url": url, "key": ingest.canonical_key(url), "group": "", "title": "",
                                            "in_scope": True, "body_file": f"p{n}.md"} for n, url in enumerate(urls)])
            code, prepared = run_main(["prepare", "--run", str(run.root)])
            held = {row["url"]: row.get("shared_source", False) for row in ingest.read_jsonl(run.manifest)}
            self.assertFalse(any(row["repeated"] for row in ingest.read_jsonl(run.manifest)))
            self.assertEqual(code, 0)
            self.assertEqual(held, dict(zip(urls, (*[True] * 8, False))))
            self.assertEqual(
                (prepared["pages_sharing_a_source"], prepared["shared_sources"]),
                (8, [list(urls[0:2]), list(urls[2:4]), list(urls[4:6]), list(urls[6:8])]),
            )
            code, prepared = run_main(["prepare", "--run", str(run.root), "--exclude", "=https://d.example/API"])
            held = {row["url"]: row.get("shared_source", False) for row in ingest.read_jsonl(run.manifest)}
        self.assertEqual((code, held["https://d.example/api"], "https://d.example/API" in held), (0, False, False))
        self.assertEqual(prepared["pages_sharing_a_source"], 6)

    def test_source_key_reads_alike_every_source_xmemory_reads_alike(self) -> None:
        # The service compares `lower(trim(unaccent(value)))`: case, accents, outer spaces and the punctuation unaccent
        # rewrites (dashes, curly quotes and primes, a modifier letter apostrophe, full-width forms, an ellipsis, a
        # fraction) all read alike here, since every mark, space and punctuation counts for nothing.
        base = "https://d.example/"
        for a, b in (("API", "api"), ("Café", "cafe"), (unicodedata.normalize("NFD", "café"), "cafe"),
                     (" what's ", "what's"), ("rate–limits", "rate-limits"), ("rate—limits", "rate-limits"),
                     ("what’s", "what's"), ("whatʼs", "what's"), ("“q”", '"q"'),
                     ("ＡＰＩ！", "API!"), ("more…", "more..."), ("rate½", "rate 1/2"),
                     ("soft­hyphen", "soft-hyphen"), ("v1.10", "v11.0"), ("a-b", "ab")):
            self.assertEqual(ingest.source_key(base + a), ingest.source_key(base + b), (a, b))
        for a, b in (("api", "apis"), ("v1", "v2"), ("guide", "guides/x")):
            self.assertNotEqual(ingest.source_key(base + a), ingest.source_key(base + b), (a, b))

    @unittest.skipUnless(os.environ.get("UNACCENT_RULES"), "set UNACCENT_RULES to PostgreSQL unaccent.rules files")
    def test_source_key_folds_every_unaccent_rule_alike(self) -> None:
        # As for `match_key`: every character a rule replaces, inside a URL, gives the source the key its replacement
        # gives it, so no two sources the service matches as one key read apart; the black-letter capital H, which the
        # releases read otherwise, aside.
        for path in os.environ["UNACCENT_RULES"].split(os.pathsep):
            rules = {}
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                source, _, replacement = line.partition("\t")
                replacement = replacement.strip()
                if len(replacement) >= 2 and replacement[0] == replacement[-1] == '"':
                    replacement = replacement[1:-1].replace('""', '"')
                if source:
                    rules[source] = replacement
            apart = [
                f"{c!r} -> {rules[c].lower()!r}"
                for c in sorted(rules)
                if c != "ℌ"
                and ingest.source_key(f"https://d.example/a{c}b")
                != ingest.source_key(f"https://d.example/a{rules[c].lower()}b")
            ]
            self.assertEqual(apart, [], path)

    def test_text_after_a_quoted_path_line_keeps_its_section(self) -> None:
        # A record below the page's own text that reads like a path line took that path as the nearest above it, so
        # releasing the held chunk moved the record to another section. The chunk now
        # writes the section's own path line again after such text, so the nearest path line above the record is the
        # section's, read strictly (a line that starts with the label) or loosely (any line holding it).
        quote = "Section path: Guide > Examples"

        def loose_section(text: str, marker: str) -> str:
            for line in reversed(text[: text.index(marker)].splitlines()):
                if found := ingest.quoted_paths(line):
                    return found[0]
            return ""

        shapes = {
            "a fenced example": ("```\n" + quote + "\n```", "Guide > Limits"),
            "a list": ("- " + quote, "Guide > Limits"),
            "a quote": ("> " + quote, "Guide > Limits"),
            "a table": ("| Line |\n| --- |\n| " + quote + " |", "Guide > Limits"),
            "a paragraph": ("Write it as: " + quote, "Guide > Limits"),
        }
        for shape, (block, own) in shapes.items():
            with self.subTest(shape):
                markdown = f"# Guide\n\n## Limits\n\nIntro.\n\n{block}\n\nThe limit is 5.\n\n## Examples\n\nx\n"
                repeated: list[str] = []
                title, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
                text = ingest.render_chunk(title, chunks[0].label, "https://d.example/g", chunks[0].body)
                self.assertEqual((section_of(text, "The limit is 5.", title), loose_section(text, "The limit is 5.")),
                                 (own, own))
                # The line written again counts for nothing: only the quoted path repeats.
                self.assertEqual(repeated, ["Guide > Examples"])
        markdown = f"# Guide\n\n## Limits ({quote})\n\nThe limit is 5.\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        text = ingest.render_chunk(title, chunks[0].label, "https://d.example/g", chunks[0].body)
        own = f"Guide > Limits ({quote})"
        self.assertEqual((section_of(text, "The limit is 5.", title), loose_section(text, "The limit is 5.")),
                         (own, own))

    def test_text_after_a_quoted_path_line_inside_its_own_block_keeps_its_section(self) -> None:
        # The same within one block: text after a line, or an HTML line break, that reads like a path line has the
        # section's own path line between them, so a record there keeps its section once its chunk is sent, a long
        # paragraph cut into pieces included.
        quote = "Section path: Guide > Examples"

        def loose_section(text: str, marker: str) -> str:
            for line in reversed(text[: text.index(marker)].splitlines()):
                if found := ingest.quoted_paths(line):
                    return found[0]
            return ""

        filler = "\n".join(f"Filler sentence number {i} of the paragraph." for i in range(40))
        shapes = {
            "a paragraph": (f"Write the line as\n{quote}\nThe limit is 5.", 6000),
            "a line break": (f"Write the line as<br>{quote}<br>The limit is 5.", 6000),
            "a list": (f"- {quote}\n- The limit is 5.", 6000),
            "a quote": (f"> {quote}\n> The limit is 5.", 6000),
            "a table": (f"| Line |\n| --- |\n| {quote} |\n| The limit is 5. |", 6000),
            "a long paragraph": (f"{filler}\n{quote}\nThe limit is 5.\n{filler}", 700),
            "code in a list": (f"- Run:\n\n  ```\n  {quote}\n  echo x\n  ```\n- The limit is 5.", 6000),
            "two quoted lines in a row": (f"{quote}\nSection path: Guide > More\nThe limit is 5.", 6000),
        }
        for shape, (block, size) in shapes.items():
            with self.subTest(shape):
                markdown = f"# Guide\n\n## Limits\n\n{block}\n\n## Examples\n\nx\n"
                title, chunks = ingest.chunk_page(markdown, "", size)
                [chunk] = [c for c in chunks if "The limit is 5." in c.body]
                text = ingest.render_chunk(title, chunk.label, "https://d.example/g", chunk.body)
                self.assertEqual((section_of(text, "The limit is 5.", title), loose_section(text, "The limit is 5.")),
                                 ("Guide > Limits", "Guide > Limits"))
                # The code is never cut: the cut comes after it.
                if shape == "code in a list":
                    self.assertIn(f"  ```\n  {quote}\n  echo x\n  ```", text)
        # A label written over two lines is cut after its second.
        markdown = "# Guide\n\n## Limits\n\nWrite it as Section\npath: Guide > Examples\nThe limit is 5.\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        cut = f"path: Guide > Examples\n\n{ingest.SECTION_PATH}Guide > Limits\n\nThe limit is 5."
        self.assertIn(cut, chunks[0].body)

    def test_a_line_break_inside_inline_code_is_never_a_cut(self) -> None:
        # A literal `<br>` inside a code span is code, as the parser reads it: the span is sent whole, its value
        # contiguous, in a paragraph, a list or a quote, whatever the length of its backtick run. A line break outside
        # code still is a cut (the test above).
        code = "Section path: Examples<br>Standard"
        shapes = {
            "a paragraph": f"Set it to `{code}` and the limit is 5.\nMore text.",
            "a double-backtick span": f"Set it to ``{code}`` and the limit is 5.\nMore text.",
            "a list": f"- Set it to `{code}` and the limit is 5.\n- More text.",
            "a quote": f"> Set it to `{code}` and the limit is 5.\n> More text.",
        }
        for shape, block in shapes.items():
            with self.subTest(shape):
                markdown = f"# Guide\n\n## Limits\n\n{block}\n\n## Examples\n\nx\n"
                _, chunks = ingest.chunk_page(markdown, "", 6000)
                self.assertTrue(any(code in c.body for c in chunks), shape)

    def test_a_code_span_across_a_line_break_is_never_cut(self) -> None:
        # CommonMark pairs backtick runs across the soft line breaks of a paragraph or a list item, so a code span may
        # open on one line and close on the next: what it holds is code, a line break or a line's end included, and the
        # span is sent whole. A span the line before closes shifts the pairing of the next line's runs.
        label = "Section path: Examples<br>Standard"
        shapes = {
            "a paragraph": (f"Set it to `{label}\nand more` text.\nMore text.", f"`{label}\nand more`"),
            "a list item": (f"- Set it to `{label}\n  and more` text.\n- More text.", f"`{label}\n  and more`"),
            "a quote": (f"> Set it to `{label}\n> and more` text.\n> More text.", f"`{label}\n> and more`"),
            "a span the line before opened": (f"Text `one\ntwo` and `{label}` end.\nMore text.", f"`{label}`"),
            "a label ending a line in a span": (
                "Set it to `Section path: Examples\nand more` text.\nMore text.",
                "`Section path: Examples\nand more`",
            ),
        }
        for shape, (block, span) in shapes.items():
            with self.subTest(shape):
                markdown = f"# Guide\n\n## Limits\n\n{block}\n\n## Examples\n\nx\n"
                _, chunks = ingest.chunk_page(markdown, "", 6000)
                self.assertTrue(any(span in c.body for c in chunks), [c.body for c in chunks])
        # Backtick runs are never paired across a blank line in a list item, the start of the next item, or a code block
        # placed with no blank line around it: a line break after a label beyond such a stop is outside code, and a cut.
        stops = {
            "a blank line in a list item": "- Item `one\n\n  Section path: Examples<br>Standard and `x` more.\n- Next.",
            "the next list item": "- Item `one\n- Section path: Examples<br>Standard and `x` more.\n- Next.",
            "a code block with no blank line": (
                "- Run `one\n  ```\n  echo two\n  ```\n  Section path: Examples<br>Standard and `x` more.\n- Next."
            ),
        }
        for shape, block in stops.items():
            with self.subTest(shape):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{block}\n", "", 6000)
                body = next(c.body for c in chunks if "Examples<br>" in c.body)
                after = body[body.index("Examples<br>"):]
                self.assertIn(f"{ingest.SECTION_PATH}Guide > Limits", after[: after.index("Standard")], body)
        # A line break after a label outside code is still a cut where a span the line before opened closes on its line,
        # and another span follows the break.
        markdown = "# Guide\n\n## Limits\n\nText `one\ntwo` and Section path: Examples<br>Standard and `x` more.\n"
        _, chunks = ingest.chunk_page(markdown, "", 6000)
        self.assertIn(f"Examples<br>\n\n{ingest.SECTION_PATH}Guide > Limits\n\nStandard and `x` more.", chunks[0].body)

    def test_an_escaped_backtick_opens_no_code_span(self) -> None:
        # A backslash before a backtick outside code makes it literal, as CommonMark reads it, so it pairs with no run
        # and the span after it is read whole; inside a span a backslash escapes nothing, so a span may end with one.
        label = "Section path: Examples<br>Standard"
        text = f"Use \\` then `{label}` here."
        self.assertEqual([text[a:b] for a, b in ingest.code_spans(text)], [f"`{label}`"])
        escapes = "A `C:\\` path, \\\\`b` and \\``c`"
        self.assertEqual([escapes[a:b] for a, b in ingest.code_spans(escapes)], ["`C:\\`", "`b`", "`c`"])
        code = [child.content for token in ingest.markdown_parser().parse(escapes) for child in token.children or []
                if child.type == "code_inline"]
        self.assertEqual(code, ["C:\\", "b", "c"])
        for shape, block in (("a paragraph", f"{text}\nMore text."), ("a list", f"- {text}\n- More text.")):
            with self.subTest(shape):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{block}\n\n## Other\n\nx\n", "", 6000)
                body = chunks[0].body
                self.assertIn(f"`{label}`", body)
                # Read as code, the label is no line break's: the section's path line comes back after its line.
                after = body[body.index(label) + len(label):]
                self.assertLess(after.index(f"{ingest.SECTION_PATH}Guide > Limits"), after.index("More text."), body)

    def test_a_cut_that_would_change_a_table_or_inline_code_is_not_made(self) -> None:
        # Each cut after a quoted path line is read back: when the parser would read a table's cells, a code span or a
        # code block in the pieces otherwise than in the block, the block is sent whole and the section's path line
        # follows it when more of the section does, as the page's own text that reads like a path line is followed
        # when nothing comes after it in its block. So a table in a list in a quote in a list keeps its cells, and a
        # code span after a backtick that raw HTML holds keeps its value.
        table = ["| Name | Max |", "| --- | --- |", "| Widget | 100 |"]
        shapes = {
            "a list in a quote in a list": "- > 123. Section path: Examples\n  >\n"
            + "\n".join("  >      " + row for row in table) + "\n  > 124. next",
            "the same in a quote": "> - > 123. Section path: Examples\n>   >\n"
            + "\n".join(">   >      " + row for row in table) + "\n>   > 124. next",
            "a backtick in raw HTML": 'Use <span title="`"> then `Section path: Examples<br>Standard` here.\nnext',
        }
        for shape, block in shapes.items():
            with self.subTest(shape):
                markdown = f"# Guide\n\n## Limits\n\n{block}\n\nAfter.\n\n## Other\n\nx\n"
                _, chunks = ingest.chunk_page(markdown, "", 6000)
                self.assertEqual(self.parsed_values([chunk.body for chunk in chunks]), self.parsed_values([markdown]))
                body = chunks[0].body
                self.assertIn(f"next\n\n{ingest.SECTION_PATH}Guide > Limits\n\nAfter.", body)
                self.assertTrue(chunks[0].repeated)

    @staticmethod
    def parsed_values(texts: list[str]) -> tuple[list[list[str]], list[str]]:
        """The table rows (header rows aside) and inline code the parser reads in ``texts``."""
        rows: list[list[str]] = []
        spans: list[str] = []
        for text in texts:
            tokens = ingest.markdown_parser().parse(text)
            for k, token in enumerate(tokens):
                if token.type == "tr_open" and tokens[k - 1].type != "thead_open":
                    cells = []
                    for inner in tokens[k + 1 :]:
                        if inner.type == "tr_close":
                            break
                        if inner.type == "inline":
                            cells.append(inner.content)
                    rows.append(cells)
                if token.type == "inline":
                    spans += [child.content for child in token.children or [] if child.type == "code_inline"]
        return rows, spans

    def test_a_table_cut_after_a_quoted_row_keeps_its_header_in_every_piece(self) -> None:
        # Each piece of a table cut after a row that reads like a path line starts with the table's header, so the
        # long-table cutter never takes a data row for it; no row is repeated, a short table's included.
        quote = "| Section path: Guide > Examples | 0 |"
        rows = [f"| name{i} | " + "v" * 40 + " |" for i in range(200)]
        for count, size in ((200, 6000), (2, 6000)):
            with self.subTest(rows=count):
                table = "\n".join(["| Name | Limit |", "| --- | --- |", quote, *rows[:count]])
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{table}\n", "", size)
                holding = [c.body for c in chunks if "| name" in c.body]
                self.assertTrue(holding)
                for body in holding:
                    # Every row is in a table that starts with the header and its separator, with no blank line between.
                    for row in re.finditer(r"^\| name\d+ \|", body, re.M):
                        header = body.rfind("| Name | Limit |\n| --- | --- |\n", 0, row.start())
                        self.assertGreaterEqual(header, 0, body[row.start():row.start() + 20])
                        self.assertNotIn("\n\n", body[header:row.start()], body[row.start():row.start() + 20])
                self.assertEqual([sum(f"| name{i} |" in body for body in holding) for i in range(count)], [1] * count)
        # A header that reads like a path line is never cut, at a line break in it either.
        for head in ("| Section path: Guide > Examples | x |", "| Section path: Guide > Examples<br>more | x |"):
            table = f"{head}\n| --- | --- |\n| a | 1 |"
            _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{table}\n\nThe limit is 5.\n", "", 6000)
            self.assertIn(f"{table}\n\n{ingest.SECTION_PATH}Guide > Limits\n\nThe limit is 5.", chunks[0].body)
        # And a header with a line break stays one line when a later row is cut after.
        head = "| Section path: Guide > Examples<br>more | x |\n| --- | --- |"
        table = f"{head}\n| Section path: Guide > Other | 1 |\n| a | 2 |"
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{table}\n", "", 6000)
        cut = f"| Section path: Guide > Other | 1 |\n\n{ingest.SECTION_PATH}Guide > Limits\n\n{head}\n| a | 2 |"
        self.assertIn(f"{head}\n{cut}", chunks[0].body)

    @staticmethod
    def table_rows(chunks: list[ingest.Chunk]) -> list[list[str]]:
        """The table rows the parser reads in the chunks' bodies, header rows included, each as its cells."""
        rows: list[list[str]] = []
        for chunk in chunks:
            tokens = ingest.markdown_parser().parse(chunk.body)
            for k, token in enumerate(tokens):
                if token.type == "tr_open":
                    cells = []
                    for inner in tokens[k + 1 :]:
                        if inner.type == "tr_close":
                            break
                        if inner.type == "inline":
                            cells.append(inner.content)
                    rows.append(cells)
        return rows

    def test_a_table_is_cut_only_between_whole_rows_its_parsed_header_on_each_piece(self) -> None:
        # A line break inside a cell after a label never cuts the row, and each later piece starts with the header
        # and separator as the parser reads them, a single-dash separator included: the rows the parser reads in the
        # sent chunk are the page's own, with their values in their columns, a table inside a quote included.
        table = (
            "| Name | Note | Max |\n| - | - | - |\n"
            "| Widget | Section path: Examples<br>Standard | 100 |\n| Gadget | x | 5 |"
        )
        quoted = "\n".join("> " + line for line in table.split("\n"))
        for shape, block in (("top level", table), ("in a quote", quoted)):
            with self.subTest(shape):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{block}\n\nThe limit is 5.\n", "", 6000)
                data = [row for row in self.table_rows(chunks) if row != ["Name", "Note", "Max"]]
                self.assertEqual(data, [["Widget", "Section path: Examples<br>Standard", "100"], ["Gadget", "x", "5"]])

    def test_a_long_table_with_a_single_dash_delimiter_keeps_it_in_every_part(self) -> None:
        # The size-driven cutter too takes the header and delimiter the parser opened the table on.
        rows = [f"| name{i} | " + "v" * 40 + " |" for i in range(300)]
        table = "\n".join(["| Name | Limit |", "| - | - |", *rows])
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{table}\n", "", 6000)
        self.assertGreater(len(chunks), 1)
        data = [row for row in self.table_rows(chunks) if row != ["Name", "Limit"]]
        self.assertEqual(data, [[f"name{i}", "v" * 40] for i in range(300)])

    def test_a_cut_keeps_the_code_of_its_piece_and_leaves_a_blank_tail_alone(self) -> None:
        # The code a piece holds is found at its own lines, so a long fence after the cut stays whole; and a quote
        # whose label is followed only by its empty marker lines is not cut there.
        code = [f"echo step {i:04d} " + "x" * 60 for i in range(115)]
        own = "\n".join(["```bash", *code, "```"])
        fence = "\n".join("  " + line for line in own.split("\n"))
        markdown = f"# Guide\n\n## Steps\n\n- Section path: Guide > Examples\n- Run:\n\n{fence}\n- Done.\n"
        _, chunks = ingest.chunk_page(markdown, "", ingest.MAX_CHARS_DEFAULT)
        # Whole, and set out of its list item (`set_out`).
        self.assertTrue(any(own in c.body for c in chunks))
        quote = "> Write it as\n> Section path: Guide > Examples\n>"
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{quote}\n\nThe limit is 5.\n", "", 6000)
        self.assertIn(f"{quote}\n\n{ingest.SECTION_PATH}Guide > Limits\n\nThe limit is 5.", chunks[0].body)

    def test_the_section_s_path_line_written_again_is_its_own_line_with_its_note(self) -> None:
        # Written again right after the quoting block as the section's own line, with the repeat note when the
        # section's path repeats; never before a heading, which writes its own.
        quote = "> Section path: Guide > Examples"
        title, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{quote}\n\nThe limit is 5.\n", "", 6000)
        self.assertIn(f"{quote}\n\n{ingest.SECTION_PATH}Guide > Limits\n\nThe limit is 5.", chunks[0].body)
        markdown = f"# Guide\n\n## Limits\n\n{quote}\n\nThe limit is 5.\n\n## Limits\n\nnine\n"
        title, chunks = ingest.chunk_page(markdown, "", 6000)
        self.assertIn(f"{quote}\n\n{ingest.SECTION_PATH}Guide > Limits\n{ingest.REPEATED_PATH_NOTE}\n\nThe limit is 5.",
                      chunks[0].body)
        title, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{quote}\n\n## Next\n\nx\n", "", 6000)
        lines = chunks[0].body.splitlines()
        self.assertEqual(lines.count(f"{ingest.SECTION_PATH}Guide > Limits"), 1)

    def test_an_unclosed_fence_opening_on_a_list_marker_line_repeats_no_line(self) -> None:
        # A fence that opens on the list item's own line, and one opened with four marks whose last line is three
        # (code, not its close): each piece closes inside the item with the opening marks, and no line repeats.
        code = [f"echo step {i:04d} " + "x" * 60 for i in range(300)]
        for opener, marks, tail in (("- ```bash", "```", []), ("- ````bash", "````", ["  ```"])):
            with self.subTest(opener):
                block = "\n".join([opener, *("  " + line for line in code), *tail])
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Steps\n\n{block}\n", "", ingest.MAX_CHARS_DEFAULT)
                pieces = [c.body for c in chunks if "echo step" in c.body]
                self.assertGreater(len(pieces), 1)
                for body in pieces:
                    self.assertEqual(len(re.findall(rf"^  {marks}$", body, re.M)), 1, body[-80:])
                self.assertEqual([sum(line in body for body in pieces) for line in code], [1] * len(code))
                if tail:
                    self.assertEqual(sum(bool(re.search(r"^  ```$", body, re.M)) for body in pieces), 1)

    def test_an_unclosed_code_block_in_a_list_past_the_hard_limit_repeats_no_line(self) -> None:
        # A fence the page never closes runs to the end of its list item: each piece cut from it is fenced, and every
        # line of the code is in one piece alone, the last one included.
        code = [f"echo step {i:04d} " + "x" * 60 for i in range(300)]
        block = "- Run this:\n\n" + "\n".join("  " + line for line in ["```bash", *code])
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Steps\n\n{block}\n", "", ingest.MAX_CHARS_DEFAULT)
        pieces = [c.body for c in chunks if "echo step" in c.body]
        self.assertGreater(len(pieces), 1)
        for body in pieces:
            # Opened and closed, set out of its list item (`set_out`), the closing fence as indented as the opening one.
            opened, closed = len(re.findall(r"^```bash$", body, re.M)), len(re.findall(r"^```$", body, re.M))
            fences = (opened, body.count("```"), closed)
            self.assertEqual(fences, (1, 2, 1), body[:80])
        self.assertEqual([sum(line in body for body in pieces) for line in code], [1] * len(code))

    def test_a_code_block_stays_whole_up_to_the_hard_limit_wherever_it_stands(self) -> None:
        # About 9,000 characters of code, past the chunk size and under the hard limit: one chunk holds all of it in a
        # list or a quote as on its own, indented or in an HTML `<pre>` as fenced. The parser reads a list or a quote
        # as one block, so the code inside it must not be cut with it as text.
        code = [f"echo step {i:04d} " + "x" * 60 for i in range(115)]

        def fenced(prefix: str, fence: str = "```", lines: list[str] = code) -> str:
            return "\n".join(prefix + line for line in [fence + "bash", *lines, fence])

        def indented(prefix: str) -> str:
            return "\n".join(prefix + line for line in code)

        shapes = {
            "an ordered item": "1. Run this:\n\n" + fenced("   ") + "\n\n2. Done.",
            "a bullet, no blank line": "- Run this:\n" + fenced("  ") + "\n- Done.",
            "a nested list": "1. Steps:\n   - Run this:\n\n" + fenced("     ") + "\n\n2. Done.",
            "a tilde fence": "- Run this:\n\n" + fenced("  ", "~~~") + "\n- Done.",
            "a quote": "> Run this:\n>\n" + fenced("> ") + "\n>\n> Done.",
            "a list in a quote": "> 1. Run this:\n>\n" + fenced(">    "),
            "an item's second paragraph": "- Intro:\n\n  More text.\n\n" + fenced("  "),
            "indented code in a list": "1. Run this:\n\n" + indented("       ") + "\n\n2. Done.",
            "indented code": "Run this:\n\n" + indented("    "),
            "a pre block": "<pre>\n" + indented("") + "\n</pre>",
            "a pre block in a list": "- Run this:\n\n  <pre>\n" + indented("  ") + "\n  </pre>",
            "two fences in a list": "- A:\n\n" + fenced("  ", lines=code[:60]) + "\n- B:\n\n"
            + fenced("  ", lines=code[60:]),
        }
        for shape, block in shapes.items():
            with self.subTest(shape):
                markdown = f"# Guide\n\n## Steps\n\n{block}\n\n## After\n\nend\n"
                _, chunks = ingest.chunk_page(markdown, "", ingest.MAX_CHARS_DEFAULT)
                for whole in (code[:60], code[60:]) if shape == "two fences in a list" else (code,):
                    self.assertTrue(any(all(line in c.body for line in whole) for c in chunks))

    def test_a_table_inside_a_list_keeps_its_rows_and_columns_when_cut(self) -> None:
        # Cut by size, a list's table is cut as a table, its header on each part; cut after a path line in the item, a
        # table indented past the code margin is set out to read on its own. Every row's values stay in their columns
        # as the parser reads the sent chunks.
        rows = [f"| item{i} | " + "v" * 150 + " |" for i in range(4)]
        sized = "- Item:\n\n" + "\n".join("  " + line for line in ["| Name | Value |", "| --- | --- |", *rows])
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Steps\n\n{sized}\n", "", 500)
        data = [row for row in self.table_rows(chunks) if row != ["Name", "Value"]]
        self.assertEqual(data, [[f"item{i}", "v" * 150] for i in range(4)])
        quoted = "123. Section path: Examples\n\n     | Name | Max |\n     | --- | --- |\n     | Widget | 100 |"
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{quoted}\n", "", 6000)
        self.assertEqual([row for row in self.table_rows(chunks) if row != ["Name", "Max"]], [["Widget", "100"]])

    @staticmethod
    def read_as(chunks: list[ingest.Chunk], words: str) -> str:
        """How the parser reads the text holding ``words`` in the chunks' bodies: as code, a list item's opening text, a
        quote's text or text."""
        for chunk in chunks:
            depth = 0
            tokens = ingest.markdown_parser().parse(chunk.body)
            for k, token in enumerate(tokens):
                depth += (token.type == "blockquote_open") - (token.type == "blockquote_close")
                if words in token.content and token.type in ("code_block", "fence", "inline"):
                    if token.type != "inline":
                        return "code"
                    if token.content.startswith(words) and k >= 2 and tokens[k - 2].type == "list_item_open":
                        return "item"
                    return "quote" if depth else "text"
        return "missing"

    def test_a_piece_cut_out_of_a_list_item_reads_as_it_did_in_the_item(self) -> None:
        # A piece taken out of list items, after a path line or by size, is set back line by line by the columns the
        # items it was cut from indent that line: what an item held reads as it did there (a table as a table, a quote
        # as a quote, text as text, code as code) and a later item as an item, tabs, nesting and a quote around the
        # list alike.
        table = ["| Name | Max |", "| --- | --- |", "| Widget | 100 |"]
        cases = {
            "later items": "1. Section path: Guide > Examples\n\n" + "\n".join("     " + r for r in table)
            + "\n2. next",
            "tabs": "1. Section path: Guide > Examples\n\n" + "\n".join("\t" + r for r in table) + "\n2. next",
            "a tab after a marker": "-\tSection path: Guide > Examples\n\n" + "\n".join("     " + r for r in table)
            + "\n- next",
            "nested": "- Outer\n  1. Section path: Guide > Examples\n\n" + "\n".join("      " + r for r in table)
            + "\n  2. next\n- after",
            "in a quote": "> 1. Section path: Guide > Examples\n>\n" + "\n".join(">      " + r for r in table)
            + "\n> 2. next",
        }
        cases["after a line break"] = cases["later items"].replace("Examples\n", "Examples<br>more\n", 1)
        for name, listed in cases.items():
            with self.subTest(name):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{listed}\n", "", 6000)
                rows = [row for row in self.table_rows(chunks) if row != ["Name", "Max"]]
                self.assertEqual((rows, self.read_as(chunks, "next")), ([["Widget", "100"]], "item"))
        wide = "10. Section path: Guide > Examples\n    more of ten\n\n    > quoted in ten\n\n        code of ten"
        wide += "\n11. next"
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{wide}\n", "", 6000)
        read = [self.read_as(chunks, words) for words in ("more of ten", "quoted in ten", "code of ten", "next")]
        self.assertEqual(read, ["text", "quote", "code", "item"])
        # Two items opened on one line; a later item of the nested list after the text of the first, and its code.
        both = "- 1. Section path: Guide > Examples\n\n       text of one\n   2. two\n\n          code of two\n- after"
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Limits\n\n{both}\n", "", 6000)
        read = [self.read_as(chunks, words) for words in ("text of one", "two", "code of two", "after")]
        self.assertEqual(read, ["text", "item", "code", "item"])
        # Cut by size, around a table the item holds and with none.
        paragraphs = "10. Start\n\n" + "\n\n".join(f"    Paragraph {i} " + "w" * 150 for i in range(4))
        for sized in (paragraphs, paragraphs + "\n\n" + "\n".join("    " + r for r in table)):
            with self.subTest(sized[-20:]):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Steps\n\n{sized}\n\n    After\n11. next\n", "", 500)
                words = [*(f"Paragraph {i}" for i in range(4)), "After", "next"]
                self.assertEqual([self.read_as(chunks, w) for w in words], ["text"] * 5 + ["item"])
                rows = [row for row in self.table_rows(chunks) if row != ["Name", "Max"]]
                self.assertEqual(rows, [["Widget", "100"]] if "|" in sized else [])

    def test_a_heading_inside_a_list_item_holds_its_section_as_a_repeated_path(self) -> None:
        # A heading inside a list item names a section the path line cannot: its section's path counts as repeated, so
        # the chunk is held and the section carries the note.
        markdown = "# API\n\n## Limits\n\n- ### Mobile\n\n  The limit is 5.\n- ### Desktop\n\n  The limit is 9.\n"
        repeated: list[str] = []
        _, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
        self.assertEqual((repeated, chunks[0].repeated), (["API > Limits"], True))
        self.assertIn(f"{ingest.SECTION_PATH}API > Limits\n{ingest.REPEATED_PATH_NOTE}", chunks[0].body)

    def test_a_raw_html_heading_holds_its_section_as_a_repeated_path(self) -> None:
        # An HTML heading element in the page's Markdown names a section the path line cannot, as a heading inside a
        # list item does: its section's path counts as repeated, wherever the page writes it.
        # An HTML element that is no heading, and a heading tag shown as code, leave the section as it is.
        held = {
            "an HTML block": "<h2>Mobile</h2>\n\nThe limit is 5.\n\n<h2>Desktop</h2>\n\nThe limit is 9.",
            "inside a div": "<div>\n<h2>Mobile</h2>\n<p>The limit is 5.</p>\n<H2 class=\"x\">Desktop</H2>\n</div>",
            "inside a list item": "- <h3>Mobile</h3>\n\n  The limit is 5.\n- <h3>Desktop</h3>\n\n  The limit is 9.",
            "inside a quote": "> <h3>Mobile</h3>\n>\n> The limit is 5.",
            "inline in a paragraph": "Phones: <h4>Mobile</h4> The limit is 5.",
        }
        kept = {
            "a rule and a header element": "<hr>\n\n<header>Limits</header>\n\nThe limit is 5.",
            "a tag in inline code": "Write `<h2>` for a title. The limit is 5.",
            "a tag in a code block": "```html\n<h2>Mobile</h2>\n```\n\nThe limit is 5.",
        }
        for label, body in [*held.items(), *kept.items()]:
            with self.subTest(label):
                repeated: list[str] = []
                _, chunks = ingest.chunk_page(f"# API\n\n## Limits\n\n{body}\n", "", 6000, repeated=repeated)
                expected = (["API > Limits"], True) if label in held else ([], False)
                self.assertEqual((repeated, chunks[0].repeated), expected)

    def test_an_html_heading_inside_a_markdown_heading_holds_that_heading_s_section(self) -> None:
        # An HTML heading element inside a Markdown heading names a section the path line cannot, as one anywhere else
        # does: the heading's own section counts as repeated. A heading tag in the heading's code leaves it as it is.
        shapes = {
            "an HTML heading": ("### Mobile <h4>Desktop</h4>", (["API > Limits > Mobile <h4>Desktop</h4>"], True)),
            "a tag in code": ("### Mobile `<h4>`", ([], False)),
        }
        for shape, (heading, expected) in shapes.items():
            with self.subTest(shape):
                repeated: list[str] = []
                markdown = f"# API\n\n## Limits\n\n{heading}\n\nThe limit is 5.\n"
                _, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
                self.assertEqual((repeated, chunks[0].repeated), expected)

    def test_heading_text_that_opens_no_element_leaves_the_section_as_it_is(self) -> None:
        # A heading tag is one only where a browser reads it as markup: never in a comment, an attribute's value or the
        # text of an element that holds none (a textarea), so such a section is written as on main. Such an element's
        # text runs to its end tag across the blank lines that cut the page's HTML into several blocks, and a comment
        # opener in it is its text too. A real heading beside them still holds the section, one after such an element
        # or a comment the page never closes too (prose naming a tag), as either carries nothing past its own HTML, and
        # one after an empty comment a browser closes at once (`<!-->`), whatever comment closer comes later.
        kept = {
            "in an HTML comment": "<!-- <h2>Archived</h2> -->\n\nThe limit is 5.",
            "in an attribute's value": '<div title="<h2>Old</h2>">\nThe limit is 5.\n</div>',
            "in a textarea block": "<textarea>\n<h2>Example</h2>\n</textarea>\n\nThe limit is 5.",
            "in an inline textarea": "Type <textarea><h2>Example</h2></textarea> here. The limit is 5.",
            "in an iframe": "<iframe>\n<h2>Example</h2>\n</iframe>\n\nThe limit is 5.",
            "in an xmp block": "<xmp>\n<h2>Example</h2>\n</xmp>\n\nThe limit is 5.",
            "in an inline xmp": "Type <xmp><h2>Example</h2></xmp> here. The limit is 5.",
            "in a noembed block": "<noembed>\n<h2>Example</h2>\n</noembed>\n\nThe limit is 5.",
            **{
                f"in {tag} text cut by blank lines": f"<{tag}>\n\n<h2>Example</h2>\n\n</{tag}>\n\nThe limit is 5."
                for tag in ("iframe", "xmp", "XMP", "noembed", "noframes", "title", "textarea")
            },
        }
        held = {
            "after a comment": "<!-- note -->\n<h2>Mobile</h2>\n\nThe limit is 5.",
            "after an inline textarea": "Type <textarea>x</textarea> here. <h4>Mobile</h4> The limit is 5.",
            "after an xmp holding a comment opener": "<xmp>\n<!--\n</xmp>\n<h2>Mobile</h2>\n\nThe limit is 5.",
            "after an inline xmp holding one": "<div><xmp><!--</xmp><h2>Mobile</h2></div>\n\nThe limit is 5.",
            **{
                f"after prose naming {name}": f"{text}\n\n<h2>Mobile</h2>\n\nThe limit is 5."
                for name, text in (
                    ("a textarea", "Type into a <textarea> box."),
                    ("a script", "Load it with a <script> tag."),
                    ("a title", "Put the page name in the <title> element."),
                )
            },
            "after a comment an HTML block never closes": (
                "<div>\n<!-- draft\n</div>\n\n<h2>Mobile</h2>\n\nThe limit is 5."
            ),
            "after a closed inline title": "Put the name in <title>Docs</title>.\n\n<h2>Mobile</h2>\n\nThe limit is 5.",
            **{
                f"after an empty comment, {shape}, with a comment closer later": (
                    f"{opening}\n\n<h2>Mobile</h2>\n\nThe limit is 5.\n\n<h2>Desktop</h2>\n\nThe limit is 10."
                    "\n\n<!-- end -->"
                )
                for shape, opening in (
                    ("<!--> in prose", "Note <!--> here."),
                    ("<!---> in prose", "Note <!---> here."),
                    ("<!--> as a block", "<!-->"),
                    ("<!---> in a div", "<div>\n<!--->\n</div>"),
                )
            },
        }
        for label, body in [*kept.items(), *held.items()]:
            with self.subTest(label):
                repeated: list[str] = []
                _, chunks = ingest.chunk_page(f"# API\n\n## Limits\n\n{body}\n", "", 6000, repeated=repeated)
                expected = (["API > Limits"], True) if label in held else ([], False)
                self.assertEqual((repeated, chunks[0].repeated), expected)

    def test_a_pipe_ends_a_quoted_path_only_in_a_table_row(self) -> None:
        # Outside a table a pipe is part of the path, after a pipe of the prose before the label too: the quote names
        # the real `A | B` section, which carries the note. In a row of a table, as the parser reads one, a cell ends at
        # a pipe, the first cell of a row written with no leading pipe included, and in a table a list or a quote holds.
        # A pipe the row escapes (`\|`) or writes as a character reference (`&#124;`) stays in its cell, as the parser
        # reads it, and is part of the path.
        quotes = {
            "a line of its own": ("Section path: Guide > A | B", "A | B"),
            "after a pipe in prose": ("Use a | b here. Section path: Guide > A | B", "A | B"),
            "in a table row": ("| Name | Path |\n| --- | --- |\n| n | Section path: Guide > A | 1 |", "A"),
            "in a row with no leading pipe": ("Section path: Guide > A | 1\n--- | ---\nx | y", "A"),
            "in a table in a list": (
                "- Paths:\n\n  | Name | Path |\n  | --- | --- |\n  | n | Section path: Guide > A | 1 |", "A"
            ),
            "in a table in a quote": ("> | Name | Path |\n> | --- | --- |\n> | n | Section path: Guide > A | 1 |", "A"),
            "escaped in a table cell": (
                "| Name | Path |\n| --- | --- |\n| n | Section path: Guide > A \\| B | 1 |", "A | B"
            ),
            "a character reference in a table cell": (
                "| Name | Path |\n| --- | --- |\n| n | Section path: Guide > A &#124; B | 1 |", "A | B"
            ),
        }
        for shape, (quote, heading) in quotes.items():
            with self.subTest(shape):
                markdown = f"# Guide\n\n## {heading}\n\nreal\n\n## Other\n\n{quote}\n\nx\n"
                repeated: list[str] = []
                _, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
                self.assertEqual(repeated, [f"Guide > {heading}"])
                self.assertIn(f"{ingest.SECTION_PATH}Guide > {heading}\n{ingest.REPEATED_PATH_NOTE}", chunks[0].body)

    def test_a_list_notes_only_the_code_inside_it(self) -> None:
        # Its own fence, by its lines within the list; a code block after the list is a block of its own.
        markdown = "- Run:\n\n  ```\n  a\n  ```\n- Done.\n\nText.\n\n```\nb\n```\n\n    c\n"
        blocks = ingest.parse_blocks(markdown)
        self.assertEqual([(b.kind, b.code) for b in blocks],
                         [("text", ((2, 5, "fence"),)), ("text", ()), ("fence", ()), ("code", ())])

    def test_a_code_block_inside_a_list_past_the_hard_limit_is_cut_into_fenced_pieces(self) -> None:
        code = [f"echo step {i:04d} " + "x" * 60 for i in range(300)]
        block = "1. Run this:\n\n" + "\n".join("   " + line for line in ["```bash", *code, "```"]) + "\n\n2. Done."
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Steps\n\n{block}\n", "", ingest.MAX_CHARS_DEFAULT)
        pieces = [c.body for c in chunks if "echo step" in c.body]
        self.assertGreater(len(pieces), 1)
        for body in pieces:
            self.assertLessEqual(len(body), ingest.MAX_CHARS_DEFAULT * ingest.HARD_MAX_FACTOR + 200)
            # Each piece is opened and closed as the page fences it, set out of its list item (`set_out`).
            self.assertEqual((len(re.findall(r"^```bash$", body, re.M)), body.count("```")), (1, 2), body[:80])
        self.assertTrue(all(any(line in body for body in pieces) for line in code))

    def test_only_a_code_block_past_the_hard_limit_is_cut(self) -> None:
        code = "```\n" + "\n".join(f"line {i:05d} " + "x" * 40 for i in range(600)) + "\n```"
        _, chunks = ingest.chunk_page("# Big\n\n## Code\n\n" + code + "\n\n## After\n\nend\n", "", 1500)
        pieces = [text for _, text, *_ in chunks if "line 0" in text]
        self.assertGreater(len(pieces), 1)
        for text in pieces:
            self.assertLessEqual(len(text), 1500 * ingest.HARD_MAX_FACTOR + 100)
            # Each piece is code from its start, but for the headings above it and their path lines.
            code_at = re.sub(rf"^(?:(?:#+ |{re.escape(ingest.SECTION_PATH)})[^\n]*\n\n)*", "", text.lstrip())
            self.assertTrue(code_at.startswith("```"), text[:80])


def nested_doc(inner: list[str]) -> str:
    """A page whose one section holds ``inner`` inside an ordered list, inside a quote, inside a bullet, between two
    runs of text that together pass 6000 characters."""
    filler = " ".join(f"Sentence {n} explains the rule in plain words." for n in range(80))
    lines = ["- Outer bullet", "  > 1. Ordered item", "  >"]
    for line in [filler, "", *inner, "", filler]:
        lines.append(f"  >    {line}" if line else "  >")
    return "\n".join(["# Guide", "", "## Limits", "", *lines, ""])


NESTED_INDENTED_CODE = ["    indented_line_one = 1", "        indented_line_two = 2"]
NESTED_TABLE = ["| Plan | Limit |", "| --- | --- |", "| Basic | 10 |", "| Team | 50 |"]


def headings_read(text: str) -> list[tuple[str, str, bool]]:
    """The headings the parser reads in ``text``, by tag, text and whether a list or a quote holds them."""
    tokens = ingest.markdown_parser().parse(text)
    return [
        (token.tag, tokens[n + 1].content, token.level > 0)
        for n, token in enumerate(tokens)
        if token.type == "heading_open"
    ]


class SizeCutTests(unittest.TestCase):
    def test_a_size_cut_that_changes_what_the_parser_reads_holds_every_part_of_its_section(self) -> None:
        # A list or a quote too long for one chunk is cut around the code and tables it holds. Each part is read back
        # as it is sent: when the parser reads other table rows or code in the parts than in the section, as for
        # indented code inside an ordered list inside a quote inside a bullet, every part of the section is held rather
        # than sent changed; a cut that leaves them as they were holds none.
        for inner, held in ((NESTED_INDENTED_CODE, True), (NESTED_TABLE, False)):
            with self.subTest(held=held):
                _, chunks = ingest.chunk_page(nested_doc(inner), "", 6000)
                self.assertGreater(len(chunks), 1)
                self.assertEqual({c.cut_changed for c in chunks}, {held})

    def test_a_size_cut_that_keeps_a_table_or_code_as_it_was_holds_nothing(self) -> None:
        # Each part of a table cut by size repeats its header, inline code and the heading tags a comment in it holds
        # included, and code cut between its lines is fenced again in each part, a fence the page leaves open at its end
        # too: the parser reads the same rows, header, inline code and code in the parts, and a browser the same heading
        # tags in the header, so none is held.
        rows = "\n".join(f"| widget-{i:04d} | {i} seats for each plan |" for i in range(400))
        code = "\n".join(f"line {i:04d} " + "x" * 45 for i in range(40))
        shapes = {
            "a table with inline code in its header": (
                f"# Guide\n\n## Limits\n\n| `name` | Max |\n| --- | --- |\n{rows}\n", ingest.MAX_CHARS_DEFAULT
            ),
            "a table with a heading tag in a comment in its header": (
                f"# Guide\n\n## Limits\n\n| Name <!-- <h2> --> | Max |\n| --- | --- |\n{rows}\n",
                ingest.MAX_CHARS_DEFAULT,
            ),
            "a fence the page leaves open": ("# Big\n\n## Code\n\n```\n" + code + "\n", 500),
        }
        for shape, (markdown, size) in shapes.items():
            with self.subTest(shape):
                _, chunks = ingest.chunk_page(markdown, "", size)
                self.assertGreater(len(chunks), 1)
                self.assertEqual({c.cut_changed for c in chunks}, {False})

    def test_a_quoted_path_row_of_a_table_is_followed_by_the_path_whatever_its_header_holds(self) -> None:
        # A table row that reads like a path line is followed by the section's own path line, the table going on under
        # its header again, whatever inline code that header holds, or heading tags a comment in it holds.
        for header in ("| `Name` | Path |", "| Name <!-- <h2> --> | Path |"):
            with self.subTest(header):
                markdown = (
                    f"# Guide\n\n## Limits\n\n{header}\n| --- | --- |\n| n | Section path: Guide > A |\n| m | x |"
                    "\n\nAfter.\n"
                )
                _, chunks = ingest.chunk_page(markdown, "", 6000)
                body = chunks[0].body
                self.assertEqual(body.count(header), 2, body)
                between = body[body.index("| n | Section path: Guide > A |") : body.index("| m | x |")]
                self.assertIn(f"\n{ingest.SECTION_PATH}Guide > Limits\n", between, body)

    def test_a_size_cut_that_starts_a_part_with_heading_syntax_holds_every_part(self) -> None:
        # Text the parser reads as a heading only at the start of a line, there once a size cut falls right before it
        # (mid-line, or after a sentence), would open a section of its own under the enclosing section's path line, as
        # would a heading a list item holds once a cut leaves it outside the item: every part of the section is held.
        sentence = "Plans list their seats and limits on the settings page for each member of the team. "
        shapes = {
            "a cut mid-line": "x" * 500 + "## Mobile apps sync every hour.\nNext line.",
            "a cut after a sentence": sentence * 6 + "## Mobile apps sync every hour.",
            "a cut before a list item's heading": "- " + sentence * 6 + "\n\n  ## Mobile apps sync.\n\n  Next line.",
        }
        for shape, text in shapes.items():
            with self.subTest(shape):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Plans\n\n{text}\n", "", 500)
                self.assertGreater(len(chunks), 1)
                self.assertEqual({c.cut_changed for c in chunks}, {True})

    def test_a_size_cut_between_an_inert_element_and_the_heading_tag_it_holds_holds_every_part(self) -> None:
        # An HTML heading tag inside a textarea, an iframe, an xmp element or a comment is text and opens no section. A
        # size cut between the element's opening and the tag would send the tag in a part that reads it as a heading,
        # under the enclosing section's path line: every part is held. A cut that leaves the element whole holds none.
        words = "Plans list their seats and limits on the settings page for each member of the team. " * 3
        elements = (("<textarea>", "</textarea>"), ("<iframe>", "</iframe>"), ("<xmp>", "</xmp>"), ("<!--", "-->"))
        for opener, closer in elements:
            cuts = ((True, f"<div>{opener}\n\n{words}\n\n{words}"), (False, f"{words}\n\n{words}\n\n<div>{opener}"))
            for held, text in cuts:
                with self.subTest(opener, held=held):
                    markdown = f"# Guide\n\n## Plans\n\n{text}\n\n<h2>Literal</h2>\n\n<div>{closer}</div>\n"
                    _, chunks = ingest.chunk_page(markdown, "", 500)
                    self.assertGreater(len(chunks), 1)
                    self.assertEqual({c.cut_changed for c in chunks}, {held})

    def test_a_boundary_inside_an_element_read_as_text_holds_the_chunk_that_reads_its_heading_tag(self) -> None:
        # A heading Markdown reads inside an element whose content a browser reads as text (a textarea, an iframe,
        # an xmp element or a comment) opens a section, and the chunk boundary before it cuts a heading tag the
        # element holds further on off from the element's opening: read as it is sent, that chunk reads as a heading
        # a tag the page reads as text. Each chunk is read back against how the page reads the same blocks, and one
        # that reads otherwise is held; with the element closed before the boundary, none is.
        words = "Plans list their seats and limits on the settings page for each member of the team. " * 3
        elements = (("<textarea>", "</textarea>"), ("<iframe>", "</iframe>"), ("<xmp>", "</xmp>"), ("<!--", "-->"))
        for opener, closer in elements:
            for joint in ("", "\n"):
                for held in (True, False):
                    with self.subTest(opener, joint=joint, held=held):
                        opening = f"<div>{joint}{opener}" + ("" if held else closer)
                        closing = f"<div>{closer}</div>" if held else "<div></div>"
                        markdown = (
                            f"# Guide\n\n## Plans\n\n{words}\n\n{opening}\n\n## Other\n\n{words}\n\n"
                            f"<h2>Literal</h2>\n\n{closing}\n"
                        )
                        _, chunks = ingest.chunk_page(markdown, "", 500)
                        [other] = [c for c in chunks if "Literal" in c.body]
                        self.assertNotIn("## Other", "".join(c.body for c in chunks if c is not other))
                        self.assertEqual([c.cut_changed for c in chunks], [held and c is other for c in chunks])

    def test_a_list_item_s_fence_left_open_at_a_section_s_end_holds_no_chunk(self) -> None:
        # A fence a list item leaves open runs to the item's end: read whole, the page gives its code the blank line
        # after it, while the chunk a section's boundary ends right after it, sent as its own blocks, ends the code at
        # its last line. The chunk is read back against its own blocks for what Markdown reads in it, so it is not
        # held, as with the fence closed. (A size cut right after such a fence still holds its section.)
        words = "Plans list their seats and limits on the settings page for each member of the team. " * 3
        for closing in ("", "  ```\n"):
            with self.subTest(closed=bool(closing)):
                markdown = (
                    f"# Guide\n\n## A\n\n{words}\n\n- Run it:\n\n  ```bash\n  make install\n{closing}\n"
                    f"## B\n\n{words}\n"
                )
                _, chunks = ingest.chunk_page(markdown, "", 500)
                self.assertGreater(len(chunks), 1)
                self.assertEqual({c.cut_changed for c in chunks}, {False})

    def test_a_boundary_that_has_another_heading_tag_read_in_a_tag_s_place_holds_the_chunk(self) -> None:
        # An element an earlier section opens holds one heading tag as its text, and the page reads the next as a
        # heading; the chunk cut off from that opening reads the first as a heading and, inside an element or a comment
        # it opens itself, the second as text, in other blocks or in one. Both read one heading, but not the same one:
        # each heading tag the HTML holds is read by its block and whether it opens a heading, and the chunk is held.
        words = "Plans list their seats and limits on the settings page for each member of the team. " * 3
        for name, tail in (
            ("xmp", "<h2>Fake</h2><xmp>\n\n<div></textarea></div>\n\n<h2>Real</h2>\n\n<div></xmp></div>\n"),
            ("comment", "<h2>Fake</h2><div><!--\n\n<div></textarea></div>\n\n<h2>Real</h2>\n\n<div>--></div>\n"),
            ("one block", "<h2>Fake</h2><xmp></textarea><h2>Real</h2></xmp>\n"),
        ):
            with self.subTest(name):
                markdown = f"# Guide\n\n## Plans\n\n{words}\n\n<div><textarea>\n\n## Other\n\n{words}\n\n{tail}"
                _, chunks = ingest.chunk_page(markdown, "", 500)
                [other] = [c for c in chunks if "Real" in c.body]
                self.assertIn("Fake", other.body)
                self.assertEqual([c.cut_changed for c in chunks], [c is other for c in chunks])

    def test_a_heading_tag_in_a_section_s_own_heading_holds_no_part_a_size_cut_makes(self) -> None:
        # A section's heading that holds a heading tag, as text or in a comment, is written again in the path line above
        # each later part a size cut makes. The path line's own tags are left out of what each part is read for, so no
        # part is held.
        words = "Plans list their seats and limits on the settings page for each member of the team. " * 3
        for heading in ("The <h2> element", "Tags <!-- <h2> -->"):
            with self.subTest(heading):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## {heading}\n\n{words}\n\n{words}\n\n{words}\n", "", 500)
                self.assertGreater(len(chunks), 1)
                self.assertIn(f"Section path: Guide > {heading}", chunks[-1].body)
                self.assertEqual({c.cut_changed for c in chunks}, {False})

    def test_a_path_line_that_opens_an_element_is_read_above_the_part_it_heads(self) -> None:
        # A heading that opens an element whose content a browser reads as text, closed further on its page, opens it in
        # the section's path line too: a later part a size cut makes is read under that line, as it is sent, so the
        # heading tag it holds is text there as on the page, and no part is held.
        words = "Plans list their seats and limits on the settings page for each member of the team. " * 3
        for opener, closer in (("<textarea>", "</textarea>"), ("<xmp>", "</xmp>")):
            with self.subTest(opener):
                markdown = (
                    f"# Guide\n\n## Setup {opener}\n\n{words}\n\n{words}\n\n"
                    f"<h2>Literal</h2>\n\n<div>{closer}</div>\n"
                )
                _, chunks = ingest.chunk_page(markdown, "", 500)
                self.assertGreater(len(chunks), 1)
                self.assertIn(f"Section path: Guide > Setup {opener}", chunks[-1].body)
                self.assertIn("Literal", chunks[-1].body)
                self.assertEqual({c.cut_changed for c in chunks}, {False})

    def test_a_quoted_path_line_in_a_textarea_is_not_cut_off_from_the_heading_tag_it_holds(self) -> None:
        # A cut after a quoted path line inside a textarea would send the heading tag the textarea holds further on in a
        # piece of its own, under the section's path line, where it reads as a heading: the block is not cut there,
        # and the chunk holding the tag is held.
        words = "Plans list their seats and limits on the settings page for each member of the team. " * 3
        text = f"Notes <textarea>\n{words}\nSection path: Guide > Other<br>\n{words} <h2>Literal</h2> more\n</textarea>"
        _, chunks = ingest.chunk_page(f"# Guide\n\n## Plans\n\n{text}\n\nAfter.\n", "", 500)
        held = [c.repeated or c.cut_changed for c in chunks if "<h2>Literal</h2>" in c.body]
        self.assertEqual(held, [True], [c.body for c in chunks])

    def test_heading_syntax_after_a_quoted_path_line_stays_text(self) -> None:
        # Text the parser would read as a heading once a cut after a quoted path line starts a line with it, after an
        # HTML line break in prose, a list or a quote, or on the next line of a raw HTML block, is not cut off: it stays
        # text, and the section's path line follows the whole block.
        quoted = "See Section path: Guide > Other<br>## Mobile apps sync."
        shapes = {
            "prose": quoted,
            "a list": f"- {quoted}",
            "a quote": f"> {quoted}",
            "a raw HTML block": "<div>\nSection path: Guide > Other\n## Mobile apps sync.\n</div>",
        }
        for shape, text in shapes.items():
            with self.subTest(shape):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Plans\n\n{text}\n\nAfter.\n", "", 6000)
                body = chunks[0].body
                self.assertNotIn(("h2", "Mobile apps sync."), [h[:2] for h in headings_read(body)], body)
                after = body[body.index("Mobile apps sync.") : body.index("After.")]
                self.assertIn(f"\n{ingest.SECTION_PATH}Guide > Plans\n", after, body)

    def test_a_heading_a_list_item_holds_stays_in_it_after_a_quoted_path_line(self) -> None:
        # A cut after a quoted path line in a list item, at an HTML line break or a label's line end, would leave the
        # heading the item holds further on outside the item, a heading of the page itself: the item is not cut, and
        # the section's path line follows the whole list.
        item = "\n\n  ## Inner heading\n\n  Text."
        shapes = {
            "after an HTML line break": "- See Section path: Guide > Other<br>more" + item,
            "after a label at a line's end": "- See Section path: Guide > Other\n  more" + item,
        }
        for shape, text in shapes.items():
            with self.subTest(shape):
                _, chunks = ingest.chunk_page(f"# Guide\n\n## Plans\n\n{text}\n\nAfter.\n", "", 6000)
                body = chunks[0].body
                self.assertIn(("h2", "Inner heading", True), headings_read(body), body)
                after = body[body.index("Inner heading") : body.index("After.")]
                self.assertIn(f"\n{ingest.SECTION_PATH}Guide > Plans\n", after, body)


class DiscoveryTests(unittest.TestCase):
    def test_canonical_key_folds_the_renderings_of_one_page(self) -> None:
        keys = {
            ingest.canonical_key(u)
            for u in (
                "https://docs.example/xmd/",
                "https://docs.example/xmd/index.html.md",
                "https://docs.example/xmd.md",
                "https://Docs.example/xmd",
            )
        }
        self.assertEqual(keys, {"https://docs.example/xmd"})

    def test_llms_full_is_split_on_its_page_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = ingest.Run(os.path.join(tmp, "run"))
            run.ensure()
            discovery = ingest.Discovery(run)
            text = (
                "## Nav\n\n# Guides\nSource: https://docs.example/guides.md\n\nGetting started.\n\n"
                "# Reference\nSource: https://docs.example/reference.md\n\nAll options.\n"
            )
            self.assertTrue(discovery.from_llms_full(text, "llms-full.txt"))
            self.assertEqual([p["title"] for p in discovery.pages], ["Guides", "Reference"])
            body = (run.root / discovery.pages[1]["body_file"]).read_text()
            self.assertIn("All options.", body)
            self.assertNotIn("Getting started.", body)

    def test_llms_index_keeps_groups_and_drops_duplicates_and_non_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = ingest.Run(os.path.join(tmp, "run"))
            run.ensure()
            discovery = ingest.Discovery(run)
            text = textwrap.dedent("""\
                # Site
                ## Guides
                - [XMD](https://docs.example/xmd/): the format
                - [XMD again](https://docs.example/xmd/index.html.md)
                ## Machine
                - [Coordinates](https://docs.example/.well-known/x.json)
                - [CLI](/cli/index.html.md)
                """)
            discovery.from_llms_index(text, "https://docs.example/llms.txt")
            self.assertEqual([(p["title"], p["group"]) for p in discovery.pages], [("XMD", "Guides"), ("CLI", "Machine")])
            self.assertEqual(discovery.pages[1]["url"], "https://docs.example/cli/index.html.md")
            self.assertEqual(discovery.skipped, 1)

    def test_discover_reports_the_documents_it_could_not_take(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            docs.mkdir()
            (docs / "guide.md").write_text("# Guide\n\ntext\n")
            for name in ("manual.pdf", "logo.png", ".DS_Store"):
                (docs / name).write_bytes(b"x")
            (docs / "api.yaml").write_text("openapi: 3.1.0\ninfo:\n  title: API\n")
            (docs / "spec.json").write_text('{"swagger":"2.0","info":{}}')
            (docs / "mkdocs.yml").write_text("site_name: Docs\n")
            (docs / "_category_.json").write_text('{"label": "Guides"}')
            code, found = run_main(["discover", str(docs), "--run", os.path.join(tmp, "run")])
            self.assertEqual(found["pages"], 1)
            self.assertEqual(found["skipped_documents"], {".json": 1, ".pdf": 1, ".yaml": 1})
            self.assertEqual(found["skipped_examples"][".pdf"], [str(docs / "manual.pdf")])
            # The picture and the two site config files are counted, not offered for conversion.
            self.assertEqual(found["skipped_other"], 3)

    def test_a_linked_json_file_is_a_document_only_when_its_name_says_so(self) -> None:
        for name in ("openapi.json", "openapi3.json", "swagger2.yaml", "apispec_1.json", "oas.yaml", "api-docs.json"):
            self.assertTrue(ingest.looks_like_api_spec(f"https://docs.example/ref/{name}"), name)
        for name in (".well-known/api.json", "capital/data.json", "search-index.json", "rapid.json"):
            self.assertFalse(ingest.looks_like_api_spec(f"https://docs.example/{name}"), name)

    def test_linked_config_files_are_named_so_a_spec_under_another_name_shows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp, "llms.txt")
            index.write_text("## Docs\n- [Guide](https://docs.example/guide.md)\n"
                             "- [Spec](https://docs.example/reference/spec.yaml)\n"
                             "- [API](https://docs.example/openapi.json)\n")
            run = ingest.Run(os.path.join(tmp, "run"))
            run.ensure()
            discovery = ingest.Discovery(run)
            discovery.from_llms_index(index.read_text(), "https://docs.example/llms.txt")
            self.assertEqual(discovery.skipped_types, {".json": 1, ".yaml (not an API spec)": 1})
            self.assertEqual(discovery.skipped_examples[".yaml (not an API spec)"],
                             ["https://docs.example/reference/spec.yaml"])

    def test_every_skipped_link_is_kept_beyond_the_examples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp, "llms.txt")
            links = [f"- [Config {n}](https://docs.example/config/{n}.yaml)" for n in ("a", "b", "c")]
            links.append("- [Spec](https://docs.example/reference/spec.yaml)")
            index.write_text("## Docs\n- [Guide](https://docs.example/guide.md)\n" + "\n".join(links) + "\n")
            code, found = run_main(["discover", str(index), "--run", os.path.join(tmp, "run")])
            self.assertEqual(code, 0)
            self.assertEqual(len(found["skipped_config_examples"][".yaml (not an API spec)"]), 3)
            rows = ingest.read_jsonl(Path(found["skipped_file"]))
            self.assertIn({"location": "https://docs.example/reference/spec.yaml", "kind": ".yaml (not an API spec)"}, rows)
            self.assertEqual(len(rows), 4)
            # A later discover with fewer skipped links replaces the list rather than adding to it.
            index.write_text("## Docs\n- [Guide](https://docs.example/guide.md)\n" + links[0] + "\n")
            _, found = run_main(["discover", str(index), "--run", os.path.join(tmp, "run")])
            self.assertEqual(len(ingest.read_jsonl(Path(found["skipped_file"]))), 1)

    def test_a_remote_index_cannot_point_at_local_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = ingest.Run(os.path.join(tmp, "run"))
            run.ensure()
            discovery = ingest.Discovery(run)
            text = "## Docs\n- [Guide](guide.md)\n- [Notes](C:/Users/someone/private-notes.txt)\n" \
                "- [Keys](file:///home/someone/.ssh/id_rsa)\n"
            discovery.from_llms_index(text, "https://d.example/llms.txt")
            self.assertEqual([p["url"] for p in discovery.pages], ["https://d.example/guide.md"])
            self.assertFalse(any(p.get("local") for p in discovery.pages))

    def test_an_llms_full_file_without_page_markers_is_one_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "llms-full.txt")
            source.write_text("# Product docs\n\n## Setup\n\nInstall it.\n")
            run_dir = os.path.join(tmp, "run")
            _, found = run_main(["discover", str(source), "--run", run_dir])
            self.assertEqual(found["pages"], 1)
            _, prepared = run_main(["prepare", "--run", run_dir])
            self.assertEqual(prepared["chunks"], 1)

    def test_the_run_directory_is_never_read_as_a_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "guide.md").write_text("# Guide\n\ntext\n")
            run_dir = os.path.join(tmp, "xmemory-ingest", "site")
            for _ in range(3):
                _, found = run_main(["discover", tmp, "--run", run_dir])
                _, prepared = run_main(["prepare", "--run", run_dir])
            self.assertEqual(found["pages"], 1)
            self.assertEqual(prepared["chunks"], 1)

    def test_a_url_with_a_query_is_fetched_as_given(self) -> None:
        requested = []

        def fake_get(url: str, attempts: int = 3) -> object:
            requested.append(url)
            return ingest.Response(200, "text/html", "<main><h1>API v1</h1><p>" + "Version one. " * 30 + "</p></main>", url)

        original = ingest.http_get
        ingest.http_get = fake_get
        try:
            markdown, _ = ingest.Fetcher().fetch("https://d.example/api?version=v1")
        finally:
            ingest.http_get = original
        self.assertEqual(requested, ["https://d.example/api?version=v1"])
        self.assertIn("# API v1", markdown)

    def test_linked_documents_are_reported_once_each(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = ingest.Run(os.path.join(tmp, "run"))
            run.ensure()
            discovery = ingest.Discovery(run)
            text = "## Files\n- [Manual](https://d.example/manual.pdf)\n- [Again](https://d.example/manual.pdf)\n" \
                "- [Notes](https://d.example/notes.rst)\n"
            discovery.from_llms_index(text, "https://d.example/llms.txt")
            self.assertEqual(discovery.skipped_types, {".pdf": 1, ".rst": 1})

    def test_the_query_string_names_a_page(self) -> None:
        self.assertNotEqual(
            ingest.canonical_key("https://wiki.example/index.php?title=A"),
            ingest.canonical_key("https://wiki.example/index.php?title=B"),
        )

    def test_rerunning_discover_keeps_the_saved_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            (docs / "guides").mkdir(parents=True)
            (docs / "billing").mkdir()
            (docs / "guides" / "setup.md").write_text("# Setup\n\ntext\n")
            (docs / "billing" / "invoice.md").write_text("# Invoice\n\ntext\n")
            run_dir = os.path.join(tmp, "run")
            _, first = run_main(["discover", str(docs), "--run", run_dir, "--include", "guides"])
            self.assertEqual(first["in_scope"], 1)
            self.assertEqual(len(first["in_scope_pages"]), 1)
            self.assertIn("setup.md", first["in_scope_pages"][0])
            _, again = run_main(["discover", str(docs), "--run", run_dir])
            self.assertEqual(again["in_scope"], 1)
            self.assertEqual(again["scope"]["include"], ["guides"])
            _, reset = run_main(["discover", str(docs), "--run", run_dir, "--reset-scope"])
            self.assertEqual(reset["in_scope"], 2)

    def test_a_page_that_cannot_be_read_does_not_stop_prepare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            docs.mkdir()
            (docs / "a.md").write_text("# A\n\nfine\n")
            (docs / "llms.txt").write_text("# Site\n## Pages\n- [A](a.md)\n- [Gone](missing.md)\n")
            run_dir = os.path.join(tmp, "run")
            _, found = run_main(["discover", str(docs / "llms.txt"), "--run", run_dir])
            self.assertEqual(found["pages"], 2)
            code, prepared = run_main(["prepare", "--run", run_dir])
            self.assertEqual(code, 0)
            self.assertEqual(prepared["chunks"], 1)
            self.assertEqual(prepared["pages_failed_count"], 1)

    def test_scope_filters_by_url_group_or_title(self) -> None:
        pages = [
            {"url": "https://d.example/guides/setup", "group": "guides", "title": "Setup"},
            {"url": "https://d.example/billing/x", "group": "billing", "title": "Invoices"},
        ]
        ingest.apply_scope(pages, ["guides"], [])
        self.assertEqual([p["in_scope"] for p in pages], [True, False])
        ingest.apply_scope(pages, [], ["invoices"])
        self.assertEqual([p["in_scope"] for p in pages], [True, False])

    def test_a_filter_of_one_exact_url_names_that_page_alone(self) -> None:
        # Filters read a page's URL case aside, so none can single out one of two pages whose URLs differ only in
        # case; `=URL` names the page at exactly that URL, and no other.
        pages = [{"url": url} for url in ("https://d.example/API", "https://d.example/api", "https://d.example/API/v2")]
        ingest.apply_scope(pages, [], ["=https://d.example/API"])
        self.assertEqual([p["in_scope"] for p in pages], [False, True, True])
        ingest.apply_scope(pages, ["=https://d.example/api"], [])
        self.assertEqual([p["in_scope"] for p in pages], [False, True, False])

    def test_without_its_parser_library_a_markdown_page_names_both_ways_to_install_it(self) -> None:
        ingest.markdown_parser.cache_clear()
        try:
            with mock.patch.dict(sys.modules, {"markdown_it": None}), self.assertRaises(RuntimeError) as raised:
                ingest.markdown_parser()
        finally:
            ingest.markdown_parser.cache_clear()
        self.assertIn("uv run", str(raised.exception))
        self.assertIn("pip install", str(raised.exception))

    def test_a_scope_saved_before_exact_urls_keeps_its_meaning_on_a_refresh(self) -> None:
        # An earlier version read every filter as text, `=` included: a saved exclude of `=draft` leaves out each page
        # whose URL, group or title holds that text. A refresh reads it so still, by `discover` or by a `prepare` that
        # replaces the other list, until a command replaces it; a list given since reads `=URL` as one exact page.
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            docs.mkdir()
            (docs / "plain.md").write_text("# Plain\n\ntext\n")
            (docs / "status=draft.md").write_text("# Status\n\ntext\n")
            run_dir = os.path.join(tmp, "run")
            run_main(["discover", str(docs), "--run", run_dir])
            config_path = Path(run_dir, "run.json")
            config = json.loads(config_path.read_text())
            config.update({"include": [], "exclude": ["=draft"]})
            config.pop("filters_with_exact_urls", None)
            config_path.write_text(json.dumps(config))
            _, again = run_main(["discover", str(docs), "--run", run_dir])
            self.assertEqual(again["in_scope"], 1, again)
            self.assertTrue(again["in_scope_pages"][0].endswith("plain.md"), again)
            run_main(["prepare", "--run", run_dir, "--include", ".md"])
            pages = sorted(ingest.read_jsonl(Path(run_dir, "pages.jsonl")), key=lambda p: p["url"])
            self.assertEqual([p["in_scope"] for p in pages], [True, False])
            _, later = run_main(["discover", str(docs), "--run", run_dir])
            self.assertEqual(later["in_scope"], 1, later)
            # Replaced, the excludes read `=URL` as one exact page, on every refresh after.
            _, replaced = run_main(["discover", str(docs), "--run", run_dir, "--exclude", "=" + pages[1]["url"]])
            _, kept = run_main(["discover", str(docs), "--run", run_dir])
            self.assertEqual((replaced["in_scope"], kept["in_scope"]), (1, 1))
            _, missed = run_main(["discover", str(docs), "--run", run_dir, "--exclude", "=draft"])
            self.assertEqual(missed["in_scope"], 2)


class HtmlTests(unittest.TestCase):
    def test_main_content_headings_lists_code_and_tables(self) -> None:
        document = textwrap.dedent("""\
            <html><head><title>Limits | Docs</title><script>var x = 1;</script></head>
            <body><nav><a href="/">Home</a> Sidebar</nav>
            <main>
              <h1>Limits<a class="hash-link" href="#limits" title="Direct link to Limits"></a></h1>
              <p>See the <a href="/docs/plans">plans page</a>.</p>
              <p>Each <strong>project</strong> has limits.</p>
              <ul><li>Seats: 8</li><li>Projects: 64</li></ul>
              <pre><code class="language-bash">toolctl limits list
            --all</code></pre>
              <table><tr><th>Plan</th><th>Limit</th></tr><tr><td>pro</td><td>8</td></tr></table>
            </main><footer>Copyright</footer></body></html>
            """)
        markdown, title = ingest.html_to_markdown(document)
        self.assertEqual(title, "Limits | Docs")
        self.assertIn("# Limits\n", markdown)
        self.assertIn("See the plans page.", markdown)
        self.assertIn("Each **project** has limits.", markdown)
        self.assertNotIn("](", markdown)  # link targets are dropped, their text kept
        self.assertIn("- Seats: 8\n- Projects: 64", markdown)
        self.assertIn("```bash\ntoolctl limits list\n--all\n```", markdown)
        self.assertIn("| Plan | Limit |\n| --- | --- |\n| pro | 8 |", markdown)
        for chrome in ("Sidebar", "Copyright", "var x"):
            self.assertNotIn(chrome, markdown)

    def test_a_heading_tag_an_html_page_escapes_stays_text_and_holds_no_section(self) -> None:
        # A page explaining the syntax writes the tag escaped (`&lt;h2&gt;`): it is text, so the Markdown the page
        # becomes opens no element there, and its section is written. A real heading element is still a heading.
        document = (
            "<html><body><main><h1>API</h1><h2>Limits</h2>"
            "<p>Write &lt;h2&gt; to open a section, and &lt;/h2&gt; to close it.</p>"
            "<p>" + "The limit is five requests a second for each key the account holds. " * 4 + "</p>"
            "</main></body></html>"
        )
        markdown, _ = ingest.html_to_markdown(document)
        repeated: list[str] = []
        _, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
        self.assertIn("## Limits\n", markdown)
        self.assertEqual((repeated, [chunk.repeated for chunk in chunks]), ([], [False] * len(chunks)))

    def test_tag_text_a_page_shows_in_pieces_stays_text(self) -> None:
        # A page can show a tag's text in pieces: an escaped `<` with the name in an inline element of its own
        # (`&lt;<span>h2</span>&gt;`), or a literal backslash before an escaped `<`. Each piece is text, so the Markdown
        # the page becomes opens no element there however its pieces join, and its section is written.
        shapes = {
            "the name in a span": "Write &lt;<span>h2</span>&gt;Other&lt;<span>/h2</span>&gt; to open one.",
            "the name in bold": "Write &lt;<b>h2</b>&gt;Other&lt;/h2&gt; to open one.",
            "a comment opened in pieces": "Write &lt;<span>!--</span> to hide text. The limit is 5.",
            "a backslash before the angle": "Write \\&lt;h2&gt;Other\\&lt;/h2&gt; to open one.",
            "two backslashes before the angle": "Write \\\\&lt;h2&gt;Other to open one.",
            "a backslash before an element holding the angle": "Write \\<span>&lt;h2&gt;</span>Other to open one.",
        }
        for name, text in shapes.items():
            with self.subTest(name):
                document = (
                    "<html><body><main><h1>API</h1><h2>Limits</h2>"
                    f"<p>{text}</p>"
                    "<p>" + "The limit is five requests a second for each key the account holds. " * 4 + "</p>"
                    "</main></body></html>"
                )
                markdown, _ = ingest.html_to_markdown(document)
                tokens = ingest.markdown_parser().parse(markdown)
                html = [t.type for t in tokens if t.type == "html_block"] + [
                    c.type for t in tokens for c in (t.children or []) if c.type == "html_inline"
                ]
                repeated: list[str] = []
                _, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
                self.assertEqual(html, [], markdown)
                self.assertEqual(repeated, [], markdown)
                self.assertEqual([chunk.repeated for chunk in chunks], [False] * len(chunks), markdown)

    def test_heading_syntax_an_html_page_writes_as_text_stays_text(self) -> None:
        # Text a page writes that reads like a heading in Markdown (`## Other`, or a line of `=` or `-` under a line
        # break) is text in the page: it stays text in the Markdown, so it opens no section the page does not hold, an
        # invisible character before it (dropped from the Markdown) included.
        document = (
            "<html><body><main><h1>API</h1><h2>Limits</h2><p>" + "Every plan has limits. " * 12 + "</p>"
            "<p>## Other</p><p>Other<br>===</p><p>Third<br>---</p><p>\u200b## Fourth</p><p>Fifth<br>\u200b===</p>"
            "<p>\ufeff# Sixth</p><p>The limit is 5.</p></main></body></html>"
        )
        markdown, _ = ingest.html_to_markdown(document)
        headings = [t.tag for t in ingest.markdown_parser().parse(markdown) if t.type == "heading_open"]
        self.assertEqual(headings, ["h1", "h2"], markdown)
        for text in ("## Other", "Other", "===", "Third", "---", "## Fourth", "Fifth", "# Sixth"):
            self.assertIn(text, markdown.replace("\\", ""))

    def test_a_heading_inside_a_table_cell_holds_its_section(self) -> None:
        # Markdown has no heading inside a table cell: one the page writes there stays a heading element, so the
        # section that holds it is held as one whose headings the path line cannot name, never sent under one path.
        document = (
            "<html><body><main><h1>API</h1><h2>Limits</h2><p>" + "Every plan has limits. " * 12 + "</p>"
            "<table><tr><th>Device</th><th>Limit</th></tr><tr><td><h3>Mobile</h3></td><td>5</td></tr>"
            "<tr><td><h3>Desktop</h3></td><td>9</td></tr></table></main></body></html>"
        )
        markdown, _ = ingest.html_to_markdown(document)
        repeated: list[str] = []
        _, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
        self.assertEqual((repeated, [chunk.repeated for chunk in chunks]), (["API > Limits"], [True]), markdown)

    def test_an_element_the_page_names_like_the_cell_heading_placeholder_stays_text(self) -> None:
        # A heading in a table cell is carried through the conversion as an element of its own; an element of the page
        # that bears that element's name is not one, so it stays text and holds no section.
        document = (
            "<html><body><main><h1>API</h1><h2>Limits</h2><p>" + "Every plan has limits. " * 12 + "</p>"
            '<p><cellheading data-heading="h2">Plans</cellheading> are listed here. The limit is 5.</p>'
            "</main></body></html>"
        )
        markdown, _ = ingest.html_to_markdown(document)
        repeated: list[str] = []
        _, chunks = ingest.chunk_page(markdown, "", 6000, repeated=repeated)
        self.assertNotIn("<h2>", markdown)
        self.assertIn("Plans are listed here.", markdown)
        self.assertEqual((repeated, [chunk.repeated for chunk in chunks]), ([], [False]), markdown)

    def test_an_element_named_like_a_heading_past_the_six_html_defines_stays_text(self) -> None:
        # A browser shows an element a page names like a heading beyond the six HTML defines (`<h0>`, `<h7>`, `<h10>`)
        # as its text alone: it stays text in the Markdown, so it opens no section the page does not hold.
        document = (
            "<html><body><main><h1>API</h1><h2>Limits</h2><p>" + "Every plan has limits. " * 12 + "</p>"
            "<h7>Mobile</h7><p>The limit is 5.</p><h0>Desktop</h0><p>The limit is 9.</p><h10>Watch</h10><p>None.</p>"
            "</main></body></html>"
        )
        markdown, _ = ingest.html_to_markdown(document)
        headings = [t.tag for t in ingest.markdown_parser().parse(markdown) if t.type == "heading_open"]
        self.assertEqual(headings, ["h1", "h2"], markdown)
        for text in ("Mobile", "Desktop", "Watch"):
            self.assertIn(text, markdown)

    def test_a_page_an_earlier_release_cached_is_fetched_and_converted_again(self) -> None:
        # A run keeps each fetched page as the Markdown it converted it to. A page an earlier release kept, converted
        # as that release did, is fetched and converted again rather than read as it was; the new copy is read after.
        with tempfile.TemporaryDirectory() as tmp:
            run = ingest.Run(tmp)
            run.ensure()
            page = {"url": "https://d.example/api", "key": "https://d.example/api"}
            stem = ingest.short_hash(page["key"])
            (run.page_dir / f"{stem}.md").write_text("# API\n\n## Mobile\n\nAs an earlier release converted it.\n")
            (run.page_dir / f"{stem}.title").write_text("Old")
            fetched: list[str] = []

            class Fetcher(ingest.Fetcher):
                def fetch(self, url: str) -> tuple[str, str]:
                    fetched.append(url)
                    return "# API\n\n<h2>Mobile</h2>\n", "API"

            reads = [ingest.load_page_body(run, page, Fetcher(), False) for _ in range(2)]
            self.assertEqual((reads, fetched), ([("# API\n\n<h2>Mobile</h2>\n", "API")] * 2, [page["url"]]))

    def test_a_page_whose_content_is_marked_by_role_drops_its_chrome(self) -> None:
        document = (
            '<body><div class="related" role="navigation"><ul><li>index<li>modules</ul></div>'
            '<div class="body" role="main"><h1>Setup\u00b6</h1><p>Install\u200b it first.</p>'
            '<div class="note"><p>Inside the main content.</p></div>'
            # Enough text that the main region is not mistaken for an empty wrapper.
            '<p>' + 'The installer checks the environment and writes a config file. ' * 5 + '</p></div>'
            '<div class="footer">Last updated</div></body>'
        )
        markdown, _ = ingest.html_to_markdown(document)
        self.assertIn("# Setup\n", markdown)
        self.assertIn("Install it first.", markdown)
        self.assertIn("Inside the main content.", markdown)
        for chrome in ("modules", "Last updated", "\u00b6", "\u200b"):
            self.assertNotIn(chrome, markdown)

    def test_a_skipped_block_inside_the_captured_element_does_not_keep_it_open(self) -> None:
        document = (
            '<body><div role="main"><h1>Title</h1><p>' + "Real content. " * 20 + "</p>"
            '<div id="toc" role="navigation"><div class="toctitle">Contents</div></div>'
            "<p>After the contents.</p></div>"
            '<div id="site-navigation"><h2>Navigation menu</h2></div><div class="footer">Footer text</div></body>'
        )
        markdown, _ = ingest.html_to_markdown(document)
        self.assertIn("After the contents.", markdown)
        for outside in ("Contents", "Navigation menu", "Footer text"):
            self.assertNotIn(outside, markdown)

    def test_a_table_whose_end_tags_are_left_out_keeps_its_values(self) -> None:
        # HTML lets </th>, </td> and </tr> be omitted; every value must still arrive.
        document = (
            "<main><h1>Limits</h1>" + "<p>" + "Every plan has limits. " * 12 + "</p>"
            "<table><tr><th>Plan<th>Seats<tr><td>Pro<td>8<tr><td>Team<td>50</table></main>"
        )
        markdown, _ = ingest.html_to_markdown(document)
        self.assertIn("| Plan | Seats |", markdown)
        self.assertIn("| Pro | 8 |", markdown)
        self.assertIn("| Team | 50 |", markdown)

    def test_a_pipe_inside_a_table_cell_stays_in_its_cell(self) -> None:
        document = (
            "<main><h1>Fields</h1><p>" + "Each field has a type. " * 12 + "</p>"
            "<table><tr><th>Field<th>Type<tr><td>id<td><code>string | null</code></table></main>"
        )
        markdown, _ = ingest.html_to_markdown(document)
        self.assertIn("| id | `string \\| null` |", markdown)

    def test_code_blocks_are_left_exactly_as_written(self) -> None:
        code = 'grep \u00b6 notes.txt\nvalue = "padded  "\n\n\n\nend'
        document = (
            "<main><h1>Search\u00b6</h1><p>" + "Search the notes. " * 12 + "</p>"
            '<pre><code class="language-bash">' + code + "</code></pre></main>"
        )
        markdown, _ = ingest.html_to_markdown(document)
        self.assertIn("# Search\n", markdown)
        self.assertIn("```bash\n" + code + "\n```", markdown)
        # And the chunk that is sent keeps it too.
        _, chunks = ingest.chunk_page(markdown, "", 6000)
        self.assertIn("```bash\n" + code + "\n```", chunks[0][1])

    def test_a_code_sample_containing_a_fence_line_stays_whole(self) -> None:
        code = "first\n```\ngrep \u00b6\n\n\nlast"
        document = "<main><h1>Fences</h1><p>" + "About fences. " * 15 + "</p><pre><code>" + code + "</code></pre></main>"
        markdown, _ = ingest.html_to_markdown(document)
        self.assertIn("````\n" + code + "\n````", markdown)
        _, chunks = ingest.chunk_page(markdown, "", 6000)
        self.assertIn("````\n" + code + "\n````", chunks[0][1])

    def test_joiners_that_are_part_of_words_are_kept(self) -> None:
        self.assertEqual(ingest.INVISIBLE.sub("", "a\u200cb\u200dc\u200bd\ufeff"), "a\u200cb\u200dcd")
        self.assertEqual(ingest.clean_heading("Setup\u00b6"), "Setup")
        self.assertEqual(ingest.clean_heading("Legal \u00b6 12"), "Legal \u00b6 12")

    def test_unclosed_tags_inside_skipped_chrome_do_not_swallow_the_page(self) -> None:
        document = "<body><nav><ul><li>A<li>B</ul></nav><h1>Page</h1><p>Real text here.</p></body>"
        markdown, _ = ingest.html_to_markdown(document)
        self.assertIn("Real text here.", markdown)
        self.assertNotIn("A", markdown.replace("Page", "").replace("Real", ""))
        document = "<main><h1>T</h1><aside><p>Note</aside><h2>Limits</h2><p>Eight seats.</p></main>"
        markdown, _ = ingest.html_to_markdown(document)
        self.assertIn("## Limits", markdown)
        self.assertIn("Eight seats.", markdown)
        self.assertNotIn("Note", markdown)


class WriteLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "fake"
        self.state.mkdir()
        fake = root / "xmemcli"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_XMEMCLI)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.fake = str(fake)
        self.docs = root / "docs"
        self.docs.mkdir()
        for name in ("alpha", "beta", "gamma"):
            (self.docs / f"{name}.md").write_text(page(name.title(), {"Usage": f"How {name} works. " * 5}))
        self.run_dir = str(root / "run")
        os.environ["FAKE_XMEMCLI_DIR"] = str(self.state)
        self.mode("ok")
        code, _ = run_main(["discover", str(self.docs), "--run", self.run_dir])
        self.assertEqual(code, 0)
        code, prepared = run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(prepared["chunks"], 3)

    def tearDown(self) -> None:
        os.environ.pop("FAKE_XMEMCLI_DIR", None)
        os.environ.pop("FAKE_XMEMCLI_MODE", None)
        self.tmp.cleanup()

    def mode(self, value: str) -> None:
        os.environ["FAKE_XMEMCLI_MODE"] = value

    def calls(self, command: str) -> int:
        path = self.state / "calls.jsonl"
        if not path.exists():
            return 0
        return sum(1 for line in path.read_text().splitlines() if command in json.loads(line))

    def schema(self, **keys: list[str]) -> None:
        """The schema the fake reads back from here on: each object with the primary key given."""
        objects = {name: {"primary_key": key, "fields": {}} for name, key in keys.items()}
        (self.state / "schema.json").write_text(json.dumps({"data_schema": {"objects": objects, "relations": {}}}))

    def write(self, *extra: str) -> tuple[int, dict]:
        return self.write_to(INSTANCE, *extra)

    def write_to(self, instance: str, *extra: str) -> tuple[int, dict]:
        return run_main(["write", "--run", self.run_dir, "--xmemcli", self.fake, "--instance", instance,
                         "--concurrency", "1", *extra])

    def test_bulk_write_then_rerun_writes_nothing(self) -> None:
        code, report = self.write("--all")
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 3)
        self.assertEqual(self.calls("--no-wait"), 3)
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 3)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 0)
        self.assertEqual(self.calls("--no-wait"), 3)

    def test_a_local_html_page_showing_tag_text_in_pieces_is_written(self) -> None:
        # The page shows `<h2>Other</h2>` as text, its `<` escaped and the name in an inline element: its chunk is
        # sent with the others, never held as a section whose headings the path line cannot name.
        (self.docs / "delta.html").write_text(
            "<html><body><main><h1>Delta</h1><h2>Usage</h2>"
            "<p>Write &lt;<span>h2</span>&gt;Other&lt;/h2&gt; to open a section.</p>"
            "<p>" + "How delta works for each key the account holds. " * 6 + "</p></main></body></html>"
        )
        run_main(["discover", str(self.docs), "--run", self.run_dir])
        _, prepared = run_main(["prepare", "--run", self.run_dir])
        self.assertEqual((prepared["chunks"], prepared["pages_repeating_a_heading_path"]), (4, 0))
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 4))
        self.assertEqual(report["instances"][INSTANCE]["held_repeated_path"], 0)
        self.assertEqual(self.calls("--no-wait"), 4)

    def test_changing_one_section_rewrites_exactly_that_chunk(self) -> None:
        self.write("--all")
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta changed. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE], {
            "completed": 1, "already_written": 2, "failed": 0, "refused": 0, "pending": 0, "unknown": 0,
            "not_attempted": 0, "held_repeated_path": 0, "held_shared_source": 0, "held_cut_changed": 0,
        })
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["completed"], 3)
        # Every chunk's current version is the one written; none is left outdated.
        self.assertEqual(status["instances"][INSTANCE]["outdated"], 0)

    def test_a_refresh_that_repeats_a_heading_path_holds_its_chunk_until_the_keys_allow_for_it(self) -> None:
        # Keys settled on a corpus with no repeated path; the page then gains a second `Limits`. Sent as it is, both
        # sections' records would share one key, so the chunk is held until the run is told the keys allow for it.
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n")
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 3))
        sent = self.calls("--no-wait")
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n")
        _, prepared = run_main(["prepare", "--run", self.run_dir, "--refresh"])
        self.assertEqual(prepared["pages_repeating_a_heading_path"], 1)
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["held_repeated_path"]), (1, 1))
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual((status["instances"][INSTANCE]["held_repeated_path"], status["instances"][INSTANCE]["outdated"]),
                         (1, 0))
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 2)
        self.assertEqual(len(report["held_repeated_path"]), 1)
        self.assertIn("--repeated-paths-keyed", report["held_repeated_path_next"])
        self.assertEqual(self.calls("--no-wait"), sent)
        code, report = self.write("--all", "--repeated-paths-keyed")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), sent + 1)
        # Not remembered: a later refresh that repeats another path is held again until a write passes the flag.
        (self.docs / "gamma.md").write_text("# Gamma\n\n## Usage\n\na\n\n## Usage\n\nb\n")
        run_main(["prepare", "--run", self.run_dir, "--refresh"])
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["held_repeated_path"]), (1, 1))

    def test_a_refresh_that_failed_to_publish_its_manifest_sends_no_chunk_whose_file_it_rewrote(self) -> None:
        # A refresh rewrites the chunk files, then publishes the manifest that describes them. Should that last step
        # fail, the manifest left in place describes other text, and the holds decided on its rows do not hold for
        # what the files now say: the second `Limits` would be sent under the first one's key. A chunk whose file no
        # longer has its row's hash is sent by no write until a `prepare` publishes a manifest for it.
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n")
        run_main(["prepare", "--run", self.run_dir, "--refresh"])
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n")
        publish = ingest.write_jsonl

        def manifest_not_published(path: Path, rows: Any) -> None:
            if path.name == "manifest.jsonl":
                raise OSError("No space left on device")
            publish(path, rows)

        with mock.patch.object(ingest, "write_jsonl", side_effect=manifest_not_published):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ingest.main(["prepare", "--run", self.run_dir, "--refresh"]), 1)
        code, report = self.write("--all")
        self.assertNotEqual(code, 0)
        counts = report["instances"][INSTANCE]
        self.assertEqual((counts["completed"], counts["failed"], counts["held_repeated_path"]), (2, 1, 0))
        self.assertEqual(self.calls("--no-wait"), 2)
        [failure] = report["failures"]
        self.assertIn("run `prepare`", failure["error"])
        # Once a prepare publishes the manifest, the repeated path is held, as after any refresh that repeats one.
        run_main(["prepare", "--run", self.run_dir, "--refresh"])
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["held_repeated_path"]), (1, 1))
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_no_write_takes_an_acknowledgment_while_the_last_prepare_stopped_before_it_finished(self) -> None:
        # A prepare publishes the lists of repeated paths and shared sources, then the manifest. One that stops between
        # them leaves lists that describe another manifest than the one every hold is read from, so no write takes
        # --repeated-paths-keyed or --shared-sources-keyed until a prepare finishes. A write without them still runs.
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n")
        run_main(["prepare", "--run", self.run_dir])
        publish = ingest.write_jsonl

        def manifest_not_published(path: Path, rows: Any) -> None:
            if path.name == "manifest.jsonl":
                raise OSError("No space left on device")
            publish(path, rows)

        with mock.patch.object(ingest, "write_jsonl", side_effect=manifest_not_published):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ingest.main(["prepare", "--run", self.run_dir]), 1)
        for flag in ("--repeated-paths-keyed", "--shared-sources-keyed"):
            code, report = self.write("--all", flag)
            self.assertEqual(code, 2, flag)
            self.assertIn("run `prepare` again", report["error"])
        self.assertEqual(self.calls("--no-wait"), 0)
        code, report = self.write("--all")
        self.assertNotEqual(code, 2)
        sent = self.calls("--no-wait")
        self.assertGreater(sent, 0)
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all", "--repeated-paths-keyed", "--shared-sources-keyed")
        self.assertEqual(code, 0)
        self.assertEqual(self.calls("--no-wait"), sent)

    def test_a_prepare_that_stops_at_its_first_chunk_file_or_list_takes_no_acknowledgment_either(self) -> None:
        # The run is marked before a prepare rewrites any chunk file or list, not only before it publishes the
        # manifest: one that stops at the first of them already leaves files that describe no published manifest.
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n")
        write_text = Path.write_text
        for stop_at in ("chunks", "shared_sources.json"):
            with self.subTest(stop_at=stop_at):
                run_main(["prepare", "--run", self.run_dir])

                def stopped(path: Path, *args: Any, **kwargs: Any) -> int:
                    if stop_at in (path.parent.name, path.name):
                        raise OSError("No space left on device")
                    return write_text(path, *args, **kwargs)

                with mock.patch.object(Path, "write_text", autospec=True, side_effect=stopped):
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(ingest.main(["prepare", "--run", self.run_dir]), 1)
                for flag in ("--repeated-paths-keyed", "--shared-sources-keyed"):
                    code, report = self.write("--all", flag)
                    self.assertEqual(code, 2, flag)
                    self.assertIn("run `prepare` again", report["error"])
        self.assertEqual(self.calls("--no-wait"), 0)

    def test_a_config_saved_from_a_read_before_the_prepare_keeps_the_prepare_s_mark(self) -> None:
        # `discover` takes no lock, so one that read the run's config before a prepare started may save it while the
        # prepare runs. The mark that the prepare has not finished is no part of that config: such a save keeps it.
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n")
        run_main(["prepare", "--run", self.run_dir])
        run = ingest.Run(self.run_dir)
        read_before = run.load_config()
        publish = ingest.write_jsonl

        def saved_then_not_published(path: Path, rows: Any) -> None:
            if path.name == "manifest.jsonl":
                run.save_config(read_before)
                raise OSError("No space left on device")
            publish(path, rows)

        with mock.patch.object(ingest, "write_jsonl", side_effect=saved_then_not_published):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ingest.main(["prepare", "--run", self.run_dir]), 1)
        for flag in ("--repeated-paths-keyed", "--shared-sources-keyed"):
            code, report = self.write("--all", flag)
            self.assertEqual(code, 2, flag)
            self.assertIn("run `prepare` again", report["error"])
        self.assertEqual(self.calls("--no-wait"), 0)

    def test_a_refresh_that_puts_an_h1_after_the_text_before_the_first_heading_keeps_that_text_s_section(self) -> None:
        def preamble_section() -> str:
            for path in Path(self.run_dir, "chunks").glob("*.md"):
                text = path.read_text()
                if "Preamble record." in text:
                    return section_of(text, "Preamble record.", "Beta")
            raise AssertionError("no chunk holds the preamble")

        (self.docs / "beta.md").write_text("Preamble record.\n\n# Mobile\n\nMobile text.\n")
        run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(self.write("--all")[0], 0)
        before = preamble_section()
        (self.docs / "beta.md").write_text(
            "Preamble record.\n\n# Desktop\n\nDesktop text.\n\n# Mobile\n\nMobile text.\n"
        )
        _, prepared = run_main(["prepare", "--run", self.run_dir, "--refresh"])
        self.assertEqual((before, preamble_section(), prepared["pages_repeating_a_heading_path"]),
                         (ingest.INTRO_PATH, ingest.INTRO_PATH, 0))
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))

    def test_a_chunk_is_held_for_a_repeated_path_only_when_its_page_repeats_one(self) -> None:
        # The hold follows the chunker, not the chunk's text: a page that quotes the note repeats no path.
        (self.docs / "beta.md").write_text(
            f"# Beta\n\n## Notes\n\nA section whose path repeats is marked {ingest.REPEATED_PATH_NOTE}\n"
        )
        _, prepared = run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(prepared["pages_repeating_a_heading_path"], 0)
        self.assertFalse(any(row["repeated"] for row in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))))
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 3))
        self.assertEqual(report["instances"][INSTANCE]["held_repeated_path"], 0)

    def test_a_write_in_flight_for_an_earlier_text_is_followed_before_the_new_text_is_sent(self) -> None:
        # A chunk queued, then its text changed before that write finished, by a refresh of the page or by a release
        # that writes every chunk differently, its id unchanged: status counts it pending, and the next write follows
        # the queued write by its id, sending no second write of the chunk beside it, then sends the new text once the
        # followed one has ended, forced or not: the chunk then stands written, never reported done unsent.
        for forced in (False, True):
            with self.subTest(forced=forced):
                self.setUp()
                (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 10 seats. " * 5}))
                run_main(["prepare", "--run", self.run_dir])
                manifest = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
                [beta] = [r["id"] for r in manifest if "beta" in r["url"]]
                self.mode("pending")
                self.write("--chunks", beta, "--status-timeout", "1")
                sent = self.calls("--no-wait")
                (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 20 seats. " * 5}))
                run_main(["prepare", "--run", self.run_dir])
                self.assertEqual(
                    [r["id"] for r in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if "beta" in r["url"]],
                    [beta],
                )
                _, status = run_main(["status", "--run", self.run_dir])
                self.assertEqual(status["instances"][INSTANCE]["pending"], 1)
                self.mode("ok")
                extra = ("--force",) if forced else ()
                code, report = self.write("--chunks", beta, "--status-timeout", "1", *extra)
                self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
                self.assertEqual(self.calls("--no-wait"), sent + 1)
                # The followed write's outcome is logged under the text it sent, never the new one.
                rows = [r for r in ingest.read_jsonl(Path(self.run_dir, "state.jsonl")) if r["chunk"] == beta]
                followed = [r["hash"] for r in rows if r.get("write_id") == rows[1]["write_id"]]
                self.assertEqual(len(set(followed)), 1, rows)
                _, status = run_main(["status", "--run", self.run_dir])
                self.assertEqual(status["instances"][INSTANCE].get("outdated", 0), 0)
                code, report = self.write("--chunks", beta)
                self.assertEqual((code, report["instances"][INSTANCE]["already_written"]), (0, 1))
                self.assertEqual(self.calls("--no-wait"), sent + 1)
                self.tearDown()

    def refreshed_beta(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """A page's chunk before and after a refresh changed its text, its id unchanged."""
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 10 seats. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        [old] = [r for r in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if "beta" in r["url"]]
        return old, self.refresh_beta(old)

    def refresh_beta(self, old: dict[str, Any]) -> dict[str, Any]:
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 20 seats. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        [new] = [r for r in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if "beta" in r["url"]]
        self.assertEqual((new["id"], new["hash"] != old["hash"]), (old["id"], True))
        return new

    def test_an_earlier_text_s_write_that_may_still_land_holds_the_chunk_until_a_check(self) -> None:
        # A write of an earlier text that may still land and cannot be followed, sent with no id back (a run stopped
        # after sending it) or unknown since, holds the chunk as unknown, so no second write goes out beside it.
        # --mark-stored records that attempt, under its own text and its page's source, and the next write sends the
        # new text; --resend-unknown sends the new text at once.
        cases = (("sending", "--mark-stored"), ("unknown", "--mark-stored"), ("sending", "--resend-unknown"))
        for status, then in cases:
            with self.subTest(status=status, then=then):
                self.setUp()
                (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 10 seats. " * 5}))
                run_main(["prepare", "--run", self.run_dir])
                [old] = [r for r in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if "beta" in r["url"]]
                state = Path(self.run_dir, "state.jsonl")
                row = {"at": "then", "instance": INSTANCE, "chunk": old["id"], "hash": old["hash"], "url": old["url"],
                       "status": status}
                ingest.append_log(state, [row])
                new = self.refresh_beta(old)
                code, report = self.write("--chunks", new["id"])
                self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
                self.assertEqual(self.calls("--no-wait"), 0)
                if then == "--mark-stored":
                    code, marked = run_main(["write", "--run", self.run_dir, "--instance", INSTANCE, "--chunks",
                                             new["id"], "--mark-stored"])
                    self.assertEqual((code, len(marked["marked_stored"])), (0, 1))
                    last = ingest.read_jsonl(state)[-1]
                    marked_row = (last["status"], last["hash"], last["url"])
                    self.assertEqual(marked_row, ("completed", old["hash"], old["url"]))
                    code, report = self.write("--chunks", new["id"])
                else:
                    code, report = self.write("--chunks", new["id"], "--resend-unknown")
                self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
                self.assertEqual(self.calls("--no-wait"), 1)
                self.tearDown()

    def test_a_chunk_a_size_cut_changed_is_held_by_every_write(self) -> None:
        # `prepare` marks each part of a section a size cut would send changed, and lists the section; every write,
        # --force included, holds those parts and names them, and sends the page's other chunks.
        (self.docs / "beta.md").write_text(nested_doc(NESTED_INDENTED_CODE))
        _, prepared = run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(
            [(s["page"].rsplit("/", 1)[-1], s["section"]) for s in prepared["sections_a_cut_would_change"]],
            [("beta.md", "Guide > Limits")],
        )
        manifest = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
        held = [r["id"] for r in manifest if r.get("cut_changed")]
        self.assertGreater(len(held), 1)
        for flag in ((), ("--force",)):
            with self.subTest(flag=flag):
                code, report = self.write("--all", *flag)
                self.assertEqual(code, 1)
                self.assertEqual(report["instances"][INSTANCE]["held_cut_changed"], len(held))
                self.assertEqual(sorted(e["chunk"] for e in report["held_cut_changed"]), sorted(held))
                self.assertEqual(report["held_cut_changed_next"], ingest.CUT_CHANGED_NEXT)
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["held_cut_changed"], len(held))

    def kept_beside_dropped(self, dropped_status: str) -> tuple[dict, str]:
        """One chunk of a page queued with its id, then another chunk of the page sent with no id back (`sending`), or
        queued with an id too old to look up by the next write (`pending`); a refresh then drops the second and keeps
        the first, its text unchanged: (the kept chunk, its write's id)."""
        parts = {f"Part {n}": f"Part {n} allows {n} seats. " * 12 for n in (1, 2, 3)}
        (self.docs / "beta.md").write_text(page("Beta", parts))
        run_main(["prepare", "--run", self.run_dir, "--max-chars", "500"])
        manifest = Path(self.run_dir, "manifest.jsonl")
        beta = [r for r in ingest.read_jsonl(manifest) if "beta" in r["url"]]
        kept = next(r for r in beta if "Part 1" in Path(self.run_dir, r["file"]).read_text())
        dropped = next(r for r in beta if "Part 2" in Path(self.run_dir, r["file"]).read_text())
        self.mode("pending")
        self.write("--chunks", kept["id"], "--status-timeout", "1")
        self.assertEqual(self.calls("--no-wait"), 1)
        state = Path(self.run_dir, "state.jsonl")
        [queued] = sorted({r["write_id"] for r in ingest.read_jsonl(state) if r.get("write_id")})
        row = {"at": "then", "instance": INSTANCE, "chunk": dropped["id"], "hash": dropped["hash"],
               "url": dropped["url"], "status": dropped_status}
        if dropped_status == "pending":
            row["write_id"] = "11111111-0000-4000-8000-000000000002"
        ingest.append_log(state, [row])
        (self.docs / "beta.md").write_text(page("Beta", {n: parts[n] for n in ("Part 1", "Part 3")}))
        run_main(["prepare", "--run", self.run_dir, "--max-chars", "500"])
        now = {r["id"]: r["hash"] for r in ingest.read_jsonl(manifest) if "beta" in r["url"]}
        self.assertEqual((now.get(kept["id"]), dropped["id"] in now), (kept["hash"], False))
        return kept, queued

    def test_a_kept_chunk_s_write_in_flight_is_followed_before_its_page_s_hold_decides(self) -> None:
        # The dropped chunk's write may have landed, but the kept chunk's own write is in flight by its id: every write,
        # --force and --resend-unknown included, follows that id and sends no copy beside it while it is in flight.
        for dropped_status in ("sending", "pending"):
            for flag in ((), ("--force",), ("--resend-unknown",)):
                with self.subTest(dropped=dropped_status, flag=flag):
                    self.setUp()
                    kept, queued = self.kept_beside_dropped(dropped_status)
                    self.mode("old_status_not_found_else_pending")
                    polls = self.calls(queued)
                    _, report = self.write("--chunks", kept["id"], "--status-timeout", "1", *flag)
                    self.assertEqual((self.calls("--no-wait"), report["instances"][INSTANCE]["pending"]), (1, 1))
                    self.assertGreater(self.calls(queued), polls)
                    self.tearDown()

    def test_a_kept_chunk_s_followed_write_that_failed_leaves_its_page_s_hold(self) -> None:
        # Once the kept chunk's own write has ended unlanded, the page's hold decides as it did before: the dropped
        # chunk's write may still have landed, so no copy is sent until --resend-unknown says to.
        for flag in ((), ("--resend-unknown",)):
            with self.subTest(flag=flag):
                self.setUp()
                kept, _ = self.kept_beside_dropped("sending")
                self.mode("fail_status")
                _, report = self.write("--chunks", kept["id"], "--status-timeout", "1", *flag)
                if flag:
                    self.assertGreater(self.calls("--no-wait"), 1)
                else:
                    self.assertEqual((self.calls("--no-wait"), report["instances"][INSTANCE]["unknown"]), (1, 1))
                self.tearDown()

    def upgraded_beta(self, status: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The beta page in three chunks under the ids an earlier release gave them, each with a write that release
        logged (no source on the row) standing in ``status``, then prepared by this release, which names the page's
        chunks otherwise: (the earlier chunks, the new ones)."""
        sections = {f"Part {n}": f"Part {n} allows {n} seats. " * 12 for n in range(1, 4)}
        (self.docs / "beta.md").write_text(page("Beta", sections))
        run_main(["prepare", "--run", self.run_dir, "--max-chars", "500"])
        manifest = Path(self.run_dir, "manifest.jsonl")
        rows = ingest.read_jsonl(manifest)
        old = [row for row in rows if "beta" in row["url"]]
        self.assertGreater(len(old), 1)
        for n, row in enumerate(old):
            earlier = f"earlier{n}"
            os.replace(Path(self.run_dir, row["file"]), Path(self.run_dir, "chunks", f"{earlier}.md"))
            row.update(id=earlier, file=f"chunks/{earlier}.md")
            row.pop("repeated", None)
        ingest.write_jsonl(manifest, rows)
        ingest.append_log(Path(self.run_dir, "state.jsonl"), [
            {"at": "then", "instance": INSTANCE, "chunk": row["id"], "hash": row["hash"], "status": status,
             **({"write_id": f"22222222-2222-4222-8222-{n:012d}"} if status == "queued" else {})}
            for n, row in enumerate(old)
        ])
        run_main(["prepare", "--run", self.run_dir])
        new = [row for row in ingest.read_jsonl(manifest) if "beta" in row["url"]]
        self.assertFalse({row["id"] for row in new} & {row["id"] for row in old})
        return old, new

    def upgraded_pages(self, parts: dict[str, int]) -> dict[str, tuple[list[str], list[str]]]:
        """Each page named in *parts* in that many sections, a chunk each, under ids an earlier release gave them, each
        with a write that release logged (no source on the row) sent with no id back, then prepared by this release,
        which names the pages' chunks otherwise: per page, (the earlier chunk ids, the new ones)."""
        for name, count in parts.items():
            sections = {f"Part {n}": f"Part {n} allows {n} seats. " * 12 for n in range(1, count + 1)}
            (self.docs / f"{name}.md").write_text(page(name.title(), sections))
        run_main(["prepare", "--run", self.run_dir, "--max-chars", "500"])
        manifest = Path(self.run_dir, "manifest.jsonl")
        rows = ingest.read_jsonl(manifest)
        old: dict[str, list[str]] = {}
        for row in rows:
            name = next((name for name in parts if name in row["url"]), None)
            if name is None:
                continue
            earlier = f"{name}-earlier{len(old.setdefault(name, []))}"
            os.replace(Path(self.run_dir, row["file"]), Path(self.run_dir, "chunks", f"{earlier}.md"))
            row.update(id=earlier, file=f"chunks/{earlier}.md")
            row.pop("repeated", None)
            old[name].append(earlier)
        ingest.write_jsonl(manifest, rows)
        ingest.append_log(Path(self.run_dir, "state.jsonl"), [
            {"at": "then", "instance": INSTANCE, "chunk": row["id"], "hash": row["hash"], "status": "sending"}
            for row in rows if "-earlier" in row["id"]
        ])
        run_main(["prepare", "--run", self.run_dir, "--max-chars", "500"])
        new = ingest.read_jsonl(manifest)
        return {name: (ids, [row["id"] for row in new if name in row["url"]]) for name, ids in old.items()}

    def test_a_page_cut_into_many_held_chunks_hides_no_other_page_s_earlier_writes(self) -> None:
        # The unknown writes of a page's earlier chunk ids hold each of its new chunks: the report lists them once per
        # instance and page, with how many chunks they hold, so the writes of every page held are there to check.
        pages = self.upgraded_pages({"beta": 51, "gamma": 1})
        self.assertGreater(len(pages["beta"][1]), 50)
        _, report = self.write("--chunks", ",".join(chunk for _, new in pages.values() for chunk in new))
        listed = {tuple(entry["earlier_writes"]): entry.get("chunks_held") for entry in report["unknown"]}
        self.assertEqual(listed, {tuple(old): len(new) for old, new in pages.values()})
        self.assertEqual(report["unknown_count"], 2)

    def test_mark_stored_records_only_the_earlier_writes_a_check_named(self) -> None:
        # Every earlier write of a page that may have landed is listed by its id on each chunk it holds, and
        # --mark-stored records only the ones named: a chunk of the page named in their place records none and lists
        # them, and the page stays held, listing those left, until each is settled.
        old, new = self.upgraded_beta("sending")
        beta = ",".join(row["id"] for row in new)
        earlier = [row["id"] for row in old]
        self.assertGreater(len(earlier), 2)

        def stored() -> set[str]:
            rows = ingest.read_jsonl(Path(self.run_dir, "state.jsonl"))
            return {r["chunk"] for r in rows if r["status"] == "completed"} & set(earlier)

        def mark(ids: str) -> tuple[int, dict]:
            return run_main(["write", "--run", self.run_dir, "--instance", INSTANCE, "--chunks", ids, "--mark-stored"])

        _, report = self.write("--chunks", beta)
        self.assertEqual(
            [(e.get("earlier_writes"), e.get("chunks_held")) for e in report["unknown"]], [(earlier, len(new))]
        )
        code, marked = mark(new[0]["id"])
        self.assertEqual((code, marked["marked_stored"], stored()), (1, [], set()))
        self.assertEqual(marked["earlier_writes_to_name"],
                         [{"chunk": new[0]["id"], "instance": INSTANCE, "earlier_writes": earlier}])
        code, marked = mark(earlier[0])
        marked_ids = [m["chunk"] for m in marked["marked_stored"]]
        self.assertEqual((code, marked_ids, stored()), (0, earlier[:1], {earlier[0]}))
        _, report = self.write("--chunks", beta)
        self.assertEqual((report["instances"][INSTANCE]["unknown"], self.calls("--no-wait")), (len(new), 0))
        self.assertEqual(
            [(e.get("earlier_writes"), e.get("chunks_held")) for e in report["unknown"]], [(earlier[1:], len(new))]
        )
        self.assertEqual(mark(",".join(earlier[1:]))[0], 0)
        code, report = self.write("--chunks", beta)
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, len(new)))
        code, refused = mark(earlier[0])
        self.assertEqual(code, 2)
        self.assertIn(earlier[0], refused["error"])

    def test_an_earlier_write_of_a_page_still_unsettled_holds_a_chunk_that_kept_its_id(self) -> None:
        # A release names one chunk of a page otherwise and keeps the other's id. A write of the renamed chunk still in
        # flight by its id is followed before the kept chunk's new text is sent, whatever that chunk's own writes did
        # since; one that may have landed waits on a check, unless a write of the kept chunk that may hold left after
        # it: a failed one holds nothing.
        cases = {
            "in flight, the kept chunk written since": ("queued", "completed", "pending", "pending"),
            "in flight and gone, the kept chunk written since": ("queued", "completed", "status_not_found", "unknown"),
            "may have landed, the kept chunk failing since": ("sending", "failed", "ok", "unknown"),
        }
        for label, (earlier_status, kept_status, mode, expected) in cases.items():
            with self.subTest(label):
                self.setUp()
                sections = {f"Part {n}": f"Part {n} allows {n} seats. " * 12 for n in range(1, 3)}
                (self.docs / "beta.md").write_text(page("Beta", sections))
                run_main(["prepare", "--run", self.run_dir, "--max-chars", "500"])
                manifest = Path(self.run_dir, "manifest.jsonl")
                rows = ingest.read_jsonl(manifest)
                renamed, kept = [row for row in rows if "beta" in row["url"]][:2]
                os.replace(Path(self.run_dir, renamed["file"]), Path(self.run_dir, "chunks", "earlier0.md"))
                renamed.update(id="earlier0", file="chunks/earlier0.md")
                ingest.write_jsonl(manifest, rows)
                ingest.append_log(Path(self.run_dir, "state.jsonl"), [
                    {"at": "then", "instance": INSTANCE, "chunk": "earlier0", "hash": renamed["hash"],
                     "status": earlier_status,
                     **({"write_id": "22222222-2222-4222-8222-000000000000"} if earlier_status == "queued" else {})},
                    {"at": "then", "instance": INSTANCE, "chunk": kept["id"], "hash": "0" * 64, "status": kept_status,
                     **({"write_id": "33333333-3333-4333-8333-000000000000"} if kept_status == "completed" else {})},
                ])
                run_main(["prepare", "--run", self.run_dir, "--max-chars", "500"])
                ids = {row["id"] for row in ingest.read_jsonl(manifest)}
                self.assertEqual(("earlier0" in ids, kept["id"] in ids), (False, True))
                self.mode(mode)
                _, report = self.write("--chunks", kept["id"], "--status-timeout", "1")
                counts = report["instances"][INSTANCE]
                self.assertEqual((self.calls("--no-wait"), counts["completed"], counts[expected]), (0, 0, 1), report)
                self.tearDown()

    def two_part_beta(self) -> tuple[list[dict], dict, dict]:
        """The beta page prepared in two chunks: (the manifest, its first chunk, its second)."""
        sections = {f"Part {n}": f"Part {n} allows {n} seats. " * 12 for n in range(1, 3)}
        (self.docs / "beta.md").write_text(page("Beta", sections))
        run_main(["prepare", "--run", self.run_dir, "--max-chars", "500"])
        rows = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
        first, second = [row for row in rows if "beta" in row["url"]][:2]
        return rows, first, second

    def test_a_write_of_a_text_the_manifest_no_longer_gives_holds_every_chunk_of_its_page(self) -> None:
        # A release or a refresh that cuts a page otherwise can keep a chunk's id for other text and move lines its
        # earlier write held into a sibling. A write of the page's text that the manifest no longer gives and that may
        # still land, under a kept id or a replaced one, an older one still queued behind a later one stored under its
        # id included, the chunk's own under the id it kept among them, whatever spelling of the page's source its row
        # has, is followed first by its id and holds every chunk of the page, targeted, in a pilot, forced or in bulk:
        # none is sent beside it.
        queued = "22222222-2222-4222-8222-000000000000"
        cases = {
            "targeted": (("--chunks", "@sibling"), "kept", False, False),
            "in a pilot": (("--chunks", "@sibling", "--sync"), "kept", False, False),
            "forced": (("--chunks", "@sibling", "--force"), "kept", False, False),
            "in bulk": (("--all",), "kept", False, False),
            "behind a later write stored under its id": (("--chunks", "@sibling"), "earlier0", True, False),
            "with its source spelled otherwise": (("--chunks", "@sibling"), "earlier0", False, True),
            "the chunk's own, behind a later write stored under its id": (("--chunks", "@kept"), "kept", True, False),
            "the chunk's own, in bulk": (("--all",), "kept", True, False),
        }
        for label, (selection, chunk, stored_since, respelled) in cases.items():
            with self.subTest(label):
                self.setUp()
                rows, kept, sibling = self.two_part_beta()
                url = kept["url"]
                if respelled:
                    url = os.path.join(os.path.dirname(url), ".", os.path.basename(url))
                earlier = {"at": "then", "instance": INSTANCE, "chunk": kept["id"] if chunk == "kept" else chunk,
                           "hash": "1" * 64, "url": url}
                later = {**earlier, "hash": "2" * 64}
                since = [{**later, "status": "sending"},
                         {**later, "status": "completed", "write_id": "33333333-3333-4333-8333-000000000000"}]
                ingest.append_log(Path(self.run_dir, "state.jsonl"), [
                    {**earlier, "status": "queued", "write_id": queued}, *(since if stored_since else []),
                ])
                others = len([row for row in rows if "beta" not in row["url"]])
                self.mode("pending")
                named = {"@sibling": sibling["id"], "@kept": kept["id"]}
                _, report = self.write(*(named.get(a, a) for a in selection), "--status-timeout", "1")
                self.assertIn(queued, self.polled(), report)
                self.assertEqual(self.calls("--no-wait"), others if "--all" in selection else 0, report)
                self.tearDown()

    def test_a_followed_write_under_its_page_s_hold_reports_the_earlier_writes_still_holding_it(self) -> None:
        # A chunk's own write in flight is followed before its page's hold decides the chunk. Once that write has
        # ended, stored, refused, too old to look up or failed, the page's earlier write that may have landed still
        # holds the chunk, as `status` says: the report lists it by its id, as a check needs it, and the write exits 1.
        # One too old to look up may have landed as well, so it is listed beside it, under the chunk's own id.
        for mode in ("ok", "refused", "status_not_found", "fail_status"):
            with self.subTest(mode):
                self.setUp()
                _, kept, _ = self.two_part_beta()
                ingest.append_log(Path(self.run_dir, "state.jsonl"), [
                    {"at": "then", "instance": INSTANCE, "chunk": kept["id"], "hash": kept["hash"],
                     "url": kept["url"], "status": "queued", "write_id": "22222222-2222-4222-8222-000000000000"},
                    {"at": "then", "instance": INSTANCE, "chunk": "earlier0", "hash": "1" * 64, "url": kept["url"],
                     "status": "sending"},
                ])
                self.mode(mode)
                code, report = self.write("--chunks", kept["id"], "--status-timeout", "1")
                listed = [kept["id"], "earlier0"] if mode == "status_not_found" else ["earlier0"]
                self.assertEqual((code, [e.get("earlier_writes") for e in report["unknown"]]), (1, [listed]), report)
                # The earlier write holds both chunks of the page.
                _, status = run_main(["status", "--run", self.run_dir])
                self.assertEqual(status["instances"][INSTANCE]["unknown"], 2, status)
                self.tearDown()

    def test_a_followed_write_that_failed_under_its_page_s_hold_reports_the_page_s_write_beside_its_copy(self) -> None:
        # A chunk's own write in flight is followed under its page's hold, here of a chunk whose fresh copy is held for
        # a repeated path. Once it has failed, the page's earlier write that may have landed still holds the chunk: the
        # report lists that write by its id, as a check needs it, beside the copy held, and nothing is sent.
        self.schema(Limit=["source_url", "section", "name"])
        repeated = "# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n"
        (self.docs / "beta.md").write_text(repeated)
        run_main(["prepare", "--run", self.run_dir])
        [held] = [row for row in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if row["repeated"]]
        ingest.append_log(Path(self.run_dir, "state.jsonl"), [
            {"at": "then", "instance": INSTANCE, "chunk": held["id"], "hash": held["hash"], "url": held["url"],
             "status": "queued", "write_id": "22222222-2222-4222-8222-000000000000"},
            {"at": "then", "instance": INSTANCE, "chunk": "earlier0", "hash": "1" * 64, "url": held["url"],
             "status": "sending"},
        ])
        self.mode("fail_status")
        code, report = self.write("--chunks", held["id"], "--status-timeout", "1")
        earlier_writes = [e.get("earlier_writes") for e in report["unknown"]]
        held_copies = report["instances"][INSTANCE]["held_repeated_path"]
        self.assertEqual((code, earlier_writes, held_copies), (1, [["earlier0"]], 1), report)
        self.assertEqual(self.calls("--no-wait"), 0, report)

    def test_a_write_this_write_finds_unknown_waits_on_its_own_check_even_under_resend_unknown(self) -> None:
        # A chunk's write may have landed; a check found it absent and --resend-unknown sent the text again, and that
        # resend was still in flight when a later `prepare` gave the chunk other text under the same id. The next
        # write follows the resend first and finds it too old to look up: it may have landed, and the check that
        # allowed the first resend covered another write. So the --resend-unknown given to that write, targeted, of a
        # sibling or in bulk, sends nothing of the page beside it and reports it, saying it needs a check of its own; a
        # plain write holds it too, --force sends anyway, and a later --resend-unknown, once that check is done, sends.
        resend = "11111111-1111-4111-8111-000000000000"
        cases = {
            "targeted": (("--chunks", "@kept", "--resend-unknown"), 0),
            "a sibling": (("--chunks", "@sibling", "--resend-unknown"), 0),
            "in bulk": (("--all", "--resend-unknown"), "others"),
            "plain": (("--chunks", "@kept"), 0),
            "forced": (("--chunks", "@kept", "--force"), 1),
        }
        for label, (selection, sends) in cases.items():
            with self.subTest(label):
                self.setUp()
                rows, kept, sibling = self.two_part_beta()
                then = {"at": "then", "instance": INSTANCE, "chunk": kept["id"], "hash": "1" * 64, "url": kept["url"]}
                ingest.append_log(Path(self.run_dir, "state.jsonl"), [
                    {**then, "status": "sending"},
                    {**then, "status": "unknown", "error": ingest.MAY_HAVE_LANDED},
                    {**then, "status": "sending"},
                    {**then, "status": "queued", "write_id": resend},
                ])
                others = len([row for row in rows if "beta" not in row["url"]])
                self.mode("old_status_not_found")
                named = {"@kept": kept["id"], "@sibling": sibling["id"]}
                command = [named.get(a, a) for a in selection]
                code, report = self.write(*command)
                self.assertIn(resend, self.polled(), report)
                self.assertEqual(self.calls("--no-wait"), others if sends == "others" else sends, report)
                if sends != 1:
                    reasons = [e["error"] for e in report["unknown"]]
                    self.assertTrue(reasons, report)
                    if "--resend-unknown" in selection:
                        self.assertTrue(all(ingest.FOUND_NOW in reason for reason in reasons), report)
                if label == "targeted":
                    # Checked since, and found absent: the same command now sends the chunk.
                    code, report = self.write(*command)
                    self.assertEqual((code, self.calls("--no-wait")), (0, 1), report)
                self.tearDown()

    def test_a_chunk_s_own_write_that_may_have_landed_is_listed_beside_its_page_s_earlier_writes(self) -> None:
        # Both chunks of a page were sent and their answers lost, the first of other text than the manifest gives it
        # now or of its text, and the second of earlier text under its id. The second's write holds the first, and so
        # does the first's own: a write naming the first, or both, lists both by their ids, so a check settles each and
        # no resend sends the first past its own write unchecked. --mark-stored naming the first records its own write
        # alone, and the page stays held, listing the second, until that one is settled too.
        for own_text in ("an earlier text", "its text"):
            with self.subTest(own_text):
                self.setUp()
                _, first, second = self.two_part_beta()
                first_hash = "1" * 64 if own_text == "an earlier text" else first["hash"]
                ingest.append_log(Path(self.run_dir, "state.jsonl"), [
                    {"at": "then", "instance": INSTANCE, "chunk": c["id"], "hash": h, "url": c["url"],
                     "status": "sending"}
                    for c, h in ((first, first_hash), (second, "2" * 64))
                ])
                for selection in ((first["id"],), (first["id"], second["id"])):
                    _, report = self.write("--chunks", ",".join(selection))
                    listed = [e.get("earlier_writes") for e in report["unknown"] if e["chunk"] == first["id"]]
                    self.assertEqual(listed, [[first["id"], second["id"]]], report)
                code, marked = run_main(["write", "--run", self.run_dir, "--instance", INSTANCE, "--chunks",
                                         first["id"], "--mark-stored"])
                self.assertEqual((code, [m["chunk"] for m in marked["marked_stored"]]), (0, [first["id"]]), marked)
                _, report = self.write("--chunks", first["id"])
                self.assertEqual([e.get("earlier_writes") for e in report["unknown"]], [[second["id"]]], report)
                self.assertEqual(self.calls("--no-wait"), 0, report)
                self.tearDown()

    def test_a_followed_write_s_refusal_or_failure_is_reported_beside_the_hold_that_decides_its_chunk(self) -> None:
        # A chunk's own write in flight is followed under its page's hold, or its write of an earlier text under the id
        # it kept is followed before the chunk is decided. Refused or failed, that end is reported, a refusal with the
        # records it names, beside the page's hold that decides the chunk now, and nothing is sent.
        for mode, listed in (("refused", "refused"), ("fail_status", "failures")):
            for own_text in (True, False):
                with self.subTest(mode=mode, own_text=own_text):
                    self.setUp()
                    _, kept, _ = self.two_part_beta()
                    ingest.append_log(Path(self.run_dir, "state.jsonl"), [
                        {"at": "then", "instance": INSTANCE, "chunk": kept["id"],
                         "hash": kept["hash"] if own_text else "1" * 64, "url": kept["url"], "status": "queued",
                         "write_id": "22222222-2222-4222-8222-000000000000"},
                        {"at": "then", "instance": INSTANCE, "chunk": "earlier0", "hash": "3" * 64, "url": kept["url"],
                         "status": "sending"},
                    ])
                    self.mode(mode)
                    code, report = self.write("--chunks", kept["id"], "--status-timeout", "1")
                    ends = [e for e in report[listed] if e["chunk"] == kept["id"]]
                    holds = [e.get("earlier_writes") for e in report["unknown"]]
                    self.assertEqual((code, len(ends), self.calls("--no-wait")), (1, 1, 0), report)
                    self.assertTrue(holds and all("earlier0" in ids for ids in holds), report)
                    if mode == "refused":
                        self.assertEqual([r["status"] for r in ends[0]["records_to_fix"]], ["incomplete"], report)
                    self.tearDown()

    def test_a_followed_write_of_text_no_chunk_gives_now_is_reported_only_beside_a_hold_of_its_page(self) -> None:
        # A chunk's write of an earlier text under the id it kept is followed before the chunk is decided, and is
        # refused or fails. That text is no chunk's now: where nothing holds the page's chunks, the chunk's current
        # text is sent and stored, or is still on its way when the status wait runs out, and the write exits 0 with that
        # end only logged. Where a hold keeps a chunk of the page back, its sibling's standing refusal here, the end is
        # reported beside it.
        for mode, listed, status in (("old_refused", "refused", "refused"), ("old_fail_status", "failures", "failed")):
            for sibling_held, fresh_pending in ((False, False), (True, False), (False, True)):
                with self.subTest(mode=mode, sibling_held=sibling_held, fresh_pending=fresh_pending):
                    self.setUp()
                    _, kept, sibling = self.two_part_beta()
                    rows = [{"at": "then", "instance": INSTANCE, "chunk": kept["id"], "hash": "1" * 64,
                             "url": kept["url"], "status": "queued", "write_id": "22222222-2222-4222-8222-000000000000"}]
                    if sibling_held:
                        rows.append({"at": "then", "instance": INSTANCE, "chunk": sibling["id"],
                                     "hash": sibling["hash"], "url": sibling["url"], "status": "refused",
                                     "write_id": "33333333-3333-4333-8333-000000000000", "error": ingest.REFUSED})
                    ingest.append_log(Path(self.run_dir, "state.jsonl"), rows)
                    self.mode(f"{mode}_else_pending" if fresh_pending else mode)
                    code, report = self.write("--chunks", f"{kept['id']},{sibling['id']}", "--status-timeout", "1")
                    ends = [e for e in report[listed] if e["chunk"] == kept["id"]]
                    counts = report["instances"][INSTANCE]
                    self.assertEqual(self.calls("--no-wait"), 1 if sibling_held else 2, report)
                    sent = "pending" if fresh_pending else "completed"
                    if sibling_held:
                        self.assertEqual((code, len(ends)), (1, 1), report)
                    else:
                        self.assertEqual((code, ends, counts[sent], counts[status]), (0, [], 2, 0), report)
                    self.tearDown()

    def test_a_run_an_earlier_version_prepared_and_wrote_is_reported_as_sent_again_in_full(self) -> None:
        # This version writes each section's `Section path:` line into its chunks, so in a run an earlier version
        # prepared, which has no record of its chunk ids' pages, every chunk reads as changed. Once that run was
        # written, `prepare` says the next `write --all` sends each written chunk again, and what to settle first; a run
        # never written, and one this version prepared before, get no such note.
        pages = Path(self.run_dir, "chunk_pages.json")
        pages.unlink()
        _, prepared = run_main(["prepare", "--run", self.run_dir])
        self.assertNotIn("earlier_version_writes", prepared)
        self.write("--all")
        pages.unlink()
        _, prepared = run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(prepared.get("earlier_version_writes"), 3, prepared)
        self.assertIn("Section path:", prepared.get("earlier_version_writes_next", ""), prepared)
        _, again = run_main(["prepare", "--run", self.run_dir])
        self.assertNotIn("earlier_version_writes", again)

    def polled(self) -> set[str]:
        """The write ids the fake was asked the status of."""
        lines = (self.state / "calls.jsonl").read_text().splitlines() if (self.state / "calls.jsonl").exists() else []
        return {args[args.index("write-status") + 1] for args in map(json.loads, lines) if "write-status" in args}

    def test_a_write_in_flight_under_an_id_a_later_prepare_replaced_holds_its_page_until_it_is_followed(self) -> None:
        # A release that names a page's chunks otherwise gives a page queued under the earlier ids new ones: the next
        # write follows each earlier write of the page still in flight by its id before it sends any chunk of the
        # page, so none runs beside a write that may still land, even under --force; once those have ended, it sends
        # the page's chunks, and their outcomes are logged under the earlier ids. (--force sends the other pages'
        # chunks again once their own writes are followed, as it does any chunk.)
        for forced in (False, True):
            with self.subTest(forced=forced):
                self.setUp()
                old, new = self.upgraded_beta("queued")
                earlier_ids = {f"22222222-2222-4222-8222-{n:012d}" for n in range(len(old))}
                _, status = run_main(["status", "--run", self.run_dir])
                self.assertEqual(status["instances"][INSTANCE]["pending"], len(new))
                extra = ("--force",) if forced else ()
                self.mode("pending")
                code, report = self.write("--all", "--status-timeout", "1", *extra)
                self.assertEqual(report["instances"][INSTANCE]["pending"], len(new) + 2)
                self.assertEqual((self.calls("--no-wait"), earlier_ids <= self.polled()), (2, True))
                self.mode("ok")
                code, report = self.write("--all", "--status-timeout", "1", *extra)
                self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, len(new) + 2))
                self.assertEqual(self.calls("--no-wait"), 2 + len(new) + (2 if forced else 0))
                rows = ingest.read_jsonl(Path(self.run_dir, "state.jsonl"))
                stored = {r["chunk"] for r in rows if r.get("write_id") in earlier_ids and r["status"] == "completed"}
                self.assertEqual(stored, {row["id"] for row in old})
                code, report = self.write("--all")
                self.assertEqual((code, report["instances"][INSTANCE]["already_written"]), (0, len(new) + 2))
                self.assertEqual(self.calls("--no-wait"), 2 + len(new) + (2 if forced else 0))
                self.tearDown()

    def test_a_write_that_may_have_landed_under_an_id_a_later_prepare_replaced_holds_until_a_check(self) -> None:
        # One that cannot be followed, sent with no id back, holds every chunk of its page as unknown: --mark-stored
        # naming each such earlier write of the page by its own id, as the report lists them, records each as stored,
        # and --resend-unknown sends the page's chunks at once.
        # `status` counts the page the same way, and once either has settled it, a later write sends nothing more.
        for then in ("--mark-stored", "--resend-unknown"):
            with self.subTest(then=then):
                self.setUp()
                old, new = self.upgraded_beta("sending")
                beta = ",".join(row["id"] for row in new)
                _, report = self.write("--chunks", beta)
                self.assertEqual((report["instances"][INSTANCE]["unknown"], self.calls("--no-wait")), (len(new), 0))
                self.assertIn("prepare", report["unknown"][0]["error"])
                _, status = run_main(["status", "--run", self.run_dir])
                self.assertEqual(status["instances"][INSTANCE]["unknown"], len(new))
                if then == "--mark-stored":
                    earlier = report["unknown"][0].get("earlier_writes")
                    self.assertEqual(earlier, [row["id"] for row in old])
                    code, marked = run_main(["write", "--run", self.run_dir, "--instance", INSTANCE, "--chunks",
                                             ",".join(earlier or []), "--mark-stored"])
                    self.assertEqual((code, len(marked["marked_stored"])), (0, len(old)))
                    rows = ingest.read_jsonl(Path(self.run_dir, "state.jsonl"))
                    self.assertEqual({r["chunk"] for r in rows if r["status"] == "completed"},
                                     {row["id"] for row in old})
                    code, report = self.write("--chunks", beta)
                else:
                    code, report = self.write("--chunks", beta, "--resend-unknown")
                self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, len(new)))
                self.assertEqual(self.calls("--no-wait"), len(new))
                code, report = self.write("--chunks", beta)
                self.assertEqual((code, report["instances"][INSTANCE]["already_written"]), (0, len(new)))
                self.assertEqual(self.calls("--no-wait"), len(new))
                _, status = run_main(["status", "--run", self.run_dir])
                self.assertEqual(status["instances"][INSTANCE]["unknown"], 0)
                self.tearDown()

    def test_a_new_text_resent_past_an_earlier_unknown_write_and_refused_reads_as_refused(self) -> None:
        # Once --resend-unknown has sent the new text past an earlier text's unknown write, the new text's own outcome
        # decides: refused, it reads as refused, and --resend-refused sends it again.
        old, new = self.refreshed_beta()
        state = Path(self.run_dir, "state.jsonl")
        ingest.append_log(state, [{"at": "then", "instance": INSTANCE, "chunk": old["id"], "hash": old["hash"],
                                   "url": old["url"], "status": "sending"}])
        self.mode("refused")
        code, report = self.write("--chunks", new["id"], "--resend-unknown")
        self.assertEqual((code, report["instances"][INSTANCE]["refused"]), (1, 1))
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual((status["instances"][INSTANCE]["refused"], status["instances"][INSTANCE]["unknown"]), (1, 0))
        self.mode("ok")
        code, report = self.write("--chunks", new["id"], "--resend-refused")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), 2)

    def beta_as(self, seats: int) -> dict[str, Any]:
        """The beta page's chunk once its page says it allows `seats` seats, prepared."""
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": f"Beta allows {seats} seats. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        [chunk] = [r for r in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if "beta" in r["url"]]
        return chunk

    def test_a_text_s_standing_refusal_still_holds_after_a_followed_write_of_another_text_ends(self) -> None:
        # The chunk's v1 is refused, v2 is queued, then the page goes back to v1's very words: the next write follows
        # v2 to its own refusal and then decides v1 as any write does, so v1's refusal still stands and it is not sent
        # again until --resend-refused. Both refusals are reported: v2's, which the write followed, beside v1's.
        v1 = self.beta_as(10)
        self.mode("refused")
        self.write("--chunks", v1["id"])
        self.beta_as(20)
        self.mode("pending")
        self.write("--chunks", v1["id"], "--status-timeout", "1")
        self.assertEqual(self.beta_as(10)["hash"], v1["hash"])
        self.mode("refused")
        code, report = self.write("--chunks", v1["id"], "--status-timeout", "1")
        self.assertEqual((code, report["instances"][INSTANCE]["refused"]), (1, 2))
        self.assertEqual([e["chunk"] for e in report["refused"]], [v1["id"], v1["id"]], report)
        self.assertEqual(self.calls("--no-wait"), 2)
        self.mode("ok")
        code, report = self.write("--chunks", v1["id"], "--resend-refused")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), 3)

    def test_a_resend_that_never_reached_sending_leaves_an_earlier_text_s_unknown_hold(self) -> None:
        # An earlier text's write left with no id holds the chunk as unknown; a --resend-unknown whose chunk file cannot
        # be read sends nothing (a local failure, `preflight`), so the hold stands: no later plain write sends the new
        # text beside the write that may still land.
        v1 = self.beta_as(10)
        state = Path(self.run_dir, "state.jsonl")
        ingest.append_log(state, [{"at": "then", "instance": INSTANCE, "chunk": v1["id"], "hash": v1["hash"],
                                   "url": v1["url"], "status": "sending"}])
        v2 = self.beta_as(20)
        chunk_file = Path(self.run_dir, v2["file"])
        kept = chunk_file.read_text(encoding="utf-8")
        chunk_file.unlink()
        self.write("--chunks", v2["id"], "--resend-unknown")
        self.assertEqual(ingest.read_jsonl(state)[-1].get("preflight"), True)
        self.assertEqual(self.calls("--no-wait"), 0)
        _, status = run_main(["status", "--run", self.run_dir])
        mine = status["instances"][INSTANCE]
        self.assertEqual((mine["unknown"], mine.get("failed", 0)), (1, 0))
        chunk_file.write_text(kept, encoding="utf-8")
        code, report = self.write("--chunks", v2["id"])
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.assertEqual(self.calls("--no-wait"), 0)

    def test_a_resend_that_failed_before_sending_in_any_way_leaves_an_earlier_text_s_unknown_hold(self) -> None:
        # Any failure logged before the chunk was logged as sending sent nothing: a chunk too long for the Windows
        # command line, refused before it is sent, and an error the write raised first, which the write loop logs as a
        # failure. An xmemcli process that could not be started sent nothing either, though the chunk was logged as
        # sending just before. None releases an earlier text's unknown hold, so no later plain write sends the new text
        # beside a write that may still land.
        too_long = (None, "too long for the Windows command line; shorten that section in the source")
        start = ingest.subprocess.run

        def not_started(command: list[str], *args: Any, **kwargs: Any) -> Any:
            if "--no-wait" in command:
                raise PermissionError(13, "Permission denied")
            return start(command, *args, **kwargs)

        shapes = {
            "too long for Windows": mock.patch.object(ingest.Writer, "submit", return_value=too_long),
            "an error raised first": mock.patch.object(ingest.Writer, "perform", side_effect=RuntimeError("broken")),
            "an xmemcli that could not be started": mock.patch.object(
                ingest.subprocess, "run", side_effect=not_started
            ),
        }
        for shape, patched in shapes.items():
            with self.subTest(shape):
                self.setUp()
                v1 = self.beta_as(10)
                state = Path(self.run_dir, "state.jsonl")
                ingest.append_log(state, [{"at": "then", "instance": INSTANCE, "chunk": v1["id"], "hash": v1["hash"],
                                           "url": v1["url"], "status": "sending"}])
                v2 = self.beta_as(20)
                with patched:
                    self.write("--chunks", v2["id"], "--resend-unknown")
                last = ingest.read_jsonl(state)[-1]
                self.assertEqual((last["status"], last.get("preflight")), ("failed", True))
                _, status = run_main(["status", "--run", self.run_dir])
                mine = status["instances"][INSTANCE]
                self.assertEqual((mine["unknown"], mine.get("failed", 0)), (1, 0))
                _, report = self.write("--chunks", v2["id"])
                self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
                self.assertEqual(self.calls("--no-wait"), 0)
                self.tearDown()

    def test_a_followed_earlier_text_s_write_too_old_to_look_up_says_what_each_check_does(self) -> None:
        # A followed write of an earlier text whose status is gone is logged unknown under the text it sent, and its
        # advice says what each flag does for the new text.
        old, new = self.refreshed_beta()
        ingest.append_log(Path(self.run_dir, "state.jsonl"), [
            {"at": "then", "instance": INSTANCE, "chunk": old["id"], "hash": old["hash"], "url": old["url"],
             "status": "queued", "write_id": "11111111-1111-4111-8111-111111111111"},
        ])
        self.mode("status_not_found")
        code, report = self.write("--chunks", new["id"], "--status-timeout", "1")
        last = ingest.read_jsonl(Path(self.run_dir, "state.jsonl"))[-1]
        self.assertEqual((last["status"], last["hash"]), ("unknown", old["hash"]))
        self.assertIn("--mark-stored records it and the next write sends the new text", last["error"])
        self.assertIn("--resend-unknown sends the new text", last["error"])
        self.assertEqual(self.calls("--no-wait"), 0)

    def test_a_forced_write_sends_the_new_text_once_a_followed_earlier_write_is_too_old_to_look_up(self) -> None:
        # Under --force a followed write of an earlier text whose status is gone is logged unknown under the text it
        # sent, and the new text is then sent once: read as still queued, it would be followed on every run instead.
        old, new = self.refreshed_beta()
        expired = "11111111-1111-4111-8111-111111111111"
        ingest.append_log(Path(self.run_dir, "state.jsonl"), [
            {"at": "then", "instance": INSTANCE, "chunk": old["id"], "hash": old["hash"], "url": old["url"],
             "status": "queued", "write_id": expired},
        ])
        self.mode("old_status_not_found")
        code, report = self.write("--chunks", new["id"], "--status-timeout", "1", "--force")
        self.assertEqual(self.calls("--no-wait"), 1)
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(report["instances"][INSTANCE]["pending"], 0)
        rows = ingest.read_jsonl(Path(self.run_dir, "state.jsonl"))
        ended = [r for r in rows if r.get("write_id") == expired][-1]
        self.assertEqual((ended["status"], ended["hash"]), ("unknown", old["hash"]))
        self.assertIn("--force sends the new text", ended["error"])
        self.assertEqual((rows[-1]["status"], rows[-1]["hash"]), ("completed", new["hash"]))

    def test_a_write_in_flight_is_followed_whatever_came_before_it(self) -> None:
        # The newest write of a text decides where it stands: a resend still in flight after a refusal is followed by
        # its id on every later run, with or without --resend-refused or --force, and never sent a second time.
        chunk = self.first_chunk()
        self.mode("refused")
        self.write("--chunks", chunk)
        self.mode("pending")
        code, report = self.write("--chunks", chunk, "--resend-refused", "--status-timeout", "1")
        self.assertEqual((code, report["instances"][INSTANCE]["pending"]), (0, 1))
        _, status = run_main(["status", "--run", self.run_dir])
        mine = status["instances"][INSTANCE]
        self.assertEqual((mine["pending"], mine["refused"]), (1, 0))
        sent = self.calls("--no-wait")
        for flags in ((), ("--resend-refused",), ("--force",)):
            polls = self.calls("write-status")
            code, report = self.write("--chunks", chunk, "--status-timeout", "1", *flags)
            self.assertEqual((code, report["instances"][INSTANCE]["pending"], report["refused"]), (0, 1, []), flags)
            self.assertGreater(self.calls("write-status"), polls, flags)
        self.assertEqual(self.calls("--no-wait"), sent)
        self.mode("ok")
        code, report = self.write("--chunks", chunk)
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), sent)
        _, status = run_main(["status", "--run", self.run_dir])
        mine = status["instances"][INSTANCE]
        self.assertEqual((mine["completed"], mine["refused"]), (1, 0))

    def test_keys_that_allow_for_repeated_paths_are_told_per_instance(self) -> None:
        # Each instance has its own schema: --repeated-paths-keyed releases, on its own write, the held chunks of the
        # instances that write names, and only theirs; a later write and status hold the others still.
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n")
        run_main(["prepare", "--run", self.run_dir])
        both = ["write", "--run", self.run_dir, "--xmemcli", self.fake, "--instance", INSTANCE, "--instance", OTHER,
                "--concurrency", "1", "--all"]
        code, report = run_main(both)
        self.assertEqual([report["instances"][i]["held_repeated_path"] for i in (INSTANCE, OTHER)], [1, 1])
        run_main(["write", "--run", self.run_dir, "--xmemcli", self.fake, "--instance", INSTANCE, "--all",
                  "--repeated-paths-keyed"])
        sent = self.calls("--no-wait")
        code, report = run_main(both)
        self.assertEqual(code, 1)
        mine, other = report["instances"][INSTANCE], report["instances"][OTHER]
        self.assertEqual((mine["already_written"], other["held_repeated_path"]), (3, 1))
        self.assertEqual(self.calls("--no-wait"), sent)
        _, status = run_main(["status", "--run", self.run_dir])
        mine, other = status["instances"][INSTANCE], status["instances"][OTHER]
        self.assertEqual((mine["held_repeated_path"], other["held_repeated_path"]), (0, 1))

    def test_keys_that_allowed_for_repeated_paths_and_changed_since_no_longer_do(self) -> None:
        # Told on one write, under `[source_url, section, name]`, that the keys allow for repeated paths, the run must
        # not take that for the keys changed later to `[source_url, section]`, which a page that repeats a path breaks:
        # a refresh that adds a third `Limits` is held, in write and in status, until a write is told so again.
        self.schema(Limit=["source_url", "section", "name"])
        repeated = "# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n"
        (self.docs / "beta.md").write_text(repeated)
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all", "--repeated-paths-keyed")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 3))
        self.schema(Limit=["source_url", "section"])
        (self.docs / "beta.md").write_text(repeated + "\n## Limits\n\nThe limit is 12.\n")
        run_main(["prepare", "--run", self.run_dir, "--refresh"])
        sent = self.calls("--no-wait")
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["held_repeated_path"]), (1, 1))
        self.assertEqual(self.calls("--no-wait"), sent)
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["held_repeated_path"], 1)
        code, report = self.write("--all", "--repeated-paths-keyed")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))

    def test_status_lists_every_instance_a_write_named_even_with_nothing_sent(self) -> None:
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n")
        run_main(["prepare", "--run", self.run_dir])
        held = [row["id"] for row in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if row["repeated"]]
        code, report = self.write("--chunks", ",".join(held))
        self.assertEqual((code, report["instances"][INSTANCE]["held_repeated_path"]), (1, 1))
        self.assertEqual(self.calls("--no-wait"), 0)
        _, status = run_main(["status", "--run", self.run_dir])
        mine = status["instances"][INSTANCE]
        self.assertEqual((mine["held_repeated_path"], mine["not_written"]), (1, 2))

    def test_a_chunk_named_twice_is_sent_once(self) -> None:
        chunk = self.first_chunk()
        code, report = self.write("--chunks", f"{chunk},{chunk}")
        self.assertEqual((code, report["chunks_selected"], report["instances"][INSTANCE]["completed"]), (0, 1, 1))
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_an_instance_id_in_another_case_is_the_same_instance(self) -> None:
        lettered = "0000abcd-0000-4000-8000-00000000000c"
        code, report = self.write_to(lettered, "--all")
        self.assertEqual((code, report["instances"][lettered]["completed"]), (0, 3))
        code, report = self.write_to(lettered.upper(), "--all")
        self.assertEqual((code, report["instances"][lettered]["already_written"]), (0, 3))
        self.assertEqual(self.calls("--no-wait"), 3)
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(list(status["instances"]), [lettered])

    def test_a_log_line_cut_short_does_not_take_the_next_row_with_it(self) -> None:
        # A run stopped mid-append leaves a last line with no end; the next row appended starts a line of its own, so
        # a chunk marked stored after a check is not sent again by --resend-unknown.
        chunk = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))[0]
        row = {"at": "then", "instance": INSTANCE, "chunk": chunk["id"], "hash": chunk["hash"], "status": "sending"}
        Path(self.run_dir, "state.jsonl").write_text(json.dumps(row) + '\n{"at": "then", "instance": "')
        code, marked = run_main(["write", "--run", self.run_dir, "--instance", INSTANCE, "--chunks", chunk["id"],
                                 "--mark-stored"])
        self.assertEqual((code, len(marked["marked_stored"])), (0, 1))
        code, report = self.write("--chunks", chunk["id"], "--resend-unknown")
        self.assertEqual((code, report["instances"][INSTANCE]["already_written"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), 0)

    def test_force_sends_a_refused_chunk_again(self) -> None:
        chunk = self.first_chunk()
        self.mode("refused")
        self.write("--chunks", chunk)
        self.mode("ok")
        code, report = self.write("--chunks", chunk, "--force")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_force_does_not_lift_the_repeated_path_hold(self) -> None:
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n")
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all", "--force")
        self.assertEqual((code, report["instances"][INSTANCE]["held_repeated_path"]), (1, 1))
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_a_resend_stopped_by_the_quota_leaves_the_refusal_held(self) -> None:
        chunk = self.first_chunk()
        self.mode("refused")
        self.write("--chunks", chunk)
        self.mode("quota_after:1")
        code, report = self.write("--chunks", chunk, "--resend-refused")
        self.assertEqual(code, 3)
        self.assertIn("quota", report["stopped"])
        self.mode("ok")
        code, report = self.write("--chunks", chunk)
        self.assertEqual((code, report["instances"][INSTANCE]["refused"]), (1, 1))
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_a_second_writer_on_the_same_run_is_refused(self) -> None:
        lock = Path(self.run_dir, "run.lock")
        lock.write_text(json.dumps({"pid": os.getpid(), "host": ingest.socket.gethostname(), "since": "now"}))
        code, report = self.write("--all")
        self.assertEqual(code, 2)
        self.assertIn("another `write` or `prepare`", report["error"])
        self.assertEqual(self.calls("write"), 0)

    @unittest.skipIf(os.name == "nt", "stale locks are only detected on POSIX")
    def test_a_lock_left_by_a_dead_process_is_taken_over(self) -> None:
        lock = Path(self.run_dir, "run.lock")
        lock.write_text(json.dumps({"pid": 2 ** 22 + 12345, "host": ingest.socket.gethostname(), "since": "then"}))
        code, report = self.write("--all")
        self.assertEqual(code, 0)
        self.assertFalse(lock.exists())

    def test_every_chunk_goes_to_every_instance(self) -> None:
        code, report = run_main(["write", "--run", self.run_dir, "--xmemcli", self.fake, "--instance", INSTANCE,
                                 "--instance", OTHER, "--all"])
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 3)
        self.assertEqual(report["instances"][OTHER]["completed"], 3)

    def test_quota_stops_the_run_and_a_rerun_finishes_the_rest(self) -> None:
        self.mode("quota_after:1")
        code, report = self.write("--all")
        self.assertEqual(code, 3)
        self.assertIn("quota", report["stopped"])
        counts = report["instances"][INSTANCE]
        self.assertEqual(counts["completed"], 1)
        self.assertEqual(counts["not_attempted"], 2)
        self.mode("ok")
        code, report = self.write("--all")
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 2)
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 1)

    def test_a_rate_limit_is_retried(self) -> None:
        self.mode("rate_limit_first")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_a_rejected_write_is_reported_not_retried(self) -> None:
        self.mode("bad_request")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(code, 1)
        self.assertEqual(report["failures"][0]["error"], "text too long")
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_a_refused_write_is_reported_with_its_fix_and_not_sent_again(self) -> None:
        # Nothing of it was stored, and the same text would get the same answer.
        self.mode("refused")
        chunk = self.first_chunk()
        code, report = self.write("--chunks", chunk)
        self.assertEqual(code, 1)
        self.assertEqual(report["instances"][INSTANCE]["refused"], 1)
        self.assertEqual((report["failures"], report["unknown"]), ([], []))
        [refused] = report["refused"]
        self.assertTrue(refused["error"].startswith("Nothing was stored. Incomplete records: 1 of 2."))
        self.assertEqual([r["stated"]["first_name"] for r in refused["records_to_fix"]], ["Lisevka"])
        self.assertIn("--resend-refused", report["refused_next"])
        # A record the text does not complete: the chunk's other records are stored by a resend once extraction
        # leaves it out, and the record itself only with what the user gives, written to this instance.
        self.assertIn("leaves such a record out", report["refused_next"])
        self.assertIn("ask the user for what is missing", report["refused_next"])
        self.assertIn("--instance-id <id> write --mutations-file", report["refused_next"])
        self.assertNotIn("leave it out", report["refused_next"])
        self.assertEqual(self.calls("--no-wait"), 1)
        rows = [json.loads(line) for line in Path(self.run_dir, "state.jsonl").read_text().splitlines()]
        self.assertEqual([row["status"] for row in rows], ["sending", "queued", "refused"])
        self.assertEqual(rows[-1]["rejection"]["records_to_fix"], 1)
        self.mode("ok")
        code, report = self.write("--chunks", chunk)
        self.assertEqual(code, 1)
        self.assertEqual(self.calls("--no-wait"), 1)
        self.assertEqual(report["refused"], [refused])
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["refused"], 1)

    def test_a_refusal_keeps_the_count_of_incomplete_records_the_server_did_not_list(self) -> None:
        listed = {"stored": False, "records_to_fix": 101, "records": [{"status": "incomplete", "missing": []}]}
        entry = ingest.refused_entry("c1", INSTANCE, {"rejection": {**listed, "more_incomplete_records": 100}})
        self.assertEqual(entry["more_incomplete_records"], 100)
        self.assertNotIn("more_incomplete_records", ingest.refused_entry("c1", INSTANCE, {"rejection": listed}))

    def test_a_refusal_that_would_clear_a_required_field_is_reported_with_its_recovery(self) -> None:
        self.mode("refused_would_clear")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(code, 1)
        [refused] = report["refused"]
        self.assertEqual(refused["records_to_fix"][0]["missing"], [])
        self.assertEqual(refused["records_to_fix"][0]["would_clear"][0]["field"], "city")
        # The operator is told to give the field a value or leave it out to keep the stored one, then resend.
        self.assertIn("would clear a required field", report["refused_next"])
        self.assertIn("gives that field a value or leaves it out to keep the stored one", report["refused_next"])

    def test_a_write_refused_as_it_is_sent_is_not_sent_again(self) -> None:
        self.mode("refused_at_once")
        chunk = self.first_chunk()
        code, report = self.write("--chunks", chunk)
        self.assertEqual(code, 1)
        self.assertEqual(report["instances"][INSTANCE]["refused"], 1)
        self.assertEqual((report["failures"], report["unknown"], report["stopped"]), ([], [], None))
        self.assertEqual(report["refused"][0]["records_to_fix"][0]["missing"][0]["field"], "last_name")
        refused = report["refused"]
        self.mode("ok")
        code, report = self.write("--chunks", chunk)
        # Held, not sent: the rerun reports the same refusal and exits 1.
        self.assertEqual((code, report["instances"][INSTANCE]["refused"], report["refused"]), (1, 1, refused))
        self.assertEqual(report["instances"][INSTANCE]["completed"], 0)
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_a_followed_write_that_was_refused_is_not_sent_again(self) -> None:
        self.mode("pending")
        chunk = self.first_chunk()
        self.write("--chunks", chunk, "--status-timeout", "1")
        self.mode("refused")
        code, report = self.write("--chunks", chunk)
        self.assertEqual(code, 1)
        self.assertEqual(report["instances"][INSTANCE]["refused"], 1)
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_a_refused_chunk_is_sent_again_with_resend_refused(self) -> None:
        # The fake CLI accepting the resend stands for an instance description changed so that extraction now
        # states what the refusal named.
        self.mode("refused")
        chunk = self.first_chunk()
        self.write("--chunks", chunk)
        self.mode("ok")
        code, report = self.write("--chunks", chunk, "--resend-refused")
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertNotIn("refused_next", report)
        self.assertEqual(self.calls("--no-wait"), 2)
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["refused"], 0)

    def test_a_refused_version_does_not_replace_the_stored_one(self) -> None:
        original = page("Beta", {"Usage": "Beta allows 10 seats. " * 5})
        (self.docs / "beta.md").write_text(original)
        run_main(["prepare", "--run", self.run_dir])
        self.write("--all")
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 20 seats. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        self.mode("refused_at_once")
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["refused"], 1)
        (self.docs / "beta.md").write_text(original)
        run_main(["prepare", "--run", self.run_dir])
        self.mode("ok")
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 3)
        self.assertEqual(self.calls("--no-wait"), 4)

    def test_a_refused_rewrite_leaves_the_stored_version_stored(self) -> None:
        chunk = self.first_chunk()
        self.write("--chunks", chunk)
        self.mode("refused")
        code, report = self.write("--chunks", chunk, "--force")
        self.assertEqual(code, 1)
        self.assertEqual(report["instances"][INSTANCE]["refused"], 1)
        self.mode("ok")
        code, report = self.write("--chunks", chunk)
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 1)
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_a_refused_changed_version_is_held_over_the_stored_one(self) -> None:
        # Stored version 1, refused version 2: a plain rerun holds version 2 and reports it, --resend-refused sends it.
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 10 seats. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        self.write("--all")
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 20 seats. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        self.mode("refused_at_once")
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["refused"]), (1, 1))
        sent = self.calls("--no-wait")
        self.mode("ok")
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["refused"], report["refused_count"]), (1, 1, 1))
        self.assertEqual(self.calls("--no-wait"), sent)
        code, report = self.write("--all", "--resend-refused")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), sent + 1)

    def test_a_failed_rewrite_after_a_refused_one_keeps_the_resend(self) -> None:
        chunk = self.first_chunk()
        self.write("--chunks", chunk)
        self.mode("refused")
        self.write("--chunks", chunk, "--force")
        self.mode("bad_request")
        self.write("--chunks", chunk, "--force")
        self.mode("ok")
        code, report = self.write("--chunks", chunk, "--resend-refused")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))

    def test_a_resend_that_fails_keeps_a_refused_rewrite_held_for_the_next_resend(self) -> None:
        chunk = self.first_chunk()
        self.write("--chunks", chunk)
        self.mode("refused")
        self.write("--chunks", chunk, "--force")
        self.mode("fail_status")
        code, _ = self.write("--chunks", chunk, "--resend-refused")
        self.assertEqual(code, 1)
        self.mode("ok")
        sent = self.calls("--no-wait")
        code, report = self.write("--chunks", chunk, "--resend-refused")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), sent + 1)

    def test_a_resend_that_fails_keeps_a_first_refusal_held_from_a_plain_rerun(self) -> None:
        chunk = self.first_chunk()
        self.mode("refused")
        self.write("--chunks", chunk)
        self.mode("fail_status")
        self.write("--chunks", chunk, "--resend-refused")
        self.mode("ok")
        sent = self.calls("--no-wait")
        code, report = self.write("--chunks", chunk)
        self.assertEqual((code, report["instances"][INSTANCE]["refused"]), (1, 1))
        self.assertEqual(self.calls("--no-wait"), sent)
        # status reads the refusal record too: the last row is the failed resend, the text still refused.
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual((status["instances"][INSTANCE]["refused"], status["instances"][INSTANCE]["failed"]), (1, 0))

    def test_a_refused_rewrite_of_the_same_text_is_sent_again_with_resend_refused(self) -> None:
        # The report of a refused forced rewrite points at --resend-refused, so that sends it; a plain rerun keeps
        # the version stored before. The fake CLI accepting it stands for the description fixed in between.
        chunk = self.first_chunk()
        self.write("--chunks", chunk)
        self.mode("refused")
        code, report = self.write("--chunks", chunk, "--force")
        self.assertEqual(code, 1)
        self.assertIn("--resend-refused", report["refused_next"])
        self.mode("ok")
        code, report = self.write("--chunks", chunk, "--resend-refused")
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(self.calls("--no-wait"), 3)
        code, report = self.write("--chunks", chunk, "--resend-refused")
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 1)
        self.assertEqual(self.calls("--no-wait"), 3)

    def test_a_pilot_write_still_in_flight_is_followed_by_its_id_not_sent_again(self) -> None:
        # The server is still extracting when the wait runs out: the write keeps its id, and the
        # same command later picks it up with its report instead of sending it a second time.
        self.mode("pending")
        code, report = self.write("--chunks", self.first_chunk(), "--sync", "--status-timeout", "1")
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["pending"], 1)
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 0)
        self.mode("ok")
        code, report = self.write("--chunks", self.first_chunk(), "--sync")
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(len(report["pilot"]), 1)
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_a_write_accepted_but_still_processing_is_followed_by_its_id(self) -> None:
        self.mode("still_processing")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 0)

    def test_a_followed_write_sends_no_fresh_copy_of_a_repeated_path_its_write_does_not_acknowledge(self) -> None:
        # A repeated chunk queued by a write that acknowledged it, still in flight on a later write that does not:
        # --force follows its id, reports what became of that write, and sends no fresh copy, held for the repeat; a
        # followed id too old to look up is reported, and logged, as unknown.
        for status_mode, followed in (("ok", "completed"), ("status_not_found", "unknown")):
            with self.subTest(followed):
                self.setUp()
                self.schema(Limit=["source_url", "section", "name"])
                repeated = "# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n"
                (self.docs / "beta.md").write_text(repeated)
                run_main(["prepare", "--run", self.run_dir])
                manifest = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
                [held] = [row["id"] for row in manifest if row["repeated"]]
                self.mode("pending")
                self.write("--chunks", held, "--repeated-paths-keyed", "--sync", "--status-timeout", "1")
                self.mode(status_mode)
                code, report = self.write("--chunks", held, "--force", "--sync")
                mine = report["instances"][INSTANCE]
                self.assertEqual((code, mine[followed], mine["held_repeated_path"]), (1, 1, 1))
                self.assertEqual(self.calls("--no-wait"), 1)
                _, status = run_main(["status", "--run", self.run_dir])
                self.assertEqual(status["instances"][INSTANCE]["pending"], 0)
                self.tearDown()

    def test_a_followed_write_sends_no_fresh_copy_of_a_shared_source_its_write_does_not_acknowledge(self) -> None:
        # As for a repeated path: --force follows the write in flight and holds the fresh copy of a page that shares
        # its source with another, since this write does not acknowledge that.
        self.add_url_pages(("https://d.example/API", "# A\n\nThe limit is 5.\n"),
                           ("https://d.example/api", "# B\n\nThe limit is 9.\n"))
        run_main(["prepare", "--run", self.run_dir])
        manifest = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
        [shared] = [row["id"] for row in manifest if row["url"] == "https://d.example/API"]
        self.mode("pending")
        self.write("--chunks", shared, "--shared-sources-keyed", "--sync", "--status-timeout", "1")
        self.mode("ok")
        code, report = self.write("--chunks", shared, "--force", "--sync")
        mine = report["instances"][INSTANCE]
        self.assertEqual((code, mine["completed"], mine["held_shared_source"]), (1, 1, 1))
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_a_forced_write_that_acknowledges_a_repeated_path_sends_its_fresh_copy(self) -> None:
        # The flag on the forced write itself releases the fresh copy, once the write it follows has landed.
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n")
        run_main(["prepare", "--run", self.run_dir])
        [held] = [row["id"] for row in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if row["repeated"]]
        self.mode("pending")
        self.write("--chunks", held, "--repeated-paths-keyed", "--sync", "--status-timeout", "1")
        self.mode("ok")
        code, report = self.write("--chunks", held, "--force", "--sync", "--repeated-paths-keyed")
        mine = report["instances"][INSTANCE]
        self.assertEqual((code, mine["completed"], mine["held_repeated_path"]), (0, 1, 0))
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_a_chunk_that_cannot_be_read_keeps_what_was_written_of_it(self) -> None:
        # A read failure before anything is sent is no attempt at the text: the completed write still stands, so the
        # same text is not sent again once the file is back, a file gone or one holding bytes that are not UTF-8.
        chunk = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))[0]
        self.assertEqual(self.write("--chunks", chunk["id"])[0], 0)
        path = Path(self.run_dir, chunk["file"])
        original = path.read_bytes()
        for damage in ("not utf-8", "gone"):
            with self.subTest(damage):
                if damage == "gone":
                    path.unlink()
                else:
                    path.write_bytes(b"\xff\xfe" + original)
                code, report = self.write("--chunks", chunk["id"], "--force")
                self.assertEqual((code, report["instances"][INSTANCE]["failed"]), (1, 1))
                path.write_bytes(original)
                code, report = self.write("--chunks", chunk["id"])
                self.assertEqual((code, report["instances"][INSTANCE]["already_written"]), (0, 1))
                self.assertEqual(self.calls("--no-wait"), 1)

    def add_url_pages(self, *pages: tuple[str, str]) -> None:
        """Pages read from the run directory under the URLs given, beside the local ones."""
        rows = ingest.read_jsonl(Path(self.run_dir, "pages.jsonl"))
        for url, text in pages:
            name = f"url{len(rows)}.md"
            Path(self.run_dir, name).write_text(text)
            rows.append({"url": url, "key": ingest.canonical_key(url), "group": "", "title": "", "in_scope": True,
                         "body_file": name})
        ingest.write_jsonl(Path(self.run_dir, "pages.jsonl"), rows)

    def test_a_source_written_before_still_collides_after_it_leaves_the_pages(self) -> None:
        # A page written once may still have records stored after it fails to load or leaves the scope: a new page
        # whose source xmemory reads as that one is held all the same. One never written leaves no such records (the
        # exclude case of the shared-sources test).
        self.add_url_pages(("https://d.example/API", "# Rate limits\n\n## Limits\n\nThe limit is 5.\n"))
        run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(self.write("--all")[0], 0)
        self.add_url_pages(("https://d.example/api", "# Rate limits\n\n## Limits\n\nThe limit is 9.\n"))
        _, prepared = run_main(["prepare", "--run", self.run_dir, "--exclude", "=https://d.example/API"])
        self.assertEqual(prepared["pages_sharing_a_source"], 1)
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["held_shared_source"]), (1, 1))

    def test_a_source_an_older_log_names_by_its_chunk_alone_still_collides_after_it_leaves_the_pages(self) -> None:
        # An older version logged each write by its chunk id, with no URL. Such a write may have stored records under
        # its page's source all the same: its page is found from the chunk id wherever the run still records it, and
        # while any such write stays unresolved, every page discovered, in scope or not, is compared. Two pages never
        # written that share a source, one of them left out, tell the ways apart: only that last comparison counts them,
        # and `prepare` and the hold say that a write logged by its chunk alone brings such a collision in.
        stages = ("through the run's chunk pages", "through the manifest the upgrade replaces", "with neither left")
        for stage in stages:
            with self.subTest(stage):
                self.setUp()
                self.add_url_pages(("https://d.example/API", "# Rate limits\n\n## Limits\n\nThe limit is 5.\n"))
                run_main(["prepare", "--run", self.run_dir])
                self.assertEqual(self.write("--all")[0], 0)
                if stage != "through the manifest the upgrade replaces":
                    # A later prepare left the page out: the manifest names its chunk no more.
                    run_main(["prepare", "--run", self.run_dir, "--exclude", "=https://d.example/API"])
                state = Path(self.run_dir, "state.jsonl")
                rows = ingest.read_jsonl(state)
                ingest.write_jsonl(state, [{k: v for k, v in row.items() if k != "url"} for row in rows])
                if stage != "through the run's chunk pages":
                    Path(self.run_dir, "chunk_pages.json").unlink(missing_ok=True)
                self.add_url_pages(("https://d.example/api", "# Rate limits\n\n## Limits\n\nThe limit is 9.\n"),
                                   ("https://e.example/Notes", "# Notes\n\nText.\n"),
                                   ("https://e.example/notes", "# Notes\n\nOther text.\n"))
                _, prepared = run_main(["prepare", "--run", self.run_dir, "--exclude", "=https://d.example/API",
                                        "--exclude", "=https://e.example/Notes"])
                untraced = stage == "with neither left"
                held = 2 if untraced else 1
                self.assertEqual(prepared["pages_sharing_a_source"], held)
                groups = [sorted(urls) for urls in prepared.get("shared_sources_untraced", [])]
                self.assertEqual(sorted(groups), sorted([
                    ["https://d.example/API", "https://d.example/api"],
                    ["https://e.example/Notes", "https://e.example/notes"],
                ]) if untraced else [], prepared)
                code, report = self.write("--all")
                self.assertEqual((code, report["instances"][INSTANCE]["held_shared_source"]), (1, held))
                causes = [entry.get("cause") for entry in report["held_shared_source"]]
                self.assertEqual(causes, [ingest.UNTRACED_SOURCE] * held if untraced else [None], report)
                self.tearDown()

    def test_a_source_whose_writes_were_all_refused_does_not_collide_after_it_leaves_the_pages(self) -> None:
        # A refused write stored nothing, though its log once said it was being sent and queued: each attempt counts by
        # its newest outcome, so a page excluded after a refusal leaves no source behind, and its alias is not held.
        self.add_url_pages(("https://d.example/API", "# Rate limits\n\n## Limits\n\nThe limit is 5.\n"))
        run_main(["prepare", "--run", self.run_dir])
        self.mode("refused")
        self.assertEqual(self.write("--all")[0], 1)
        self.mode("ok")
        self.add_url_pages(("https://d.example/api", "# Rate limits\n\n## Limits\n\nThe limit is 9.\n"))
        _, prepared = run_main(["prepare", "--run", self.run_dir, "--exclude", "=https://d.example/API"])
        self.assertEqual(prepared["pages_sharing_a_source"], 0)
        _, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["held_shared_source"], 0)

    def test_a_followed_refusal_is_reported_with_its_records_beside_the_held_copy(self) -> None:
        # The followed write was refused: the report gives that refusal, its records and its next step, and the fresh
        # copy, which this write does not acknowledge, is held, with no second send.
        self.schema(Limit=["source_url", "section", "name"])
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n")
        run_main(["prepare", "--run", self.run_dir])
        [held] = [row["id"] for row in ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl")) if row["repeated"]]
        self.mode("pending")
        self.write("--chunks", held, "--repeated-paths-keyed", "--sync", "--status-timeout", "1")
        self.mode("refused")
        code, report = self.write("--chunks", held, "--force", "--sync")
        mine = report["instances"][INSTANCE]
        self.assertEqual((code, mine["refused"], mine["held_repeated_path"]), (1, 1, 1))
        self.assertEqual(len(report["refused"]), 1)
        self.assertTrue(report["refused"][0]["records_to_fix"])
        self.assertIn("refused_next", report)
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_pages_sharing_a_source_are_held_until_their_collision_is_acknowledged(self) -> None:
        # An acknowledgement of repeated paths releases no page whose source xmemory reads as another's: those are
        # held on their own until a write passes --shared-sources-keyed, which releases them for that write alone; a
        # page that joins a collision later is held again.
        self.add_url_pages(("https://d.example/API", "# Rate limits\n\n## Limits\n\nThe limit is 5.\n"))
        run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(self.write("--all", "--repeated-paths-keyed")[0], 0)
        sent = self.calls("--no-wait")
        self.add_url_pages(("https://d.example/api", "# Rate limits\n\n## Limits\n\nThe limit is 9.\n"))
        _, prepared = run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(len(prepared["shared_sources"]), 1)
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["held_shared_source"]), (1, 1))
        self.assertEqual(self.calls("--no-wait"), sent)
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["held_shared_source"], 1)
        code, report = self.write("--all", "--shared-sources-keyed")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.add_url_pages(("https://d.example/Api", "# Rate limits\n\n## Limits\n\nThe limit is 12.\n"))
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all")
        self.assertEqual((code, report["instances"][INSTANCE]["held_shared_source"]), (1, 1))

    def test_an_acknowledgement_holds_for_its_own_write_alone(self) -> None:
        # Nothing is remembered: --repeated-paths-keyed and --shared-sources-keyed release the held chunks their own
        # write sends, and only those. A later write without them holds a repeated path's changed text, whatever
        # changed since (keys, the description or nothing), and every chunk of a shared source, of the collision a
        # write acknowledged for one selected chunk and of one outside that selection alike; status counts them so.
        self.add_url_pages(*[(f"https://d.example/{name}", f"# {name}\n\n## Limits\n\nThe limit is {n}.\n")
                             for n, name in enumerate(("API", "api", "Guide", "guide"))])
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n")
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all")
        mine = report["instances"][INSTANCE]
        self.assertEqual((code, mine["held_repeated_path"], mine["held_shared_source"]), (1, 1, 4))
        manifest = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
        [repeated] = [row["id"] for row in manifest if row["repeated"]]
        [shared] = [row["id"] for row in manifest if row["url"] == "https://d.example/API"]
        code, report = self.write(
            "--chunks", f"{repeated},{shared}", "--repeated-paths-keyed", "--shared-sources-keyed"
        )
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 2))
        sent = self.calls("--no-wait")
        (self.docs / "beta.md").write_text("# Beta\n\n## Limits\n\nThe limit is 6.\n\n## Limits\n\nThe limit is 9.\n")
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all")
        mine = report["instances"][INSTANCE]
        self.assertEqual((code, mine["held_repeated_path"], mine["held_shared_source"]), (1, 1, 3))
        self.assertEqual(self.calls("--no-wait"), sent)
        _, status = run_main(["status", "--run", self.run_dir])
        mine = status["instances"][INSTANCE]
        self.assertEqual((mine["held_repeated_path"], mine["held_shared_source"]), (1, 3))
        code, report = self.write("--all", "--repeated-paths-keyed", "--shared-sources-keyed")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 4))

    def test_a_chunk_held_for_both_a_repeated_path_and_a_shared_source_needs_both_flags(self) -> None:
        # Each hold is lifted by its own flag alone: a chunk whose page repeats a heading path and shares its source
        # with another is held by a write that passes either flag alone, and sent once by one that passes both.
        twice = "# Rate limits\n\n## Limits\n\nThe limit is 5.\n\n## Limits\n\nThe limit is 9.\n"
        self.add_url_pages(("https://d.example/API", twice), ("https://d.example/api", "# Other\n\nText.\n"))
        run_main(["prepare", "--run", self.run_dir])
        manifest = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
        [both] = [r["id"] for r in manifest if r["url"] == "https://d.example/API" and r.get("repeated")]
        self.assertTrue(next(r for r in manifest if r["id"] == both).get("shared_source"))
        sent = self.calls("--no-wait")
        alone = (("--repeated-paths-keyed", "held_shared_source"), ("--shared-sources-keyed", "held_repeated_path"))
        for flag, held in alone:
            code, report = self.write("--chunks", both, flag)
            self.assertEqual((code, report["instances"][INSTANCE][held]), (1, 1), flag)
            self.assertEqual(self.calls("--no-wait"), sent, flag)
        code, report = self.write("--chunks", both, "--repeated-paths-keyed", "--shared-sources-keyed")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 1))
        self.assertEqual(self.calls("--no-wait"), sent + 1)

    def test_every_shared_source_is_listed_in_a_run_file_the_report_names(self) -> None:
        # prepare's report shows at most 20 collisions, 10 pages each, and --shared-sources-keyed releases every one
        # its write sends: the run file the report names lists them all, each with every page, so all can be checked.
        groups = [[f"https://d.example/{case}{n}" for case in ("API", "api")] for n in range(20)]
        groups.append([f"https://d.example/{'ratelimits'[:k].upper()}{'ratelimits'[k:]}" for k in range(11)])
        self.add_url_pages(*[(url, f"# P{n}\n\nText {n}.\n") for n, urls in enumerate(groups) for url in urls])
        _, prepared = run_main(["prepare", "--run", self.run_dir])
        self.assertEqual((prepared["pages_sharing_a_source"], len(prepared["shared_sources"])), (51, 20))
        listed = json.loads(Path(prepared["shared_sources_file"]).read_text())
        self.assertEqual(sorted(sorted(urls) for urls in listed), sorted(sorted(urls) for urls in groups))

    def test_force_waits_for_a_write_still_in_flight_then_sends_again(self) -> None:
        self.mode("pending")
        self.write("--chunks", self.first_chunk(), "--sync", "--status-timeout", "1")
        # Still in flight: --force does not send a second copy beside it.
        code, report = self.write("--chunks", self.first_chunk(), "--sync", "--force", "--status-timeout", "1")
        self.assertEqual(report["instances"][INSTANCE]["pending"], 1)
        self.assertEqual(self.calls("--no-wait"), 1)
        # Once it has landed, --force sends the rewrite, and the report is the rewrite's.
        self.mode("ok")
        code, report = self.write("--chunks", self.first_chunk(), "--sync", "--force")
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(self.calls("--no-wait"), 2)
        rows = ingest.read_jsonl(Path(self.run_dir, "state.jsonl"))
        completed = [r["write_id"] for r in rows if r["status"] == "completed"]
        self.assertEqual(len(set(completed)), 2)
        calls = [json.loads(line) for line in (self.state / "calls.jsonl").read_text().splitlines()]
        report_reads = [c for c in calls if "write-status" in c and "--verbose" in c]
        self.assertEqual(report_reads[-1][report_reads[-1].index("write-status") + 1], completed[-1])

    def test_a_report_that_cannot_be_read_is_not_shown_as_an_empty_extraction(self) -> None:
        self.mode("report_unreadable")
        saved = ingest.REPORT_RETRY_SECONDS
        ingest.REPORT_RETRY_SECONDS = 0
        try:
            code, report = self.write("--chunks", self.first_chunk(), "--sync")
        finally:
            ingest.REPORT_RETRY_SECONDS = saved
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertIn("could not read the report", report["pilot"][0]["report_error"])
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_a_queueing_call_that_may_have_been_accepted_is_not_resent(self) -> None:
        self.mode("async_502_first")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.assertEqual(self.calls("--no-wait"), 1)
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.assertEqual(self.calls("--no-wait"), 3)
        code, report = self.write("--all", "--resend-unknown")
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 2)
        self.assertEqual(self.calls("--no-wait"), 4)

    def test_a_write_that_failed_in_an_unforeseen_way_is_not_resent(self) -> None:
        # An accepted write whose 200 could not be parsed, and an xmemcli that exited unexpectedly, may both
        # have been stored: only a definite rejection is sent again on a later run.
        for mode in ("unreadable_200", "unexpected_exit"):
            self.mode(mode)
            code, report = self.write("--chunks", self.first_chunk(), "--force")
            self.assertEqual(report["instances"][INSTANCE]["unknown"], 1, mode)
        self.mode("ok")
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.assertEqual(self.calls("--no-wait"), 4)

    def test_an_accepted_write_without_an_id_is_not_resent(self) -> None:
        self.mode("no_write_id")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.mode("ok")
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.assertEqual(self.calls("--no-wait"), 3)

    def test_a_rejected_version_does_not_replace_the_stored_one(self) -> None:
        original = page("Beta", {"Usage": "Beta allows 10 seats. " * 5})
        (self.docs / "beta.md").write_text(original)
        run_main(["prepare", "--run", self.run_dir])
        self.write("--all")
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 20 seats. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        self.mode("bad_request")
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["failed"], 1)
        (self.docs / "beta.md").write_text(original)
        run_main(["prepare", "--run", self.run_dir])
        self.mode("ok")
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 3)
        self.assertEqual(self.calls("--no-wait"), 4)
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["outdated"], 0)

    def test_a_section_changed_and_changed_back_is_written_again(self) -> None:
        original = page("Beta", {"Usage": "Beta allows 10 seats. " * 5})
        (self.docs / "beta.md").write_text(original)
        run_main(["prepare", "--run", self.run_dir])
        self.write("--all")
        (self.docs / "beta.md").write_text(page("Beta", {"Usage": "Beta allows 20 seats. " * 5}))
        run_main(["prepare", "--run", self.run_dir])
        self.write("--all")
        (self.docs / "beta.md").write_text(original)
        run_main(["prepare", "--run", self.run_dir])
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(self.calls("--no-wait"), 5)
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["completed"], 3)

    def test_a_failed_pilot_report_leaves_the_write_completed(self) -> None:
        original = ingest.Writer.pilot_record

        def broken(writer: object, task: object, doc: object) -> dict:
            raise PermissionError("pilot directory is read-only")

        ingest.Writer.pilot_record = broken
        try:
            code, report = self.write("--chunks", self.first_chunk(), "--sync")
        finally:
            ingest.Writer.pilot_record = original
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertIn("read-only", report["pilot"][0]["report_error"])
        code, report = self.write("--chunks", self.first_chunk(), "--sync")
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 1)

    def test_a_resumed_write_the_server_no_longer_knows_is_not_resent(self) -> None:
        self.mode("pending")
        self.write("--chunks", self.first_chunk(), "--status-timeout", "1")
        self.mode("status_not_found")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.mode("ok")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.assertEqual(self.calls("--no-wait"), 1)
        code, report = self.write("--chunks", self.first_chunk(), "--force")
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_a_resumed_pilot_write_still_gets_its_report(self) -> None:
        chunk = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))[0]
        row = {"at": "then", "instance": INSTANCE, "chunk": chunk["id"], "hash": chunk["hash"], "status": "queued",
               "write_id": "00000000-0000-4000-8000-00000000000a"}
        Path(self.run_dir, "state.jsonl").write_text(json.dumps(row) + "\n")
        code, report = self.write("--chunks", chunk["id"], "--sync")
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(len(report["pilot"]), 1)
        self.assertEqual(report["pilot"][0]["tokens"], 30.0)
        self.assertEqual(self.calls("--no-wait"), 0)

    def test_prepare_waits_for_a_running_write(self) -> None:
        Path(self.run_dir, "run.lock").write_text(
            json.dumps({"pid": os.getpid(), "host": ingest.socket.gethostname(), "since": "now"})
        )
        code, report = run_main(["prepare", "--run", self.run_dir])
        self.assertEqual(code, 2)
        self.assertIn("another `write` or `prepare`", report["error"])

    def test_a_failed_write_is_retried_once(self) -> None:
        self.mode("fail_status_first")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        statuses = [json.loads(line)["status"] for line in Path(self.run_dir, "state.jsonl").read_text().splitlines()]
        self.assertEqual(statuses, ["sending", "queued", "failed", "sending", "queued", "completed"])

    def test_a_run_killed_while_a_write_was_leaving_does_not_send_it_again(self) -> None:
        # The last row a hard-killed run left for this chunk says it was being sent: it may have
        # landed, so the next run reports it as unknown instead of sending a second copy.
        chunk = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))[0]
        row = {"at": "then", "instance": INSTANCE, "chunk": chunk["id"], "hash": chunk["hash"], "status": "sending"}
        Path(self.run_dir, "state.jsonl").write_text(json.dumps(row) + "\n")
        code, report = self.write("--chunks", chunk["id"])
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        # Held back, but named, so the agent can check that one chunk.
        self.assertEqual([u["chunk"] for u in report["unknown"]], [chunk["id"]])
        self.assertIn("may have landed", report["unknown"][0]["error"])
        self.assertEqual(self.calls("--no-wait"), 0)
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["unknown"], 1)
        code, report = self.write("--chunks", chunk["id"], "--resend-unknown")
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_an_unknown_chunk_found_stored_can_be_marked_written(self) -> None:
        chunks = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
        unknown = {"at": "then", "instance": INSTANCE, "chunk": chunks[0]["id"], "hash": chunks[0]["hash"], "status": "sending"}
        Path(self.run_dir, "state.jsonl").write_text(json.dumps(unknown) + "\n")
        code, refused = run_main(["write", "--run", self.run_dir, "--instance", INSTANCE, "--all", "--mark-stored"])
        self.assertEqual(code, 2)
        self.assertIn("--mark-stored needs --chunks", refused["error"])
        # It sends nothing, so it works without xmemcli at hand.
        code, marked = run_main(["write", "--run", self.run_dir, "--xmemcli", "no-such-xmemcli", "--instance", INSTANCE,
                                 "--chunks", f"{chunks[0]['id']},{chunks[1]['id']}", "--mark-stored"])
        self.assertEqual(code, 0)
        self.assertEqual([m["chunk"] for m in marked["marked_stored"]], [chunks[0]["id"]])
        self.assertEqual(marked["not_unknown"][0]["status"], "not_written")
        self.assertEqual(self.calls("--no-wait"), 0)
        # Now it counts as written: neither a rerun nor --resend-unknown sends it again.
        code, report = self.write("--all", "--resend-unknown")
        self.assertEqual(report["instances"][INSTANCE]["already_written"], 1)
        self.assertEqual(self.calls("--no-wait"), len(chunks) - 1)

    def test_mark_stored_touches_only_the_instance_where_the_chunk_is_unknown(self) -> None:
        chunk = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))[0]
        rows = [
            {"at": "then", "instance": INSTANCE, "chunk": chunk["id"], "hash": chunk["hash"], "status": "unknown",
             "error": "it may have landed - connection reset"},
            {"at": "then", "instance": OTHER, "chunk": chunk["id"], "hash": chunk["hash"], "status": "completed", "write_id": "w"},
        ]
        Path(self.run_dir, "state.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        # The held chunk is listed with the reason its own log row gave.
        code, report = self.write("--chunks", chunk["id"])
        self.assertEqual(report["unknown"], [{"chunk": chunk["id"], "instance": INSTANCE, "error": "it may have landed - connection reset"}])
        # A check confirms one instance at a time: naming two is refused, so the other is never marked unseen.
        code, refused = run_main(["write", "--run", self.run_dir, "--instance", INSTANCE, "--instance", OTHER,
                                  "--chunks", chunk["id"], "--mark-stored"])
        self.assertEqual(code, 2)
        self.assertIn("takes one --instance", refused["error"])
        code, marked = run_main(["write", "--run", self.run_dir, "--instance", INSTANCE, "--chunks", chunk["id"], "--mark-stored"])
        self.assertEqual(marked["marked_stored"], [{"chunk": chunk["id"], "instance": INSTANCE}])
        code, marked = run_main(["write", "--run", self.run_dir, "--instance", OTHER, "--chunks", chunk["id"], "--mark-stored"])
        self.assertEqual(marked["not_unknown"], [{"chunk": chunk["id"], "instance": OTHER, "status": "completed"}])

    def test_mark_stored_records_the_write_the_check_found_and_not_a_later_one_of_the_same_text(self) -> None:
        # A write that may have landed (with the server's id, or sent with none back) and a later forced rewrite of the
        # same text that was refused: the check finds the first one stored, so --mark-stored records that one, and the
        # refused rewrite stands refused, so --resend-refused sends it again.
        manifest = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))[:2]
        rows = []
        for chunk, earlier_id in zip(manifest, ("w-expired", None)):
            sent = {"at": "then", "instance": INSTANCE, "chunk": chunk["id"], "hash": chunk["hash"],
                    "url": chunk["url"]}
            rows.append({**sent, "status": "sending"})
            if earlier_id:
                rows.append({**sent, "status": "unknown", "write_id": earlier_id, "error": "status expired"})
            rows.append({**sent, "status": "sending", "forced": True})
            rows.append({**sent, "status": "refused", "write_id": f"w-refused-{chunk['id']}", "error": "refused"})
        ingest.append_log(Path(self.run_dir, "state.jsonl"), rows)
        ids = [chunk["id"] for chunk in manifest]
        code, marked = self.write("--chunks", ",".join(ids), "--mark-stored")
        self.assertEqual((code, [entry["chunk"] for entry in marked["marked_stored"]]), (0, ids))
        _, status = run_main(["status", "--run", self.run_dir])
        self.assertEqual(status["instances"][INSTANCE]["unknown"], 0)
        self.mode("ok")
        code, report = self.write("--chunks", ",".join(ids), "--resend-refused")
        self.assertEqual((code, report["instances"][INSTANCE]["completed"]), (0, 2))
        self.assertEqual(self.calls("--no-wait"), 2)

    def test_a_lost_connection_stops_the_run_instead_of_leaving_every_chunk_unknown(self) -> None:
        self.mode("network_down")
        code, report = self.write("--all")
        self.assertEqual(code, 3)  # a stopped run, as for an exhausted quota
        self.assertIn("could not be reached", report["stopped"])
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)
        self.assertEqual(report["instances"][INSTANCE]["not_attempted"], 2)
        self.assertEqual(self.calls("--no-wait"), 1)
        # Once it is back, the same command sends the rest and holds the one in doubt for a check.
        self.mode("ok")
        code, report = self.write("--all")
        self.assertEqual(report["instances"][INSTANCE]["completed"], 2)
        self.assertEqual(report["instances"][INSTANCE]["unknown"], 1)

    def test_a_send_that_was_refused_leaves_the_chunk_as_it_was(self) -> None:
        run = ingest.Run(self.run_dir)
        rows = [
            {"instance": INSTANCE, "chunk": "c1", "hash": "A", "status": "completed", "write_id": "w1"},
            {"instance": INSTANCE, "chunk": "c1", "hash": "B", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c1", "hash": "B", "status": "not_sent"},
            {"instance": INSTANCE, "chunk": "c2", "hash": "A", "status": "completed", "write_id": "w2"},
            {"instance": INSTANCE, "chunk": "c2", "hash": "B", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c2", "hash": "B", "status": "failed", "error": "HTTP 400"},
            {"instance": INSTANCE, "chunk": "c3", "hash": "A", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c3", "hash": "A", "status": "not_sent"},
            # A forced rewrite of the stored version, refused as it was sent.
            {"instance": INSTANCE, "chunk": "c4", "hash": "A", "status": "completed", "write_id": "w4"},
            {"instance": INSTANCE, "chunk": "c4", "hash": "A", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c4", "hash": "A", "status": "failed", "error": "HTTP 400"},
            # A forced rewrite of the stored version, accepted and then failed on the server.
            {"instance": INSTANCE, "chunk": "c5", "hash": "A", "status": "completed", "write_id": "w5"},
            {"instance": INSTANCE, "chunk": "c5", "hash": "A", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c5", "hash": "A", "status": "queued", "write_id": "w6"},
            {"instance": INSTANCE, "chunk": "c5", "hash": "A", "status": "failed", "write_id": "w6", "error": "x"},
            # A first version refused: it was never stored, so it is due again.
            {"instance": INSTANCE, "chunk": "c6", "hash": "A", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c6", "hash": "A", "status": "failed", "error": "HTTP 400"},
            # A stored, then B may have landed (unknown, in flight, or no answer at all), then the
            # section changed back to A and A failed: the instance may hold B, so A is due again.
            {"instance": INSTANCE, "chunk": "c7", "hash": "A", "status": "completed", "write_id": "w7"},
            {"instance": INSTANCE, "chunk": "c7", "hash": "B", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c7", "hash": "B", "status": "unknown", "error": "x"},
            {"instance": INSTANCE, "chunk": "c7", "hash": "A", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c7", "hash": "A", "status": "queued", "write_id": "w8"},
            {"instance": INSTANCE, "chunk": "c7", "hash": "A", "status": "failed", "write_id": "w8", "error": "x"},
            {"instance": INSTANCE, "chunk": "c8", "hash": "A", "status": "completed", "write_id": "w9"},
            {"instance": INSTANCE, "chunk": "c8", "hash": "B", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c8", "hash": "B", "status": "pending", "write_id": "w10"},
            {"instance": INSTANCE, "chunk": "c8", "hash": "A", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c8", "hash": "A", "status": "queued", "write_id": "w11"},
            {"instance": INSTANCE, "chunk": "c8", "hash": "A", "status": "failed", "write_id": "w11", "error": "x"},
            {"instance": INSTANCE, "chunk": "c9", "hash": "A", "status": "completed", "write_id": "w12"},
            {"instance": INSTANCE, "chunk": "c9", "hash": "B", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c9", "hash": "A", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c9", "hash": "A", "status": "queued", "write_id": "w13"},
            {"instance": INSTANCE, "chunk": "c9", "hash": "A", "status": "failed", "write_id": "w13", "error": "x"},
            # B refused for certain, then a forced A refused: A is still what the instance holds.
            {"instance": INSTANCE, "chunk": "c10", "hash": "A", "status": "completed", "write_id": "w14"},
            {"instance": INSTANCE, "chunk": "c10", "hash": "B", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c10", "hash": "B", "status": "failed", "error": "HTTP 400"},
            {"instance": INSTANCE, "chunk": "c10", "hash": "A", "status": "sending"},
            {"instance": INSTANCE, "chunk": "c10", "hash": "A", "status": "failed", "error": "HTTP 400"},
        ]
        Path(self.run_dir, "state.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        latest = ingest.state_by_instance(run)[INSTANCE]
        self.assertEqual((latest["c1"]["hash"], latest["c1"]["status"]), ("A", "completed"))
        self.assertEqual((latest["c2"]["hash"], latest["c2"]["status"]), ("A", "completed"))
        self.assertNotIn("c3", latest)
        self.assertEqual((latest["c4"]["status"], latest["c4"]["write_id"]), ("completed", "w4"))
        self.assertEqual((latest["c5"]["status"], latest["c5"]["write_id"]), ("completed", "w5"))
        self.assertEqual(latest["c6"]["status"], "failed")
        for chunk in ("c7", "c8", "c9"):
            self.assertEqual((latest[chunk]["hash"], latest[chunk]["status"]), ("A", "failed"), chunk)
        self.assertEqual((latest["c10"]["status"], latest["c10"]["write_id"]), ("completed", "w14"))

    def test_a_write_in_progress_is_polled_until_it_lands(self) -> None:
        # The CLI answers exit 5 with the write's state while it is still in flight; more such
        # answers than the error budget must not give up on the write.
        self.mode("in_progress_status")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(code, 0)
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(self.calls("write-status"), 7)

    def test_a_queued_write_is_polled_on_rerun_not_sent_again(self) -> None:
        self.mode("pending")
        code, report = self.write("--chunks", self.first_chunk(), "--status-timeout", "1")
        self.assertEqual(report["instances"][INSTANCE]["pending"], 1)
        self.mode("ok")
        code, report = self.write("--chunks", self.first_chunk())
        self.assertEqual(report["instances"][INSTANCE]["completed"], 1)
        self.assertEqual(self.calls("--no-wait"), 1)

    def test_the_pilot_shows_objects_key_folding_and_overwrites(self) -> None:
        code, report = self.write("--chunks", self.first_chunk(), "--sync")
        self.assertEqual(code, 0)
        pilot = report["pilot"][0]
        self.assertIn("CliCommand[command='write'](purpose=\"writes\")", pilot["objects"])
        self.assertIn("CliCommand[command='read'].purpose: \"old text\" -> \"new text\"", pilot["objects"])
        # A field filled on an earlier record is shown, but is not an overwrite.
        self.assertIn("CliCommand[command='read'].usage: (empty) -> \"xmemcli read\"", pilot["objects"])
        self.assertIn("CliCommand(purpose=\"no key here\")", pilot["objects"])
        self.assertEqual(pilot["changed_records"], ["CliCommand(command='write')", "CliCommand", "CliCommand(command='read')"])
        # The pilot write was queued like any other (the fake refuses a waiting write) and its
        # report read back from its status.
        self.assertEqual(self.calls("--no-wait"), 1)
        self.assertTrue(any("CliCommand came out without its key field(s) command" in w for w in pilot["warnings"]))
        self.assertTrue(any("overwrote 1 value(s)" in w and "CliCommand.purpose" in w for w in pilot["warnings"]))
        self.assertEqual(pilot["server_notes"], {"overwritten_field_values": 1})
        self.assertEqual(pilot["tokens"], 30.0)
        self.assertIn(INSTANCE, report["token_estimate"])
        self.assertEqual(report["token_estimate"][INSTANCE]["based_on_chunks"], 1)
        saved = json.loads(Path(pilot["file"]).read_text())
        self.assertEqual(saved["overwrote_existing"][0]["old"], "old text")
        # Nothing but the token count is read from the trace.
        self.assertEqual(self.calls("trace"), 1)

    def test_a_pilot_rewrite_keeps_the_earlier_rounds_file(self) -> None:
        chunk = self.first_chunk()
        self.write("--chunks", chunk, "--sync")
        self.write("--chunks", chunk, "--sync", "--force")
        files = sorted(Path(self.run_dir, "pilot").glob(f"{chunk}__*.json"))
        self.assertEqual(len(files), 2)
        ids = {json.loads(path.read_text())["write_id"] for path in files}
        self.assertEqual(len(ids), 2)

    def test_the_pilot_asks_again_for_a_trace_not_yet_available(self) -> None:
        self.mode("trace_late")
        code, report = self.write("--chunks", self.first_chunk(), "--sync")
        self.assertEqual(code, 0)
        pilot = report["pilot"][0]
        self.assertEqual(pilot["tokens"], 30.0)
        self.assertIn("CliCommand[command='write'](purpose=\"writes\")", pilot["objects"])
        self.assertEqual(self.calls("trace"), 2)

    def test_a_key_that_is_present_is_not_reported_as_folding(self) -> None:
        summary = ingest.summarise_changes(
            {"created": {"objects": [{"name": "Plan", "identifier": "code='pro', tier=None", "fields": []}]}},
            {"Plan": ["code"]},
        )
        self.assertEqual(summary["warnings"], [])
        summary = ingest.summarise_changes(
            {"created": {"objects": [{"name": "Plan", "identifier": "code='pro', tier=None", "fields": []}]}},
            {"Plan": ["code", "tier"]},
        )
        self.assertEqual(len(summary["warnings"]), 1)
        self.assertIn("tier", summary["warnings"][0])

    def test_what_the_pilot_warns_about(self) -> None:
        keys = {"Plan": ["code"]}
        keyless = ingest.summarise_changes({"created": {"objects": [{"name": "Note", "identifier": "#1"}]}}, keys)
        self.assertEqual(keyless["warnings"], [])
        folded = ingest.summarise_changes({"created": {"objects": [{"name": "Plan", "identifier": "#2"}]}}, keys)
        self.assertIn("came out without its key", folded["warnings"][0])
        relinked = ingest.summarise_changes({"deleted": {"objects": [], "relations": [{"name": "offers"}]}}, keys)
        self.assertEqual(relinked["warnings"], [])
        # A previous value the server did not report is not taken for an empty one.
        unreported = ingest.summarise_changes({"updated": {"objects": [{"name": "Plan", "identifier": "code='pro'",
            "fields": [{"name": "price", "new_value": {"string_value": "10"}}]}]}}, keys)
        self.assertEqual(unreported["filled_existing"], [])
        self.assertIn("overwrote 1 value(s)", unreported["warnings"][0])
        shown = ingest.compact_pilot({"chunk": "c", "instance": INSTANCE, "section": "s", **unreported})
        self.assertIn("Plan[code='pro'].price: (not reported) -> \"10\"", shown["objects"])
        deleted = ingest.summarise_changes({"deleted": {"objects": [{"name": "Plan", "identifier": "code='pro'"}]}}, keys)
        self.assertIn("deleted 1 record(s)", deleted["warnings"][0])
        merged = ingest.summarise_changes({"merged_field_conflicts": [{"object": "Plan"}]}, keys)
        self.assertIn("key may be too coarse", merged["warnings"][0])

    def test_sample_and_ask(self) -> None:
        questions = Path(self.tmp.name) / "q.txt"
        questions.write_text("1. How does gamma work?\n# a comment\n- What is beta usage?\n")
        code, sample = run_main(["sample", "--run", self.run_dir, "--questions", str(questions)])
        self.assertEqual([p["title"] for p in sample["picks"]], ["Gamma", "Beta"])
        code, answers = run_main(["ask", "--run", self.run_dir, "--xmemcli", self.fake, "--instance", INSTANCE,
                                  "--questions", str(questions)])
        # xresponse by default: the report lists the selected records with plain values, and
        # counts the ones past the first fifteen.
        shown = answers["answers"][0]["answer"]
        self.assertEqual(shown["records"][0],
                         {"type": "Term", "id": "term='t0'",
                          "fields": {"term": "t0", "definition": "answer to How does gamma work?"}})
        self.assertEqual((len(shown["records"]), shown["more_records"]), (15, 2))
        self.assertTrue(Path(answers["file"]).exists())
        # The answers file keeps every record.
        self.assertEqual(len(ingest.read_jsonl(Path(answers["file"]))[0]["answer"]["objects"]), 17)
        code, single = run_main(["ask", "--run", self.run_dir, "--xmemcli", self.fake, "--instance", INSTANCE,
                                 "--questions", str(questions), "--read-mode", "single"])
        self.assertEqual(single["answers"][0]["answer"], "answer to How does gamma work?")
        # Every later round keeps the earlier rounds' answers.
        one = Path(self.tmp.name) / "one.txt"
        one.write_text("What is beta usage?\n")
        run_main(["ask", "--run", self.run_dir, "--xmemcli", self.fake, "--instance", INSTANCE, "--questions", str(one)])
        saved = ingest.read_jsonl(Path(answers["file"]))
        self.assertEqual([row["question"] for row in saved],
                         ["How does gamma work?", "What is beta usage?", "How does gamma work?", "What is beta usage?",
                          "What is beta usage?"])
        self.assertTrue(all(row.get("asked_at") for row in saved))

    def test_a_long_answer_is_shown_within_its_budget(self) -> None:
        answer = {"objects": [{"name": "Concept", "identifier": "", "fields": [
            {"name": "explanation", "value": {"string_value": "x" * 1000}},
            {"name": "rank", "value": {"int_value": n}},
            {"name": "type", "value": {"string_value": "field named type"}}]} for n in range(20)],
            "relations": []}
        shown = ingest.records_shown(answer)
        self.assertLess(len(shown["records"]), 15)
        self.assertEqual(len(shown["records"]) + shown["more_records"], 20)
        self.assertLessEqual(len(json.dumps(shown["records"])), 3500)
        first = shown["records"][0]
        self.assertEqual((first["type"], first["fields"]["type"], first["fields"]["rank"]),
                         ("Concept", "field named type", 0))
        self.assertEqual(len(first["fields"]["explanation"]), 204)
        # Nothing selected is shown as such, not as an error.
        self.assertEqual(ingest.records_shown({"objects": [], "relations": []}), {"records": []})

    _LINK = {"name": "GainedOption", "identifier": "command='sync', option='--dry-run'",
             "fields": [{"name": "since_version", "value": {"string_value": "2.4"}}],
             "relations": [{"object_name": "Command", "identifier": "command='sync'"},
                           {"object_name": "Option", "identifier": "option='--dry-run'"}]}

    def test_a_link_an_answer_carries_is_shown_with_its_ends_and_fields(self) -> None:
        # An answer that carries a link shows it with both ends and the values of the fields its relation
        # declares, not only a count of links.
        shown = ingest.records_shown({"objects": [], "relations": [self._LINK]})
        self.assertEqual(shown, {"records": [], "links": [
            {"type": "GainedOption", "id": "command='sync', option='--dry-run'",
             "ends": [{"type": "Command", "id": "command='sync'"}, {"type": "Option", "id": "option='--dry-run'"}],
             "fields": {"since_version": "2.4"}}]})

    def test_links_share_the_records_budget_and_the_first_is_always_shown(self) -> None:
        # One record fills the budget: the first link is shown all the same, and the other four are counted.
        record = {"name": "Command", "identifier": "command='sync'", "fields": [
            {"name": "summary", "value": {"string_value": "s" * 1000}},
            {"name": "notes", "value": {"string_value": "n" * 1000}}]}
        shown = ingest.records_shown({"objects": [record] * 3, "relations": [self._LINK] * 5}, budget=500)
        self.assertEqual((len(shown["records"]), shown["more_records"]), (1, 2))
        self.assertEqual((len(shown["links"]), shown["more_links"]), (1, 4))

    def first_chunk(self) -> str:
        manifest = ingest.read_jsonl(Path(self.run_dir, "manifest.jsonl"))
        return manifest[0]["id"]


if __name__ == "__main__":
    unittest.main(verbosity=2)
