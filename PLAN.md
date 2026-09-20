# Hearth — Project Plan (v1)

> Working name. A local-first, proactive personal AI for your Mac that is honest about what
> leaves the device, safe when it acts, and open by default.

Status: **v1 complete** — M0–M8 shipped 2026-09-17/18. See the README for how to use it.
Date: 2026-09-17

---

## 1. Why this exists

Sentient OS (sentient-os.ai) proved the demand: an AI that reads your whole digital life overnight,
builds a knowledge base, and proactively offers to do work. Research surfaced its weaknesses, which
are Hearth's design targets:

| Sentient OS weakness | Hearth answer |
|---|---|
| "Nothing leaves your Mac" but summaries, full KB, Gmail and screenshots go to OpenAI | **Local-first**: every feature works offline. Cloud is opt-in per task, and every outbound request is logged and  vvvviewable |
| PII "backstop" catches only SSN / card / passport | **Real redaction layer**: emails, phones, cards (Luhn), IBAN (checksum), SSN, IPs, API keys/tokens, crypto addresses, passport/ID context, user deny-rules. Applied to *everything* cloud-bound |
| Computer-use agent runs `--dangerously-bypass-approvals-and-sandbox` | **No free-form agent in v1.** Model can only *propose* actions from a fixed allowlist; typed + validated params; draft-only; preview before firing; audit log |
| Writes directly into macOS TCC.db, root LaunchDaemon, unverified downloads | **No root, no TCC writes, no binary downloads.** User-level LaunchAgent; normal macOS permission prompts |
| Cloud MCP mirror with key in URL, server decrypts | **Local MCP server** (stdio) with per-client folder permissions and access log. No relay |
| KB plaintext; telemetry can't be fully disabled | Data dir `0700` / files `0600`; **zero telemetry** in v1 |
| Requires ChatGPT Plus for full experience; Gmail only via OpenAI connectors | Works with **Ollama only**. Optional cloud via Anthropic / OpenAI / any OpenAI-compatible endpoint |
| No tests, no CI | pytest suite from day one; parsers tested on synthetic fixtures |

## 2. Goals & non-goals

**Goals (v1)**
1. Ingest local life data on-device: files, Apple Notes, iMessage, WhatsApp (per-source & per-chat opt-in).
2. Triage each item locally (keep / junk / sensitive), redact, summarize.
3. Build and incrementally update an editable markdown knowledge base (Obsidian-compatible) that
   **respects user edits**.
4. Generate proactive cards with *why* + *sources*, previewable, one-click to execute.
5. Execute cards only through a sandboxed, allowlisted action layer (draft-only).
6. Expose the KB to Claude Desktop / ChatGPT / any MCP client via a **local** MCP server.
7. Web dashboard (localhost) for cards, KB, sources, egress log, audit log, settings.
8. Nightly/idle scheduling without root.

**Non-goals (v1)** — deferred to later milestones
- Free-form computer use / GUI automation.
- Sending messages or emails autonomously (drafts only).
- Gmail/Google Calendar cloud connectors (v1.1 via local Apple Mail / Calendar instead).
- Native SwiftUI menu-bar app (v2 wraps the Python core).
- Windows/Linux sources (architecture allows it; v2+).
- Image understanding (optional flag; off by default due to 8 GB RAM / disk).

## 3. Constraints (this machine)

- Apple Silicon, **8 GB RAM**, macOS 26, **~12 GB free disk** → default model must be small:
  `qwen3:4b` (~2.5 GB) via Ollama; `gemma3:4b` (vision) optional.
- Python 3.14 (venv in `.venv`), Swift 6.2 available for v2.
- Full Disk Access needed for Messages / Notes / WhatsApp DBs → granted by the user to the
  terminal/app running Hearth through System Settings (we only *guide*, never write TCC).

## 4. Architecture

