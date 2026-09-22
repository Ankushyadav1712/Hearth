# Hearth: Milestone G, the Sidekick hotkey (plan)

> One key, from any app including a full-screen one, opens a panel showing what Hearth is waiting to do and finding anything it already knows. It never waits on the model, and the app still holds no macOS permission.

Status: **approved 2026-09-21 (PR #28); G1 merged (PR #29); G2-G4 held until
`hearth find` has been used on the real knowledge base** · Base: `main` @ d824cea

Three designs were written independently and judged by a security reviewer, an engineer who would
have to build it here, and the user's own interest. This plan takes the highest-scoring one
(34.7/50), adds what the other two did better, and answers every objection the judges raised
rather than restating the design. Items marked **(unverified)** have not been checked on this Mac.

---

## 1. Goal

Cards arrive once a night, so a hotkey that only shows them is a hotkey you press once out of
curiosity. The question worth a key is the one you ask twenty times a day: *what do I already
know about this?* — the lease, the flight number, what someone said about the deposit. Hearth
judged, summarised and filed all of that at 3 a.m. G's job is to **spend that work**, not to do
more of it.

- **Instant:** what is on screen when the key goes down was written to disk hours ago. No model,
  no process started, no file read on the hotkey path.
- **From anywhere:** the menu-bar icon is unreachable from a full-screen app and costs a trip to
  the corner of the screen. A key is not.
- **Weaken nothing:** no new macOS permission, draft-only actions, confirm-first, nothing
  downloaded, nothing personal in any log.

G is the second half of PLAN.md's v2; F was the first.

## 2. What G does

**Pressing the key with nothing typed** — the "what's waiting" view:

- Warnings first, exactly as the menu shows them (job not loaded, no successful run, model down,
  a source needing permission), each with its fix.
- Waiting cards: title, why, and what would happen.
- A row of commands: Run now, Dashboard, Notes, Log.
- The last run in one line: `Today 03:02 · nightly · 12 new, 3 new cards`.

**Typing** filters and searches, in sections whose order never changes — Waiting, Notes, Items,
Do — so nothing jumps under the cursor as results arrive.

**The four things you can do**

1. **Read.** A note's opening lines and an item's summary show inline. `⏎` on a note opens it,
   or offers the dashboard when the knowledge base sits in a protected folder (F3's rule).
2. **Fire a waiting card.** `⏎` opens Details in full, then Run…, then a confirm button that
   answers **`⌘⏎` only** — never Return, never Space. Esc cancels. F2's digest, F4's 120-second
   window and 0.6-second settle stand unchanged.
3. **Copy** the line you came for: `⌘C`.
4. **Capture.** `⌘N` saves what you typed as a note in `Hearth Knowledge/Drafts`, through the
   existing `create_note` action. This is the habit-former: the panel is worth pressing even
   when you have no question.

**In the terminal, without the app:** `hearth find <words>` prints the same results, and
`hearth sidekick key <combo>` sets the key.

## 3. Deliberately not in G

| Left out | Why |
|---|---|
| Reading the frontmost app's selection or window — "act on what I'm looking at" | `AXUIElement` needs Accessibility (`AXIsProcessTrustedWithOptions`; untrusted calls return `kAXErrorAPIDisabled`). Synthesising ⌘C needs the same. This is the most tempting feature in the milestone and the clearest no: it costs the promise that the app holds nothing. |
| `NSEvent` global monitors, `CGEventTap`, double-tap chords | NSEvent.h: key events "may only be monitored if accessibility is enabled". They also hand the app the whole key stream, which Hearth must never hold. |
| A history of what you searched for | The one feature that would write down what you were looking for. Absent by construction, not by setting. |
| The model on the hotkey path | 100 s cold on 8 GB. A panel that can take 100 s is a panel you press once. |
| The Services menu as the way in | Genuinely permission-free and worth revisiting later, but it depends on two unproven things for an ad-hoc-signed bundle in `~/.hearth`, and it would cost the link-time ban on `NSPasteboard` that the app enjoys today. |
| Free-text questions answered by a model | That is a different product. G finds; it does not answer. |
| Editing cards, dry runs, browsing logs | The dashboard has them, one keystroke away from the panel. |
| Notifications | Still a permission prompt against an ad-hoc identity (F's reasoning, unchanged). |

## 4. How it works

### 4.1 A system-wide key that needs no permission

Carbon's `RegisterEventHotKey`. Checked in the macOS 26 SDK on this Mac rather than assumed:
declared in `CarbonEvents.h` outside the `#if !__LP64__` block, not deprecated, and reachable
from plain Command Line Tools `swiftc` through the `Carbon.HIToolbox` module map — so nothing is
downloaded and nothing new is linked.

It needs no permission for a mechanical reason: the window server dispatches **one event** —
"your combination was pressed" — to the registering process. The app never sees the key stream,
so there is nothing for macOS to gate. That is exactly why the alternatives in §3 do need one.

The combination lives in `config.toml`, is parsed by Python against a fixed table of about forty
keycodes, and is published in `status.json` as `{keycode, modifiers, text}`. The app re-validates
against its own copy of the table and refuses anything not in it, anything without ⌘/⌥/⌃,
anything modifier-free or Shift-only, and a blocklist (⌘Space, ⌘Q/W/C/V/X/Z/A, and ⌥+letter,
which types a character). A tampered `status.json` therefore cannot make the app swallow ⌘C.
Registration is exclusive: `eventHotKeyExistsErr` becomes a visible `hotkey-taken` warning with
"choose another key", never a silent failure.

### 4.2 Focus: the part that has to be got right

A panel that appears without activating the app is the one place where confirm-first gets weak.
The judges were right to push here, and the answer has three parts:

1. **Nothing fires on a key you were already pressing.** The confirm button answers `⌘⏎` alone.
   Return does nothing, Space does nothing, and the 0.6-second settle from F4 applies to the
   panel too. A stray keystroke landing in a just-opened panel cannot run anything.
2. **The panel takes key focus explicitly** when it opens, so keystrokes go to it rather than
   splitting between it and the app behind. Losing focus closes it; Esc closes it.
3. **Settled 2026-09-22, and it corrects this plan.** A panel in an app with no Dock icon —
   exactly Hearth.app's posture — does take key input: a spike built with the Command Line
   Tools reported `isKeyWindow: true`, `canBecomeKey: true`, and a text field as first
   responder. So the typed half of G is viable.

   What the spike also showed is that the app **activates** when the panel becomes key. A panel
   cannot both appear without activating and accept typing; those are the same switch. The
   honest design is Spotlight's: the panel takes focus. That is better for §4.2's real worry —
   keystrokes go to the panel rather than splitting between it and the app behind — and it
   means the app behind loses focus while the panel is open, which the README should say
   plainly rather than implying the panel is invisible to the system.

### 4.3 Instant, then deep

| When | What happens | Cost |
|---|---|---|
| key down → on screen | a panel built at launch and kept hidden is ordered front, drawn from state already in memory | one frame: no process, no file read, no socket |
| each keystroke | filter in memory: waiting cards, the commands, and up to 400 note names and overviews from `index.json` | sub-millisecond, ≤512 KB |
| 2+ characters | the helper is woken in the background | never blocks the panel |
| 120 ms after the last keystroke | one `POST /api/search`: note bodies and item summaries, with snippets | ~10 ms warm, ~1.5 s cold |
| results arrive | appended under Notes and Items; nothing above moves, the selection stays put | no layout jump |
| the model | never | — |

Glancing costs nothing: the helper is woken by *typing*, not by opening, so a day of glances
starts no Python. A day of searching keeps one ~57 MB helper alive during working hours, which
F4's ten-minute idle exit then closes. That is a consequence, stated rather than hidden.

**Correcting the design on one point:** `DashboardClient` is a single serial queue whose `ready()`
blocks up to ten seconds polling for the helper. The panel cannot use it as it stands, and the
claim that everything is "reused unchanged" does not survive contact with the code. G3 therefore
gives search its own path: off the main thread, one request in flight, a 2-second budget, replies
for a query that has moved on dropped rather than merged, and a quiet "looking through your
notes…" line only after 400 ms, so a warm helper never shows it.

### 4.4 What is new in the helper

Two endpoints, both token-gated on 127.0.0.1:

- `POST /api/search` — read-only, one in flight, returns cleaned and length-capped text.
- `POST /api/note` — runs exactly one allowlisted action (`create_note`) through
  `actions.validate` → `actions.run`, into `Hearth Knowledge/Drafts`, which never overwrites, and
  is audited.

The query travels in a POST **body**, never in a URL, so it cannot land in a log line or a
history. `dashboard.log` records `search ok n=7` and nothing more. The worst anyone holding the
token could do with `/api/note` is leave junk markdown in your own Drafts folder — strictly less
than the `cards fire` and `run` that same token already allows.

### 4.5 The index the panel reads

`~/.hearth/menubar/index.json` (0600, replaced atomically, ≤1 MB, read through `SafeFile` with
`O_NOFOLLOW`): note names and overviews, written by Python after every knowledge-base build. It
is what makes the first keystroke instant. Nothing in it that is not already in `status.json`'s
class of data, and the same canary test applies.

## 5. Safety

The new surface is exactly four things: a window that can appear over any app; one registered
key; your typed query leaving the app for 127.0.0.1; and two helper endpoints. Each is contained
above. Screen sharing will see the panel if you open it — inherent, and said plainly in the
README rather than engineered around.

**The promise becomes a test.** The static scan in `tests/test_menubar.py` gains rules asserting
the app's source contains no `CGEvent`/`CGEventTap`, no `AXUIElement`/`AXIsProcessTrusted`, no
`addGlobalMonitorForEvents`, no `CGWindowList`, no `ScreenCaptureKit`, and no
`NSWorkspace.frontmostApplication`; the existing checks (no entitlements, no `NS*UsageDescription`,
no `NSPasteboard` at link time) stay. "Hearth cannot see your screen or what you type" stops being
a sentence in a README and becomes something that fails the build.

## 6. The PRs

| | Delivers | Done when |
|---|---|---|
| **G1** `g1-find` (Python only) | `hearth/sidekick.py`: folding, word splitting, deterministic ranking (exact phrase > all words in a name > all words in a body > any word, recency breaking ties, no stemming, no model), over notes, kept items and waiting cards. `hearth find` prints them. `index.json` written after each build. | `pytest` green; ranking fixtures produce the expected order; a canary string planted as a query, a note body and an item summary appears in no log, not in `index.json`, not in `status.json`; `index.json` is 0600, atomic, refuses a planted symlink. |
| **G2** `g2-panel` | The focus spike (§4.2) first. Then `Core/HotKey.swift` and `Core/Sidekick.swift` (pure, testable), `System/Hotkey.swift`, the panel, and the view. Shows what is already there; no helper calls. | The Swift harness's `panel` and `hotkey` commands match Python over every fixture: query → sections, rows, selection; every key-table refusal. The extended static scan passes. |
| **G3** `g3-deep-search` | `SearchClient` (§4.3) and `POST /api/search`; merging results without reordering or moving the selection; opening a note. | Contract replay: the harness prints the request it would send, pytest replays it against `create_app`, and the query reaches no log. Fake-clock tests: a 3-second helper never blocks the panel, its late reply is dropped, two fast keystrokes make one request. |
| **G4** `g4-panel-actions` | Firing a card from the keyboard, reusing `CardFlow`/`Interaction` unchanged; capture via `⌘N` and `POST /api/note`. | No fire request unless in the confirming state, and the digest sent is the digest shown; a double `⌘⏎` sends one request; the confirmation expires at 121 s on a fake clock; a changed digest on reload resets it. Contract replay of fire and capture, including the 409 path. |

## 7. What would make this the wrong milestone

**The knowledge base may be too thin to search.** A 4B model invents a topic per item — which is
why `hearth kb regroup` exists. If Topics/ is 250 one-item notes, search returns noise and the
habit never forms. This is the biggest risk, and it is why **G1 is Python-only, ships first, and
is allowed to kill the milestone**: `hearth find` answers the question for a few hundred lines of
Python and no Swift at all. If it does not feel useful on the real knowledge base, G2–G4 are
reconsidered, not built.

**It will feel less magical than the competitor.** "Act on what I'm looking at" is precisely what
§3 refuses. Someone comparing the two will notice, and the honest answer is the trade, not a
claim that the trade does not exist.

**If the menu bar is always in view,** the key saves a mouse trip and little else; the finding is
then the whole gain.

## 8. To settle before building

1. **The key.** ⌥Space is Alfred's default and Raycast's suggestion. Registering exclusively would
   take it from them — visibly, but still. Pick knowing what else runs on this Mac.
2. **G1 first, then decide.** Ship `hearth find`, use it for a few days against the real knowledge
   base, and only then commit to G2–G4.
3. **The focus spike** (§4.2) is a two-minute check we run together, because it opens a window on
   your screen. Until it passes, the typed half of the plan is provisional.
