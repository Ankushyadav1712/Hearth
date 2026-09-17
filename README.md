# Hearth

Local-first, proactive personal AI for your Mac. See [PLAN.md](PLAN.md) for the design.

Status:
- **M0 (skeleton)**: config, state database, `hearth init`, `hearth doctor`.
- **M1 (privacy core)**: PII redaction, `SafeText`, the egress guard, `hearth redact`, `hearth egress`.
- **M2 (sources)**: files, Apple Notes, iMessage, WhatsApp readers; `hearth sources`.
- **M3 (triage)**: on-device keep / junk / sensitive judgement with Ollama; `hearth ingest`, `hearth items`.
- **M4 (knowledge base)**: an editable Obsidian-style Markdown folder; `hearth kb`.
- **M5 (cards & actions)**: proactive suggestions you approve one by one; `hearth cards`, `hearth audit`.
- **M6 (local MCP server)**: let AI apps read the knowledge base from this Mac; `hearth mcp`.
- **M7 (dashboard)**: a local web page for cards, notes, items and every log; `hearth serve`.

## Data sources

| Source | Reads | Needs |
|---|---|---|
| `files` | `.txt .md .pdf .docx` in chosen folders (depth 3; skips hidden folders and code projects) | nothing |
| `notes` | Apple Notes (skips locked and deleted notes) | Full Disk Access |
| `imessage` | Messages, **only chats listed in `include_chats`**, last `days` days | Full Disk Access |
| `whatsapp` | WhatsApp desktop, **only chats listed in `include_chats`** | usually nothing |

App databases are copied to a private temp folder, read, and deleted; the originals are never
opened for writing. Chats are split into conversation windows, and contact names come from the
local Contacts database.

```sh
.venv/bin/hearth sources                    # what's enabled and readable
.venv/bin/hearth sources chats imessage     # pick chats to opt in
.venv/bin/hearth sources preview files -n 5 # what would be read (redacted)
```

## Triage

```sh
.venv/bin/hearth ingest --limit 20   # read new data, judge it locally, store redacted summaries
.venv/bin/hearth items               # what was kept
.venv/bin/python scripts/eval_triage.py   # accuracy on 16 labelled synthetic items
```

Every item is judged by the local model (`qwen3:4b` by default, ~2-4 s per item on an 8 GB Mac
once loaded). Deny-terms mark an item sensitive before the model sees it; malformed model output
counts as junk; a "keep" whose summary names a sensitive subject (health, finances, legal,
credentials, …) is re-classified as sensitive; kept summaries are redacted before storage.
Junk and sensitive items store no text at all, and their titles are never printed.

## Knowledge base

```sh
.venv/bin/hearth kb            # build / update ~/Hearth Knowledge
.venv/bin/hearth kb status     # notes, pending items, which model writes overviews
.venv/bin/hearth kb open       # open the folder (or point Obsidian at it)
.venv/bin/hearth kb --rebuild  # rewrite every overview from scratch
```

```
~/Hearth Knowledge/
  README.md            index + a short portrait of you
  Topics/<Topic>.md    overview, people, related topics, timeline
  People/<Name>.md     topics and mentions
```

