---
name: ingest-docs
description: Use when the user wants to load a documentation corpus into xmemory — "ingest these docs", "load our documentation into xmemory", "import the docs so I can ask questions about them", "build a memory from this site / llms.txt / folder of Markdown", or wants to benchmark question answering over documentation. Works into new instances or one the user already has. Starts from the questions the user will ask, drafts or checks the schema, pilots a few sections so the user sees what comes out, then splits the docs by section and writes them in batches, resumably. Runs on xmemcli and a bundled script.
---

# Ingest documentation into xmemory

xmemory is a **first-party memory store**: it holds the data you explicitly save to your
xmemory instance, in xmemory's own backend. It does **NOT** read the assistant's built-in
memory, your past chat history, or your files, email, or cloud drives — it only stores and
returns what is written to this instance.

This skill turns a list of questions plus a documentation source into one or two populated
instances — new ones built for the docs, or one the user already has. The promise to the user, in one sentence: *give it your question list and the docs;
it drafts the schema, runs extraction on a few pages so you see what comes out, then splits the
docs by section and writes them in batches.* Every step below exists to make that true.

Two facts drive the design:

- **The schema decides what is kept.** An instance stores what its schema describes, so the
  schema comes from the questions; the docs are only input.
- **Extraction is most accurate on section-sized inputs.** So the corpus is split by section
  before anything is written, and every piece names its page and section.

## Ground rules

- **One question per message.** Use the client's option picker when 2–4 choices cover it.
- **Show every proposal before acting.** Create or write nothing without the user's go-ahead.
  There are three gates: before creating instances (with the pilot), before the bulk write, and
  before any schema change once data is in.
- **Script, not context.** Never read the corpus into your own context — no reading pages or
  chunks wholesale. The bundled script fetches, chunks, writes, retries and keeps the books. You
  read only the handful of sample chunks, the pilot output, and the answers.
- **The credential stays with xmemcli.** Never print, paste or export an API key; the script
  calls `xmemcli`, which reads its own credential.
- Write the product name lowercase: xmemory, including when you describe what you did.

## The bundled script

This skill includes [`scripts/ingest.py`](scripts/ingest.py). Resolve that linked resource to its
absolute installed path; it is `<ingest>` below. Run it with `uv`, which provides Python and the
script's pinned parser libraries (its lockfile `ingest.py.lock` sits beside it):

```bash
uv run <ingest> <command> ...
```

Without `uv`, `python3 <ingest> ...` (3.9 or newer) works for Markdown and plain-text sources
once `markdown-it-py` is installed for that Python; an HTML page then fails with a message saying
to run it with `uv run`.

Every command prints one JSON document on stdout and progress lines on stderr. Everything a run
produces — fetched pages, chunks, the manifest, the write log — lives in its **run directory**.
Use `xmemory-ingest/<short-name>` under the working directory; in a git repository, add the
line `xmemory-ingest/` to the local exclude file, `$(git rev-parse --git-path info/exclude)`,
unless it is already there: a local ignore that is never committed, so nothing a run saves is. Rerunning any command resumes from what the directory holds.

| Command | What it does |
|---|---|
| `discover SOURCE... --run DIR` | Lists the pages a source offers, grouped; sends nothing to xmemory |
| `prepare --run DIR` | Fetches the pages in scope, converts them to Markdown, splits them into chunks, writes `manifest.jsonl` |
| `sample --run DIR --questions FILE` | Picks the chunks that best match each question |
| `write --run DIR --instance ID... (--chunks IDS \| --all) [--sync]` | Writes chunks to every listed instance through xmemcli; `--sync` waits for each write and reports what it stored (the pilot, and any rewrite you want to inspect); `--force`, `--resend-unknown`, `--resend-refused`, `--repeated-paths-keyed`, `--shared-sources-keyed` and `--mark-stored` are explained where they are used |
| `status --run DIR` | What has been written, per instance |
| `ask --run DIR --instance ID... --questions FILE` | Runs the questions through `xmemcli read` |

### Searching the chunks

Each chunk is a file in `<run>/chunks/`, named by its chunk id plus `.md` — the id that
`--chunks` takes. To find the chunks that mention something, search for a literal term:
`grep -rlF -- '<term>' <run>/chunks` (the `--` lets a term like `--force` through; in PowerShell,
`Select-String -Path <run>\chunks\* -SimpleMatch -List '<term>' | Select-Object Path`). Read at
most three of the matches; when many match, narrow the term rather than reading more.

### Checking what is stored

To see whether a value is in an instance, list every record of the type that would hold it,
save the list, and search it locally:

```bash
xmemcli --json --instance-id <id> read --read-mode raw "List every <Type> with all its fields" > <run>/check-<Type>.json
grep -F -- '<part of the value>' <run>/check-<Type>.json
```

(In PowerShell, `Select-String -Path <run>\check-<Type>.json -SimpleMatch '<part of the value>'`.)
The saved JSON escapes accented letters, quotes and backslashes, so search for a plain ASCII
part of the value without them.

A value that belongs to one link is stored in a field its relation declares, not on either thing:
list that relation's links with their ends and search that listing the same way.

```bash
xmemcli --json --instance-id <id> read --read-mode raw "List every <Relation> link with its ends and all its fields" > <run>/check-<Relation>.json
```

Ask for the whole type and search the saved listing: a direct check that does not depend on
how a condition in the question is worded. A full listing without the value counts as not
stored; for a type with very many records, confirm the listing covers them all before treating a
miss as final. When the question is whether one chunk's write landed, search for a value only
that chunk states; a record other chunks also produce does not show it.

## 1. Preflight

```bash
xmemcli --json status
xmemcli --json auth status
```

Read the fields, not the exit codes:

