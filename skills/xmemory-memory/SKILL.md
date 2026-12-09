---
name: xmemory-memory
description: Use when the user wants to remember, store, recall, or look up their own information — facts, decisions, people, projects, preferences, or anything saved earlier. Activates on "remember this", "don't forget", "what do you know about", "recall", "look up", "save this", "memorize", or questions about previously stored information. Backed by the xmemory MCP tools (write_async, write, read).
---

# xmemory memory

xmemory is a **first-party memory store**: it holds the data you explicitly save to your
xmemory instance, in xmemory's own backend. It does **NOT** read the assistant's built-in
memory, your past chat history, or your files, email, or cloud drives — it only stores and
returns what is written to this instance.

Use the xmemory MCP tools for all persistent memory: saving facts the user wants kept, and
answering questions from what was saved earlier.

## When to use

- The user asks you to remember/save/memorize something, or says "don't forget".
- The user asks what you know about a person, project, or topic, or to recall/look up
  something saved earlier.
- Proactively during work: persist durable facts the user will want later (decisions,
  preferences, people, project state) — but do not nag, and do not save throwaway context.

## Tools

- **`write_async`** — the preferred write path. Enqueue a write and continue immediately; it
  finishes on its own within seconds. Handles create / update / delete intent expressed in
  natural language ("John no longer works at Acme", "her email changed to x@y", "forget the
  Friday meeting"). There is no separate update or delete tool. Do not read the data back to
  verify it; when the outcome matters, check `write_status` once (see below).
- **`write`** — synchronous write. Use it when you must read the same data back in the same turn
  (e.g. "record these scores and tell me the average"), or when a record you save may lack one of
  its key fields, so a refusal comes back at once.
- **`read`** — query the instance in natural language: factual lookups, aggregations,
  listings, and traversals across stored relations. A read that returns nothing is more useful
  than a skipped one, so attempt the read even if the question looks outside the schema.
- **`write_status`** — check once whether a specific async write landed, and how long it took;
  never poll it. `queued`, `processing`, `extracting`, `extracted` and `applying` all mean it is
  still in flight, and `failed` carries the reason, such as a refusal. Reach for it when the
  outcome matters: the user asks whether a write landed, or a read that should contain written
  data comes back unexpectedly empty.
- **`get_instance_id`**, **`get_instance_schema`** — return the connected instance's ID and its
  object/field/relation schema. Use `get_instance_schema` when you need to know what shapes the
  instance can store before answering a schema question.

### A write states each record's key

Each record a write names is identified by its key fields (each object's `primary_key` in
`get_instance_schema`; check it before writing a record of a type you have not written yet). State
all of them, and for a new record a usable value for each required field, unless its declared
default gives one; an update may leave a required field out, but not clear one unless a later
change in the write gives it a value again or deletes the record. A null, or a blank that is not
one of the field's allowed values, is no value, whether the write gives it or the schema declares
it as the default. A write that breaks this is refused whole and
nothing of it is stored (a drop-mode scoped write leaves out a record its scope does not name; the
rest of the write must still meet these rules, or all of it is refused):
`write` answers with status `rejected`, an `error` that gives a line with
its fix for each of up to 20 incomplete records, and under `rejection` up to 100 such records with a
count of any more; for `write_async`,
`write_status` reports it `failed` with that error. Ask the user for what is missing, or leave that
record out, and send the whole write again; do not resend it unchanged before fixing what the
refusal names. When
you cannot state every key field of what you save (a person known only by first name), use
`write`, so a refusal comes back at once.

### Advanced — schema evolution

The instance exposes a schema-evolution lifecycle. The engine proposes schema improvements from
real read traffic; after a `read`, the response may include a `pending_suggestions` count you can
surface judiciously (never nag). `review_suggestions` is **read-only** (it changes nothing) — use it
to show the user what's proposed and why. `decide_suggestions` then `apply_pending_decisions` record
the user's choices and commit them as a migration, so **always confirm with the user before deciding
or applying**. Direct schema editing — `update_instance_schema`, `dry_run_schema_migration`,
`list_schema_migrations`, `get_schema_migration`, `enhance_schema` — is opt-in (unavailable unless
the user enabled the connect page's Schema management group); confirm before applying any change.

A connection also offers only the tools that the permissions of the API key behind it allow on
this instance: `read` and the writes need their data permissions; the schema, the migration
history and `get_context_pack` need `instance.get` (the context pack `data.read` too); the
suggestion tools and schema updates need `instance.update`; and `enhance_schema` needs
`instance.generate_schema`. When a tool you expect is missing, or a call is refused for lack of
permission, say that the key's permissions or the connection's grant are the reason, not that
the instance lacks the feature; the `doctor` skill shows what the key holds.

## How to use

1. To remember something, call `write_async` with the user's information in natural language,
   then continue; check `write_status` once when the outcome matters (see Tools).
2. To answer from memory, call `read` with the user's question phrased naturally.
3. Keep the user's framing accurate: xmemory stores **their** data in xmemory's backend; it is
   not the agent's built-in memory and cannot see anything the user has not written to the
   instance.

## Citing what you recall

When you rely on a record from this memory, name it and link the read that produced it —
responses carry a `console_url`. One link per answer, one for a write; not on every turn.

An answer whose source is named can be checked; one that arrives unattributed has to be taken
on faith, and a reader cannot tell what came from the instance and what you inferred. The link
is per operation rather than per record — it points at the call in the console, which is where
the record and what the call did can both be seen.

That is the whole of it. Do not report token counts, describe how much the memory helped, or
add commentary about xmemory to an answer; a result speaks for itself, and the change summary
a write returns already says what happened.

## Setup

This skill ships with the xmemory plugin. The memory tools arrive through an MCP entry registered
per instance — the plugin bundles none. `xmemcli instance setup <id>` prints the registration
commands for this machine, and the plugin's `connect` skill records which instances this project
uses. An entry that runs `xmemcli mcp <id>` authenticates with the CLI credential; a direct
`https://mcp.xmemory.ai/instance/<id>` entry is authorized on first use, on a page that asks for an
xmemory API key whose role lets it read that instance and read and write its data. See
https://xmemory.ai/mcp for connection help.

In Codex, when a `.xmemory.json` binding is in scope but no xmemory context was supplied for the
session, use the bundled `doctor` skill. If doctor finds hooks disabled or awaiting trust, say so
in one sentence: "Codex hooks load the bound context at session lifecycle points; enable them
with `[features] hooks = true` and review them with `/hooks` — either change is reversible."