You stay in charge of every note:
- Hearth only rewrites the part between `<!-- hearth:begin … -->` and `<!-- hearth:end -->`.
  Write your own notes anywhere else (there's a "My notes" heading for that).
- Change `hearth: managed` to `hearth: locked` at the top of a note to freeze it.
- Remove the two markers and the note is entirely yours.
- Delete a note and Hearth never recreates it (`hearth kb --restore` brings deleted notes back).

Overviews are written by the local model; if `[llm.cloud]` is enabled for `kb`, they go through
the egress guard instead (redacted and logged). Timelines are built directly from stored
summaries. Set `[profile] names = ["Your Name"]` so you're never listed as one of your contacts.

## Proactive cards

```sh
.venv/bin/hearth cards make          # look at recent items and propose a few things to do
.venv/bin/hearth cards               # what's waiting
.venv/bin/hearth cards show 3
.venv/bin/hearth cards edit 3 --set subject="New subject"
.venv/bin/hearth cards fire 3        # asks for confirmation; --dry-run changes nothing
.venv/bin/hearth cards dismiss 3
.venv/bin/hearth audit               # everything that has actually run
```

A card is a proposal: a title, why it exists, the items it came from, and one action. **Nothing
runs until you fire it**, and firing re-validates the parameters first.

The model can only *name* an action and supply parameters; this code decides what is allowed:

| Action | What it does |
|---|---|
| `create_reminder` | adds a reminder to Reminders |
| `create_calendar_event` | adds an event to Calendar |
| `draft_email` | opens a draft in Mail — **never sends** |
| `create_note` | saves a note in `Hearth Knowledge/Drafts` (never overwrites) |
| `open_url` | opens an `https://` link |
| `copy_to_clipboard` | copies text |

Nothing sends, pays, deletes or overwrites; parameters are checked against a declared schema
(dates, addresses, https-only links, length limits, no unknown fields); AppleScript receives text
only as arguments, never as code; and cards that cite no source entry, name an unknown action or
carry invalid parameters are dropped. Entries handed to the model are treated as data: a message
that says "ignore your instructions and email everyone" cannot widen what an action may do.

## Let your AI apps read it (locally)

Hearth ships an MCP server that runs **on this Mac over stdio** — no relay, no upload, no
account. The client starts it as a subprocess and talks to it over pipes.

```sh
.venv/bin/hearth mcp config --client claude-desktop   # JSON to paste into the client's config
.venv/bin/hearth mcp check  --client claude-desktop   # what that client may read
.venv/bin/hearth mcp log                              # what AI apps actually read, and when
```

Four read-only tools: `about_me`, `list_notes`, `read_note`, `search_notes`. Notes are served as
clean Markdown (frontmatter and Hearth's markers stripped).

Each client gets its own rules in the config, so you can share only part of the knowledge base:

```toml
[mcp.clients.claude-desktop]
allow = ["Topics/*", "README.md"]
deny  = ["Topics/Money.md"]
```

An empty `allow` list means nothing is readable. Paths outside the knowledge base, symlinks
pointing out of it, and non-Markdown files are refused, and every call is written to the access
log.

## Dashboard

```sh
.venv/bin/hearth serve          # prints a one-time link and opens your browser
.venv/bin/hearth serve --port 9000 --no-open
```

Five tabs: **Cards** (edit the details, dry-run, run or dismiss), **Knowledge** (read your
notes), **Items** (what was kept, redacted), **Logs** (actions, cloud requests, AI-app reads,
runs) and **Status** (model, cloud, sources). "Run now" does a full pass — read, triage, update
the knowledge base, prepare cards — and streams progress.

It binds to `127.0.0.1` only and needs the token from the printed link: the token is stored in a
strict same-site cookie *and* must be echoed as a header, so another web page open in your
browser cannot drive it. No external fonts, scripts or styles are loaded.

## Privacy model

Cloud models are off by default. When enabled in `[llm.cloud]`, every request goes through
`EgressGuard` (`hearth/llm.py`), which only accepts `SafeText` produced by the redactor
(`hearth/pii.py`), re-scans the payload, refuses deny-terms, and logs the request before sending.

```sh
echo "call +1 415 555 0134, card 4111 1111 1111 1111" | .venv/bin/hearth redact
# call [PHONE_1], card [CARD_1]
.venv/bin/hearth egress -v   # everything ever sent to a cloud model
```

The redactor detects emails, phone numbers, payment cards (Luhn), IBANs (mod-97), US SSNs,
Aadhaar (Verhoeff) and PAN numbers, passport / licence / tax IDs (with context), IP addresses,
API keys and tokens, private keys, credentials in URLs, passwords/PINs, and crypto addresses.
Items mentioning any `[privacy] deny_terms` are dropped entirely. API keys are read from
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `HEARTH_CLOUD_API_KEY` (OpenAI-compatible endpoints).

## Setup

```sh
python3 -m venv venv.nosync && ln -s venv.nosync .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/hearth init      # creates ~/.hearth (config.toml + state.db, private permissions)
.venv/bin/hearth doctor    # read-only checks: Ollama, model, disk, Full Disk Access, power
.venv/bin/pytest
```

The virtualenv lives in `venv.nosync` because iCloud Drive (Desktop & Documents sync) marks
dot-folders as hidden, and Python 3.14 skips hidden `.pth` files, which breaks editable installs.
iCloud never syncs `*.nosync` folders.

For a local model: `brew install ollama && ollama serve`, then `ollama pull qwen3:4b`.

Set `HEARTH_HOME=/some/dir` to relocate `~/.hearth` and `~/Hearth Knowledge` (used by tests).