- **`command not found`** → ask to install it: `uv tool install --upgrade xmemcli`. If the
  install says its directory is not on `PATH`, use the path it printed in place of `xmemcli`.
- **`version` below `2.0.0`** → `uv tool install --upgrade xmemcli`. An older client can no
  longer finish the emailed sign-in, and the pilot shows what each write changed, which the CLI
  reports from 1.5.1.
- **`auth status` says `"authenticated": true`** → ready, whether the key comes from a sign-in
  or from `XMEM_API_KEY` in the environment. Go by `auth status` here: `status` reports only a
  sign-in, so it says `false` when the key comes from the environment.
- **`"authenticated": false`, or an `error` with `"stage": "auth"`** → the key is missing or was
  rejected:
  - **while `XMEM_API_KEY` is set** (check with `[ -n "$XMEM_API_KEY" ]`, or
    `[bool]$env:XMEM_API_KEY` in PowerShell — never print it) → that key takes precedence over a
    sign-in, so signing in would not help: ask the user to replace or unset it;
  - **otherwise** → sign in (below).
- **Any other `error`** → the CLI could not check the key (network, server, configuration); show
  the error and stop. Signing in does not fix it.

To sign in, ask for the email address of the user's xmemory account and run
`xmemcli auth login --rc-dir "$HOME" --email <their-address>` for them: tell them first that a
sign-in email is on its way and their one action is pressing **Approve**. The command waits up to
ten minutes, so give it a long timeout, and do not start a second attempt while one is waiting —
each attempt sends another email; once the key exists, running it again sends none.
`--rc-dir "$HOME"` keeps the key in `~/.xmemrc.json`, out of the docs directory. Without `--email`,
the same command opens the Console in a browser instead. If the emailed sign-in stops because the
organisation has no default API role yet, xmemory sets it. Meanwhile, sign in with
`xmemcli auth login --rc-dir "$HOME"` and create a key with a role on the Console's **API Keys**
page.

Then check `uv --version`. When `uv` is missing, ask to install it — `xmemcli` is usually
installed with it — or, for sources that are all Markdown, use `python3` 3.9 or newer with
`markdown-it-py` installed for it.

## 2. Inputs

Ask for three things, **one per message**:

1. **Where the docs go** — new instances built for them (the default, steps 4–6), or an instance
   the user already has. If they already have one, list their instances with
   `xmemcli --json org list instances` and let them pick (from a long list, ask for the name and
   match it; with `"degraded": true`, some instances come as an `id` alone, so ask for the id
   there); then follow
   [Into an existing instance](#into-an-existing-instance) in place of step 4.
2. **The question list** — 20 to 30 questions the user will actually ask, pasted or as a file.
   Save them one per line to `<run>/questions.txt`. Fewer than ten is fine; say the schema will
   only be as wide as the questions.
3. **The doc source** — anything: a site root URL, `llms.txt`, `llms-full.txt`, `sitemap.xml`,
   page URLs, a folder of Markdown or HTML, or `@list.txt` (one URL or path per line; quote it as
   `'@list.txt'` in PowerShell). For a site
   root the script finds `llms-full.txt`, `llms.txt` or `sitemap.xml` itself, and it prefers each
   site's own Markdown rendering of a page over its HTML. The script reads Markdown, MDX, plain
   text and HTML; anything else is converted first (below).

Then show what the source holds and settle the scope:

```bash
uv run <ingest> discover <source>... --run <run>
```

Show the groups (name, page count, examples) and ask which are in scope — a multi-select when
there are few groups, free text otherwise. Apply it by running `discover` again with
`--include TEXT` / `--exclude TEXT` (each matches a substring of a page's URL, group or title,
case aside, or, written `=URL`, the page at exactly that URL alone; repeatable) until the pages
in scope are what the user meant: `in_scope_pages` lists them (the
first 60; `pages_file` holds every page with its `in_scope` flag). The run remembers the scope: a
later `discover` without those flags keeps it, and `--reset-scope` clears it. Filters an earlier
version of this script saved keep reading as text, `=` included, until a flag replaces them.

### Other document formats

`discover` lists what it could not take under `skipped_documents`, by file type, with a few
paths per type under `skipped_examples`; `skipped_file` holds every skipped path with its type.
Nothing there is lost silently: tell the user what was
left out and offer to convert it to Markdown files in `<run>/converted/`, then pass that folder
to `discover` as one more source.
Convert with a tool or a small script — never by reading the files into your context:

| Format | Convert with |
|---|---|
| PDF | `pdftotext <file>.pdf <run>/converted/<name>.md` (poppler). A scanned PDF has no text to extract: it needs OCR first (`ocrmypdf`), so say so. |
| Word (`.docx`), PowerPoint (`.pptx`), OpenDocument, RTF, EPUB, reStructuredText, AsciiDoc, LaTeX, Org, Jupyter notebooks | `pandoc <file> -t gfm -o <run>/converted/<name>.md` — a recent pandoc; older releases cannot read PowerPoint or AsciiDoc. The old binary `.doc` / `.ppt` need saving as `.docx` / `.pptx` first (`soffice --headless --convert-to docx --outdir <run>/converted <file>`). |
| OpenAPI / Swagger specs (`.yaml`, `.json`) | A short script that writes one Markdown section per operation — method and path as the heading, then summary, parameters and responses — so every endpoint becomes its own chunk. A local file is listed when it opens as a spec, a linked one when its file name says so (`openapi.json`, `swagger.yaml`, `api-docs.json`). Other JSON and YAML is counted as site configuration under `skipped_other`, with a few names under `skipped_config_examples` and all of them in `skipped_file`: glance at them in case a spec goes by another name. |
| Spreadsheets, CSV | Ask first: a sheet of reference values can become Markdown tables through a short script; a data export is not documentation. |

A missing tool is the user's to install (`brew install poppler pandoc`, or the system's package
manager) — ask, and do not try to work around it. A page that failed in `prepare` with *no
readable text* is rendered by JavaScript; ask whether the site offers `llms.txt`, Markdown copies
or an export instead. Pages behind a sign-in need an export from the user.

