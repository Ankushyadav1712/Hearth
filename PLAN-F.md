# Hearth: Milestone F, the menu-bar app (plan)

> A small native menu-bar app. At a glance it shows whether Hearth is running and what is waiting. It lets you act on cards without a terminal. The app itself holds no macOS permission.

Status: **done: F1-F4 merged, plus two follow-ups — cards macOS blocked stay waiting (#24), and
"may have run" reaching every path (#25)** · Base: `main` @ 110ddbb
The plan builds on the "daily-use" design. Two of the three reviewers preferred it, and it had the highest combined score. Ideas from the other two designs are added, and every flaw the reviews found is fixed. Items marked **(unverified)** have not been checked on this Mac.

---

## 1. Goal

This morning the nightly job stopped without any sign: a test had unloaded it, and nobody noticed for a day. F makes that kind of failure impossible to miss, and lets you use Hearth day to day without a terminal.

- **At a glance:** when the last run happened and how it went. A clear warning appears when runs have stopped: the job isn't loaded, there has been no successful run in 26 h, the nightly job isn't starting, the model was down, or a source needs permission.
- **Act:** waiting cards with Details, Run and Dismiss. Run keeps the rules the CLI already has: draft-only, shown in full, confirmed first. Also Run now, Open notes and Open dashboard.
- **Weaken nothing:** local-first, draft-only, no root, no TCC writes, nothing downloaded. Hearth.app itself holds no permission.

F delivers the menu-bar half of PLAN.md's v2. The "Sidekick" hotkey stays in v2.

## 2. What v1 does

- **Icon:**
  - a flame when all is fine;
  - the flame plus a number when cards are waiting;
  - an hourglass while a run is going;
  - a warning triangle when something needs attention.
- **Header:** the last run in plain words, e.g. `Today 03:02 · nightly · 12 new, 2 new cards` or `· skipped (on battery)`, plus when the next nightly run is due.
- **Warnings, each with its fix** (§4.4). They cover:
  - the nightly job is installed but not loaded, or is off;
  - no successful run in 26 h, with the reason;
  - the nightly job hasn't started in 50 h;
  - the nightly job started but stopped before recording anything;
  - the model was down;
  - a source needs Full Disk Access;
  - the last run was interrupted, or a card got stuck mid-run;
  - the helper couldn't start;
  - the app is out of date, or the status file is unreadable.
- **Cards** (the newest 20; "N more in the dashboard"):
  - Each card shows its title and why.
  - **Details** shows every parameter in full, with hidden characters removed, the link's real host in punycode, and every recipient. It also shows what will happen (e.g. "Opens a draft in Mail. Nothing is sent."), the source names and the expiry.
  - **Run…** exists only inside Details and asks once more (`Create reminder` / `Cancel`). Esc cancels; Return does nothing.
  - **Dismiss** is one click.
- **Run now:** a full run that ignores the battery rule, as the dashboard's does. It shows the current step. If a run is already going, it says so ("already running: nightly, since 03:00") instead of starting a second one.
- **Turn the nightly run back on:** one click when the job is installed but not loaded, which was this morning's failure.
- **Open notes** (Finder), **Open dashboard** (browser, no terminal needed), **Show log**, **Quit**.
- **The same in the terminal:** `hearth status [--json]`, which exits with 1 on any error-level warning, and a new "Nightly run" check in `hearth doctor`. Both work without the app.

## 3. Deliberately not in v1

| Left out | Why |
|---|---|
| Notifications | They need a permission prompt tied to an ad-hoc identity, and the icon already carries the warning. Revisit after a week of use. |
| Editing card parameters, dry runs | The dashboard has both, one click away. |
| The app starting `hearth` or Python, including the private `responsibility_spawnattrs_setdisclaim` | macOS would hold Hearth.app responsible for Python's file and Apple-event access (§4.1). The only workaround is a private API. |
| Live Ollama or source checks from the app | They would need permissions for the app. A daytime "Ollama is off" also misleads when you quit it on purpose. What matters is what the last run found. |
| File-queue IPC through launchd `QueueDirectories` | launchd.plist(5) on this Mac says it "keeps the job alive as long as the directory … not empty". A Python that can't start would be relaunched every 10 s. |
| Rewriting the nightly plist from the menu | `scheduler.build_plist` uses `Path.cwd()` and the caller's PATH, so a rewrite from the helper would quietly change the job. The menu only reloads the existing plist. |
| The app rebuilding or updating itself | A click shouldn't run swiftc. Updates are `hearth app install`, prompted by a warning. |
| Log rotation | It would break the "log newer than the last run" check. The logs grow by a few lines a night. |
| Browsing notes, items or logs in the menu | The dashboard and Obsidian cover this, and it would put more personal data in more places. |
| Settings screen, hotkey or Sidekick, free-text input | Out of scope, and they would widen the attack surface. |
| App Sandbox | It blocks `/bin/launchctl`. Instead, the app's reach is limited by construction and checked by a test (§5.3). |
| SMAppService, AssociatedBundleIdentifiers, Developer ID signing, notarization, universal binary, macOS 13 | Not needed for one Mac that compiles its own copy. AssociatedBundleIdentifiers is unproven with ad-hoc signatures. |
| Cancelling a running run; undo for Dismiss | There is no safe way to do either yet. |

## 4. How it works

### 4.1 Why the app never starts Python

macOS holds the **responsible** app accountable for a child process's file and Apple-event access. Hearth's repo, its venv (`pyvenv.cfg`) and the editable package all sit in `~/Desktop`, which macOS protects.

Any Python started by Hearth.app would therefore need Desktop access, Full Disk Access and Automation granted *to Hearth.app*. Those grants would be tied to an ad-hoc signature whose identity is its cdhash.

So all Hearth code runs under launchd as the venv Python that already has Full Disk Access, the same way the nightly job runs today. The app only reads files and asks launchd to start things.

### 4.2 Processes and who runs what

```
 ┌──────────────── Hearth.app (menu bar) ─────────────────┐
 │ HearthMenu · ad-hoc signed · hardened runtime · no Dock │   holds no macOS permission;
 │ reads  ~/.hearth/menubar/status.json, dashboard.json    │   never runs Python, a shell,
 │ runs   /bin/launchctl print     ai.hearth.{nightly,dashboard}   osascript or an action
 │        /bin/launchctl kickstart ai.hearth.dashboard     │
 │ talks  HTTP 127.0.0.1:<port> + token, nothing else      │
 │ opens  notes folder · a log · the dashboard URL         │
 └──────┬───────────────────────────────┬──────────────────┘
        │ reads                         │ kickstart, then HTTP
        ▼                               ▼
 status.json (0600)          ai.hearth.dashboard   LaunchAgent, on demand
        ▲                    python -m hearth serve --background
        │ written by          random 127.0.0.1 port · exits after 10 idle min
        │                     fire · dismiss · run · reload nightly · ping
        │                               │
        └──── every run and card change ┴── ai.hearth.nightly (03:00, unchanged)
                                            hearth CLI · hearth serve
```

| Process | Started by | Responsible for TCC | Can do |
|---|---|---|---|
| Hearth.app (`HearthMenu`) | LaunchAgent `ai.hearth.menubar` at login | itself, with no grants | the five things in the box above |
| Helper | LaunchAgent `ai.hearth.dashboard`, `kickstart`ed by the app | the venv python3.14, which has Full Disk Access (unverified for a job kickstarted by an app; the F4 check settles it) | the existing dashboard API, plus ping and reload |
| Nightly run | `ai.hearth.nightly` at 03:00 | the venv python3.14 | unchanged |

### 4.3 Reading and acting

**Reading.** The app reads `~/.hearth/menubar/status.json` (schema 1, mode 0600, replaced atomically under a file lock).
- Python writes it:
  - at the start, at each step and at the end of every run, including skipped runs;
  - after every card make, fire, dismiss or edit, whatever path it came from;
  - when the helper starts.
- The app reloads it when it changes, through a folder watcher with a 60 s poll as backup.
- The app adds the live facts it can check without Python:
  - `launchctl print`, every 60 s;
  - when the Mac last woke;
  - whether a recorded run's pid is still alive (`kill(pid, 0)`);
  - when `nightly.log` was last modified;
  - the clock.
- The app works out all `~/.hearth` paths itself, from HOME or HEARTH_HOME. It never takes them from the file.
- So the glance is instant, and it keeps working when Python is broken.

**Acting.** Actions go through the existing FastAPI dashboard, run in a new `hearth serve --background` mode.
- The helper binds a pre-bound `127.0.0.1:0` socket.
- It writes `{pid, port, token}` to `~/.hearth/menubar/dashboard.json` (mode 0600) and deletes the file when it exits.
- It exits after 10 idle minutes, but never during a run or a fire.
- Before each action the app checks the helper. If the file is missing, the pid is dead or `GET /api/ping` fails, the app runs `launchctl kickstart` and waits up to 10 s.
- Every call uses the existing `x-hearth-token` header.

**Firing a card.**
1. The user opens Details, presses Run…, then confirms.
2. The app sends `POST /api/cards/{id}/fire?expect=<digest>&at=<unix time>`.
3. Python refuses with 409 if the card changed since it was shown, is no longer pending, or `at` is more than 120 s old. Nothing runs and nothing is audited.
4. Otherwise Python claims the card atomically and runs the unchanged `cards.fire → actions.run` path.

### 4.4 Warning rules

Python publishes facts plus the warnings that follow from them. The rules that depend on the clock or on something being alive are evaluated in two places: in the app (`Core/Health.swift`) and in `hearth status` (`status.assess`). Both are checked against the same test fixtures.

| Code | Level | When | Fix shown |
|---|---|---|---|
| `job-not-loaded` | error | the nightly plist exists but `launchctl print` fails | **Turn the nightly run back on**, or else `hearth schedule install` |
| `job-off` | warn | there is no nightly plist | `hearth schedule install` |
| `overdue` | warn | no run of any origin finished `ok` or `partial` in the last 26 h | the reason from the last nightly attempt (on battery, model down, failed, interrupted), and **Run now** |
| `nightly-missing` | warn | the job is loaded but has made no nightly attempt, skips included, for 50 h (clock details below) | **Show log**, **Run now**. Manual runs can't hide a job that never starts |
| `nightly-crashed` | warn | `nightly.log` changed more than 5 min after the last recorded nightly attempt finished, and no run is active | "the nightly job started but stopped before recording a run", **Show log** |
| `model-down` | error | the last run was `model-down` | `ollama serve` |
| `source:<name>` | warn | a problem recorded by the last *launchd* run (nightly or menu), because a terminal run's problems belong to that terminal | the `sources.explain()` text, which names the Python binary |
| `interrupted` | warn | a run is recorded as `running` but its pid is dead | **Run now** |
| `card-stuck` | warn | a card was claimed more than 10 min ago and never finished | "check Reminders / Calendar / Mail for it, then dismiss the card" |
| `helper-down` | warn | kickstart didn't bring the helper up within 10 s | **Show log** (`dashboard.log`) |
| `app-outdated` | info | the repo's Swift source hash differs from the app's | `hearth app install` |
| `status-missing` / `status-newer` | warn | there is no `status.json`, or its schema is newer than the app knows | `hearth status` / `hearth app install` |

The `nightly-missing` clock starts from the latest of three times: the last nightly attempt, the end of the last run recorded before F1, and the plist's modification time.

`overdue`, `nightly-missing` and `nightly-crashed` stay silent while a run is active and for 3 min after the Mac wakes, because launchd runs a missed 03:00 job at wake.

### 4.5 Where the reviews disagreed

| Choice | Decision | Why |
|---|---|---|
| Base design | Status file plus an on-demand HTTP helper (daily-use) | It reuses the tested fire, dismiss, run and token code, and has no QueueDirectories relaunch loop and no TTL, claim or outbox protocol to build. |
| Token at rest | Accept `dashboard.json` (mode 0600, deleted on exit), and say so | Anything that can read it could already run `hearth cards fire --yes`. |
| UI toolkit | SwiftUI `MenuBarExtra(.window)` | Details and the confirmation fit inline in one panel. Freshness comes from the watcher and timers, not from a panel-open hook, which isn't documented. |
| Repair | The helper runs `launchctl bootstrap` on the **existing** plist | It limits the app to `print` and `kickstart`, and never rewrites the plist (the `Path.cwd()` problem). |
| Text cleaning | Strip bidi controls, U+200B, U+FEFF, U+2028/2029 and private-use characters; keep ZWJ and ZWNJ | Stripping every Cf character would break emoji sequences and Hindi text. |
| Overdue rules | 26 h for any successful run, plus 50 h for a nightly attempt | Clicking Run now every day must not hide a dead nightly job. |
| Full Disk Access probe on each run | Not added | On this Mac, a Python without FDA can't read its venv in `~/Desktop`, so it never gets far enough to probe (unverified). `nightly-crashed` and `helper-down` catch that case. |
| Run records | A `runs.origin` column (schema v4), not a new `attempts` table | One table, and a cheap "last nightly run" query. |
| Where the app lives | `~/.hearth/app/Hearth.app` | `~/Applications` is `root:staff 755` on this Mac, and Hearth never uses sudo. |
| Swift tests | A small self-made harness | The Command Line Tools have no XCTest, and swift-testing only works through an underscored entry point. |
| Render tests | Yes: `ImageRenderer` writes PNGs, and tests check they aren't empty | It is the only way to see the UI without launching the app. |
| Executable name | `HearthMenu` | The test guard can refuse `hearthmenu` without also matching the `hearth` CLI. |

### 4.6 Facts this plan rests on (checked on this Mac)

**Checked by me during this plan:**
- A three-folder app (`Core/`, `System/`, `UI/`) using `@main` and `MenuBarExtra(.window)` compiles for macOS 14 without `-parse-as-library`.
- A core-only test program compiles in 1.7 s and passes.
- The Swift cleaner strips U+202E but keeps ZWJ.
- `ImageRenderer` turns a SwiftUI view into a PNG from a plain command-line binary, and the cleaned text renders in the right order.
- Signing with `codesign --sign - --options runtime` gives `flags=0x10002(adhoc,runtime)`. `--verify --strict` passes, and the app's identity is `cdhash H"…"`.
- Builds are repeatable only when both the module name and the output file name are fixed:
  - same source, same `-module-name` and same output file name give the same cdhash, even when built in different folders;
  - a different output file name changes the binary even with `-module-name`.
- Locally built binaries get `com.apple.provenance` but no quarantine flag.
- `~/Applications` is `root:staff 755`.
- uvicorn 0.53.0's `Server.serve` accepts `sockets=`.
- `actions.validate` currently accepts U+202E, U+200B, U+2028 and `https://аpple.com` (Cyrillic а). Python's idna codec turns that host into `xn--pple-43d.com`.
- launchd.plist(5) on this Mac:
  - `Crashed` restarts a job only after crash signals;
  - `QueueDirectories` keeps a job alive while its folder isn't empty;
  - the default throttle is 10 s.

**Read in the code:**
- `cards.fire` checks the status and then acts, with nothing in between to stop a second fire; `approved` is already allowed by the CHECK constraint.
- Rows in `runs` are written only by `ingest`.
- `run --scheduled` on battery records nothing.
- The dashboard's run lock is a `threading.Lock`, which works within one process only.
- The dashboard cookie is httponly, so app.js can't read it.
- `build_plist` uses `Path.cwd()`.
- `fda_app()` names the Python binary when `TERM_PROGRAM` is unset.

**Measured by reviewers on this Mac:**
- The helper's imports take 0.52 s, and it peaks at about 57 MB.
- `URLSession` reaches 127.0.0.1 from a hardened binary with no network-security exception.
- The hardened runtime blocks `DYLD_INSERT_LIBRARIES`.
- Ollama runs as `ollama serve` under an interactive zsh.

## 5. Safety

### 5.1 Invariants kept

| Invariant | How F keeps it |
|---|---|
| Local-first; only SafeText goes to the cloud | The app sends nothing off the Mac; its only network use is a validated 127.0.0.1 address. The helper runs the unchanged pipeline and EgressGuard. |
| Draft-only, and only after the user confirms | The only action path is still `cards.fire → actions.run`. The menu adds Details first, a second click and a digest binding. |
| No root, no TCC writes, no private API | Only user LaunchAgents: no tccutil, no private system calls, no LaunchDaemons. |
| No downloaded binaries | Compiled on this Mac from repo source by `/usr/bin/swiftc`; nothing is fetched. |
| Counts only on real data | Checks on the real Mac print counts and statuses only. Logs hold ids and result codes, never card text, and a test checks this. |
| User edits win | F never touches the knowledge base. |

### 5.2 Threats and answers

| Threat | Answer |
|---|---|
| A web page, or DNS rebinding, drives the helper | The helper listens only on 127.0.0.1, on a random port, and needs a new 24-byte token on every call. The browser cookie is SameSite=Strict and tied to the host. Note: in the browser, today's header check is really cookie-only, because app.js can't read the httponly cookie. The protection still holds; F corrects the docstring. |
| The dashboard URL with its token lands in browser history | It is the same URL `hearth serve` prints today. The token dies when the helper exits, at most 10 idle minutes later. |
| Another macOS user | `~/.hearth` is 0700 and its files 0600. The app and the helper check file ownership and refuse symlinks (`O_NOFOLLOW`). |
| A sandboxed app running as you | It can reach the loopback port, but it can't read `~/.hearth`, so it has no token. |
| Unsandboxed malware running as you | It could already run `hearth cards fire --yes`, so the token gives it nothing, and Hearth.app has no grants to borrow. Accepted and documented: code that launches python3.14 can borrow that interpreter's Full Disk Access (true today) and, after the first menu fire, its Automation grant. |
| Model-written card text (injection, visual spoofing) | `Text(verbatim:)` everywhere, so no markdown or clickable links. Bidi, zero-width, separator and private-use characters are stripped in both Python and Swift. Links show the host in punycode; emails show every recipient. Draft-only is unchanged. |
| The card changes between Details and Run (edited in the dashboard, or the email route switched to Gmail) | The digest covers `[id, action_type, params, email route]`. A mismatch returns 409 and nothing runs. |
| One card fired twice (menu plus dashboard plus CLI, or two requests in the helper's thread pool) | An atomic claim: `UPDATE cards SET status='approved', claimed_at=? WHERE id=? AND status='pending'`. |
| A stale click fires later (after sleep, or a slow helper start) | The confirmation expires in the app after 2 min, and the server refuses an `at` older than 120 s. |
| A planted, symlinked or tampered app bundle | It is rebuilt unless it is owned by you, not writable by group or others, not a symlink, passes `codesign --verify --strict` and has the matching `HearthSourceHash`. The hardened runtime blocks library injection. |
| launchd restarting something in a loop | The app's agent uses `KeepAlive {Crashed: true}` with `ThrottleInterval 30`, so Quit and a missing binary never cause a loop. The helper has no KeepAlive. A single-instance lock makes a second copy exit with 0. |
| An accidental click in the panel | Run exists only inside Details, needs a second click, Esc cancels, and there is no default button. |
| Tests touching the real Mac | The existing guard, plus `hearthmenu` added to the programs it refuses. The Swift test and render programs are built without `System/`, so they cannot run launchctl, use the network or call NSWorkspace. The app is compiled and verified in tests, never run. Simulated crashes use SIGKILL. |

### 5.3 The app's whole reach, enforced by a static test

- Only files in `System/` may use `Process`, `URLSession` or `NSWorkspace`.
- The only program the app may run is the literal `/bin/launchctl`, with `print` or `kickstart` and the two constant labels.
- URLs are built only from a validated `DashboardInfo`: host 127.0.0.1, port 1024–65535, token matching `[A-Za-z0-9_-]{32}`.
- `NSWorkspace.open` receives only three kinds of target: the notes folder, a log under `~/.hearth/logs`, or that dashboard URL.
- The source contains no `LocalizedStringKey(`, `AttributedString(markdown`, `Link(` or `openURL`.
- The bundle has no `NS*UsageDescription` keys and no entitlements.

The app never checks or lists the notes folder itself. Python publishes `kb.exists` and `kb.protected`. If the folder sits inside Desktop, Documents, Downloads or iCloud Drive, the button says "Open from the dashboard" instead: it is unverified whether `NSWorkspace.open` would trigger a prompt there. The default `~/Hearth Knowledge` is not a protected folder.

## 6. Build, install, update, login, uninstall

**Source.** `hearth/native/menubar/{Core,System,UI}/*.swift` is the app. `Tests/` and `Render/` are test-only. All of it ships as package data.

**`hearth app install`**, run by the user in iTerm, no sudo:

1. **Checks before building:**
   - Refuse unless the Mac runs macOS 14 or later.
   - Refuse if the data folder is inside Desktop, Documents, Downloads or iCloud Drive, because the app would then hit a folder prompt.
   - Check that `/usr/bin/swiftc` exists and that `/usr/bin/xcode-select -p` succeeds, before running swiftc: without the tools, swiftc is a stub that pops up an installer. This follows `ocr.py`.
2. **Source hash.** sha256 over the sorted relative paths and bytes of the app's `.swift` files, plus the Info.plist contents and the compile flags. The first 12 hex characters become `HearthSourceHash`. If the installed bundle passes the trust check, verifies and carries the same hash, the build is skipped.
3. **Compile** in a private staging folder, `~/.hearth/app/.build-<random>/`:
   `/usr/bin/swiftc -O -swift-version 5 -module-name Hearth -target <arch>-apple-macos14.0 -o <stage>/Hearth.app/Contents/MacOS/HearthMenu Core/*.swift System/*.swift UI/*.swift`
   The module name and the output file name are always the same, so the build is byte-identical from any folder (verified).
4. **Info.plist**, written with plistlib and containing no timestamps:
   - `CFBundleIdentifier ai.hearth.menubar`, `CFBundleName Hearth`, `CFBundleExecutable HearthMenu`, `CFBundlePackageType APPL`;
   - `LSUIElement true` (no Dock icon), `LSMinimumSystemVersion 14.0`;
   - the version and `HearthSourceHash`.

   It is checked with `plutil -lint`. It has no network-security exception, which loopback doesn't need.
5. **Sign and verify.** `codesign --force --sign - --options runtime --timestamp=none --identifier ai.hearth.menubar`, then `codesign --verify --strict`. The flags must include `runtime`, and there must be no entitlements.
6. **Swap in.** Rename the old bundle to `.Hearth.app.old-<pid>`, rename the new one in, delete the old one. Remove staging folders older than the compile timeout. All folders are 0700.
7. **Write two LaunchAgents** in `~/Library/LaunchAgents`, with plistlib:
   - `ai.hearth.menubar`:
     - `ProgramArguments [~/.hearth/app/Hearth.app/Contents/MacOS/HearthMenu]`
     - `RunAtLoad true`, `KeepAlive {Crashed: true}`, `ThrottleInterval 30`
     - `LimitLoadToSessionType Aqua`, `ProcessType Interactive`
     - HEARTH_HOME passed on if set; log `~/.hearth/logs/menubar.log`
   - `ai.hearth.dashboard` (added in F4):
     - `[venv python, -m, hearth, serve, --background]`
     - no RunAtLoad, no KeepAlive
     - `WorkingDirectory ~/.hearth`, not the repo in Desktop (launchd.plist(5) CAVEATS)
     - PATH and HEARTH_HOME as for the nightly job; log `~/.hearth/logs/dashboard.log`
8. **Load them.** `bootout`, then `bootstrap`, for each agent in `gui/<uid>`, with the legacy `load -w` fallback that `scheduler.install` uses. Bootstrapping the menubar agent starts the new build. macOS shows a one-time "Background Items Added" notice per agent (wording unverified).
9. **Report.** Print what was installed, that Hearth.app holds no permissions, and how to remove it. Refresh `status.json`.

**Time:** about 5 s for the app (reviewers measured 4.7–5.5 s) and about 2 s for the test program.

**Starting.** The app calls `NSApp.setActivationPolicy(.accessory)` and takes a `flock` on `~/.hearth/app/menubar.lock`; a second copy exits with 0. It is unverified that a MenuBarExtra app started directly by launchd shows its icon. The fallback is `ProgramArguments [/usr/bin/open, -W, -a, <bundle>]`.

**Update.** `git pull`, then `hearth app install`, which rebuilds only if the Swift source changed. The `app-outdated` warning and `hearth doctor` both say when that is needed. The app never rebuilds itself. Python changes need no step, because the install is editable.

**Login and quit.** The agent starts the app at every login. Quit exits with 0, and the app stays down until the next login or `hearth app open` (which runs `launchctl kickstart gui/<uid>/ai.hearth.menubar`). A crash restarts it after 30 s.

**Uninstall.** `hearth app uninstall`:
- boots out both agents, which also stops a running helper;
- deletes both plists, `~/.hearth/app` and `~/.hearth/menubar`;
- never touches the nightly job.

`hearth wipe` does the same. There are no TCC entries for Hearth.app to clean up. python3.14's Full Disk Access and Automation entries belong to you; the README says where they are.

## 7. Changes on the Hearth (Python) side

Each item is tagged with the milestone that adds it.

**Run records** [F1]
- **Schema v4 in `store.py`:**
  - `ALTER TABLE runs ADD COLUMN origin TEXT NOT NULL DEFAULT ''`, with values `nightly`, `manual`, `dashboard` or `menubar`; an empty value means the run predates F1.
  - `ALTER TABLE cards ADD COLUMN claimed_at REAL`.
  - `runs.status` has no CHECK constraint, so its new values need no migration.
- **New `hearth/runlock.py`:**
  - An exclusive `fcntl.flock` on `~/.hearth/run.lock`, retried for up to 5 s. The holder writes `{pid, origin, started_at}` into the lock file.
  - Every full run takes it: CLI, nightly, dashboard and menu. It replaces the dashboard's `threading.Lock`.
  - When the lock is busy, the API answers 409 `a run is already in progress (nightly, since 03:00)`.
- **New `pipeline.full_run(cfg, store, model, *, origin, steps, progress) -> RunOutcome`**, used by both `hearth run` and the dashboard's `_run`:
  - It takes the lock first, then marks older `running` rows whose pid is dead as `interrupted`.
  - It checks the local model first: one `GET /api/tags` with a 3 s timeout and `trust_env=False`. If the model is unreachable, the run is recorded as `model-down` without reading any source.
  - It writes one row for the whole pass. `ingest` gets an optional `run_id`; standalone `hearth ingest` keeps its own row.
  - A `LocalLLMError` in the knowledge-base or cards step marks the run `model-down`. `EgressRefused` or `CloudError` marks it `failed`, with a fixed-text reason in `counters.problems['kb'|'cards']`.
  - It stores the counts-only summary lines in `counters['summary']`.
  - It refreshes the status file at the start, after each step, and in a `finally` block.
- **Skips are recorded.** `hearth run --scheduled` on battery, and a busy lock, now each write a `skipped` row with `counters.reason`. `--origin` is internal (`--scheduled` implies `nightly`). Exit codes don't change.

**Status** [F1]
- **New `hearth/status.py`:**
  - `snapshot(cfg, store, now) -> dict`.
  - `assess(snapshot, job_loaded, now, woke_at, log_mtime) -> Health`, implementing the §4.4 rules.
  - `write()`: a temp file plus `os.replace`, mode 0600, inside a 0700 `~/.hearth/menubar`. The snapshot is computed while holding a `flock` on `status.lock`.
  - `refresh()` is best-effort: it never raises and prints one stderr line on failure.
  - It never calls `sources.build` and never reads inside the notes folder.
- **`status.json`, schema 1.** Fields added later keep schema 1; only a breaking change bumps it.
  ```json
  {"schema": 1, "generated_at": 0.0, "hearth_version": "0.1.0", "app_source": "<12 hex>",
   "kb": {"path": "…", "exists": true, "protected": false},
   "schedule": {"installed": true, "plist_mtime": 0.0, "hour": 3, "minute": 0,
                "require_ac_power": true},
   "run": {"active": {"pid": 1, "origin": "nightly", "step": "…", "since": 0.0},
           "last": {"origin": "nightly", "started_at": 0.0, "finished_at": 0.0,
                    "status": "ok|partial|failed|model-down|stopped|skipped|interrupted",
                    "reason": null, "summary": ["…"]},
           "last_success_at": 0.0, "last_nightly": {"…": "same shape as last"},
           "nightly_base_at": 0.0},
   "attention": [{"id": "source:notes", "level": "warn", "text": "…", "fix": "…"}],
   "counts": {"cards": 3, "kept": 812, "notes": 64},
   "cards": [{"id": 12, "title": "…", "why": "…", "action": "create_reminder",
              "verb": "Create reminder", "preview": [["Reminder", "…"], ["Due", "…"]],
              "consequence": "…", "link_host": null, "from": ["Apple Notes"],
              "created_at": 0.0, "expires_at": 0.0, "confirm": "<64 hex>"}]}
  ```
  - It holds no item titles or summaries, no note text, no egress previews and no log lines.
  - Cards are pending ones only, newest 20. The card fields arrive in F2.
- **New `hearth status [--json]`:**
  - The text form prints counts and warnings, never card titles, and checks live whether the job is loaded through `scheduler.status()`.
  - `--json` prints the status document.
  - It exits with 1 when there is any error-level warning.
- **New doctor check, "Nightly run":**
  - not scheduled: WARN;
  - installed but not loaded: FAIL, with `hearth schedule install`;
  - last success more than 26 h ago: WARN, with the reason.

**Safe firing** [F2]
- **Text cleaning in `actions._text`.** Also strip U+202A–202E, U+2066–2069, U+200E/F, U+061C, U+200B, U+FEFF, U+2028/2029 and private-use characters; keep ZWJ and ZWNJ.
  - For `url` fields, IDNA-encode the host, refuse the link if that fails, and keep the punycode form.
  - Existing cards are cleaned when shown and when fired, since firing validates again.
- **New `actions.verb(name)` and `actions.consequence(name, params, runner)`.** Examples:
  - "Opens a draft in Mail. Nothing is sent."
  - "Opens Gmail in your browser; the draft travels to Google inside the link. Nothing is sent."
  - "Opens xn--pple-43d.com in your browser."
- **Better Automation errors.** `actions._apple_error` names the app to allow: the terminal, or "the Python app at <path>" under launchd (reusing `fda_app()`), plus the target app.
- **New `cards.confirm_digest(card, runner)`:** sha256 of the canonical JSON `[id, action_type, params, route]`. For `draft_email`, `route` is `[email, gmail_account]`; otherwise it is null.
- **`cards.fire(store, id, runner, *, expect=None, at=None)`:**
  - If `expect` is given and differs, it raises `Changed` ("this card changed since you looked at it"). An `at` older than 120 s is refused.
  - Otherwise `store.claim_card(id)` claims the card atomically (exactly one row updated), runs the action, and marks the card `done` or `failed`. Any exception marks it `failed`, so a card is never left `approved`.
  - Dry runs don't claim the card.
  - Refusals run nothing and write no audit row, since the audit log records only what ran. They are logged as result codes.
- **`cards.dismiss`** works atomically, on pending cards only, or on a card stuck in `approved` with `claimed_at` more than 10 min old.
- **CLI and dashboard pass the digest.**
  - CLI `cards fire` computes the digest when it prints the card and passes it along after the y/N answer.
  - The dashboard's `/api/cards` returns `confirm`, `verb` and `consequence`.
  - `/api/cards/{id}/fire` requires `expect`: 400 without it, 409 on a mismatch.
  - PATCH returns the new `confirm`, and app.js sends it.
- **Status refresh on card changes.** `cards.fire`, `dismiss` and `edit` call `status.refresh()` in a `finally` block; one place covers the CLI, the dashboard and the menu. The snapshot gains the card fields.

**Menu-bar app** [F3]
- **New `hearth/menubar.py`:** build (§6), a trust check modelled on `ocr._trusted` but for a bundle, plists, and install, uninstall, status and open. The launchctl and plist helpers move out of `scheduler.py` into shared functions; the nightly job's behaviour and tests don't change.
- **New commands:** `hearth app install [--force] | uninstall | status | open`. `hearth wipe` calls uninstall.
- **New doctor check, "Menu-bar app":** not installed is OK; out of date, an invalid signature or an unloaded agent is a WARN.
- **Packaging and tests:**
  - `pyproject` package-data adds `native/menubar/*/*.swift`.
  - `tests/guard` adds `hearthmenu` to `REAL_EFFECTS`.
  - `FakeLaunchctl` moves to `tests/fakes.py`.

**Helper** [F4]
- **`hearth serve --background [--idle-minutes 10]`:**
  - It passes a pre-bound `127.0.0.1:0` socket to `uvicorn.Server.serve(sockets=[s])`.
  - It writes `dashboard.json {schema, pid, port, token, started_at, version}` atomically with mode 0600, and deletes it on exit.
  - It opens no browser.
  - It exits when no request has come for N minutes and no run or fire is in progress.
  - It refreshes the status file when it starts.
- **New endpoints:**
  - `GET /api/ping`, which needs the token and returns `{ok, version, pid}`.
  - `POST /api/run?origin=menubar`.
  - `POST /api/schedule/reload`. If the nightly plist exists and isn't loaded, it runs `launchctl bootstrap gui/<uid> <that plist>`, never rewriting it. On failure it returns a fixed hint: either where to switch the job back on in Login Items, or `hearth schedule install`.
- **Cookie per port.** The cookie becomes `hearth_token_<port>`. This is a server-only change: app.js's cookie read is dead code (the cookie is httponly) and is removed. A manual `hearth serve` on 8765 and the helper can then never overwrite each other's cookie.
- **Log content.** `dashboard.log` records the operation, card id and result code, never card text.
- **Lifecycle.** The `ai.hearth.dashboard` agent is installed and removed together with the app.

## 8. Milestones

Each milestone is its own branch and PR. The full suite and pyflakes stay green, and no test reaches the real Mac.

### F1 · Status: every run leaves a record (`f1-status`, Python only)

**Scope:**
- schema v4 and the run lock;
- `pipeline.full_run` used by `hearth run` and the dashboard;
- skipped, interrupted, model-down and failed runs recorded for the whole pass;
- `status.py`, `status.json` and the refresh calls in runs;
- `hearth status [--json]` and the doctor "Nightly run" check;
- a README section, "Is it running?".

**Tests:**
- **Upgrade:** a v3 database becomes v4 and keeps its runs and cards.
- **One run row per path:**
  - ok, partial and stopped;
  - failed (an error in the knowledge-base or cards step);
  - model-down, both at the pre-check and mid-run, with FakeLLM;
  - skipped on battery, and skipped because a child process holds the lock;
  - interrupted: a child is killed with SIGKILL, never abort(). The next status reads it as interrupted and the next run proceeds.
- **Dashboard:** `/api/run` returns 409 while a CLI run holds the lock.
- **Snapshot:** a golden JSON with schema 1.
- **Canary:** a distinctive string planted in item titles and summaries, a note and an egress preview never appears in `status.json`, in `hearth status` text or in any log.
- **Writer:**
  - atomic, mode 0600 inside a 0700 folder;
  - a planted symlink is replaced, not followed;
  - two writers, a thread and a child process, take turns;
  - a writer that fails leaves no partial file.
- **`assess()` against the shared fixtures** in `tests/fixtures/status/*.json` with their expected results. They cover:
  - 25 h vs 27 h without a successful run, and the 50 h nightly rule;
  - where the 50 h clock starts before F1;
  - the grace after wake, and a run in progress;
  - the crashed-log rule, and source problems counted only from launchd runs.
- **Command and doctor:**
  - `hearth status` text, JSON and exit codes;
  - the doctor matrix with FakeLaunchctl: not scheduled, not loaded, loaded, overdue;
  - the guard log stays empty.

**Done when:** the PR is merged, and after the next nightly run on your Mac Claude prints only counts and statuses:
- `hearth status --json` shows the last run with origin `nightly` and status `ok` or `partial`, plus the card and warning counts;
- `hearth doctor` shows "Nightly run: loaded";
- `status.json` has mode 0600.

This PR alone would have exposed this morning's failure in both `hearth status` and `hearth doctor`.

### F2 · Safe firing (`f2-safe-firing`, Python only)

**Scope:**
- text cleaning and punycode hosts;
- `verb` and `consequence`;
- `_apple_error` naming the right app;
- the confirm digest, `expect` and `at`;
- the atomic claim and the dismiss rules;
- the CLI and dashboard passing the digest;
- status refresh after card changes;
- the card fields in the snapshot.

**Tests:**
- **Cleaning:**
  - U+202E, U+200B, U+2028 and U+E000 are stripped, both in validation and in the snapshot;
  - a ZWJ emoji and a Hindi body survive;
  - `https://аpple.com/login` validates to `xn--pple-43d.com`.
- **Digest and refusals:**
  - the digest changes when a card is edited, and when `email` or `gmail_account` changes;
  - a stale digest gets 409, the card stays pending, the fake Runner isn't called and no audit row is written;
  - an `at` 121 s old is refused.
- **Claim:**
  - two threads firing the same card make the fake Runner run exactly once;
  - an exception inside the Runner leaves the card `failed`, never `approved`;
  - a dry run doesn't claim.
- **Dismiss:** a pending card can be dismissed, and so can one stuck in `approved` for 11 minutes. A done card and a freshly `approved` one are refused.
- **CLI:** an edit between printing the card and answering "y" gives "changed, look again".
- **Refresh:** every card-changing path (make, fire, dismiss and edit, in the CLI and the web API) refreshes `status.json`, in one parametrized test.
- **Existing behaviour:** `_apple_error` in a launchd-like environment names the Python path, and the existing action and no-shell tests still pass.

**Done when:** the PR is merged. On your Mac, `hearth cards` lists the same number of cards as before, and `hearth status --json` shows a `confirm` value for each (counts only). No card is fired for this check.

### F3 · Glance: Hearth in the menu bar, read-only (`f3-menubar-glance`)

**Scope:**
- **Swift Core:**
  - tolerant decoding: unknown fields are ignored, missing optional fields are fine, and schema above 1 gives `status-newer`;
  - `assess()`, the text cleaner, which cards are visible, and time formatting with an explicit time zone;
  - file checks: a regular file, owned by you, at most 1 MB, opened with `O_NOFOLLOW`.
- **Swift System:**
  - the folder watcher (reopened if the folder is replaced) with a 60 s poll;
  - `launchctl print` every 60 s, the wake observer and `kill(pid, 0)`;
  - `NSWorkspace.open` for notes and logs;
  - the single-instance lock.
- **UI:**
  - `MenuBarExtra(.window)` with the state icon and card count;
  - the header, warning rows with their fixes, and cards with read-only Details;
  - a footer with Open notes, Show log and Quit;
  - all card text through `Text(verbatim:)`.
- **Python:** `hearth/menubar.py`, the `hearth app` commands, the `ai.hearth.menubar` agent, integration with wipe and doctor, the guard entry and package data.

**Tests:**
- **Swift test harness** (Core plus `Tests/`, about 2 s, skipped without a Swift compiler like the OCR tests):
  - Contract test: pytest writes fixtures with `status.snapshot()`, the harness prints its Health as JSON, and the results must match Python's `assess()`.
  - Decoding with unknown and missing fields.
  - A symlink, a foreign owner, an oversized file and a newer schema are refused.
  - The cleaning table.
  - Formatting ("Today 03:02", "Yesterday", weekday) with a fixed time zone.
- **Render harness** (Core, the views and `Render/`, without `System/`):
  - `ImageRenderer` writes a PNG for each fixture state: ok, running, not loaded, overdue, cards and spoofed text.
  - pytest checks the PNGs are not empty.
  - With `HEARTH_RENDER_OUT` set, the PNGs are kept so Claude and you can look at them.
- **Full app build:**
  - compiled into a temp bundle and signed;
  - `codesign --verify --strict` and `plutil -lint` pass;
  - the flags include `runtime`; there are no entitlements and no `NS*UsageDescription`;
  - never run;
  - two builds from different folders give the same cdhash.
- **Static scan** of the Swift sources, as in §5.3.
- **Python builder, with a fake runner:**
  - exact swiftc and codesign arguments, including `-module-name Hearth`;
  - a cache hit skips the build, and a source change rebuilds and removes the old bundle;
  - a compile error reports the first error, leaves nothing behind and leaves the old app untouched;
  - missing tools are reported;
  - a planted or symlinked bundle is not trusted;
  - a protected HEARTH_HOME is refused.
- **Agents, install and doctor:**
  - plist keys: `KeepAlive {Crashed: true}`, `ThrottleInterval 30`, Aqua only, no LaunchDaemons;
  - install, uninstall and wipe with FakeLaunchctl;
  - the doctor app check.

About 10 s is added to the suite on a Mac with the Command Line Tools; elsewhere these tests are skipped.

**Done when:** the PR is merged, and you check on your Mac:
- `hearth app install` finishes in under 30 s and the flame appears;
- after a logout and login, it's back;
- the panel's last-run line and card count match `hearth status` (Claude compares counts only);
- nothing new appears for Hearth under Privacy & Security;
- `codesign --verify --strict` passes on the installed bundle.

An optional drill that replays this morning, only if you choose it: run `launchctl bootout gui/$UID/ai.hearth.nightly`. The icon should turn into a warning within a minute, and `hearth schedule install` should clear it.

### F4 · Act: cards, Run now and repair from the menu (`f4-menubar-actions`)

**Scope:**
- **Python:** `serve --background`, `/api/ping`, `/api/schedule/reload`, the per-port cookie, the `ai.hearth.dashboard` agent, and `run?origin=menubar`.
- **Swift Core:**
  - `DashboardInfo` validation, and request builders that take integer ids;
  - the card state machine: idle → details → confirming → working → done, failed or changed. The confirmation expires after 2 min, or when a reload shows a different digest;
  - the Run now model.
- **Swift System:** `DashboardClient`.
  - It reads `dashboard.json`, pings, kickstarts and waits up to 10 s.
  - It uses an ephemeral URLSession with no cache and no proxies, sends the token in the header, and allows 60 s for a fire.
- **UI:**
  - Run… inside Details, with an inline confirmation (Esc cancels, no default button);
  - Dismiss;
  - Run now with the current step;
  - **Turn the nightly run back on**;
  - Open dashboard;
  - `helper-down` with Show log.
- **Docs:**
  - a README "Menu bar" section covering what runs where, which permissions and why, the one-time Automation prompt, and how to remove the app;
  - the PLAN.md milestone F entry.

**Tests:**
- **Python:**
  - the background mode through TestClient, plus one real bind on `127.0.0.1:0` that checks `dashboard.json`'s content, mode and removal;
  - idle exit with a fake clock, never during a run or a fire;
  - ping needs the token;
  - `/api/run` is refused while the lock is held;
  - `schedule/reload` with FakeLaunchctl: a loaded job means nothing to do; an unloaded one gets the exact bootstrap arguments for the existing plist and the plist's bytes don't change; a failure returns the hint;
  - the cookie name per port;
  - `dashboard.log` never contains a seeded card title.
- **Swift:**
  - no fire request is sent without the confirming state, and the digest sent is the digest shown;
  - a double confirm sends one request;
  - the confirmation expires after 2 min (fake clock), and a changed digest on reload resets it;
  - a 409 shows "changed, look again";
  - `DashboardInfo` rejects non-loopback hosts, bad ports and malformed tokens;
  - the kickstart arguments are exactly `kickstart gui/<uid>/ai.hearth.dashboard`.
- **Contract replay:** the harness prints the requests it would send for fire, dismiss, run, reload and ping. pytest replays them against `create_app` through TestClient and checks their effects. The app is still only compiled, never run.

**Done when:** the PR is merged, and you do these checks on your Mac:
- **Dismiss and fire:**
  - Dismiss one card.
  - Fire a `create_note` card; there should be no prompt.
  - Fire a reminder card; macOS should ask once whether python3.14 may control Reminders (unverified). If instead the error names python3.14 as the app to allow, the other actions and the CLI and dashboard still work.
  - The `hearth audit` count goes up by 2; Claude checks the count only.
- **Run now on battery:** it completes and the icon shows the current step. `hearth status --json` then shows origin `menubar` and no Full Disk Access problem for Notes. That proves the helper, not Hearth.app, is the responsible process.
- **Open dashboard:** it opens without a terminal. Ten minutes after the last click, `pgrep -f "hearth serve --background"` counts 0.
- **Repair:** the button is covered by tests. Your real job is not unloaded to try it unless you choose the drill.

## 9. Risks and how we'd notice

| Risk | How we'd notice | Answer |
|---|---|---|
| TCC holds Hearth.app responsible for a job it kickstarts (unverified) | F4 check: Run now from the menu reports Notes needing Full Disk Access | The menu keeps the glance and shows the terminal commands for acting; nothing ever gets granted to Hearth.app. |
| No Automation prompt for osascript started by a launchd Python, so it fails with -1743 (unverified) | F4 check with a reminder card | The error names python3.14 and the Settings path. Notes, links and clipboard are unaffected, and the CLI still works. |
| A MenuBarExtra app started directly by launchd shows no icon (unverified) | F3 check | `ProgramArguments [/usr/bin/open, -W, -a, <bundle>]` |
| `open` or `pbcopy` from the launchd helper fails (unverified) | F4 check with a link card, a copy card or a Gmail draft | A clear error; fire from the CLI instead. |
| A Homebrew Python upgrade moves the binary and drops its Full Disk Access and Automation grants | `nightly-crashed`, `nightly-missing` or `helper-down`, with Show log | `hearth schedule install && hearth app install`, then grant Full Disk Access again. By design F can't do this for you (no TCC writes). |
| Ollama runs from a terminal tab, so after a restart the 03:00 run finds no model | `model-down` from the pre-check | User decision 9. |
| Some path changes cards without refreshing the status file | A stale card in the menu; firing it gets 409 "changed" | Refresh calls in `finally` blocks, one test over every path, and the helper refreshes on start and after each call. |
| Panel quirks: focus closes it, and `onAppear` may not fire on every open (unverified) | Daily use during F3 and F4 | The state lives in the view-model, and freshness comes from the watcher and timers. |
| You switch an agent off in Login Items | Kickstart fails and `helper-down` appears; if the app's own agent is off, there's no icon | The message says where to switch it back on. |
| False alarms right after wake or during a long run | You notice | A 3-minute grace after wake, and silence while a run is active. |
| The Mac is shut down, not asleep, at 03:00, so the job doesn't run (unverified) | `nightly-missing` after 50 h | The warning is accurate; Run now. |
| A Command Line Tools update brings a new swiftc | The app is compiled in every test run on a Mac | `-swift-version 5`. A new cdhash costs nothing, since the app holds no grants. |
| The first click after the helper has gone idle waits for a cold start (0.52 s of imports measured, plus the bind) | A spinner | A longer idle timeout, if it annoys. |
| RAM: the helper uses about 57 MB while alive (measured); the app is not measured, estimated at 25–45 MB (unverified) | Activity Monitor during the F3 check | The helper exits when idle. |
| F3 is the largest PR | Review | Split the builder and installer into their own PR if needed. |

## 10. Decisions for the user

| # | Decision | Recommended default |
|---|---|---|
| 1 | Where the app lives | `~/.hearth/app/Hearth.app`: no sudo needed, and `hearth wipe` removes it. `~/Applications` is owned by root on this Mac. |
| 2 | Start at login | Yes, through the LaunchAgent `ai.hearth.menubar`. It restarts after a crash and stays down after Quit. |
| 3 | Run cards from the menu | Yes: Details, then Run…, then Confirm. The first Reminders, Calendar or Mail fire makes macOS ask once whether python3.14 may control that app, and again after each Python upgrade. The alternative is a read-only menu whose Run opens the dashboard. |
| 4 | Run now on battery | Run anyway, as the dashboard and CLI do. |
| 5 | Card count next to the icon | Shown when above 0. The alternative is the icon only, for privacy from people looking at your screen. |
| 6 | Warning thresholds | 26 h without a successful run; 50 h without a nightly attempt. |
| 7 | Notifications | None in v1, so there's no permission prompt; revisit after a week. |
| 8 | Helper idle timeout | 10 min; it uses about 57 MB while alive. |
| 9 | Start Ollama at login with `brew services start ollama` (outside Hearth) | Yes. Today it runs from a terminal tab (a reviewer saw this), so a restart silently breaks the 03:00 run. |
| 10 | Minimum macOS for the app | 14 (you run 26.3). |
| 11 | Later, outside F: move the repo and venv out of `~/Desktop` | Consider it after F. Hearth would then need Full Disk Access only for the sources, not just to start. |