```
            ┌──────────────────────── Your Mac ─────────────────────────┐
 Sources    │  files · Apple Notes · iMessage · WhatsApp                 │
            │        │  (WAL-safe temp copies, read-only)               │
            │        ▼                                                   │
            │  Chunker ──► Local LLM triage (Ollama, JSON schema)        │
            │        │        keep / junk / sensitive, summary, topics,  │
            │        │        people, candidate actions                  │
            │        ▼                                                   │
            │  Redactor (deterministic PII) ──► State DB (SQLite 0600)   │
            │        │                                                   │
            │        ▼                                                   │
            │  KB Builder ──► ~/Hearth Knowledge/*.md  (user-editable)   │
            │        │                                                   │
            │        ▼                                                   │
            │  Card Engine ──► cards (why, sources, typed action)        │
            │        │                                                   │
            │        ▼   user approves in dashboard                      │
            │  Action Sandbox (allowlist, validation, draft-only, audit) │
            │                                                            │
            │  Local MCP server (stdio) ◄── Claude Desktop / others      │
            │  Dashboard (127.0.0.1) · CLI · LaunchAgent scheduler       │
            └──────────────────────────┬─────────────────────────────────┘
                                       │ OPTIONAL, opt-in per task
                                       ▼
                         Egress Guard (SafeText only + log)
                                       ▼
                   Anthropic / OpenAI / OpenAI-compatible endpoint
```

### Key invariants (enforced in code + tests)
1. **Raw text never reaches a cloud client.** Cloud clients accept only `SafeText`, a type that can
   only be constructed by the redactor. Unit-tested.
2. **Sensitive items leave no trace**: no summary, no log content — only a counter.
3. **Fail closed**: unparseable model output = junk.
4. **The model never executes anything.** It emits an action *type* from an enum + params; the
   sandbox validates against a schema and runs fixed code. No shell strings from model output;
   AppleScript receives data only via `argv`.
5. **Draft-only**: no action sends an email/message or spends money.
6. **User edits win**: KB notes carry a managed section between markers; content outside is never
   touched; `hearth: locked` in frontmatter freezes a note entirely.
7. **Every outbound request is logged** (destination, task, bytes, redacted preview, timestamp).

## 5. Components & files

```
hearth/
  config.py          TOML config (~/.hearth/config.toml), paths, defaults, permissions
  store.py           SQLite state: items, pointers, cards, audit, egress, mcp_access
  pii.py             Redactor + SafeText type + detectors + user deny-rules
  llm.py             Provider abstraction: OllamaClient (local), CloudClient (Anthropic/OpenAI-compat)
                     + EgressGuard; structured-JSON outputs
  triage.py          Prompts + schema; fail-closed parsing; chat windowing
  sources/
    base.py          Item dataclass, Source protocol, incremental pointers
    sqlite_copy.py   WAL-safe copy-read-delete helper
    files.py         txt/md/pdf/docx; caps; skip code repos & hidden dirs
    notes.py         NoteStore.sqlite → gzip → protobuf text decode
    imessage.py      chat.db; attributedBody typedstream decode; per-chat opt-in
    whatsapp.py      ChatStorage.sqlite; per-chat opt-in
  kb.py              Topic/person canonicalisation, incremental note merge, index/README, wikilinks
  cards.py           Proactive card generation, dedupe, expiry, ranking
  actions.py         Action registry: create_reminder, create_calendar_event (draft/tentative),
                     draft_email (Mail draft, never send), create_note, open_url (https only),
                     copy_to_clipboard; schema validation; dry-run preview; audit
  pipeline.py        run(): ingest → triage → KB → cards; resumable; power/idle gates
  scheduler.py       LaunchAgent install/uninstall (user-level), AC-power check
  mcp_server.py      Local stdio MCP: list_notes, read_note, search_kb, list_cards; per-client perms
  web/app.py         FastAPI dashboard + JSON API (127.0.0.1 only, CSRF token)
  web/static/        index.html, app.js, style.css (no external CDNs)
  cli.py             hearth init | doctor | sources | ingest | kb | cards | run | serve | mcp |
                     schedule | egress | wipe
tests/               pii, parsers (synthetic DBs), triage parsing, kb merge, actions, egress guard
```

## 6. Data model (SQLite)

| Table | Key columns |
|---|---|
| `items` | id, source, source_key, content_hash, verdict, title, summary (redacted), topics, people, ts, processed_at |
| `pointers` | source, cursor (high-water mark) |
| `cards` | id, created_at, expires_at, title, why, sources(json), action_type, params(json), status(pending/approved/done/dismissed/failed), result |
| `audit` | ts, card_id, action_type, params, outcome |
| `egress` | ts, provider, task, bytes, redacted_preview, sha256 |
| `mcp_access` | ts, client, tool, paths |
| `counters` | junk / sensitive counts per run (no content) |

## 7. Config (example)