## 3. Chunk

```bash
uv run <ingest> prepare --run <run>
```

Nothing is sent to xmemory here. The script splits each page on its headings — one chunk per
page when it fits, else per section, else per subsection — packs small neighbouring sections
together, and caps chunks at 6,000 characters. It never splits a table row (a long table is cut
between rows with its header repeated), and keeps a code block whole, one inside a list or a
quote included, unless it alone runs past 18,000 characters, when it is cut between lines. Every
chunk starts with its context:

```
Page: <title> > Section: <path>
Source: <url>
```

and keeps the page's text as written, headings included, with a `Section path: <path>` line
above each heading: the section's full heading path, every heading above it counted. The text
before the page's first heading has the path `(before any heading)`.

Report pages loaded, pages that failed (and why — a JavaScript-rendered or signed-in page cannot
be fetched), the chunk count and sizes. On Windows, a chunk listed under `too_long_for_windows`
cannot be passed to the CLI: shorten that section in the source before writing. Report
`pages_repeating_a_heading_path` too, with a few of its `repeated_heading_paths`: the pages that use
one heading path for more than one section, which the keys below must allow for (the report shows
20; the file `repeated_paths_file` lists every such page with every such path, and a write passing
`--repeated-paths-keyed` sends every such chunk it selects that is due, so check every listed path
before acknowledging a `write --all`), and
`pages_sharing_a_source` with its `shared_sources`: pages whose `Source:` lines xmemory may read
as one ([Keys](#keys-settle-them-in-the-pilot)); the report shows 20 of them, and the file
`shared_sources_file` lists every one with every page. Report `sections_a_cut_would_change` too: sections
too long for one chunk whose cut would change what the parser reads in them (a table's rows, inline
code, a code block or a heading, by its text and whether a list or a quote holds it, as with code inside
a list inside a quote, text read as a heading once a cut starts a line with it, or a list item's heading
a cut leaves outside the item), and sections with a chunk a boundary cuts off from raw HTML an
earlier chunk opens (a textarea or a comment running on past a section's end), so it would read a
heading tag that HTML holds as a heading; `write` holds every chunk of a section a cut changes, and
each such chunk, under `held_cut_changed`, below (the report shows 20, with
`sections_a_cut_would_change_count`). Leave `--max-chars` alone unless the pilot gives a reason.

## 4. Question analysis

Group the questions by shape and show the grouping as a table:

- **Exact lookups** — a value of a named thing: a product code, a price, a version, an endpoint,
  a flag, a limit.
- **Descriptive** — how or why something works, procedures, comparisons.

Propose one **tight** instance for the lookup groups and, when descriptive questions exist, one
**broad** instance for them. The user picks one or both. Name each in 2–4 words.

## 5. Schema — you write the XMD

Read the XMD guide first and follow it: fetch `https://xmemory.ai/xmd/index.html.md` (the
Markdown copy of https://xmemory.ai/xmd/). Write the schema yourself from the questions; do not
hand it to a generator. The guide is your reference, not part of the corpus: read it whole even
when the docs being loaded include it. Take from it how to write the XMD; this workflow tests
extraction in the pilot below, once the user approves it, not in a separate step before the
instance exists.

Look at how the docs phrase things before you write: run `sample` on the questions and read five
of the chunk files it names, spread across the question groups — those five only.

```bash
uv run <ingest> sample --run <run> --questions <run>/questions.txt
```

Write one XMD file per instance, `<run>/<instance-slug>.xmd.yml`:

- **Objects** for the things the questions ask about, **fields** for the values they ask for,
  **relations** only where a question crosses from one thing to another.
- **A value that belongs to one link, not to either thing** — the role a person has on a project,
  the version in which a command gained an option — goes in a field the relation declares of its
  own (`fields` on the relation, shaped like an object's fields). Text writes set it from what the
  chunk states about that link; text tells two links between the same two things apart only by a
  relation key that names such a field. A number that belongs to one link — a quota, a limit, a
  price — goes on an object of its own connected to both things, with a field description that
  says how the docs write it: text writes set a number in a relation's field only from some
  spellings and markup, and a sample of pages cannot show that every page, now and after a
  refresh, writes it so.
- **Descriptions are extraction rules**, not labels: what qualifies and what does not, units and
  formats, how to tell similar fields apart, enum decision rules. Say in descriptions that each
  input starts with a `Page:` / `Section:` breadcrumb and a `Source:` URL, and that a value's
  subject (the product a limit belongs to, say) may come from that breadcrumb rather than the
  paragraph.
- For the broad instance, model the subjects the descriptive questions ask about — features,
  procedures, concepts — with text fields that keep the explanation.
- **Provenance is optional but cheap.** Decide on a `SourcePage` object keyed on `url` (every
  chunk carries its `Source:` line, so this key is always present) with a relation to the
  extracted records, so answers can name their page; leave it out when it would bloat a small
  schema. The schema table shows the choice, so the user can change it at the gate.

### Keys: settle them in the pilot

A primary key is a **unique constraint**: two mentions with the same key values are one record.

- **Key only on values the docs always state.** Records are matched by their key, and a write
  with a record that leaves out a key value is refused whole: nothing of its chunk is stored, and
  `write` holds the chunk as `refused`. Key only on
  values that are stated *every* time the thing is mentioned — a product code, an endpoint path, a version number,
  a command name — and mark those fields `required: true`. Use a composite key when one value is
  not unique alone (`[product, version]`).
- **Every object needs a key.** When no single value is stated every time, key on the
  combination that is (`[product, version]`). For a thing a section of a page introduces, with no
  such value, key on where it is introduced, `[source_url, section]`, two required text fields
  described as:
  - `source_url`: the chunk's `Source:` line, as written (two pages whose `Source:` lines differ
    only in case, accents or other signs xmemory reads alike, `/API` and `/api` or `/rate–limits`
    and `/rate-limits`, read as one to xmemory: `prepare` lists them under `shared_sources` and
    `write` holds their chunks under `held_shared_source`, below; so are pages whose sources
    differ in punctuation alone, `/v1.10` and `/v11.0`, which xmemory may tell apart, and a page
    whose source reads as one the run wrote before, though that page failed to load or left the
    scope since; if two are
    one page, leave all but one out with `--exclude =URL`, its exact URL, and prepare again,
    repeating the run's earlier excludes with it, since a new `--exclude` replaces them; if they
    are different pages, key every type keyed on the source, a page record keyed on its URL
    included, on a value its records state as well, or leave such records out, then pass
    `--shared-sources-keyed` on the write that sends them, once every collision in
    `shared_sources_file` is checked);
  - `section`: the section the thing sits in, as the chunk names it: the nearest `Section path:`
    line above it in the chunk's text, without that label (the chunk writes one above every
    heading, a thing the heading itself names included, above the text before the page's first
    heading, `(before any heading)`, at the start of a part that begins inside a section, and again
    after any of the page's own text that reads like one, a line of a paragraph, list, quote or
    table included, with the section's full path, `Install > API > Limits > Mobile > Examples`). A
    `Section path:` line counts only when it stands on a line of its own and a blank line or the
    line `(This heading path appears more than once on this page.)` follows it, as every line the
    chunk writes does; one inside a code block, a quote, a list or a table, or in a heading's own
    text, is the page's text, never the section. A heading inside a list item or a quote, or an HTML
    heading element (`<h2>`) anywhere in the page, opens no path of its own, so its section's path
    counts as repeated (below).
    A heading's own title is not enough: two sections of one page often share one
    (`Mobile > Examples` and `Desktop > Examples`).

  This key suits only a type that one section introduces at most once. When a section can
  introduce several things of the type (two limits in one `Examples` section), add the value
  that tells them apart, such as the thing's name (`[source_url, section, name]`). Records keyed
  this way stay separate per section, so a thing described in several sections may appear more
  than once.

  A page can also use one heading path for two sections (two `Limits > Examples`), or two that
  xmemory may match as one key (`Łódź` and `Lodz`; paths are compared with case, accents,
  spacing and punctuation aside, more loosely than xmemory compares keys). Each such section's
  path line is followed by the line `(This heading path appears more than once on this page.)`
  in the chunk, and `prepare` reports those pages. A page whose own text reads like a path line
  (`Section path: …` in an example, a list, a table or a heading, under any markup) is treated
  the same way: the path it names counts as repeated, and the chunk holding that text is held too. The path cannot tell
  such sections apart, and neither can their order on the page, which changes when the page
  does. Where the corpus repeats a path, key any type keyed on its section on a value its
  records state as well, such as the thing's name (`[source_url, section, name]`), marked
  `required: true`. A write with a record that
  states no such value is refused whole, with a fix line for that record: nothing of the chunk is
  stored, and `write` holds it. Change the description so extraction leaves such a record out,
  then `--resend-refused`: that section's thing is left out, rather than stored under another
  section's key, and the chunk's other records are stored. `write` holds every chunk with a
  repeated path unless that `write` is told the keys allow for it: pass `--repeated-paths-keyed`
  once the keys are settled so. Nothing is remembered: it releases those chunks for that write's
  `--instance`s alone, and a later `write` without it holds them again, so pass it on a later
  `write` only while the keys still allow for repeated paths.
- **Settle keys in the pilot.** A key can never be removed later, and changing one needs the
  stored records to be distinct under the new key — `xmemcli schema dry-run` says whether they
  are. A documentation corpus mentions the same things in many sections, so the pilot is the
  easy moment to get keys right: while an instance holds only a handful of sections, a key change
  costs no more than a fresh pilot instance.
- Never add a generated id just to link records: a relation links them without one.
- **A keyed record collects every section that mentions it.** Each write that names a keyed
  record can set its fields, and the latest value stands. On an object many sections mention —
  a product, an API endpoint, a command — keep to fields the docs state the same way wherever
  the thing appears, and leave out catch-all text such as `notes`. Model a fact that differs from
  section to section as its own keyed object: each parameter of an endpoint as a `Parameter`
  keyed on `[endpoint, name]`, not a `parameters` field on the endpoint. When most sections
  mention the thing only in passing, say in the object description which sections may create or
  update it ("only a section about the product itself, not one that lists it among others").

Validate each file until it passes (exit 0; a pass prints the schema back, normalised):

```bash
xmemcli xmd validate <run>/<instance-slug>.xmd.yml
```

When the account sees more than one cluster, `xmd validate` and `instance create` say so. Pick
the cluster yourself: for an instance that already exists, pass `--instance-id <id>` before the
command; for a new one, take the cluster the user's other instances are on, else the one named
`Default` (`xmemcli --json org list clusters` lists them), set `XMEM_CLUSTER_ID=<its id>` for
both commands, and say which one you used. Ask only when neither settles it — their instances
spread over several clusters and none is named `Default`.

Show each instance as a table — objects, their fields (type, required, allowed values), keys,
relations, and whether `SourcePage` is in — not raw YAML unless asked.

Pick the pilot now, so the gate can name it: 5–10 chunks that cover every question group. Write
one or two representative questions per group to `<run>/pilot-questions.txt` and run `sample` on
that file; its `chunk_ids` line is the starting point. `sample` matches words, not meaning, so
look at the first lines of each pick (the pilot shows them anyway): when one does not hold its
question's answer, [search the chunks](#searching-the-chunks) for a term the answer would contain
and pilot that chunk instead.

**Gate 1.** Ask: "Create <names> and write these <N> pilot sections to them?" — list the
sections — *Create and pilot* / *Change something*.

### Into an existing instance

When the docs go into an instance the user already has — one they prepared for them, one that
already holds other docs, or one with their own records — its schema is the starting point: it
is extended, never replaced. Follow these items in place of step 4; step 5's guidance — the XMD
guide, `sample`, the five chunks, keys — applies to what you add.

1. Read the schema: `xmemcli --json schema get <id>`. Show it as a table (objects, fields, keys,
   relations), then map every question to the field that would hold its answer, an object's or one
   a relation declares (for a number that belongs to one link, an object's only, as above), and
   list the questions with no place in it. When most questions have no place, say so and offer
   new instances for the docs (steps 4–6) instead of reshaping theirs.
2. For questions with no place, write additions — new fields, objects or relations, with
   descriptions that mention the `Page:` / `Section:` breadcrumb. Start from
   `xmemcli schema get <id> -o <file>`, edit that file, `xmemcli xmd validate` it, then
   `xmemcli schema dry-run <id> --schema-file <file>`, show the preview, and on approval
   `xmemcli schema update <id> --schema-file <file>`. Leave the existing keys alone unless the
   user asks, and change one only if the dry-run finds no colliding records. A relation's fields
   are declared when the relation is added: for a value that belongs to one link of a relation
   already in their schema, add an object of its own connected to both things, or, for a value
   other than a number, a new relation that declares the field.
3. Say plainly what writing docs here does, as their schema defines it: records the docs name
   are updated in place, values already there included, and new records are added.
4. Pick the pilot as above, grouping the questions by shape as step 4 does. **Gate 1** becomes:
   "Write these <N> pilot sections to <name>?" — *Write the pilot* / *Change something*.

Then run step 6 without the create. Its `overwrote … value(s)` warnings show which values
already in the instance the docs replace; show them, so the user sees it before the bulk write.
A fix goes into their schema as in item 2; then write the pilot chunks again with
`--chunks <ids> --force --sync`, and say that a rewrite updates keyed records in place but does
not take back what the earlier version stored — records of an unkeyed object may be stored again
beside the first ones. A stray record the pilot created (a thing the docs only mention in
passing, say) can be removed by a structured write, as under **Stored wrong** in
[Verify](#8-verify), once the description that produced it is fixed — only a record the pilot
created: its pilot files list them under `objects` and, for unkeyed types, `server_notes` →
`created_keyless_objects`. If a key must change and the dry-run refuses it, do not replace their
instance — offer a separate instance for the docs and let the user decide.

## 6. Create and pilot

```bash
xmemcli --json instance create --name "<Name>" --description "<one line>" --schema-file <run>/<instance-slug>.xmd.yml
```

Keep each returned instance id. The CLI picks the cluster when there is exactly one; with more
than one, use the cluster chosen at validation (step 5). On an instance-limit error,
say the plan's limit is reached, point at the Console, and stop — never delete anything to make
room.

If the create is refused because an object has no primary key, give that object one by the key
rules above and create again. Key fields are always stored as required, and the create may warn
that it made some required: mark every key field `required: true` in
`<run>/<instance-slug>.xmd.yml`, so the file matches the instance whether or not a warning was
shown.

Then write the pilot chunks for real to every chosen instance, waiting for each. Where two links
share both ends and it matters which one a write changes, first read those links with their key
values, so the reads after the write have something to compare with:

```bash
uv run <ingest> write --run <run> --instance <id> [--instance <id2>] --chunks <chunk_ids from sample> --sync
```

These are real writes into the instance; they count as done, and the bulk write skips them.
The report shows, per chunk and instance, what each write stored — records created with their
field values, fields it changed or filled on earlier records (old → new, `(empty)` → new) — plus
warnings, the xmemory tokens the write used, and a Console link; `pilot/*.json` holds the full
record, one file per write (the chunk id and the write id are in its name), so earlier rounds
stay. A chunk lists up to 15 records; `more_objects` counts the rest, so when a record you
expected is not listed, look in that chunk's `pilot/*.json` file. Show each chunk's section and
first dozen lines (read those pilot chunk files only) next to what came out of it, with the values
each write set or changed on links, old and new, read from its `pilot/*.json` file (a changed
link value there names only the link's ends, so where two links share both ends, read those links
with their key values again and compare with the read before the write; say where the reads cannot
tell which link changed), then the `token_estimate` projection for the whole corpus, in xmemory
tokens — the usage unit, not model tokens. It is projected from this command's writes that report
tokens (`based_on_chunks` counts them), so take it from the full pilot; a run of one or two chunks
projects roughly at best.

Check, and say what you see:

- Does each question group's information come out as fields? The report lists what each write
  changed (`changed_records`), not everything it extracted: a record extracted exactly as an
  earlier chunk or round already stored it is not listed. So an empty report from a chunk that
  clearly holds the answer is inconclusive — [check what is stored](#checking-what-is-stored)
  for that answer; only when it is missing is a description too narrow. A record with
  `report_error` landed but its report could not be read: look at that write in the Console.
- **`came out without its key`** — a keyed object was extracted without a key value; the server
  refuses such a write (`refused`, below). Fix the key or the description that should fill it.
- **`refused`** — nothing of that write was stored: a record extracted from the chunk leaves out a
  key part, is a new record left without a usable value for a required field once its declared
  defaults and the write's changes are applied, or would clear a required field with no later
  change in the write giving it a value again or deleting the record (an update that leaves a
  required field out keeps the stored value; a null, or a blank that is not one of the field's
  allowed values, is no value, whether the write gives it or the schema declares it as the
  default). The report
  lists the chunk under
  `refused` with the server's message, which gives a line with its fix for each of up to 20
  incomplete records, and those records under `records_to_fix` (up to 100 a write, with
  `more_incomplete_records` counting the rest), each with what is `missing` and what it
  `would_clear`. A key part or required field the chunk states needs a description that makes
  extraction state it; one the docs do not state every time the thing is mentioned does not belong
  in the key, or should not be required (see [Keys](#keys-settle-them-in-the-pilot)). A required
  field a record would clear needs a description that gives it a value or leaves it out, so the
  stored value stays.
- **`merged_field_conflicts`** — the server merged records whose values disagree: the key may be
  too coarse. Other `server_notes` buckets are counts for information.
- **`overwrote … value(s)`** — a write changed a record an earlier chunk wrote, and the warning
  names the fields. Fine when it is the same thing described again (a page title refined, a
  purpose reworded); a sign the key is too coarse when two different things now share one record.
  When the field is catch-all text (a `notes`, a list of parameters) on a record many sections
  mention, each section replaces what the last one said: give that fact its own keyed object, or
  say which sections may fill it (see [Keys](#keys-settle-them-in-the-pilot)).
  Pilot writes run four at a time, so which chunk wrote first can differ from round to round.
- **The same thing as separate records** of an unkeyed object across chunks — it needs a key,
  and now is when it can still get one cleanly.
- **`deleted`** — unexpected when loading documentation; find the description that
  made it.

Fixing it: edit the XMD, `xmemcli xmd validate` it, and apply the fix through **a fresh pilot
instance**: create a new instance from the corrected schema (with approval) and write the pilot
chunks to it with `--sync`. The pilot holds only a handful of sections, so this is cheap, and the
new instance starts with nothing left over from the earlier version — a stray record the earlier
descriptions produced (a thing the docs only mention in passing, say) is simply not there. A
rewrite into the same instance would update keyed records in place but keep what the earlier
version stored: records of an unkeyed object stored again beside the first ones, and a record
the fix now names differently under its old name too. From then on name the new instance in
`write` in place of the old one; `status` still lists the old one as unwritten, which is
expected.

The superseded instance holds only pilot sections. Name it and its id, and ask the user to delete
it in the Console straight away, so the organisation holds only the instances in use; this
matters most in an organisation other people work in. If creating the fresh instance hits the
plan's instance limit, ask the user to delete the superseded one first, then create again. A
fresh instance is for instances this skill created: an instance the user already had is never
replaced, and takes its fixes as in [Into an existing instance](#into-an-existing-instance).

Repeat until the user is satisfied. A pilot write the server has not finished when the wait runs
out is `pending`: rerun the command later without `--force`, and it collects the write and its
report without sending it again. With `--force`, it waits for that write to finish and then
sends the chunk again, so a rewrite never overlaps an earlier copy and its report is the
rewrite's own. A write reported `unknown` may have landed; the report names its chunk, and no
later run sends it on its own. [Check whether it landed](#checking-what-is-stored), then handle it
as under **`unknown`** in [step 7](#7-bulk-write).

If the pilot shows no token figures and a `tokens_error` about a Console origin (an API other than
`https://api.xmemory.ai`), set `XMEM_CONSOLE_URL` to the Console paired with that API and rerun;
everything else in the report does not depend on it.

## 7. Bulk write

**Gate 2.** State, then ask to start:

- chunks × instances = writes, minus the pilot chunks already written;
- the projected xmemory tokens from the pilot against what is left of the quota:
  `xmemcli --json --instance-id <id> quota` lists usage and limit per window when the plan sets
  them; when it lists nothing or reports an error, ask the user to check the plan in the
  Console. A run that hits a quota stops cleanly and resumes later;
- the time it may take: the first full pilot's `seconds` divided by its chunks, times the chunks
  left, is a rough guide (the pilot runs four writes at a time and also builds its reports, so
  it errs long; at `--concurrency 8`, expect less); say that an interrupted run resumes where it
  stopped. For a corpus of several hundred chunks or more, offer `--concurrency 8`: more writes
  in flight shorten a long run.

```bash
uv run <ingest> write --run <run> --instance <id> [--instance <id2>] --all [--concurrency 8]
```

Every chunk goes to every chosen instance; each schema keeps what it describes. A large corpus
takes a while: run it as a background task if the client supports one and check its progress lines
now and then; otherwise give it a long timeout. An interrupted run sends nothing more; writes
already sent finish on the server, and the same command picks them up without sending them
again. That includes a background task the client stopped at a time limit, with no report:
run the same command again. Only one `write` or `prepare` runs per run directory at a time.

When it ends, report per instance: `completed`, `already_written`, `failed`, `refused`,
`pending`, `unknown`, `not_attempted`, and `stopped` if set. The bulk write does not count tokens per write;
the Console shows what the run used.

- **Quota** (`stopped: quota exhausted…`) — say which limit; the same command resumes after the
  reset or a plan change.
- **Unreachable** (`stopped: xmemory could not be reached…`) — run the same command again once
  it answers; the write that was leaving when it stopped comes back as `unknown`, settled as
  below.
- **`failed`** — list the chunk ids and errors; the same command retries them. A write that keeps
  failing with the same error needs a look at that one chunk. One whose file no longer matches the
  manifest, as after a `prepare` that stopped before it finished, is not sent; once `prepare` runs
  again, it is written or held like any other chunk.
- **`refused`** — nothing of that write was stored: a record extracted from the chunk leaves out a
  key part, is a new record left without a usable value for a required field once its declared
  defaults and the write's changes are applied, or would clear a required field with no later
  change in the write giving it a value again or deleting the record (an update that leaves a
  required field out keeps the stored value; a null, or a blank that is not one of the field's
  allowed values, is no value, whether the write gives it or the schema declares it as the
  default). The report
  lists them under
  `refused`, including those held from earlier runs, with the server's message (a line with its
  fix for each of up to 20 incomplete records) and those records under `records_to_fix`; it lists
  at most 20 chunks, `refused_count` gives how many there are, and the run's state log (`log` in
  the report) holds every one, so work through them all. Apart from that, the server lists up to
  100 incomplete records a write: a chunk with more gives `more_incomplete_records`, the count it
  did not list. A refused chunk is held: it is not sent again on its own while its text
  is unchanged. For each record it names:
  - **the chunk states what is missing** → the description that should carry it is too narrow:
    propose the fix as in [step 8](#8-verify), then send the chunk again with
    `write --chunks <ids> --resend-refused`;
  - **the chunk does not state it** → fix the description so extraction leaves such a record out,
    then `--resend-refused`; to store that record anyway, ask the user for what is missing and
    write it by its whole key with a structured write, as in [step 8](#8-verify);
  - **a record would clear a required field** (`would_clear`) → fix the description so extraction
    gives that field a value, or leaves it out to keep the stored one, then `--resend-refused`, so
    the record's other values are stored with it.
- **`held_repeated_path`** — a chunk holds a heading path its page uses for more than one section,
  and the write was not told the keys allow for that: it was not sent. The report lists up to
  20 under `held_repeated_path`, with `held_repeated_path_count` and what to do in
  `held_repeated_path_next`. Key every type keyed on its section on a value its records state as
  well ([Keys](#keys-settle-them-in-the-pilot); check the change with `xmemcli schema dry-run`),
  checking every page and path `repeated_paths_file` lists, then write again with
  `--repeated-paths-keyed`. Nothing is remembered: it releases them for
  that write alone, and a later `write` without it holds them again. `status` counts them.
- **`held_shared_source`** — a chunk comes from a page whose `Source:` line xmemory may read as
  another page's (`shared_sources` in `prepare`), and the write was not told the keys keep such
  pages apart: it was not sent (`held_shared_source_count`,
  `held_shared_source_next`). One page twice → `--exclude =URL`, with the run's earlier excludes,
  which it replaces; that alone ends the hold when the run never wrote the page left out. When it
  did, its stored records are that same page's, under a source xmemory reads as the kept one's, so
  pass `--shared-sources-keyed` on the write that sends the kept page;
  different pages → key every source-keyed type on a value its records state as
  well, or leave such records out, then write again with `--shared-sources-keyed`, once every
  collision `prepare` lists in `shared_sources_file` is checked: it releases every such chunk that
  write sends, for that write alone, and a later `write` without it holds them again.
  `--repeated-paths-keyed` does not release them. `status` counts them. A held chunk with a
  `cause` collides with a page compared only because a write an earlier version logged by its chunk
  alone names no page (`shared_sources_untraced` in `prepare`): that write may have stored records
  under any page's source, so the hold stays on the safe side, released the same way.
- **`held_cut_changed`** — a chunk is part of a section too long for one chunk, and cutting that
  section changes what the parser reads in it, or a boundary cuts the chunk off from raw HTML an
  earlier chunk opens (a textarea or a comment running on past a section's end), so it would read a
  heading tag that HTML holds as a heading (`sections_a_cut_would_change` in `prepare`): it was
  not sent, whatever the write was told (`held_cut_changed_count`, `held_cut_changed_next`). Split
  the section on its page under headings of its own, close such an element in the section that
  opens it, or raise `--max-chars` so the text fits one chunk, then `prepare` again. No flag releases them.
  `status` counts them.
- **`pending`** — still processing when the wait ran out; the same command checks them again
  without resending. A write of an earlier text of a chunk (a refresh changed it) is followed the
  same way before the new text is sent, so two writes of one chunk never run at once.
- **`unknown`** — the script could not confirm the outcome (for example, the connection dropped
  before the answer arrived), or the write is too old for its status to be looked up. It may
  already be stored, so it is not sent again on its own. (`failed` means it was certainly not
  stored.) A chunk whose earlier text's write is unknown is held the same way, and its new text
  is not sent beside it: settling it below settles that earlier write. Check that one against a
  value only the earlier text held (the page as it stood then), never the chunk file, which now
  holds the new text; with no such value at hand, the check cannot settle it.
  The report lists each under `unknown` with its chunk and reason, including those held back
  from earlier runs (`unknown_count` says how many there are; past the first 50, a write naming
  some with `--chunks` lists theirs). Writes of a page's text a later `prepare` no longer gives,
  under chunk ids it replaced or under one it kept for other text, hold each of its chunks, also
  after a write of a chunk itself was followed to its end, and are listed once per instance and
  set of earlier writes: every one
  of them under `earlier_writes`, with the number of chunks they hold (`chunks_held`); a page
  whose chunks are held by different sets (a chunk that kept its id and was sent after some of
  them) is listed once per set. A chunk's own write that may have landed is listed among them,
  under the chunk's id. Check each, and name
  the ones found by those ids (`--chunks earlier0,earlier1`): naming a chunk records only its own
  write, when it is listed there, and otherwise records none and lists them under
  `earlier_writes_to_name`; the page stays held until
  each is settled. [Check whether each landed](#checking-what-is-stored), and settle it:
  - **found** → `write --chunks <ids> --instance <id> --mark-stored`, naming the one instance
    the check covered; it sends nothing and stops the chunk coming up again (an earlier text's
    write is recorded as stored, and the next `write` sends the new text);
  - **clearly not found** in a full listing → check once more after the `--status-timeout` wait
    has passed (a write that left late can still land), then send it with
    `write --chunks <ids> --resend-unknown`. That covers only the writes checked before it ran: a
    write it finds `unknown` while it runs (one it followed, still in flight before) is reported
    and not sent, its reason saying so; check that one too, then run the same command again;
  - **the check cannot settle it** (a listing that may be incomplete) → ask the user, saying a
    resend may store it twice.

  Tell the user what was found and done for each.

`uv run <ingest> status --run <run>` shows where every instance stands, counting `outdated`
chunks: an earlier version of them was written, the current one not yet.

## 8. Verify

```bash
uv run <ingest> ask --run <run> --instance <id> [--instance <id2>] --questions <run>/questions.txt
```

`ask` reads in `xresponse` mode: each answer lists the records the read selected, with their id
and fields, which is the evidence to judge it by. A read answers from rows, so a value that
belongs to one link usually comes back as a field of a record with no type or id; any links an
answer carries are shown with their ends and the fields their relation declares. It prints the
first records and links of each answer — up to 15 of each within about 3,000 characters, long
values shortened — and counts the rest under `more_records` and `more_links`;
`answers.jsonl` holds each answer whole. `--read-mode single` asks for one short
answer instead, and `--read-mode raw` for the tables (whole in `answers.jsonl`).

Judge every answer. To check one against the docs, [search the chunks](#searching-the-chunks) for
a term the answer would contain, or run `sample` on just that question with `--per-question 3` —
never read the corpus. Show a table: question, instance, short answer (what the records say),
verdict (correct, partial, wrong, no answer), Console link.
`answers.jsonl` keeps every round, each answer with the time it was asked.

For each miss, first [check whether the answer was stored](#checking-what-is-stored), listing
the type that should hold it, or the relation where the value belongs to one link.

- **Stored, under different words** — the record is there; the question did not reach it. Try the
  question phrased the way the user would really ask it, and consider a field description that
  names how people refer to the value.
- **Not stored** — either the schema has no place for it (a new field or object) or a
  description needs to say more precisely what to pick up.
- **Stored wrong** — a keyed record or a link holds a wrong value, or one should not be there.
  A rewrite does not remove records, and clears a field only where the text says its value no
  longer holds (leaving the value out keeps the old one on a link whose ends stay the same); it
  extracts by the same descriptions as before. Correct it with a structured write, which changes
  exactly the record named and extracts nothing. To set a field, write a file holding
  `[{"object_mutation": {"object_type": "<Type>", "update": {"key": {"<key field>": "<value>"},
  "values": {"<field>": "<correct value>"}}}}]` and run
  `xmemcli --json --instance-id <id> write --mutations-file <file>`. To remove one record, run
  `xmemcli --json --instance-id <id> write --delete '<Type>:<key field>=<value>'` (a composite
  key as `'<Type>:<field>=<value>,<field>=<value>'`; a value with a comma in it needs a `delete`
  entry, `{"key": {...}}`, in a mutations file instead); a record of a type without a key is
  named by the values it holds, a `delete` entry `{"match": {"<field>": "<value>"}}` in a
  mutations file. To set a field a relation declares on one link, write
  `[{"relation_mutation": {"relation_type": "<Relation>", "update": {"endpoints":
  [{"object_name": "<role>", "key": {"<key field>": "<value>"}}], "values": {"<field>":
  "<correct value>"}}}}]`, with an endpoint for every role, and beside `endpoints`, where a
  relation key names one of the relation's own fields, `"key": {"<own key field>": "<value>"}`
  holding the link's value of each; to remove the link, a `delete` entry with the same `endpoints`
  and `key`. An endpoint of a type without a key is named by the values that single out its
  record, `{"object_name": "<role>", "match": {"<field>": "<value>"}}`. Where no such request
  singles out one link, stop and ask the user. Always pass `--instance-id`.
  Show the exact change and get the user's approval first, and fix the description that led to
  it, so a later rewrite does not bring it back.

Propose the fix. Schema changes go through `xmemcli xmd validate`, `xmemcli schema dry-run` and the
user's approval before `xmemcli schema update` — **never replace a live schema from scratch**. A
key can only be tightened now if the dry-run finds no colliding records. A schema change does not
re-extract what is already written: rewrite the chunks that matter — [search the
chunks](#searching-the-chunks) for a term from the answer or from the wrong record, then
`write --chunks <ids> --force`, adding
`--sync` to see what each rewrite changed. Rewrite everything with `--all --force`, at full
cost, only if the user asks. As noted in the pilot, a rewrite does not take back what the earlier
version stored: unkeyed records may now appear twice.

## Finish

Summarise: instances (name and id), chunks written, how many questions answered, the gaps and
proposed fixes. Offer to connect the instances for later sessions — the plugin's `connect` skill
records the binding, and `xmemcli instance setup <id>` prints the MCP entry. The run directory
stays: when the docs change, run `discover` on the same sources (the saved scope applies),
`prepare --refresh`, and `write --all`; only chunks whose text changed are written again. In a run
an earlier version of this script prepared and wrote, every chunk's text changes once, since this
version writes each section's `Section path:` line into it: `prepare` then reports
`earlier_version_writes`, and the next `write --all` sends every written chunk again. Before that
write, key every type keyed on nothing its records state on values they state, or leave its
records out (Keys, above), since a rewrite does not take back what was stored. A
changed chunk with a heading path its page repeats, or from a page sharing its source, is held as
on the first run: if the keys were settled without such a value, key the section- or
source-keyed types on a value their records state as well (Keys, above; check the change with
`xmemcli schema dry-run`), then write again with `--repeated-paths-keyed` or
`--shared-sources-keyed`, as on every `write` that sends such chunks. Records from sections that
were removed, and the earlier values of changed ones that the new text does not overwrite, stay
in the instance.