```toml
[llm.local]
provider = "ollama"
model = "qwen3:4b"
url = "http://127.0.0.1:11434"

[llm.cloud]                 # off by default
enabled = false
provider = "anthropic"      # anthropic | openai | openai_compatible
model = "claude-sonnet-5"
tasks = ["kb", "cards"]     # which tasks may use cloud; triage is ALWAYS local

[sources.files]
enabled = true
paths = ["~/Documents", "~/Desktop", "~/Downloads"]

[sources.imessage]
enabled = false
include_chats = []          # explicit opt-in

[privacy]
deny_terms = []             # items mentioning these are treated as sensitive
redact_names = false

[schedule]
hour = 3
require_ac_power = true

[mcp.clients.claude-desktop]
allow = ["*"]
deny = ["Health/*"]
```

## 8. Milestones

| # | Milestone | Deliverable | Done when |
|---|---|---|---|
| M0 | Skeleton | package, config, store, CLI `init`/`doctor` | `hearth doctor` reports Ollama, FDA, disk |
| M1 | Privacy core | `pii.py`, `SafeText`, EgressGuard, tests | redaction test suite green; cloud client rejects raw str |
| M2 | Sources | files, notes, imessage, whatsapp + synthetic-DB tests | `hearth sources` lists counts; parsers tested |
| M3 | Triage | Ollama client, JSON schema, fail-closed | `hearth ingest` processes real files locally |
| M4 | Knowledge base | kb builder, edit-preservation, index | `~/Hearth Knowledge` populated; manual edits survive rebuild |
| M5 | Cards + actions | card engine, action sandbox, audit | cards generated; approved reminder/draft works; invalid params rejected |
| M6 | MCP server | local stdio server + perms + access log | Claude Desktop can query KB; denied folders invisible |
| M7 | Dashboard | FastAPI + static UI | review/approve cards, browse KB, view egress/audit logs |
| M8 | Scheduling & polish | LaunchAgent, README, wipe command | nightly run on AC power; `hearth wipe` removes everything |
| v1.1 | Local Apple Mail/Calendar/Reminders sources (D), image understanding (E), cost meter for cloud |
| F | Menu-bar app, in four PRs: F1 status (every run recorded, `hearth status`, doctor check), F2 safe firing, F3 read-only menu bar, F4 acting from the menu. Plan: [PLAN-F.md](PLAN-F.md) (approved 2026-09-19) | the app shows the last run and warns when runs stop; cards run from the menu, confirm-first |
| G | The "Sidekick" hotkey: one key opens a panel showing what is waiting and finding what Hearth already knows, with no new macOS permission. Plan: [PLAN-G.md](PLAN-G.md) (proposed 2026-09-21) | `hearth find` is useful on the real knowledge base; the panel opens from a full-screen app and fires a card confirm-first |
| v3 | Sandboxed computer use (separate macOS user / VM), Windows/Linux sources, enterprise connectors |

## 9. Testing strategy
- **Unit**: redactor (true/false positives), SafeText enforcement, typedstream + protobuf decoders,
  action param validation, KB managed-section merge, fail-closed triage parsing.
- **Fixtures**: synthetic `chat.db`, `NoteStore.sqlite`, `ChatStorage.sqlite` built in tests — never
  real user data in the repo.
- **LLM**: a `FakeLLM` for deterministic pipeline tests; a manual smoke test against Ollama.
- **Security checks**: grep-test that no module calls `subprocess` with `shell=True`; dashboard binds
  127.0.0.1 only.

## 10. Risks & mitigations
| Risk | Mitigation |
|---|---|
| 4B model quality is weaker than frontier | JSON-schema outputs, small focused prompts, optional cloud for KB/cards |
| 8 GB RAM / 12 GB disk | one model loaded at a time; items processed sequentially; caps per source |
| Apple DB schema changes | defensive column detection; parser tests; source health in `doctor` |
| Prompt injection via messages/emails | model can't execute; typed allowlist; draft-only; preview shows exact params |
| Full Disk Access is powerful | read-only temp copies; sources opt-in; documented clearly |
| Redaction misses | layered: model flags sensitive + deterministic detectors + user deny-terms; cloud off by default |

## 11. Open decisions (defaults chosen unless you say otherwise)
1. Name: **Hearth** (placeholder).
2. License: **MIT** (vs AGPL like Sentient).
3. Default model: **qwen3:4b** via Ollama.
4. Chat sources (iMessage/WhatsApp) **off by default**, per-chat opt-in.
5. KB location: `~/Hearth Knowledge/`; state: `~/.hearth/`.
