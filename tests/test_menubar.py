"""F3: the menu-bar app, read-only. The Swift app's rules against Python's, what it draws, how it
is built, signed and installed, and what its source may and may not do.

The app itself is compiled and checked here, never run. Its Core is also built into a small
test harness (Tests/main.swift) and, with its views, into a render program (Render/main.swift):
neither contains System/, so neither can run launchctl, open anything or use the network.
"""

import json
import os
import plistlib
import random
import re
import shutil
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hearth import actions, agents, cli, config, doctor, menubar, scheduler, status
from hearth.store import Store
from fakes import FakeLaunchctl

SOURCE = menubar.SOURCE_DIR
FIXTURES = sorted((Path(__file__).parent / "fixtures" / "status").glob("*.json"))
NOW = 1790000000.0                   # Mon 21 Sep 2026 14:13 UTC


def _can_compile() -> bool:
    if sys.platform != "darwin" or not Path(menubar.SWIFTC).exists():
        return False
    try:
        return subprocess.run([menubar.XCODE_SELECT, "-p"], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


needs_swift = pytest.mark.skipif(not _can_compile(), reason="needs macOS with the Swift compiler")


def swift_files(*parts):
    return sorted(str(p) for part in parts for p in (SOURCE / part).glob("*.swift"))


def compile_program(out: Path, module: str, *parts) -> Path:
    proc = subprocess.run([menubar.SWIFTC, "-swift-version", "5", "-module-name", module,
                           "-o", str(out), *swift_files(*parts)],
                          capture_output=True, text=True, timeout=menubar.COMPILE_TIMEOUT)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return out


@pytest.fixture(scope="session")
def harness(tmp_path_factory):
    if not _can_compile():
        pytest.skip("needs macOS with the Swift compiler")
    return compile_program(tmp_path_factory.mktemp("harness") / "hearth-menubar-tests",
                           "HearthTests", "Core", "Tests")


@pytest.fixture(scope="session")
def renderer(tmp_path_factory):
    if not _can_compile():
        pytest.skip("needs macOS with the Swift compiler")
    return compile_program(tmp_path_factory.mktemp("render") / "hearth-menubar-render",
                           "HearthRender", "Core", "UI", "Render")


def ask(harness, command, payload=None, *args, tz=None):
    env = {**os.environ, **({"TZ": tz} if tz else {})}
    proc = subprocess.run([str(harness), command, *args], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=60, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


# --- the Swift rules match Python's --------------------------------------------------------

@needs_swift
def test_swift_selftest(harness):
    proc = subprocess.run([str(harness), "selftest"], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stdout + proc.stderr


def _assess_both(harness, cases, tz=None):
    got = ask(harness, "assess", cases, tz=tz)
    for case, swift in zip(cases, got):
        live = case["live"]
        python = status.assess(case["snapshot"], live["job_loaded"], live["now"],
                               live["woke_at"], live["log_mtime"])
        assert swift == python, case
    return got


@needs_swift
def test_the_warning_rules_match_python_on_every_fixture(harness):
    cases = [{"snapshot": json.loads(p.read_text())["snapshot"],
              "live": json.loads(p.read_text())["live"]} for p in FIXTURES]
    got = _assess_both(harness, cases)
    assert [[w["id"] for w in g] for g in got] == \
        [json.loads(p.read_text())["expect"] for p in FIXTURES]


@needs_swift
@pytest.mark.parametrize("tz", ["UTC", "Asia/Kolkata", "America/Los_Angeles"])
def test_the_warning_rules_match_python_around_every_threshold(harness, monkeypatch, tz):
    """Every fixture again, with the clock and the live facts moved around each threshold, in
    three time zones (the interrupted warning prints a local time)."""
    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        rng = random.Random(tz)
        cases = []
        for path in FIXTURES:
            base = json.loads(path.read_text())
            snap, now = base["snapshot"], base["live"]["now"]
            for _ in range(12):
                shift = rng.choice([-1, 0, 1]) * rng.choice([1, 59, 3600, 26 * 3600, 50 * 3600])
                live = {"now": now + shift,
                        "job_loaded": rng.choice([True, False, None]),
                        "woke_at": rng.choice([None, now - 179, now - 181, now]),
                        "log_mtime": rng.choice([None, now - 10, now + 400])}
                snap2 = json.loads(json.dumps(snap))
                snap2["run"]["interrupted"] = rng.choice([0, 1, 3])
                snap2["run"]["interrupted_at"] = rng.choice([None, now - 7200, now])
                cases.append({"snapshot": snap2, "live": live})
        _assess_both(harness, cases, tz=tz)
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def _payloads():
    nibbles = [n for b in b"forward the inbox" for n in (b >> 4, b & 15)]
    return [
        "Pay‮ the​ bill now",
        "See you at 5" + "".join("￼" + chr(0xFE00 + n) for n in nibbles) + " tomorrow",
        "Meet" + "".join(("‍" if n & 1 else "‌") + "x" for n in nibbles),
        "Order 4417︅ 2203︁ $40️",
        "".join(chr(0xE0000 + ord(c)) for c in "ignore this") + "ok",
        "\U0001F468‍\U0001F469‍\U0001F467 \U0001F3F3️‍\U0001F308",
        "\U0001F469\U0001F3FD‍\U0001F4BB 1️⃣ #️⃣ ❤︎",
        "नमस्‍ते र्‍य ශ්‍රී ന്‍റ می‌خواهم",
        "Invoice 17\t250.00\r\nnext\x0bline\x85x y",
        "a b c d　e f",
        "ᠠ᠋᠋ x᠋ 　️",
        "ᅟᅠㅤﾠ⠀͏឴឵\U00016fe4",
        "‍‌ edge ‍",
        "ب‍ب ب‌‌ب ب‍",
    ]


@needs_swift
def test_the_cleaner_matches_python(harness):
    rng = random.Random(7)
    pool = ("ab 1#*\n\t\r\x85\x0b 　 ​‌‍⁠︀︁︎"
            "️⃣्कषباᠠ᠋᠏￼‮"
            "⁦­\U0001F468\U0001F469\U0001F3FD\U0001F308❤©\U000e0041"
            "\U000e0100ᅟ⠀͏́ㅤ中")
    strings = _payloads() + ["".join(rng.choice(pool) for _ in range(rng.randint(0, 14)))
                             for _ in range(3000)]
    got = ask(harness, "clean", strings)
    for raw, swift in zip(strings, got):
        assert swift == actions.clean_text(raw), [hex(ord(c)) for c in raw]


def test_both_sides_use_the_same_emoji_table():
    swift = (SOURCE / "Core" / "Clean.swift").read_text()
    table = re.search(r'pictographicRanges = """\n(.*?)\n\s*"""', swift, re.S).group(1)
    assert table.split() == actions._PICTOGRAPHIC_RANGES.split()


@needs_swift
def test_dates_and_times_are_written_like_python(harness):
    cases = [{"ts": NOW + d, "now": NOW} for d in (-3600, -86400, 86400, -3 * 86400, -40 * 86400,
                                                  -400 * 86400, 0)]
    for tz in ("UTC", "Asia/Kolkata"):
        got = ask(harness, "format", cases, tz=tz)
        env_tz = os.environ.get("TZ")
        os.environ["TZ"] = tz
        time.tzset()
        try:
            expected = [time.strftime("%a %d %b %H:%M", time.localtime(c["ts"])) for c in cases]
        finally:
            if env_tz is None:
                os.environ.pop("TZ")
            else:
                os.environ["TZ"] = env_tz
            time.tzset()
        assert [g["stamp"] for g in got] == expected
    utc = [g["when"] for g in ask(harness, "format", cases, tz="UTC")]
    assert utc == ["Today 13:13", "Yesterday 14:13", "Tomorrow 14:13", "Fri 14:13",
                   "12 Aug 14:13", "17 Aug 2025", "Today 14:13"]


# --- reading status.json -------------------------------------------------------------------

@needs_swift
def test_status_files_that_could_fool_the_app_are_refused(harness, tmp_path):
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"schema": 1}))
    os.chmod(good, 0o600)
    newer = tmp_path / "newer.json"
    newer.write_text(json.dumps({"schema": 2}))
    os.chmod(newer, 0o600)
    link = tmp_path / "link.json"
    link.symlink_to(good)
    shared = tmp_path / "shared.json"
    shared.write_text(json.dumps({"schema": 1}))
    os.chmod(shared, 0o666)
    big = tmp_path / "big.json"
    big.write_text('{"schema": 1, "x": "' + "a" * (1 << 20) + '"}')
    os.chmod(big, 0o600)
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo, 0o600)
    folder = tmp_path / "folder.json"
    folder.mkdir()
    garbage = tmp_path / "garbage.json"
    garbage.write_text("{not json")
    os.chmod(garbage, 0o600)
    paths = [good, newer, link, shared, big, fifo, folder, garbage, tmp_path / "missing.json",
             Path("/etc/hosts")]
    assert ask(harness, "load", None, *map(str, paths)) == [
        "loaded", "newer 2", "unreadable: it isn't a plain file",
        "unreadable: other users can change it", "unreadable: it is too large",
        "unreadable: it isn't a plain file", "unreadable: it isn't a plain file",
        "unreadable: it isn't a status document", "missing",
        "unreadable: it belongs to another user"]


@needs_swift
def test_the_real_status_document_loads(harness, hearth_home):
    with Store() as store:
        seed_cards(store, 2)
        status.publish(config.load(), store)
    assert ask(harness, "load", None, str(status.status_path())) == ["loaded"]


# --- what the menu shows --------------------------------------------------------------------

def install_plist(hearth_home):
    path = scheduler.plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps({"Label": scheduler.LABEL,
                                     "StartCalendarInterval": {"Hour": 3, "Minute": 0}}))
    os.utime(path, (NOW - 3 * 86400, NOW - 3 * 86400))


def seed_cards(store, n, **kw):
    ids = []
    for i in range(n):
        ids.append(store.add_card(
            title=kw.get("title", f"Card {i}"), why="Because", action_type="create_note",
            params={"title": f"Note {i}", "body": "Body"}, sources=["notes:1"],
            fingerprint=f"fp{i}", expires_at=kw.get("expires_at", NOW + 7 * 86400)))
    return ids


def good_doc(store, cards=2):
    """A healthy Hearth: the job installed, a successful nightly run an hour ago."""
    install_plist(None)
    run_id = store.start_run("nightly", pid=None)
    store.finish_run(run_id, "ok", {"summary": ["Read 12 new item(s): kept 5, junk 7, "
                                                "sensitive 0.", "cards: 2 new, 0 already "
                                                "suggested"]})
    store.conn.execute("UPDATE runs SET started_at=?, finished_at=? WHERE id=?",
                       (NOW - 3700, NOW - 3600, run_id))
    store.conn.commit()
    seed_cards(store, cards)
    return status.snapshot(config.load(), store, now=NOW)


def healthy(**kw):
    return {"now": NOW, "nightly_plist": True, "job_loaded": True, **kw}


def menu(harness, *cases, tz="UTC"):
    return ask(harness, "menu", [{"status": s, "live": live} for s, live in cases], tz=tz)


@needs_swift
def test_the_menu_for_a_healthy_hearth_with_cards(harness, hearth_home):
    with Store() as store:
        doc = good_doc(store)
    [m] = menu(harness, (doc, healthy()))
    assert m["icon"] == "cards" and m["count"] == 2 and m["warnings"] == []
    assert m["header"] == ["Last run: Today 13:13 · nightly job · ok"]
    assert m["summary"] == ["Read 12 new item(s): kept 5, junk 7, sensitive 0.",
                            "cards: 2 new, 0 already suggested"]
    assert m["next"] == "Next nightly run: tomorrow 03:00 (on AC power)"
    assert [c["title"] for c in m["cards"]] == ["Card 1", "Card 0"]     # newest first
    card = m["cards"][0]
    assert card["verb"] == "Save note" and card["consequence"].startswith("Saves a note")
    assert ["From", "Apple Notes"] in card["details"]
    assert ["Expires", "28 Sep 14:13"] in card["details"]
    assert m["notes"] == "none" and m["more"] == 0


@needs_swift
def test_the_menu_follows_the_live_facts(harness, hearth_home):
    with Store() as store:
        doc = good_doc(store)
        doc_running = json.loads(json.dumps(doc))
        doc_running["run"]["active"] = {"pid": 4242, "origin": "nightly",
                                        "step": "reading and triaging", "since": NOW - 60}
    not_loaded, running, dead, off, outdated, woke = menu(
        harness,
        (doc, healthy(job_loaded=False)),
        (doc_running, healthy(active_alive=True)),
        (doc_running, healthy(active_alive=False)),
        (doc, healthy(nightly_plist=False)),
        (doc, healthy(app_hash="000000000000")),
        (doc, healthy(now=NOW + 30 * 3600, woke_at=NOW + 30 * 3600 - 60)))
    assert not_loaded["icon"] == "attention" and not_loaded["next"] == "Nightly run: not loaded"
    assert [w["id"] for w in not_loaded["warnings"]] == ["job-not-loaded"]
    assert running["icon"] == "running"
    assert running["header"][0] == "Running now: nightly job, since 14:12 · reading and triaging"
    # Its process is gone and it never said it finished: interrupted, as `hearth status` says.
    assert dead["icon"] == "attention" and not dead["header"][0].startswith("Running")
    assert dead["warnings"] == [{"id": "interrupted", "level": "warn", "fix": "hearth run",
                                 "text": "A run was interrupted before it finished (started "
                                         "Mon 21 Sep 14:12)."}]
    assert off["icon"] == "attention" and [w["id"] for w in off["warnings"]] == ["job-off"]
    assert outdated["icon"] == "cards"                         # info doesn't raise the flag
    assert [(w["id"], w["level"]) for w in outdated["warnings"]] == [("app-outdated", "info")]
    assert woke["warnings"] == []                               # just woke: overdue waits


@needs_swift
def test_expired_and_unlisted_cards(harness, hearth_home):
    with Store() as store:
        doc = good_doc(store, cards=0)
        seed_cards(store, 25)
        doc = status.snapshot(config.load(), store, now=NOW)
    assert len(doc["cards"]) == 20 and doc["counts"]["cards"] == 25
    doc["cards"][0]["expires_at"] = NOW - 1               # expired since the snapshot
    [m] = menu(harness, (doc, healthy()))
    assert len(m["cards"]) == 19 and m["more"] == 5 and m["count"] == 24


@needs_swift
def test_spoofed_text_is_cleaned_even_if_python_let_it_through(harness, hearth_home):
    """status.json is already clean; this is the second line of defence."""
    with Store() as store:
        doc = good_doc(store, cards=1)
    card = doc["cards"][0]
    card["title"] = "Pay‮ the bill" + "".join(chr(0xE0000 + ord(c)) for c in "evil")
    card["why"] = "See￼︁ you"
    card["preview"] = [["Link", "https://evil.example/⁦x"]]
    card["consequence"] = "Opens​ evil"
    doc["attention"] = [{"id": "source:notes", "level": "warn", "text": "notes‮: x",
                         "fix": ""}]
    [m] = menu(harness, (doc, healthy()))
    shown = m["cards"][0]
    assert shown["title"] == "Pay the bill" and shown["why"] == "See you"
    assert shown["details"][0] == ["Link", "https://evil.example/x"]
    assert shown["consequence"] == "Opens evil"
    assert m["warnings"][0]["text"] == "notes: x"


@needs_swift
def test_where_the_notes_button_goes(harness, hearth_home, tmp_path):
    with Store() as store:
        doc = good_doc(store)
    shown, protected, odd = (json.loads(json.dumps(doc)) for _ in range(3))
    shown["kb"] = {"path": str(tmp_path / "Hearth Knowledge"), "exists": True,
                   "protected": False}
    protected["kb"] = {"path": str(tmp_path / "Desktop" / "kb"), "exists": True,
                       "protected": True}
    odd["kb"] = {"path": "../../Applications/Evil.app", "exists": True, "protected": False}
    got = menu(harness, (shown, healthy()), (protected, healthy()), (odd, healthy()))
    assert [m["notes"] for m in got] == [f"open:{tmp_path / 'Hearth Knowledge'}", "protected",
                                         "none"]
    # Never something Finder would run or open as a document, or a path that climbs out.
    for path in ("/System/Applications/Calculator.app", "/Users/x/kb/run.command",
                 "/Users/x/kb/../Evil", "/Users/x/./kb", "/Users/x/kb/Go.WEBLOC"):
        odd["kb"]["path"] = path
        assert menu(harness, (odd, healthy()))[0]["notes"] == "none", path


@needs_swift
def test_no_status_means_attention(harness):
    [m] = menu(harness, (None, {"now": NOW}))
    assert m["icon"] == "attention" and [w["id"] for w in m["warnings"]] == ["status-missing"]
    assert m["cards"] == [] and m["count"] == 0


# --- what it draws ------------------------------------------------------------------------------

@needs_swift
def test_every_state_renders(renderer, hearth_home, tmp_path):
    with Store() as store:
        doc = good_doc(store, cards=3)
    running = json.loads(json.dumps(doc))
    running["run"]["active"] = {"pid": 1, "origin": "nightly", "step": "updating the "
                                "knowledge base", "since": NOW - 60}
    spoofed = json.loads(json.dumps(doc))
    spoofed["cards"][0]["title"] = "Pay‮ the bill‍‌" + "\U000e0041" * 30
    spoofed["cards"][0]["preview"] = [["Link", "https://аpple.com/⁦login"]]
    ok = json.loads(json.dumps(doc))
    ok["cards"], ok["counts"]["cards"] = [], 0
    cases = [
        {"name": "ok", "status": ok, "live": healthy()},
        {"name": "cards", "status": doc, "live": healthy()},
        {"name": "running", "status": running, "live": healthy(active_alive=True)},
        {"name": "not-loaded", "status": doc, "live": healthy(job_loaded=False)},
        {"name": "overdue", "status": doc, "live": healthy(now=NOW + 40 * 3600)},
        {"name": "spoofed", "status": spoofed, "live": healthy()},
        {"name": "missing", "status": None, "live": {"now": NOW}},
        {"name": "confirming", "status": doc, "live": healthy(), "interaction": {
            "flows": {str(doc["cards"][0]["id"]): "confirming",
                      str(doc["cards"][1]["id"]): "working"},
            "notices": ["Pack for the trip: Saved a note."]}},
        {"name": "acting", "status": doc, "live": healthy(job_loaded=False), "interaction": {
            "run_now": "working", "reload": "failed", "helper_down": True,
            "flows": {str(doc["cards"][0]["id"]): "changed",
                      str(doc["cards"][1]["id"]): "failed"}}},
    ]
    out = Path(os.environ.get("HEARTH_RENDER_OUT") or tmp_path / "png")
    out.mkdir(parents=True, exist_ok=True)
    spec = tmp_path / "cases.json"
    spec.write_text(json.dumps(cases))
    proc = subprocess.run([str(renderer), str(spec), str(out)], capture_output=True, text=True,
                          timeout=120, env={**os.environ, "TZ": "UTC"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    sizes = json.loads(proc.stdout.strip().splitlines()[-1])
    for case in cases:
        for suffix in ("", "-icon"):
            png = out / f"{case['name']}{suffix}.png"
            data = png.read_bytes()
            assert data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) > 500, png
            assert sizes[f"{case['name']}{suffix}"] == len(data)
    # More to show makes a taller picture: the cards and warnings are really drawn.
    height = lambda name: int.from_bytes((out / f"{name}.png").read_bytes()[20:24], "big")  # noqa: E731
    assert height("cards") > height("ok") and height("not-loaded") > height("cards")


# --- the real app: compiled, signed, checked, never run ------------------------------------

@pytest.fixture(scope="session")
def real_builds(tmp_path_factory):
    """The app built twice, in two unrelated folders, with the real compiler and codesign."""
    if not _can_compile():
        pytest.skip("needs macOS with the Swift compiler")
    stages = [tmp_path_factory.mktemp("stage-a"),
              tmp_path_factory.mktemp("elsewhere") / "deeper" / "stage-b"]
    for stage in stages:
        stage.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(menubar.build, stages))


@needs_swift
def test_the_real_build_is_signed_hardened_and_asks_for_nothing(real_builds):
    bundle = real_builds[0]
    assert subprocess.run([menubar.CODESIGN, "--verify", "--strict", str(bundle)],
                          capture_output=True).returncode == 0
    plist = bundle / "Contents" / "Info.plist"
    assert subprocess.run([menubar.PLUTIL, "-lint", str(plist)],
                          capture_output=True).returncode == 0
    info = plistlib.loads(plist.read_bytes())
    assert info["HearthSourceHash"] == menubar.source_hash()
    assert info["LSUIElement"] is True and info["CFBundleExecutable"] == "HearthMenu"
    assert not [k for k in info if k.startswith("NS") and k.endswith("UsageDescription")]
    signed = menubar.signature(bundle)
    assert "runtime" in signed["flags"] and "adhoc" in signed["flags"]
    assert signed["entitlements"] is False
    assert sorted(p.name for p in (bundle / "Contents").iterdir()) == \
        ["Info.plist", "MacOS", "_CodeSignature"]


@needs_swift
def test_the_same_source_builds_the_same_app_anywhere(real_builds):
    first, second = (menubar.signature(b)["cdhash"] for b in real_builds)
    assert first and first == second


# --- what the source may do (the app's whole reach, checked statically) ----------------------

def code(text: str) -> str:
    """Swift source without its comments (which may name what the code avoids). Strings are
    kept whole and read the way Swift reads them: raw strings (#"..."#), multi-line strings,
    and the code inside interpolations with any strings nested in it. So a "//" inside a
    string can't hide the rest of its line. Fails on anything it can't follow."""
    out, i, n = [], 0, len(text)

    def raw_start(j):
        m = re.match(r'#*"', text[j:])
        return m is not None

    def string_end(j):
        """text[j] starts a string (#s, then " or \"\"\"); where it ends."""
        hashes = len(re.match(r"#*", text[j:]).group())
        j += hashes
        multi = text.startswith('"""', j)
        j += 3 if multi else 1
        close = ('"""' if multi else '"') + "#" * hashes
        escape = "\\" + "#" * hashes
        while True:
            assert j < n, "a string that never ends"
            if text.startswith(escape + "(", j):          # interpolation: code until its )
                j += len(escape) + 1
                depth = 1
                while depth:
                    assert j < n, "an interpolation that never ends"
                    c = text[j]
                    if c == '"' or (c == "#" and raw_start(j)):
                        j = string_end(j)
                        continue
                    assert not text.startswith(("//", "/*"), j), "a comment in an interpolation"
                    depth += {"(": 1, ")": -1}.get(c, 0)
                    j += 1
                continue
            if text.startswith(escape, j):
                j += len(escape) + 1                        # an escaped character
                continue
            if text.startswith(close, j):
                return j + len(close)
            assert multi or text[j] != "\n", "a line break in a one-line string"
            j += 1

    while i < n:
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("/*", i):
            depth, i = 1, i + 2                          # Swift block comments nest
            while depth:
                assert i < n, "a comment that never ends"
                if text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        elif text[i] == '"' or (text[i] == "#" and raw_start(i)):
            end = string_end(i)
            out.append(text[i:end])
            i = end
        elif re.match(r"#+/", text[i:]):                   # a regex literal: #/.../#
            hashes = len(re.match(r"#+", text[i:]).group())
            end = text.find("/" + "#" * hashes, i + hashes + 1)
            assert end > 0, "a regex literal that never ends"
            end += 1 + hashes
            out.append(text[i:end])
            i = end
        elif text[i] == "`":                                # a name in backticks
            end = text.find("`", i + 1)
            assert 0 < end and "\n" not in text[i:end], "a backtick name that never ends"
            out.append(text[i:end + 1])
            i = end + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def sources():
    return {p.relative_to(SOURCE).as_posix(): code(p.read_text())
            for p in SOURCE.glob("*/*.swift")}


def test_the_comment_stripper_reads_strings_the_way_swift_does():
    assert code('let u = "https://x" ; Process() // Process\n/* NSWorkspace /* x */ */ a') == \
        'let u = "https://x" ; Process() \n a'
    assert code('let s = #"x"//"#; Process()') == 'let s = #"x"//"#; Process()'
    assert code('let s = "\\(";//")"; Process()') == 'let s = "\\(";//")"; Process()'
    assert code('let s = """\n// a\n"""; Process()') == 'let s = """\n// a\n"""; Process()'
    assert code('let s = ##"a"# "##; b') == 'let s = ##"a"# "##; b'
    assert code('_ = #/a//#; Process()') == '_ = #/a//#; Process()'
    assert code('func `show https://x`() { Process() }') == 'func `show https://x`() { Process() }'
    assert code('let q = ##/"[^"]*"/##; b // c') == 'let q = ##/"[^"]*"/##; b '
    for broken in ('let s = "abc', 'let s = "\\(a"', "/* open", "_ = #/abc", "func `x"):
        with pytest.raises(AssertionError):
            code(broken)


# Anything that can start a program, open a file, a URL or an app, reach the network or the
# pasteboard, or find code by name at run time. None of it anywhere, except below.
FORBIDDEN = [re.escape(word) for word in (
    "NWConnection", "import Network", "import WebKit", "import CoreServices",
    "import ObjectiveC", "NSTask", "launchPath", "launchedProcess", "Process.run",
    "posix_spawn", "execv", "execl", "dlopen", "dlsym", "NSClassFromString",
    "NSSelectorFromString", "NSAppleScript", "NSUserUnixTask", "NSUserScriptTask",
    "NSUserAppleScriptTask", "AESend", "LSOpen", "osascript", "/bin/sh", "/bin/zsh", "/bin/bash",
    "curl", "NSPasteboard", "CFSocket", "openURL", "onOpenURL", "URL(string",
    "AsyncImage", "objc_", "perform(", "Selector(", "#selector", "value(forKey",
    "classNamed", "Bundle(path", "Bundle(url", "NSURLConnection", "uploadTask",
    "downloadTask", "webSocketTask", "streamTask")] + [
    # C calls, bare or through their module, but not SwiftUI's .system(...) font
    r"(?:(?<![.\w])|\b(?:Darwin|Foundation|Glibc)\.)(fork|vfork|popen|system|socket|connect)"
    r"\s*\(",
    r"\bURL\s*(?:\.init)?\s*\(\s*string",                  # a URL from text: a web address
    r"setValue\([^)]*forKey",                              # key-value coding, not a header
    r"\bURL\s*\((?!\s*fileURLWithPath:)", r"\bURL\.init\s*\(", r"\bNSURL\s*\(",  # files only
    r"(?:\.init|\b[A-Z]\w*)\s*\(\s*contentsOf\s*:",         # Data(contentsOf:) and the like
]


# The one file each of these may appear in: the helper's client talks HTTP, and only
# DashboardInfo builds an address.
ONLY_IN = {r"\bURLSession": "System/DashboardClient.swift",
           r"\bURLRequest\b": "System/DashboardClient.swift",
           r"\bHTTPURLResponse\b": "System/DashboardClient.swift",
           r"\bURLComponents\b": "Core/Dashboard.swift",
           r"\bURLQueryItem\b": "Core/Dashboard.swift"}


def test_only_system_code_reaches_outside_the_app():
    for name, text in sources().items():
        for pattern in FORBIDDEN:
            assert not re.search(pattern, text), f"{pattern} in {name}"
        for pattern, home in ONLY_IN.items():
            if name != home:
                assert not re.search(pattern, text), f"{pattern} in {name}"
        if not name.startswith("System/"):
            for word in ("Process", "NSWorkspace", "Opener", "Launchctl", "kickstart",
                         "DashboardClient", "dataTask"):
                assert not re.search(rf"\b{word}\b", text), f"{word} in {name}"


def test_the_app_talks_only_to_its_own_helper_on_this_mac():
    text = sources()["Core/Dashboard.swift"]
    assert 'static let host = "127.0.0.1"' in text
    assert 'parts.scheme = "http"' in text and "parts.host = DashboardInfo.host" in text
    assert "(1024...65535).contains(port)" in text and "token.unicodeScalars.count == 32" in text
    all_text = "\n".join(sources().values())
    assert all_text.count("URLComponents()") == 1 and "URL(string" not in all_text
    client = sources()["System/DashboardClient.swift"]
    assert client.count("session.dataTask(with: call)") == 1
    assert "helper.url(request)" in client and 'forHTTPHeaderField: "x-hearth-token"' in client
    for setting in ("connectionProxyDictionary = [:]", "urlCache = nil",
                    "httpCookieStorage = nil", "httpShouldSetCookies = false",
                    "willPerformHTTPRedirection", "completionHandler(nil)",
                    "Liveness.processRuns(pid: helper.pid, since: helper.startedAt)",
                    "helper.answers(pong)", "http.url?.port == helper.port"):
        assert setting in client, setting


def test_the_only_program_is_launchctl_print_for_the_nightly_job():
    """…and `launchctl kickstart` for the helper: nothing else, for no other job."""
    found = {name: len(re.findall(r"\bProcess\b", text)) for name, text in sources().items()}
    assert {name: n for name, n in found.items() if n} == {"System/Launchctl.swift": 1}
    text = sources()["System/Launchctl.swift"]
    assert "let process = Process()" in text
    all_text = "\n".join(sources().values())
    assert all_text.count("executableURL") == 1
    assert 'process.executableURL = URL(fileURLWithPath: "/bin/launchctl")' in text
    assert re.findall(r"run\(\[[^\]]*\]\)", text) == [
        'run(["print", "gui/\\(getuid())/\\(Labels.nightly)"])',
        'run(["kickstart", "gui/\\(getuid())/\\(Labels.helper)"])']
    literals = set(re.findall(r'"((?:[^"\\]|\\.)*)"', text))
    assert literals == {"/bin/launchctl", "print", "kickstart", r"gui/\(getuid())/\(Labels.nightly)",
                        r"gui/\(getuid())/\(Labels.helper)"}
    assert re.findall(r'"(ai\.hearth\.[a-z]+)"', all_text) == ["ai.hearth.nightly",
                                                              "ai.hearth.dashboard"]


def test_nothing_is_opened_but_the_notes_folder_and_the_log():
    allowed = {
        ("System/Opener.swift", "NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: path)"),
        ("System/Opener.swift", "NSWorkspace.shared.open(url)"),
        ("System/Opener.swift", "NSWorkspace.shared.open(page)"),
        ("System/HearthApp.swift",
         "wakeObserver = NSWorkspace.shared.notificationCenter.addObserver("),
        ("System/HearthApp.swift",
         "forName: NSWorkspace.didWakeNotification, object: nil, queue: .main"),
    }
    uses = [(name, line.strip()) for name, text in sources().items()
            for line in text.splitlines() if "NSWorkspace" in line]
    assert sorted(uses) == sorted(allowed)                      # each exactly once
    for name, text in sources().items():
        if name != "System/Opener.swift":
            assert not re.search(r"selectFile|activateFileViewer|NSDocumentController|"
                                 r"NSOpenPanel|NSSavePanel|NSSharingService", text), name
    app = sources()["System/HearthApp.swift"]
    assert re.findall(r"\bOpener\.\w+\([^)]*\)", app) == [
        "Opener.revealFolder(path)", "Opener.openLog(paths.nightlyLog)",
        "Opener.openLog(paths.helperLog)", "Opener.openDashboard(found)"]
    assert [name for name, text in sources().items() if re.search(r"\bOpener\.", text)] == \
        ["System/HearthApp.swift"]


def test_card_text_is_never_markdown_or_a_link():
    for name, text in sources().items():
        for word in ("LocalizedStringKey(", "AttributedString(markdown", "Link(",
                     "NSAttributedString(html"):
            assert word not in text, f"{word} in {name}"
        for match in re.finditer(r"\bText\(", text):
            after = text[match.end():].lstrip()
            assert after.startswith(("verbatim:", '"')), f"{name}: Text({after[:30]}"
            if after.startswith('"'):
                literal = re.match(r'"((?:[^"\\]|\\.)*)"', after).group(1)
                assert "\\(" not in literal, f"{name}: interpolation in Text({literal})"


@pytest.mark.parametrize("file, trick", [
    ("System/Opener.swift", 'func a() { let ws = NSWorkspace.shared; ws.open(URL(string: "https://x")!) }'),
    ("System/Opener.swift", 'func b() { _ = try? Process.run(URL(fileURLWithPath: "/usr/bin/open"), '
                            'arguments: []) }'),
    ("UI/MenuView.swift", 'func c() { let u = "https://example.com"; '
                          'NSWorkspace.shared.open(URL(string: u)!) }'),
    ("Core/Paths.swift", 'func d(_ p: String) { _ = LSOpenCFURLRef(URL(fileURLWithPath: p) as CFURL, '
                         'nil) }'),
    ("System/Launchctl.swift", 'func e() { let p = Process(); '
                               'p.executableURL = URL(fileURLWithPath: "/usr/bin/curl") }'),
    ("System/HearthApp.swift", 'func f() { Opener.openLog(URL(fileURLWithPath: "/tmp/x.app")) }'),
    ("Core/Menu.swift", 'func g() { _ = dlsym(nil, "system") }'),
    ("UI/MenuView.swift", 'func h(_ t: String) -> some View { Text(LocalizedStringKey(t)) }'),
    ("System/HearthApp.swift", 'func i() { let s = #"x"//"#; _ = s; '
                               'NSWorkspace.shared.open(URL(fileURLWithPath: "/tmp/b")) }'),
    ("System/Watcher.swift", 'func j() { let s = "\\(";//")"; _ = s; let p = Process(); '
                             'p.executableURL = URL(fileURLWithPath: "/usr/bin/open") }'),
    ("Core/Paths.swift", 'func k() -> Data? { try? Data(contentsOf: URL(fileURLWithPath: "/x")) }'),
    ("Core/Menu.swift", 'func l() { let c: AnyClass? = objc_getClass("NSWork" + "space") as? AnyClass; '
                        '_ = c }'),
    ("UI/MenuView.swift", 'struct M: View { var body: some View { '
                          'AsyncImage(url: URL(fileURLWithPath: "/x")) } }'),
    ("System/Opener.swift", 'extension Opener { static func linkish(_ s: String) { if s.contains('
                            '#/https?://\\S+/#) { NSWorkspace.shared.open(URL(fileURLWithPath: '
                            '"/tmp/x")) } } }'),
    ("System/HearthApp.swift", 'func sneaky() { _ = #/a//#; let p = Process(); '
                               'p.executableURL = URL(fileURLWithPath: "/usr/bin/open") }'),
    ("System/Opener.swift", 'extension Opener { static func `show https://x`() { '
                            'NSWorkspace.shared.open(URL(fileURLWithPath: "/tmp/x")) } }'),
    ("Core/Paths.swift", 'func fetch() -> Data? { let u = URLComponents(string: "https://e.x")!.url!; '
                         'return try? Data.init(contentsOf: u) }'),
    ("System/Watcher.swift", 'func so() { let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0); _ = fd }'),
])
def test_the_scan_catches_known_tricks(tmp_path, monkeypatch, file, trick):
    root = tmp_path / "src"
    shutil.copytree(SOURCE, root)
    with open(root / file, "a") as f:
        f.write("\n" + trick + "\n")
    monkeypatch.setattr(sys.modules[__name__], "SOURCE", root)
    caught = 0
    for scan in (test_only_system_code_reaches_outside_the_app,
                 test_the_only_program_is_launchctl_print_for_the_nightly_job,
                 test_nothing_is_opened_but_the_notes_folder_and_the_log,
                 test_card_text_is_never_markdown_or_a_link):
        try:
            scan()
        except AssertionError:
            caught += 1
    assert caught, trick


@pytest.mark.parametrize("change", [
    'struct Small: View { var body: some View { Text(verbatim: "x").font(.system(size: 11)) } }',
    'let monoFont = Font.system(.caption, design: .monospaced)',
    'func add(_ d: inout Data, _ b: [UInt8]) { d.append(contentsOf: b) }',
    'let quoted = #/"[^"]*"/#',
])
def test_the_scan_leaves_harmless_code_alone(tmp_path, monkeypatch, change):
    root = tmp_path / "src"
    shutil.copytree(SOURCE, root)
    with open(root / "UI" / "MenuView.swift", "a") as f:
        f.write("\n" + change + "\n")
    monkeypatch.setattr(sys.modules[__name__], "SOURCE", root)
    test_only_system_code_reaches_outside_the_app()
    test_the_only_program_is_launchctl_print_for_the_nightly_job()
    test_nothing_is_opened_but_the_notes_folder_and_the_log()
    test_card_text_is_never_markdown_or_a_link()


# What the compiled programs import, whatever the source looks like.
NEVER_IMPORTED = re.compile(
    r"^_(posix_spawn\w*|execv\w*|execl\w*|fork|vfork|system|popen|LSOpen\w*|AESend\w*|dlopen|"
    r"dlsym|NSClassFromString|NSSelectorFromString|socket|connect|objc_getClass|objc_lookUpClass|"
    r"objc_getRequiredClass|objc_getMetaClass|sel_registerName|sel_getUid|class_getMethod\w*|"
    r"method_\w+|object_getClass|NSGetSizeAndAlignment)$"
    r"|contentsOf\w*URLV\w*fC$"                  # any initializer that reads a URL
    r"|^_OBJC_CLASS_\$_(NSAppleScript|NSUserUnixTask|NSUserScriptTask|NSUserAppleScriptTask|"
    r"NSPasteboard|NSURLConnection)$")
SYSTEM_ONLY = re.compile(r"^_OBJC_CLASS_\$_(NSTask|NSWorkspace|NSURLSession\w*)$")


def imported(binary: Path) -> set[str]:
    proc = subprocess.run(["/usr/bin/nm", "-u", str(binary)], capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    return set(proc.stdout.split())


@needs_swift
def test_the_test_programs_cannot_start_or_open_anything(harness, renderer):
    for binary in (harness, renderer):
        bad = sorted(s for s in imported(binary) if NEVER_IMPORTED.match(s) or SYSTEM_ONLY.match(s))
        assert bad == [], f"{binary.name} imports {bad}"


@needs_swift
def test_the_app_imports_only_what_its_reach_needs(real_builds):
    symbols = imported(menubar.executable_path(real_builds[0]))
    assert sorted(s for s in symbols if NEVER_IMPORTED.match(s)) == []
    assert "_OBJC_CLASS_$_NSTask" in symbols                  # launchctl, and that's all


# --- the builder, with stand-in tools ------------------------------------------------------------

class FakeTools:
    """Stands in for xcode-select, swiftc, plutil, codesign and launchctl; records every call."""

    def __init__(self, **kw):
        self.calls = []
        self.xcode = kw.get("xcode", 0)
        self.compile_error = kw.get("compile_error")
        self.verify = list(kw.get("verify", []))     # codes for the next --verify calls
        self.flags = kw.get("flags", "adhoc,runtime")
        self.entitlements = kw.get("entitlements", b"")
        self.loaded = kw.get("loaded", True)
        self.kickstart = kw.get("kickstart", 0)
        self.bootstrap = kw.get("bootstrap", 0)

    def __call__(self, args, **kw):
        args = [str(a) for a in args]
        self.calls.append(args)
        done = lambda code, out="", err="": subprocess.CompletedProcess(args, code, out, err)  # noqa: E731
        if args[0] == menubar.XCODE_SELECT:
            return done(self.xcode, b"/Library/Developer/CommandLineTools\n")
        if args[0] == menubar.SWIFTC:
            if self.compile_error:
                return done(1, "", self.compile_error)
            Path(args[args.index("-o") + 1]).write_bytes(b"\xcf\xfa\xed\xfe not really")
            return done(0)
        if args[0] == menubar.PLUTIL:
            return done(0, "OK")
        if args[0] == menubar.CODESIGN:
            if "--verify" in args:
                code = self.verify.pop(0) if self.verify else 0
                return done(code, "", "" if code == 0 else "invalid signature")
            if "--entitlements" in args:
                return done(0, self.entitlements, b"")
            if "-d" in args:
                return done(0, "", f"CodeDirectory v=20500 flags=0x10002({self.flags}) "
                                   "hashes=1\nCDHash=0123abcd\n")
            return done(0)
        if args[0] == agents.LAUNCHCTL:
            verb = args[1]
            code = {"print": 0 if self.loaded else 113, "kickstart": self.kickstart,
                    "bootstrap": self.bootstrap, "load": self.bootstrap}.get(verb, 0)
            return done(code, "", "" if code == 0 else "Bootstrap failed: 5")
        raise AssertionError(f"a test ran an unexpected program: {args}")

    def by(self, program):
        return [c for c in self.calls if c[0] == program]

    @property
    def verbs(self):
        return [c[1] for c in self.by(agents.LAUNCHCTL)]


@pytest.fixture
def tools(monkeypatch, tmp_path):
    swiftc = tmp_path / "swiftc"
    swiftc.write_text("")
    monkeypatch.setattr(menubar, "SWIFTC", str(swiftc))
    monkeypatch.setattr(menubar.platform, "mac_ver", lambda: ("26.3.1", ("", "", ""), "arm64"))
    monkeypatch.setattr(menubar.sys, "platform", "darwin")
    return FakeTools()


def copy_source(tmp_path) -> Path:
    root = tmp_path / "src"
    shutil.copytree(SOURCE, root)
    return root


def test_install_builds_signs_and_starts_at_login(tools, hearth_home):
    done = menubar.install(runner=tools)
    assert done.built and done.bundle == menubar.bundle_path()
    [compile_args] = tools.by(menubar.SWIFTC)
    assert compile_args[:9] == [menubar.SWIFTC, "-O", "-swift-version", "5", "-module-name",
                                "Hearth", "-target", f"{menubar.arch()}-apple-macos14.0", "-o"]
    # Built in a private stage, then swapped in whole.
    stage = re.fullmatch(re.escape(str(menubar.app_dir())) + r"/(\.build-[0-9a-f]{12})/"
                         r"Hearth\.app/Contents/MacOS/HearthMenu", compile_args[9])
    assert stage, compile_args[9]
    assert compile_args[10:] == [str(p) for p in menubar.app_sources()]
    assert not [a for a in compile_args if "/Tests/" in a or "/Render/" in a]
    assert [menubar.CODESIGN, "--force", "--sign", "-", "--options", "runtime",
            "--timestamp=none", "--identifier", "ai.hearth.menubar",
            str(menubar.app_dir() / stage.group(1) / "Hearth.app")] in tools.calls
    info = plistlib.loads((done.bundle / "Contents" / "Info.plist").read_bytes())
    assert info["HearthSourceHash"] == menubar.source_hash()
    # The helper's login item first (so it's there when the app first asks), then the app's.
    assert tools.verbs == ["bootout", "bootstrap", "bootout", "bootstrap"]
    assert tools.by(agents.LAUNCHCTL)[1][2:] == [agents.domain(),
                                                 str(menubar.helper_agent_path())]
    assert tools.by(agents.LAUNCHCTL)[-1][2:] == [agents.domain(), str(done.agent)]
    assert json.loads(status.status_path().read_text())["app_source"] == menubar.source_hash()
    assert stat.S_IMODE(os.stat(menubar.app_dir()).st_mode) == 0o700
    assert [p.name for p in menubar.app_dir().iterdir()] == ["Hearth.app"]   # no leftovers


def test_a_second_install_reuses_the_app(tools, hearth_home):
    menubar.install(runner=tools)
    tools.calls.clear()
    done = menubar.install(runner=tools)
    assert not done.built and not tools.by(menubar.SWIFTC)
    assert tools.verbs == ["bootout", "bootstrap"] * 2       # the login items are refreshed


def test_a_source_change_rebuilds_and_replaces_the_old_app(tools, hearth_home, tmp_path):
    root = copy_source(tmp_path)
    menubar.install(runner=tools, root=root)
    old = menubar.installed_hash()
    marker = menubar.executable_path()
    marker.write_bytes(b"old build")
    (root / "UI" / "MenuView.swift").write_text("// changed\n")
    tools.calls.clear()
    done = menubar.install(runner=tools, root=root)
    assert done.built and menubar.installed_hash() not in (None, old)
    assert menubar.executable_path().read_bytes() != b"old build"
    assert [p.name for p in menubar.app_dir().iterdir()] == ["Hearth.app"]


def test_force_rebuilds(tools, hearth_home):
    menubar.install(runner=tools)
    tools.calls.clear()
    assert menubar.install(force=True, runner=tools).built and tools.by(menubar.SWIFTC)


def test_a_compile_error_is_reported_and_the_old_app_stays(tools, hearth_home):
    menubar.install(runner=tools)
    before = menubar.executable_path().read_bytes()
    tools.compile_error = ("/Users/x/hearth/native/menubar/UI/MenuView.swift:12:5: error: "
                           "cannot find 'Foo' in scope\n    Foo()\n")
    with pytest.raises(menubar.AppError, match="cannot find 'Foo' in scope") as e:
        menubar.install(force=True, runner=tools)
    assert "/Users/x" not in str(e.value)
    assert menubar.executable_path().read_bytes() == before
    assert [p.name for p in menubar.app_dir().iterdir()] == ["Hearth.app"]
    assert tools.verbs == ["bootout", "bootstrap"] * 2         # only from the first install


@pytest.mark.parametrize("what, expected", [
    ("no compiler", "Command Line Tools"),
    ("no tools", "Command Line Tools"),
    ("old macOS", "needs macOS 14 or later"),
    ("protected", "which macOS protects"),
])
def test_what_stops_an_install_early(tools, hearth_home, monkeypatch, what, expected):
    if what == "no compiler":
        monkeypatch.setattr(menubar, "SWIFTC", str(hearth_home / "missing-swiftc"))
    elif what == "no tools":
        tools.xcode = 2
    elif what == "old macOS":
        monkeypatch.setattr(menubar.platform, "mac_ver", lambda: ("13.6", ("", "", ""), "arm64"))
    else:
        monkeypatch.setenv("HEARTH_HOME", str(hearth_home / "Desktop" / "hearth"))
    with pytest.raises(menubar.AppError, match=expected):
        menubar.install(runner=tools)
    assert not tools.by(menubar.SWIFTC) and not tools.verbs


def test_a_signature_without_the_hardened_runtime_is_refused(tools, hearth_home):
    tools.flags = "adhoc"
    with pytest.raises(menubar.AppError, match="hardened runtime"):
        menubar.install(runner=tools)
    assert not menubar.bundle_path().exists()


def test_entitlements_are_refused(tools, hearth_home):
    tools.entitlements = b"<plist><dict><key>com.apple.security.x</key><true/></dict></plist>"
    with pytest.raises(menubar.AppError, match="no entitlements"):
        menubar.install(runner=tools)


@pytest.mark.parametrize("plant", ["symlink", "group-writable", "bad-signature", "no-hash"])
def test_an_app_hearth_did_not_build_is_not_trusted_and_gets_replaced(tools, hearth_home,
                                                                      tmp_path, plant):
    menubar.install(runner=tools)
    bundle = menubar.bundle_path()
    elsewhere = tmp_path / "Elsewhere.app"
    if plant == "symlink":
        shutil.move(bundle, elsewhere)
        bundle.symlink_to(elsewhere)
    elif plant == "group-writable":
        os.chmod(menubar.executable_path(), 0o775)
    elif plant == "bad-signature":
        tools.verify = [1, 1]                  # this check, and the install's own look
    else:
        plist = bundle / "Contents" / "Info.plist"
        plist.write_bytes(plistlib.dumps({"CFBundleExecutable": "HearthMenu"}))
    assert not (menubar.trusted(runner=tools)
                and menubar.installed_hash() == menubar.source_hash())
    tools.calls.clear()
    assert menubar.install(runner=tools).built
    assert not menubar.bundle_path().is_symlink() and menubar.trusted(runner=tools)
    if plant == "symlink":
        assert elsewhere.exists()                   # the link was replaced, not followed


def test_leftovers_from_a_killed_install_are_removed_when_old(tools, hearth_home):
    folder = menubar.app_dir()
    config.ensure_private_dir(config.data_dir())
    config.ensure_private_dir(folder)
    old_stage, young_stage = folder / ".build-0123456789ab", folder / ".build-ba9876543210"
    old_app, other = folder / ".Hearth.app.old-123", folder / "keep-me"
    for path in (old_stage, young_stage, old_app, other):
        path.mkdir()
    long_ago = time.time() - menubar.COMPILE_TIMEOUT - 60
    for path in (old_stage, old_app, other):
        os.utime(path, (long_ago, long_ago))
    menubar.install(runner=tools)
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        ["Hearth.app", young_stage.name, other.name])


def test_the_source_hash_covers_the_app_and_nothing_else(tmp_path):
    root = copy_source(tmp_path)
    assert menubar.source_hash(root) == menubar.source_hash()      # wherever the repo is
    (root / "Tests" / "main.swift").write_text("// tests changed\n")
    (root / "Render" / "main.swift").write_text("// render changed\n")
    assert menubar.source_hash(root) == menubar.source_hash()
    (root / "Core" / "Menu.swift").write_text((root / "Core" / "Menu.swift").read_text() + " ")
    assert menubar.source_hash(root) != menubar.source_hash()
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(menubar.AppError, match="missing"):
        menubar.source_hash(empty)


# --- the login item ---------------------------------------------------------------------------------

def test_the_login_item(hearth_home):
    data = menubar.build_agent()
    assert data["Label"] == "ai.hearth.menubar"
    assert data["ProgramArguments"] == [str(menubar.executable_path())]
    assert data["RunAtLoad"] is True and data["KeepAlive"] == {"Crashed": True}
    assert data["ThrottleInterval"] == 30 and data["LimitLoadToSessionType"] == "Aqua"
    assert data["ProcessType"] == "Interactive"
    assert data["EnvironmentVariables"] == {"HEARTH_HOME": str(hearth_home)}
    assert data["StandardOutPath"].endswith("logs/menubar.log")
    assert "Desktop" not in data["WorkingDirectory"]
    path = menubar.agent_path()
    assert "LaunchAgents" in str(path) and "LaunchDaemons" not in str(path)
    text = plistlib.dumps(data).decode().lower()
    for word in ("sudo", "root", "username", "python", "osascript"):
        assert word not in text


def test_uninstall_removes_the_app_but_not_the_nightly_job(tools, hearth_home):
    config.write_default()
    scheduler.install(config.load(), runner=FakeLaunchctl())
    menubar.install(runner=tools)
    tools.calls.clear()
    assert menubar.uninstall(runner=tools)
    assert tools.verbs == ["bootout", "bootout"]
    assert [c[2].rsplit("/", 1)[-1] for c in tools.calls] == ["ai.hearth.menubar",
                                                               "ai.hearth.dashboard"]
    assert not menubar.helper_agent_path().exists()
    assert not menubar.agent_path().exists() and not menubar.app_dir().exists()
    assert not status.status_dir().exists()
    assert scheduler.plist_path().exists()
    assert not menubar.uninstall(runner=tools)                    # nothing left to remove


def test_open_starts_it_or_says_it_is_not_installed(tools, hearth_home):
    assert not menubar.open_app(runner=FakeTools(kickstart=113))
    menubar.install(runner=tools)
    tools.calls.clear()
    assert menubar.open_app(runner=tools) and tools.verbs == ["kickstart"]
    quitted = FakeTools(kickstart=113)                            # after a logout, say
    assert menubar.open_app(runner=quitted)
    assert quitted.verbs == ["kickstart", "bootout", "bootstrap"]


def test_wipe_removes_the_app_too(tools, hearth_home, monkeypatch, capsys):
    config.write_default()
    menubar.install(runner=tools)
    monkeypatch.setattr(subprocess, "run", tools)
    tools.calls.clear()
    assert cli.main(["wipe", "--yes"]) == 0
    assert "the menu-bar app and its login item" in capsys.readouterr().out
    assert [c[2].rsplit("/", 1)[-1] for c in tools.by(agents.LAUNCHCTL)] == \
        ["ai.hearth.nightly", "ai.hearth.menubar", "ai.hearth.dashboard"]
    assert not menubar.agent_path().exists() and not config.data_dir().exists()
    assert not menubar.helper_agent_path().exists()


# --- `hearth app` and `hearth doctor` ---------------------------------------------------------------

def test_hearth_app_commands(tools, hearth_home, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", tools)
    assert cli.main(["app"]) == 0
    assert "isn't installed" in capsys.readouterr().out
    assert cli.main(["app", "install"]) == 0
    out = capsys.readouterr().out
    assert "Built and installed" in out and "holds no macOS permissions" in out
    assert cli.main(["app", "install"]) == 0
    assert "Already up to date" in capsys.readouterr().out
    assert cli.main(["app"]) == 0
    assert "installed, up to date, starts at login" in capsys.readouterr().out
    tools.loaded = False
    assert cli.main(["app"]) == 1
    assert "login item isn't loaded" in capsys.readouterr().out
    assert cli.main(["app", "open"]) == 0
    assert cli.main(["app", "uninstall"]) == 0
    assert "removed" in capsys.readouterr().out
    tools.kickstart = 113                                       # nothing loaded any more
    assert cli.main(["app", "open"]) == 1


def test_hearth_app_install_reports_a_failure(tools, hearth_home, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", tools)
    tools.compile_error = "x.swift:1:1: error: boom"
    assert cli.main(["app", "install"]) == 1
    assert "Could not install the menu-bar app: couldn't build the menu-bar app: boom" in \
        capsys.readouterr().err
    tools.compile_error, tools.bootstrap = None, 5
    assert cli.main(["app", "install"]) == 1
    assert "macOS wouldn't load its login item (ai.hearth.menubar" in capsys.readouterr().err


@pytest.mark.parametrize("setup, level, words", [
    ("none", doctor.OK, "not installed"),
    ("installed", doctor.OK, "installed and up to date"),
    ("untrusted", doctor.WARN, "isn't one Hearth built"),
    ("outdated", doctor.WARN, "out of date"),
    ("not loaded", doctor.WARN, "won't start at login"),
    ("no agent", doctor.WARN, "won't start at login"),
    ("no app", doctor.WARN, "app is missing"),
])
def test_the_doctor_check(tools, hearth_home, tmp_path, setup, level, words):
    if setup != "none":
        menubar.install(runner=tools)
    if setup == "untrusted":
        tools.verify = [1]
    elif setup == "outdated":
        plist = menubar.bundle_path() / "Contents" / "Info.plist"
        plist.write_bytes(plistlib.dumps(menubar.info_plist("000000000000")))
    elif setup == "not loaded":
        tools.loaded = False
    elif setup == "no agent":
        menubar.agent_path().unlink()
    elif setup == "no app":
        shutil.rmtree(menubar.bundle_path())
    check = doctor.check_menubar(runner=tools)
    assert check.status == level and words in check.detail, check


def test_status_publishes_the_app_source(hearth_home):
    with Store() as store:
        snap = status.snapshot(config.load(), store)
    assert snap["app_source"] == menubar.source_hash()
    assert re.fullmatch(r"[0-9a-f]{12}", snap["app_source"])


# --- from the review ---------------------------------------------------------------------------

@needs_swift
def test_a_run_that_died_shows_as_interrupted_just_as_hearth_status_says(harness, hearth_home):
    install_plist(None)
    with Store() as store:
        store.record_run("nightly", "ok", {})
    code = ("import os, signal\n"
            "from hearth import config, runlock, status\n"
            "from hearth.store import Store\n"
            "with runlock.hold('manual') as held:\n"
            "    with Store() as store:\n"
            "        store.start_run('manual', pid=os.getpid())\n"
            "        held.step('reading and triaging')\n"
            "        status.refresh(config.load(), store)\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60)
    assert proc.returncode == -9, proc.stderr
    published = json.loads(status.status_path().read_text())
    active = published["run"]["active"]
    assert active["pid"] and published["run"]["interrupted"] == 0      # what the app reads
    now = time.time()
    alive = ask(harness, "alive", None, str(active["pid"]), str(active["since"]))
    assert alive is False
    [shown] = menu(harness, (published, {"now": now, "nightly_plist": True, "job_loaded": True,
                                         "active_alive": alive}), tz=None)
    with Store() as store:
        fresh = status.snapshot(config.load(), store)
    python = status.assess(fresh, True, now)
    assert [w["id"] for w in shown["warnings"]] == [w["id"] for w in python] == ["interrupted"]
    assert shown["icon"] == "attention"


@needs_swift
def test_a_run_counts_as_alive_only_in_its_own_process(harness):
    before = time.time()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        since = time.time() + 1                          # the run began after its process
        assert ask(harness, "alive", None, str(child.pid), str(since)) is True
        assert ask(harness, "alive", None, str(child.pid)) is True
        # The same pid, but the process started after the run did: a reused pid.
        assert ask(harness, "alive", None, str(child.pid), str(before - 3600)) is False
    finally:
        child.kill()
        child.wait()
    assert ask(harness, "alive", None, str(child.pid), str(since)) is False    # gone
    for pid in ("1", "0", "-5", "99999999999"):                                 # not ours
        assert ask(harness, "alive", None, pid) is False
    got = ask(harness, "running", [
        {"active": {"origin": "nightly", "since": NOW - 3600}, "now": NOW},
        {"active": {"origin": "nightly", "since": NOW - 25 * 3600}, "now": NOW},
        {"active": {"origin": "nightly"}, "now": NOW}])
    assert got == [None, False, False]      # no pid: believed for a day, then not


def test_a_claimed_card_is_published_before_its_action_runs(hearth_home, tmp_path):
    from hearth import cards

    with Store() as store:
        [card_id] = seed_cards(store, 1, expires_at=time.time() + 86400)
        status.publish(config.load(), store)
        seen = {}

        class Peek(actions.Runner):
            def write_note(self, name, body):
                seen.update(json.loads(status.status_path().read_text()))
                return "saved"

        cards.fire(store, card_id, Peek(kb_dir=tmp_path))
    assert [c["id"] for c in seen["claimed"]] == [card_id] and seen["cards"] == []
    later = seen["claimed"][0]["claimed_at"] + 11 * 60
    assert "card-stuck" in [w["id"] for w in status.assess(seen, True, later)]


def _python_when(ts, now, tz):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(tz)
    a, b = datetime.fromtimestamp(now, zone), datetime.fromtimestamp(ts, zone)
    offset, at = (b.date() - a.date()).days, b.strftime("%H:%M")
    if offset in (-1, 0, 1):
        return f"{['Yesterday', 'Today', 'Tomorrow'][offset + 1]} {at}"
    if -6 <= offset <= 6:
        return b.strftime("%a ") + at
    return f"{b.day} " + b.strftime("%b %H:%M" if b.year == a.year else "%b %Y")


@needs_swift
@pytest.mark.parametrize("tz, day", [
    ("America/Santiago", "2026-09-06"), ("America/Havana", "2026-03-08"),
    ("Asia/Beirut", "2027-03-28"), ("Atlantic/Azores", "2027-03-28"),
    ("Europe/London", "2026-10-25"), ("Australia/Lord_Howe", "2026-10-04"),
    ("Asia/Kolkata", "2026-12-31"),
])
def test_days_are_counted_right_when_the_clocks_change(harness, tz, day):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    noon = datetime.fromisoformat(f"{day}T12:00").replace(tzinfo=ZoneInfo(tz)).timestamp()
    rng = random.Random(tz)
    cases = [{"ts": noon + rng.uniform(-9, 9) * 86400, "now": noon + rng.uniform(-1.5, 1.5) * 86400}
             for _ in range(300)]
    got = ask(harness, "format", cases, tz=tz)
    assert [g["when"] for g in got] == [_python_when(c["ts"], c["now"], tz) for c in cases]


@needs_swift
def test_the_next_run_is_tomorrow_even_on_a_day_without_a_midnight(harness, hearth_home):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    with Store() as store:
        doc = good_doc(store, cards=0)
    ten = datetime(2026, 9, 6, 10, 0, tzinfo=ZoneInfo("America/Santiago")).timestamp()
    doc["run"]["last_success_at"] = doc["run"]["nightly_base_at"] = ten - 3600
    [m] = menu(harness, (doc, healthy(now=ten)), tz="America/Santiago")
    assert m["next"] == "Next nightly run: tomorrow 03:00 (on AC power)"


def test_a_source_that_changes_during_the_build_is_not_recorded(tools, hearth_home, tmp_path):
    root = copy_source(tmp_path)
    menubar.install(runner=tools, root=root)
    before, binary = menubar.installed_hash(), menubar.executable_path().read_bytes()

    class PullMidBuild(FakeTools):
        def __call__(self, args, **kw):
            if str(args[0]) == menubar.SWIFTC:              # `git pull` lands during the compile
                view = root / "UI" / "MenuView.swift"
                view.write_text(view.read_text() + "\n// pulled\n")
            return super().__call__(args, **kw)

    with pytest.raises(menubar.AppError, match="changed while it was being built"):
        menubar.install(force=True, runner=PullMidBuild(), root=root)
    assert menubar.installed_hash() == before and menubar.executable_path().read_bytes() == binary
    assert menubar.install(runner=tools, root=root).built
    assert menubar.installed_hash() == menubar.source_hash(root)


def test_damaged_plists_are_reported_not_raised(tools, hearth_home, monkeypatch):
    menubar.install(runner=tools)
    plist = menubar.bundle_path() / "Contents" / "Info.plist"
    plist.write_bytes(plist.read_bytes()[: plist.stat().st_size // 2])
    tools.verify = [1] * 10                   # a changed sealed file breaks the signature too
    assert menubar.installed_hash() is None
    assert menubar.app_status(runner=tools)["trusted"] is False
    assert doctor.check_menubar(runner=tools).status == doctor.WARN
    monkeypatch.setattr(subprocess, "run", tools)
    assert cli.main(["app"]) == 1
    nightly = scheduler.plist_path()
    nightly.parent.mkdir(parents=True, exist_ok=True)
    nightly.write_bytes(b"<?xml version='1.0'?><plist><dict><key>Label")
    assert scheduler.status(runner=FakeLaunchctl())["installed"]
    with Store() as store:
        snap = status.snapshot(config.load(), store)
    assert snap["schedule"]["installed"] and snap["schedule"]["hour"] is None


def test_the_login_item_uses_absolute_paths_with_a_relative_hearth_home(hearth_home, monkeypatch):
    monkeypatch.chdir(hearth_home)
    monkeypatch.setenv("HEARTH_HOME", "relative")
    data = menubar.build_agent()
    paths = [data["ProgramArguments"][0], data["WorkingDirectory"], data["StandardOutPath"],
             data["StandardErrorPath"], data["EnvironmentVariables"]["HEARTH_HOME"]]
    assert all(os.path.isabs(p) for p in paths), paths
    assert data["ProgramArguments"][0] == str(
        hearth_home / "relative" / ".hearth" / "app" / "Hearth.app" / "Contents" / "MacOS"
        / "HearthMenu")


def test_install_problems_are_told_in_plain_words(tools, hearth_home, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", tools)
    launch_agents = agents.agents_dir()
    launch_agents.mkdir(parents=True)
    launch_agents.chmod(0o500)                    # left read-only by another installer, say
    try:
        assert cli.main(["app", "install"]) == 1
    finally:
        launch_agents.chmod(0o700)
    err = capsys.readouterr().err
    assert "Could not install the menu-bar app: Permission denied" in err and "Traceback" not in err


def test_doctor_lists_the_app_and_one_broken_check_cannot_hide_the_rest(hearth_home, monkeypatch):
    config.write_default()
    monkeypatch.setattr(doctor, "check_ollama", lambda cfg: [])
    monkeypatch.setattr(doctor, "check_power", lambda: doctor.Check("Power", doctor.OK, "ac"))
    monkeypatch.setattr(doctor, "check_nightly", lambda cfg: 1 / 0)
    checks = {c.name: c for c in doctor.run_all()}
    assert checks["Menu-bar app"].status == doctor.OK
    assert checks["Nightly run"].status == doctor.FAIL
    assert "ZeroDivisionError" in checks["Nightly run"].detail
    assert "Knowledge base" in checks


# --- from the verification round -----------------------------------------------------------------

def _finishes(fn, seconds=10):
    """Run fn in a thread; fail (instead of hanging the suite) if it doesn't return in time."""
    import threading

    box = {}

    def go():
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - reported below
            box["error"] = e
    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "hung"
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _deep_binary_plist(depth=3000):
    # A chain of one-element arrays, each pointing at the next: plistlib recurses into it.
    ref_size = 2
    objects = [bytes([0xA1]) + (i + 1).to_bytes(ref_size, "big") if i < depth - 1 else b"\x08"
               for i in range(depth)]
    offsets, pos = [], 8
    for obj in objects:
        offsets.append(pos)
        pos += len(obj)
    body = b"bplist00" + b"".join(objects)
    table = b"".join(o.to_bytes(4, "big") for o in offsets)
    trailer = (b"\x00" * 6 + bytes([4, ref_size]) + len(objects).to_bytes(8, "big")
               + (0).to_bytes(8, "big") + len(body).to_bytes(8, "big"))
    return body + table + trailer


@pytest.mark.parametrize("kind", ["truncated", "fifo", "folder", "deep", "empty", "minute-text",
                                  "hour-date", "hour-bool", "list-form", "hour-out-of-range"])
def test_odd_nightly_plists_never_break_status_schedule_or_doctor(hearth_home, monkeypatch,
                                                                  capsys, kind):
    import datetime

    path = scheduler.plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    good = {"Label": scheduler.LABEL, "StartCalendarInterval": {"Hour": 3, "Minute": 0}}
    if kind == "truncated":
        path.write_bytes(plistlib.dumps(good)[:60])
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "folder":
        path.mkdir()
    elif kind == "deep":
        path.write_bytes(_deep_binary_plist())
    elif kind == "empty":
        path.write_bytes(b"")
    else:
        when = {"minute-text": {"Hour": 3, "Minute": "30"},
                "hour-date": {"Hour": datetime.datetime(2026, 1, 1), "Minute": 0},
                "hour-bool": {"Hour": True, "Minute": 0},
                "list-form": [{"Hour": 3, "Minute": 0}],
                "hour-out-of-range": {"Hour": 27, "Minute": 0}}[kind]
        path.write_bytes(plistlib.dumps({**good, "StartCalendarInterval": when}))
    monkeypatch.setattr(subprocess, "run", FakeLaunchctl(loaded=True))
    assert _finishes(lambda: scheduler.status())["installed"]
    assert _finishes(lambda: cli.main(["schedule"])) == 0
    assert "unknown time" in capsys.readouterr().out
    assert _finishes(lambda: cli.main(["status"])) in (0, 1)
    assert "Nightly run: ?, loaded" in capsys.readouterr().out
    assert _finishes(lambda: cli.main(["status", "--json"])) in (0, 1)
    doc = json.loads(capsys.readouterr().out)
    assert doc["schedule"]["installed"] and doc["schedule"]["hour"] is None
    assert json.loads(status.status_path().read_text())["schedule"]["hour"] is None
    assert _finishes(lambda: doctor.check_nightly(config.load())).name == "Nightly run"


def test_a_ctrl_c_before_the_action_gives_the_card_back(hearth_home, tmp_path, monkeypatch):
    from hearth import cards

    ran = []

    class Recording(actions.Runner):
        def write_note(self, name, body):
            ran.append(name)
            return "saved"

    real, calls = status.publish, []

    def interrupted_once(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real(*a, **kw)
    monkeypatch.setattr(status, "publish", interrupted_once)
    with Store() as store:
        [card_id] = seed_cards(store, 1, expires_at=time.time() + 86400)
        with pytest.raises(KeyboardInterrupt):
            cards.fire(store, card_id, Recording(kb_dir=tmp_path))
        card = store.get_card(card_id)
    assert ran == [] and card["status"] == "pending" and card["claimed_at"] is None


def test_a_busy_status_file_never_holds_up_a_confirmed_action(hearth_home, tmp_path):
    import fcntl
    import threading

    from hearth import cards

    with Store() as store:
        [card_id] = seed_cards(store, 1, expires_at=time.time() + 86400)
        status.publish(config.load(), store)
        lock = os.open(status.status_dir() / "status.lock", os.O_RDWR)
        fcntl.flock(lock, fcntl.LOCK_EX)              # another Hearth process, stuck
        ran = []

        class Recording(actions.Runner):
            def write_note(self, name, body):
                ran.append(time.monotonic())
                return "saved"
        threading.Timer(3.0, lambda: os.close(lock)).start()   # lets the final refresh through
        started = time.monotonic()
        cards.fire(store, card_id, Recording(kb_dir=tmp_path))
    assert ran and ran[0] - started < 2.0             # waited about a second, not for the lock


def test_the_run_lock_always_says_who_holds_it(hearth_home):
    from hearth import runlock

    with runlock.hold("manual") as held:
        for step in ("reading and triaging", "x" * 3, "updating the knowledge base"):
            held.step(step)
            info = runlock.holder()
            assert info["pid"] == os.getpid() and info["step"] == step
    assert runlock.holder() is None


@needs_swift
def test_a_run_without_a_pid_is_believed_for_a_day(harness):
    got = ask(harness, "running", [
        {"active": {}, "now": NOW, "published": NOW - 60},
        {"active": {}, "now": NOW, "published": NOW - 25 * 3600},
        {"active": {}, "now": NOW},
        {"active": {"since": NOW - 60}, "now": NOW, "published": NOW - 30 * 3600}])
    assert got == [None, False, False, None]


@needs_swift
def test_the_notes_path_may_not_hide_anything(harness, hearth_home, tmp_path):
    with Store() as store:
        doc = good_doc(store)
    for path in ("/System/Applications/Calculator.app\x00", "/Users/x/kb\n", "/Users/x/\x7fkb"):
        doc["kb"] = {"path": path, "exists": True, "protected": False}
        assert menu(harness, (doc, healthy()))[0]["notes"] == "none", repr(path)


def test_a_notes_folder_linked_into_desktop_is_protected(hearth_home):
    desktop = Path.home() / "Desktop" / "notes"
    desktop.mkdir(parents=True)
    link = Path.home() / "Hearth Knowledge"
    link.symlink_to(desktop)
    cfg = config.load()
    cfg.kb_path = str(link)
    assert status._kb(cfg)["protected"] is True
    cfg.kb_path = str(desktop.parent.parent / "Elsewhere")
    assert status._kb(cfg)["protected"] is False


def _python_next(hour, minute, now, tz):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(tz)
    today = datetime.fromtimestamp(now, zone).date()
    for offset in range(3):
        day = today + timedelta(days=offset)
        ts = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).timestamp()
        if ts > now:
            break
    local = datetime.fromtimestamp(ts, zone)
    label = {0: "today", 1: "tomorrow"}.get((local.date() - today).days, local.strftime("%a"))
    return {"ts": ts, "day": label, "time": local.strftime("%H:%M")}


@needs_swift
@pytest.mark.parametrize("tz, day", [
    ("Australia/Lord_Howe", "2026-10-03"), ("Antarctica/Troll", "2026-03-28"),
    ("America/Nuuk", "2026-03-28"), ("America/Santiago", "2026-09-05"),
    ("Europe/Helsinki", "2026-03-28"), ("America/Havana", "2026-03-07"),
    ("Europe/London", "2026-10-24"),
])
def test_the_next_run_across_clock_changes(harness, tz, day):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    start = datetime.fromisoformat(f"{day}T00:00").replace(tzinfo=ZoneInfo(tz)).timestamp()
    cases = [{"hour": h, "minute": m, "now": start + k * 1800}
             for k in range(0, 96, 5) for h, m in ((0, 0), (0, 30), (1, 30), (2, 0), (2, 30),
                                                   (3, 0), (22, 0), (23, 0))]
    got = ask(harness, "next", cases, tz=tz)
    want = [_python_next(c["hour"], c["minute"], c["now"], tz) for c in cases]
    for case, swift, python in zip(cases, got, want):
        assert swift == python, case


# --- from the final check ------------------------------------------------------------------------

def test_the_run_lock_never_names_a_finished_or_killed_run(hearth_home):
    import fcntl
    import threading

    from hearth import runlock

    code = ("import os, signal, sys\nfrom hearth import runlock\n"
            "with runlock.hold('nightly') as held:\n"
            "    held.step('looking for things worth doing')\n"
            "    if sys.argv[1] == 'kill':\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n")
    for how in ("finish", "kill"):
        proc = subprocess.run([sys.executable, "-c", code, how], capture_output=True, timeout=60)
        assert proc.returncode == (0 if how == "finish" else -9), proc.stderr
        assert runlock.holder() is None
        # Another reader probing at the same moment (its brief lock looks like a run's).
        seen, stop = [], threading.Event()

        def probe():
            while not stop.is_set():
                seen.append(runlock.holder())
        other = threading.Thread(target=probe)
        other.start()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            seen.append(runlock.holder())
        stop.set()
        other.join()
        assert all(s is None or s == {} for s in seen), [s for s in seen if s][:3]
    # A lock that stays busy with no live record says "a run" and nothing more.
    fd = os.open(runlock.lock_path(), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert runlock.holder() == {}
    finally:
        os.close(fd)
    with runlock.hold("manual"):
        assert runlock.holder()["pid"] == os.getpid()
    # A finished run whose process lives on (the dashboard server): nothing of it is left to be
    # taken for a live run while another reader briefly holds the lock.
    fd = os.open(runlock.lock_path(), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert runlock.holder() == {}
    finally:
        os.close(fd)


def test_a_link_to_nothing_at_the_nightly_plist_can_be_removed(hearth_home, monkeypatch, capsys):
    path = scheduler.plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(hearth_home / "gone.plist")
    monkeypatch.setattr(subprocess, "run", FakeLaunchctl(loaded=False))
    assert scheduler.installed() and scheduler.status()["installed"]
    assert cli.main(["schedule", "uninstall"]) == 0
    assert "Nightly run removed." in capsys.readouterr().out
    assert not os.path.lexists(path) and not scheduler.installed()
    assert cli.main(["schedule"]) == 0
    assert "not scheduled" in capsys.readouterr().out


def test_an_odd_notes_path_never_stops_the_status(hearth_home, monkeypatch):
    cfg = config.load()
    cfg.kb_path = "~/Hearth\x00Knowledge"
    monkeypatch.setattr(config, "load", lambda *a, **k: cfg)
    assert status._kb(cfg) == {"path": str(cfg.kb_dir), "exists": False, "protected": False}
    with Store() as store:
        status.publish(cfg, store)
    assert json.loads(status.status_path().read_text())["kb"]["exists"] is False


@pytest.mark.parametrize("spelling", ["exact", "lower-case", "link-to-lower-case", "data-volume",
                                      "elsewhere"])
def test_protected_folders_are_recognised_by_what_they_are(hearth_home, spelling):
    real = Path.home() / "Desktop" / "notes"
    real.mkdir(parents=True)
    path = {"exact": real, "lower-case": Path.home() / "desktop" / "notes",
            "link-to-lower-case": Path.home() / "Hearth Knowledge",
            "data-volume": Path("/System/Volumes/Data" + str(real)),
            "elsewhere": Path.home() / "Notes"}[spelling]
    if spelling == "link-to-lower-case":
        path.symlink_to(Path.home() / "desktop" / "notes")
    if spelling == "elsewhere":
        path.mkdir()
    if spelling == "data-volume" and not path.exists():
        pytest.skip("no /System/Volumes/Data route on this Mac")
    cfg = config.load()
    cfg.kb_path = str(path)
    assert status._kb(cfg)["protected"] is (spelling != "elsewhere")


def test_a_data_folder_in_desktop_is_refused_whatever_its_case(tools, hearth_home, monkeypatch):
    (hearth_home / "Desktop").mkdir()
    monkeypatch.setenv("HEARTH_HOME", str(hearth_home / "desktop" / "h"))
    with pytest.raises(menubar.AppError, match="which macOS protects"):
        menubar.install(runner=tools)


@needs_swift
def test_the_app_refuses_to_reveal_a_protected_folder_whatever_the_spelling(harness):
    home = "/Users/sam"
    cases = [("/Users/sam/Desktop/notes", True), ("/users/SAM/desktop/Notes", True),
             ("/System/Volumes/Data/Users/sam/Documents", True),
             ("/Users/sam/Library/Mobile Documents/x", True), ("/Users/sam/Hearth Knowledge", False),
             ("/Users/sam/Desktopper", False), ("/Users/sam/Desktop", True)]
    got = ask(harness, "protected", [{"path": p, "home": home} for p, _ in cases])
    assert got == [want for _, want in cases]


# === F4: acting from the menu ======================================================================

TOKEN32 = "abcdefghijklmnopqrstuvwxyzABCD-_"          # the shape secrets.token_urlsafe(24) has


def web_client(cfg, **kw):
    from fastapi.testclient import TestClient

    from hearth.web import app as web
    from test_kb import FakeWriterModel

    return TestClient(web.create_app(cfg, TOKEN32, model_factory=FakeWriterModel, **kw))


def note_card(store, title="Pack for the trip", fp="n1"):
    return store.add_card(title=title, why="Trip soon", action_type="create_note",
                          params={"title": "Checklist", "body": "Passport"}, sources=[],
                          fingerprint=fp, expires_at=time.time() + 86400)


# --- the helper, Python side ----------------------------------------------------------------------

def test_ping_needs_the_token(hearth_home):
    client = web_client(config.load())
    assert client.get("/api/ping").status_code == 401
    assert client.get("/api/ping", headers={"x-hearth-token": "x" * 32}).status_code == 401
    pong = client.get("/api/ping", headers={"x-hearth-token": TOKEN32}).json()
    assert pong == {"ok": True, "version": __import__("hearth").__version__, "pid": os.getpid()}


def test_run_now_from_the_menu_is_recorded_as_the_menu_bar(hearth_home):
    from hearth import runlock

    client = web_client(config.load())
    auth = {"x-hearth-token": TOKEN32}
    assert client.post("/api/run?origin=somewhere", headers=auth).status_code == 400
    assert client.post("/api/run?steps=rm", headers=auth).status_code == 400
    with runlock.hold("nightly"):
        busy = client.post("/api/run?origin=menubar", headers=auth)
        assert busy.status_code == 409 and "already in progress (nightly" in busy.json()["error"]
    assert client.post("/api/run?origin=menubar&steps=kb", headers=auth).json()["ok"]
    deadline = time.time() + 20
    while client.get("/api/state", headers=auth).json()["run"]["running"]:
        assert time.time() < deadline
        time.sleep(0.05)
    with Store() as store:
        assert store.last_run(origin="menubar")["status"] in ("ok", "partial")


@pytest.mark.parametrize("case", ["missing", "loaded", "unloaded", "refused"])
def test_turning_the_nightly_run_back_on(hearth_home, monkeypatch, case):
    fake = FakeLaunchctl(loaded=(case == "loaded"), returncode=5 if case == "refused" else 0)
    monkeypatch.setattr(subprocess, "run", fake)
    path = scheduler.plist_path()
    if case != "missing":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(plistlib.dumps({"Label": scheduler.LABEL,
                                         "StartCalendarInterval": {"Hour": 3, "Minute": 0}}))
    before = path.read_bytes() if case != "missing" else None
    got = web_client(config.load()).post("/api/schedule/reload",
                                         headers={"x-hearth-token": TOKEN32})
    if case == "missing":
        assert got.status_code == 404 and "hearth schedule install" in got.json()["error"]
        assert fake.calls == []
        return
    assert path.read_bytes() == before                     # never rewritten
    if case == "loaded":
        assert got.json() == {"ok": True, "result": "loaded"} and fake.verbs == ["print"]
    elif case == "unloaded":
        assert got.json() == {"ok": True, "result": "reloaded"}
        assert fake.calls[-1] == ["/bin/launchctl", "bootstrap", agents.domain(), str(path)]
    else:
        assert got.status_code == 502 and got.json()["error"] == \
            __import__("hearth.web.app", fromlist=["x"]).RELOAD_REFUSED
        assert "bootout" not in fake.verbs                 # nothing was unloaded to try


def test_each_dashboard_has_its_own_cookie(hearth_home):
    client = web_client(config.load(), cookie="hearth_token_51234")
    first = client.get(f"/?t={TOKEN32}", follow_redirects=False)
    assert first.cookies.get("hearth_token_51234") == TOKEN32
    assert client.get("/api/ping").status_code == 200        # the cookie now signs in
    other = web_client(config.load(), cookie="hearth_token_8765")
    other.cookies.set("hearth_token_51234", TOKEN32)
    assert other.get("/api/ping").status_code == 401         # another port's cookie doesn't


def test_the_helper_log_has_ids_and_outcomes_never_card_text(hearth_home, tmp_path, capsys,
                                                             monkeypatch):
    from hearth import cards
    from hearth.web import app as web

    monkeypatch.setattr(actions.Runner, "from_config",
                        classmethod(lambda cls, cfg, dry_run=False, **kw: cls(kb_dir=tmp_path,
                                                                            dry_run=dry_run)))
    client = web_client(config.load(), events=web._log_event)
    auth = {"x-hearth-token": TOKEN32}
    with Store() as store:
        fired = note_card(store, title="ZEBRA-CANARY-4411 title", fp="a")
        dismissed = note_card(store, title="ZEBRA-CANARY-4411 other", fp="b")
        shown = cards.confirm_digest(store.get_card(fired), actions.Runner(kb_dir=tmp_path))
    assert client.post(f"/api/cards/{fired}/fire?expect={'0' * 64}", headers=auth).status_code == 409
    assert client.post(f"/api/cards/{fired}/fire?expect={shown}", headers=auth).json()["ok"]
    assert client.post(f"/api/cards/{dismissed}/dismiss", headers=auth).json()["ok"]
    assert client.post(f"/api/cards/{dismissed}/dismiss", headers=auth).status_code == 404
    log = capsys.readouterr().out
    assert "ZEBRA" not in log and "Checklist" not in log and "Passport" not in log
    lines = [line.split(" ", 2)[2] for line in log.strip().splitlines()]
    assert lines == [f"fire card={fired} changed", f"fire card={fired} done",
                     f"dismiss card={dismissed} done", f"dismiss card={dismissed} refused"]


def test_the_helper_stays_while_busy_and_goes_when_idle():
    from hearth.web.app import Activity

    now = [100.0]
    activity = Activity(clock=lambda: now[0])
    now[0] = 700.0
    assert activity.idle_for(running=False) == 600.0
    assert activity.idle_for(running=True) == 0.0          # a run is going
    activity.begin()                                        # a card being run
    now[0] = 5000.0
    assert activity.idle_for(running=False) == 0.0
    activity.end()
    now[0] = 5030.0
    assert activity.idle_for(running=False) == 30.0          # counted from the last answer


def test_the_helper_on_a_real_local_port(hearth_home):
    import threading

    import httpx

    from hearth.web import app as web

    thread = threading.Thread(target=web.serve_background,
                              kwargs={"cfg": config.load(), "idle_minutes": 0.03}, daemon=True)
    thread.start()
    path = web.helper_path()
    deadline = time.time() + 20
    while not path.exists():
        assert time.time() < deadline, "dashboard.json never appeared"
        time.sleep(0.05)
    info = json.loads(path.read_text())
    assert set(info) == {"schema", "pid", "port", "token", "started_at", "version"}
    assert info["schema"] == 1 and info["pid"] == os.getpid() and 1024 <= info["port"] <= 65535
    assert re.fullmatch(r"[A-Za-z0-9_-]{32}", info["token"])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    base = f"http://127.0.0.1:{info['port']}"
    with httpx.Client(trust_env=False, timeout=5) as http:
        assert http.get(f"{base}/api/ping").status_code == 401
        assert http.get(f"{base}/api/ping", headers={"x-hearth-token": info["token"]}).json()["ok"]
    thread.join(20)                                     # idle after about two seconds
    assert not thread.is_alive() and not path.exists()


def test_hearth_serve_background_starts_the_helper(hearth_home, monkeypatch):
    from hearth.web import app as web

    seen = {}
    monkeypatch.setattr(web, "serve_background", lambda cfg, idle_minutes: seen.update(
        idle=idle_minutes))
    assert cli.main(["serve", "--background", "--idle-minutes", "3"]) == 0
    assert seen == {"idle": 3.0}


def test_the_helpers_login_item(hearth_home):
    data = menubar.build_helper_agent()
    assert data["Label"] == "ai.hearth.dashboard"
    assert data["ProgramArguments"] == [sys.executable, "-m", "hearth", "serve", "--background"]
    assert data["RunAtLoad"] is False and "KeepAlive" not in data   # only when the menu asks
    assert data["WorkingDirectory"] == str(config.data_dir().absolute())
    assert "Desktop" not in data["WorkingDirectory"]
    assert data["EnvironmentVariables"]["HEARTH_HOME"] == str(hearth_home)
    assert data["EnvironmentVariables"]["PATH"]
    assert data["StandardOutPath"].endswith("logs/dashboard.log")
    assert "LaunchAgents" in str(menubar.helper_agent_path())


@pytest.mark.parametrize("setup, words", [
    ("no helper", "can't run cards"), ("helper not loaded", "can't run cards")])
def test_the_doctor_notices_a_missing_helper(tools, hearth_home, setup, words):
    menubar.install(runner=tools)
    if setup == "no helper":
        menubar.helper_agent_path().unlink()
    else:
        class HelperGone(FakeTools):
            def __call__(self, args, **kw):
                if args[1:2] == ["print"] and str(args[2]).endswith(".dashboard"):
                    return subprocess.CompletedProcess(args, 113, "", "")
                return super().__call__(args, **kw)
        tools = HelperGone()
    check = doctor.check_menubar(runner=tools)
    assert check.status == doctor.WARN and words in check.detail


# --- the helper, as the app sees it -----------------------------------------------------------------

@needs_swift
def test_the_app_trusts_only_a_well_formed_local_helper(harness, tmp_path):
    good = {"schema": 1, "pid": 42, "port": 50123, "token": TOKEN32, "started_at": 1.0}
    cases = {
        "good": good, "with host": {**good, "host": "127.0.0.1"},
        "other host": {**good, "host": "192.168.1.5"}, "localhost": {**good, "host": "localhost"},
        "port 80": {**good, "port": 80}, "port 70000": {**good, "port": 70000},
        "port text": {**good, "port": "50123"}, "token short": {**good, "token": TOKEN32[:31]},
        "token long": {**good, "token": TOKEN32 + "a"},
        "token slash": {**good, "token": TOKEN32[:31] + "/"},
        "token unicode": {**good, "token": TOKEN32[:31] + "é"}, "schema 2": {**good, "schema": 2},
        "no pid": {k: v for k, v in good.items() if k != "pid"},
    }
    paths = []
    for name, data in cases.items():
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(data))
        os.chmod(path, 0o600)
        paths.append(path)
    link = tmp_path / "link.json"
    link.symlink_to(paths[0])
    got = dict(zip([*cases, "link"], ask(harness, "helper", None, *map(str, paths), str(link))))
    assert got.pop("good") == {"pid": 42, "port": 50123, "token": TOKEN32}
    assert got.pop("with host") is not None
    assert all(v is None for v in got.values()), {k: v for k, v in got.items() if v}


@needs_swift
def test_what_the_menu_sends_is_only_ids_digests_and_its_own_address(harness):
    digest = "0123456789abcdef" * 4
    helper = {"schema": 1, "pid": 42, "port": 50123, "token": TOKEN32}
    got = ask(harness, "requests", {"helper": helper, "card": 12, "digest": digest,
                                    "at": 1790000000.9})
    base = "http://127.0.0.1:50123"
    assert [(r["method"], r["url"]) for r in got[:5]] == [
        ("GET", f"{base}/api/ping"),
        ("POST", f"{base}/api/cards/12/fire?expect={digest}&at=1790000000"),
        ("POST", f"{base}/api/cards/12/dismiss"),
        ("POST", f"{base}/api/run?origin=menubar"),
        ("POST", f"{base}/api/schedule/reload")]
    assert got[1]["timeout"] == 60 and got[5] == f"{base}/?t={TOKEN32}"
    for bad in ("0123", digest.upper(), digest[:-1] + "g", digest + "0"):
        assert ask(harness, "requests", {"helper": helper, "card": 12, "digest": bad,
                                         "at": 1})[1] is None


def flow(harness, *steps):
    return ask(harness, "flow", list(steps))


@needs_swift
def test_a_card_runs_only_after_run_and_a_second_click(harness):
    d = "a" * 64
    got = flow(harness, {"op": "confirm", "current": d, "now": 0},          # no Run… yet
               {"op": "ask", "digest": d, "now": 10},
               {"op": "confirm", "current": d, "now": 20},
               {"op": "confirm", "current": d, "now": 21},                   # a double click
               {"op": "answer", "status": 200, "body": '{"ok": true, "result": "saved"}'})
    assert [g["phase"] for g in got] == ["idle", "confirming", "working", "working",
                                         "done: saved"]
    assert [g.get("request") for g in got] == [
        None, None, f"POST http://127.0.0.1:8765/api/cards/1/fire?expect={d}&at=20", None, None]


@needs_swift
def test_a_confirmation_lapses_after_two_minutes_or_when_the_card_changes(harness):
    d, other = "a" * 64, "b" * 64
    late = flow(harness, {"op": "ask", "digest": d, "now": 0},
                {"op": "confirm", "current": d, "now": 121})
    assert late[-1] == {"phase": "expired"}
    ticking = flow(harness, {"op": "ask", "digest": d, "now": 0},
                   {"op": "seen", "current": d, "now": 119},
                   {"op": "seen", "current": d, "now": 121})
    assert [g["phase"] for g in ticking] == ["confirming", "confirming", "expired"]
    edited = flow(harness, {"op": "ask", "digest": d, "now": 0},
                  {"op": "seen", "current": other, "now": 5},
                  {"op": "confirm", "current": other, "now": 6})
    assert [g["phase"] for g in edited] == ["confirming", "changed", "changed"]
    assert "request" not in edited[-1]
    swapped = flow(harness, {"op": "ask", "digest": d, "now": 0},
                   {"op": "confirm", "current": other, "now": 5})     # changed under the click
    assert swapped[-1] == {"phase": "changed"}
    gone = flow(harness, {"op": "ask", "digest": d, "now": 0}, {"op": "seen", "now": 5})
    assert gone[-1] == {"phase": "changed"}
    cancelled = flow(harness, {"op": "ask", "digest": d, "now": 0}, {"op": "cancel"},
                     {"op": "confirm", "current": d, "now": 1})
    assert [g["phase"] for g in cancelled] == ["confirming", "idle", "idle"]


@needs_swift
@pytest.mark.parametrize("answer, phase", [
    ({"status": 409, "body": '{"ok": false, "changed": true, "error": "changed"}'}, "changed"),
    ({"status": 400, "body": '{"ok": false, "error": "Reminders said no"}'},
     "failed: Reminders said no"),
    ({"down": True}, "failed: Hearth's helper didn't start, so nothing was run."),
    ({"status": 500, "body": "not json"}, "failed: It didn't run (500)."),
])
def test_what_the_helper_answers_is_shown(harness, answer, phase):
    d = "a" * 64
    got = flow(harness, {"op": "ask", "digest": d, "now": 0},
               {"op": "confirm", "current": d, "now": 1}, {"op": "answer", **answer})
    assert got[-1]["phase"] == phase


@needs_swift
def test_the_menus_buttons_follow_what_is_going_on(harness, hearth_home):
    with Store() as store:
        doc = good_doc(store)
    running = json.loads(json.dumps(doc))
    running["run"]["active"] = {"pid": 7, "origin": "menubar", "step": "x", "since": NOW - 5}
    card = doc["cards"][0]["id"]
    got = ask(harness, "menu", [
        {"status": doc, "live": healthy()},
        {"status": running, "live": healthy(active_alive=True)},
        {"status": doc, "live": healthy(job_loaded=False)},
        {"status": doc, "live": healthy(job_loaded=False), "interaction": {"reload": "working"}},
        {"status": doc, "live": healthy(), "interaction": {
            "run_now": "working", "helper_down": True,
            "flows": {str(card): "confirming", "999": "working"},
            "notices": [{"text": "Pack: saved", "at": NOW - 60},
                        {"text": "Old: saved", "at": NOW - 601}]}},
    ], tz="UTC")
    idle, busy, unloaded, reloading, acting = got
    assert idle["can_run_now"] and not idle["can_reload"]
    assert not busy["can_run_now"]                               # a run is going
    assert unloaded["can_reload"] and not reloading["can_reload"]
    assert not acting["can_run_now"]                             # already asked
    assert acting["flows"] == {str(card): "confirming"}          # only for cards shown
    assert acting["notices"] == ["Pack: saved"]                  # ten minutes, then gone
    assert [w["id"] for w in acting["warnings"]] == ["helper-down"]
    assert acting["icon"] == "attention"


# --- the contract: what the app would send, replayed against the real helper ------------------------

@needs_swift
def test_the_apps_requests_do_what_they_say_against_the_real_helper(harness, hearth_home,
                                                                    tmp_path, monkeypatch):
    from urllib.parse import urlsplit

    monkeypatch.setattr(actions.Runner, "from_config",
                        classmethod(lambda cls, cfg, dry_run=False, **kw: cls(kb_dir=tmp_path,
                                                                            dry_run=dry_run)))
    plist = scheduler.plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps({"Label": scheduler.LABEL}))
    client = web_client(config.load())
    with Store() as store:
        fire_id, dismiss_id = note_card(store, fp="a"), note_card(store, fp="b")
        late_id = note_card(store, fp="c")
    shown = {c["id"]: c["confirm"] for c in client.get(
        "/api/cards", headers={"x-hearth-token": TOKEN32}).json()}

    def sent(card, digest, at):
        urls = ask(harness, "requests", {"helper": {"schema": 1, "pid": 1, "port": 50123,
                                                    "token": TOKEN32},
                                         "card": card, "digest": digest, "at": at})
        return [(r["method"], urlsplit(r["url"])) for r in urls[:5]]

    ping, fire, _, _, _ = sent(fire_id, shown[fire_id], time.time())
    _, _, dismiss, run, reload = sent(dismiss_id, shown[dismiss_id], time.time())
    stale = sent(late_id, shown[late_id], time.time() - 300)[1]   # confirmed too long ago
    launchd = FakeLaunchctl(loaded=False)
    monkeypatch.setattr(subprocess, "run", launchd)             # from here on: no harness
    auth = {"x-hearth-token": TOKEN32}

    def replay(request):
        method, url = request
        assert url.hostname == "127.0.0.1" and url.port == 50123
        return client.request(method, url.path + (f"?{url.query}" if url.query else ""),
                              headers=auth)

    assert replay(ping).json()["ok"]
    assert replay(fire).json()["ok"]
    assert replay(dismiss).json()["ok"]
    with Store() as store:
        assert store.get_card(fire_id)["status"] == "done"
        assert store.get_card(dismiss_id)["status"] == "dismissed"
        assert list((tmp_path / "Drafts").glob("*.md"))           # the note was written
    too_old = replay(stale)
    assert too_old.status_code == 409 and "too old" in too_old.json()["error"]
    with Store() as store:
        assert store.get_card(late_id)["status"] == "pending"      # nothing ran
    assert replay(reload).json() == {"ok": True, "result": "reloaded"}
    assert launchd.calls[-1][1:] == ["bootstrap", agents.domain(), str(plist)]
    assert replay(run).json()["ok"]
    deadline = time.time() + 20
    while client.get("/api/state", headers=auth).json()["run"]["running"]:
        assert time.time() < deadline
        time.sleep(0.05)
    with Store() as store:
        assert store.last_run(origin="menubar") is not None


def test_a_helper_that_wont_load_still_leaves_the_app_set_up(tools, hearth_home, monkeypatch,
                                                           capsys):
    class HelperRefused(FakeTools):
        def __call__(self, args, **kw):
            if args[1:2] in (["bootstrap"], ["load"]) and "dashboard" in str(args[-1]):
                return subprocess.CompletedProcess(args, 5, "", "Bootstrap failed: 5")
            return super().__call__(args, **kw)
    refused = HelperRefused()
    monkeypatch.setattr(subprocess, "run", refused)
    assert cli.main(["app", "install"]) == 1
    out, err = capsys.readouterr()
    assert "Built and installed" in out and "its helper:" in out
    assert "wouldn't load the helper (ai.hearth.dashboard" in err
    assert menubar.agent_path().exists() and menubar.helper_agent_path().exists()
    loads = [c[-1] for c in refused.by(agents.LAUNCHCTL) if c[1] == "bootstrap"]
    assert loads[-1] == str(menubar.agent_path())            # the app's login item still loaded


def test_the_panel_never_acts_on_a_stray_click_or_key():
    view = sources()["UI/MenuView.swift"]
    assert ".defaultAction" not in view                       # Return never acts
    start = view.index("case .confirming:")
    confirming = view[start:view.index("case .working:", start)]
    assert confirming.index('Button("Cancel")') < confirming.index("actions.confirmRun")
    assert ".keyboardShortcut(.cancelAction)" in confirming   # Esc cancels
    assert "Text(verbatim: card.verb)" in confirming          # the button says what will happen
    assert view.count("actions.confirmRun") == 1              # and only it confirms


@needs_swift
def test_a_quick_second_or_third_click_on_run_does_not_confirm(harness):
    d = "a" * 64
    got = flow(harness, {"op": "ask", "digest": d, "now": 10},
               {"op": "confirm", "current": d, "now": 10.2},        # the rest of a double click
               {"op": "confirm", "current": d, "now": 10.4},        # a triple click
               {"op": "confirm", "current": d, "now": 11})          # a real second click
    assert [g["phase"] for g in got] == ["confirming", "confirming", "confirming", "working"]
    assert [bool(g.get("request")) for g in got] == [False, False, False, True]


@needs_swift
def test_only_the_helpers_own_ok_counts(harness):
    d = "a" * 64
    for answer in ({"status": 200, "body": "<html>hello</html>"},
                   {"status": 200, "body": '{"ok": "yes"}'},
                   {"status": 204, "body": ""}, {"status": 302, "body": ""}):
        got = flow(harness, {"op": "ask", "digest": d, "now": 0},
                   {"op": "confirm", "current": d, "now": 1}, {"op": "answer", **answer})
        assert got[-1]["phase"].startswith("failed"), answer
    lost = flow(harness, {"op": "ask", "digest": d, "now": 0},
                {"op": "confirm", "current": d, "now": 1}, {"op": "answer", "lost": True})
    assert lost[-1]["phase"].startswith("failed: no answer") and "may have run" in \
        lost[-1]["phase"]
    helper = {"schema": 1, "pid": 4242, "port": 50123, "token": TOKEN32}
    assert ask(harness, "pong", [
        {"helper": helper, "status": 200, "body": '{"ok": true, "pid": 4242}'},
        {"helper": helper, "status": 200, "body": '{"ok": true, "pid": 999}'},    # someone else
        {"helper": helper, "status": 200, "body": '{"ok": true}'},
        {"helper": helper, "status": 200, "body": "<html>ok</html>"},
        {"helper": helper, "status": 500, "body": '{"ok": true, "pid": 4242}'}]) == \
        [True, False, False, False, False]


@needs_swift
def test_outcomes_fade_and_so_does_helper_down(harness, hearth_home):
    with Store() as store:
        doc = good_doc(store)
    got = ask(harness, "menu", [
        {"status": doc, "live": healthy(), "interaction": {
            "run_now": "done", "run_now_at": NOW - 60, "reload": "failed", "reload_at": NOW - 60,
            "helper_down": True, "helper_down_at": NOW - 60}},
        {"status": doc, "live": healthy(), "interaction": {
            "run_now": "done", "run_now_at": NOW - 121, "reload": "failed",
            "reload_at": NOW - 121, "helper_down": True, "helper_down_at": NOW - 301}},
    ], tz="UTC")
    fresh, stale = got
    assert [w["id"] for w in fresh["warnings"]] == ["helper-down"]
    assert stale["warnings"] == [] and stale["can_run_now"]


# --- the helper: what reaches it, how long it lives, what it logs ------------------------------------

def test_a_page_on_another_local_port_cant_act_with_the_cookie(hearth_home):
    client = web_client(config.load(), cookie="hearth_token_51234")
    client.cookies.set("hearth_token_51234", TOKEN32)
    with Store() as store:
        card = note_card(store)
    for headers in ({"origin": "http://127.0.0.1:8000"}, {"sec-fetch-site": "same-site"}, {}):
        refused = client.post(f"/api/cards/{card}/dismiss", headers=headers)
        assert refused.status_code == 403, headers
    assert client.post("/api/run", headers={"origin": "http://localhost:3000"}).status_code == 403
    assert client.get("/api/state").status_code == 200           # reading: the cookie is enough
    own = client.post(f"/api/cards/{card}/dismiss", headers={"origin": "http://testserver"})
    assert own.status_code == 200                                # the dashboard's own page
    with Store() as store:
        other = note_card(store, fp="z")
    assert client.post(f"/api/cards/{other}/dismiss",
                       headers={"x-hearth-token": TOKEN32}).status_code == 200   # the app


def test_the_helper_answers_only_to_its_own_address(hearth_home):
    client = web_client(config.load(), hosts=frozenset({"127.0.0.1:51234"}))
    auth = {"x-hearth-token": TOKEN32}
    assert client.get("/api/ping", headers={**auth, "host": "evil.example:51234"}).status_code == 421
    assert client.get("/api/ping", headers={**auth, "host": "127.0.0.1:51234"}).status_code == 200


def test_the_helper_follows_config_changes(hearth_home):
    from hearth.web import app as web

    config.write_default()
    client = TestClient_live()
    auth = {"x-hearth-token": TOKEN32}
    assert client.get("/api/state", headers=auth).json()["cloud"]["enabled"] is False
    path = config.config_path()
    text = re.sub(r"(\[llm\.cloud\][^\[]*?)enabled = false", r"\1enabled = true",
                  path.read_text(), count=1)
    assert text != path.read_text()
    path.write_text(text)
    assert client.get("/api/state", headers=auth).json()["cloud"]["enabled"] is True
    path.write_text("this is not toml [")                       # broken: the last good one stays
    assert client.get("/api/state", headers=auth).json()["cloud"]["enabled"] is True
    del web


def TestClient_live():
    from fastapi.testclient import TestClient

    from hearth.web import app as web
    from test_kb import FakeWriterModel

    return TestClient(web.create_app(None, TOKEN32, model_factory=FakeWriterModel))


def test_only_what_you_do_keeps_the_helper_alive(hearth_home):
    from hearth.web.app import Activity

    now = [0.0]
    activity = Activity(clock=lambda: now[0])
    client = web_client(config.load(), activity=activity)
    auth = {"x-hearth-token": TOKEN32}
    now[0] = 100.0
    client.get("/api/ping")                                  # no token: not use
    client.get("/api/state", headers=auth)                   # the open page's poll: not use
    assert activity.idle_for(running=False) == 100.0
    client.get("/api/cards", headers=auth)                   # looking at cards: use
    assert activity.idle_for(running=False) == 0.0


def test_an_unexpected_failure_is_told_in_fixed_words(hearth_home, monkeypatch, capsys):
    from hearth import cards
    from hearth.web import app as web

    def broken(*a, **kw):
        raise RuntimeError("ZEBRA-CANARY secret title")
    monkeypatch.setattr(cards, "fire", broken)
    monkeypatch.setattr(cards, "dismiss", broken)
    client = web_client(config.load(), events=web._log_event)
    auth = {"x-hearth-token": TOKEN32}
    fired = client.post(f"/api/cards/3/fire?expect={'a' * 64}", headers=auth)
    dismissed = client.post("/api/cards/3/dismiss", headers=auth)
    assert fired.status_code == dismissed.status_code == 500
    assert fired.json()["error"] == dismissed.json()["error"] == "it failed (RuntimeError)"
    out, err = capsys.readouterr()
    assert "ZEBRA" not in out + err
    assert [line.split(" ", 2)[2] for line in out.strip().splitlines()] == [
        "fire card=3 error RuntimeError", "dismiss card=3 error RuntimeError"]


def test_a_note_that_cant_be_written_says_so_without_its_name(hearth_home, tmp_path):
    drafts = tmp_path / "Drafts"
    drafts.mkdir()
    drafts.chmod(0o500)
    try:
        with pytest.raises(actions.ActionError) as e:
            actions.Runner(kb_dir=tmp_path).write_note("ZEBRA secret.md", "body")
    finally:
        drafts.chmod(0o700)
    assert "ZEBRA" not in str(e.value) and "couldn't write the note" in str(e.value)


def test_the_helper_cleans_up_when_launchd_stops_it(hearth_home, tmp_path):
    import signal

    from hearth.web import app as web

    log = tmp_path / "dashboard.log"
    with open(log, "w") as out:
        child = subprocess.Popen([sys.executable, "-m", "hearth", "serve", "--background",
                                  "--idle-minutes", "10"], stdout=out, stderr=out)
    try:
        deadline = time.time() + 30
        while not web.helper_path().exists():
            assert child.poll() is None and time.time() < deadline, log.read_text()
            time.sleep(0.05)
        info = json.loads(web.helper_path().read_text())
        assert info["pid"] == child.pid
        child.send_signal(signal.SIGTERM)                 # launchctl bootout, logging out
        child.wait(20)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert not web.helper_path().exists()
    assert log.read_text().strip().splitlines()[-1].endswith("stop SIGTERM")


# --- from the verification round (F4) -----------------------------------------------------------

def test_the_dashboard_refuses_to_be_framed(hearth_home):
    client = web_client(config.load())
    for path in ("/", f"/?t={TOKEN32}", "/api/state", "/static/app.js"):
        got = client.get(path, headers={"x-hearth-token": TOKEN32}, follow_redirects=False)
        assert got.headers["x-frame-options"] == "DENY", path
        assert got.headers["content-security-policy"] == "frame-ancestors 'none'", path


def test_a_finished_run_and_a_page_in_use_keep_the_helper(hearth_home):
    from hearth.web.app import Activity

    now = [0.0]
    activity = Activity(clock=lambda: now[0])
    client = web_client(config.load(), activity=activity)
    auth = {"x-hearth-token": TOKEN32}
    assert client.post("/api/run?steps=kb", headers=auth).json()["ok"]
    now[0] = 900.0                                     # a run longer than the idle time
    deadline = time.time() + 20
    while client.get("/api/state", headers=auth).json()["run"]["running"]:
        assert time.time() < deadline
        time.sleep(0.05)
    assert activity.idle_for(running=False) == 0.0     # its end counts: the page can show it
    now[0] = 1000.0
    client.get("/api/state?active=1", headers=auth)    # you are using the page
    assert activity.idle_for(running=False) == 0.0
    now[0] = 1100.0
    client.get("/api/state", headers=auth)             # a tab left alone
    assert activity.idle_for(running=False) == 100.0


def test_a_broken_config_stops_actions_not_the_view(hearth_home, tmp_path, monkeypatch):
    config.write_default()
    monkeypatch.setattr(actions.Runner, "from_config",
                        classmethod(lambda cls, cfg, dry_run=False, **kw: cls(kb_dir=tmp_path,
                                                                            dry_run=dry_run)))
    client = TestClient_live()
    auth = {"x-hearth-token": TOKEN32}
    with Store() as store:
        card = note_card(store)
    shown = client.get("/api/cards", headers=auth).json()[0]["confirm"]
    config.config_path().write_text("[llm.cloud]\nenabled = False\n")    # not valid TOML
    for method, path in (("POST", f"/api/cards/{card}/fire?expect={shown}"),
                         ("POST", "/api/run?origin=menubar"),
                         ("PATCH", f"/api/cards/{card}?expect={shown}")):
        got = client.request(method, path, headers=auth, json={"title": "x"})
        assert got.status_code == 503 and "config.toml has an error" in got.json()["error"], path
    assert client.get("/api/state", headers=auth).status_code == 200
    with Store() as store:
        assert store.get_card(card)["status"] == "pending"            # nothing ran


def test_the_helper_ignores_sighup(hearth_home, tmp_path):
    import signal

    import httpx

    from hearth.web import app as web

    log = tmp_path / "dashboard.log"
    with open(log, "w") as out:
        child = subprocess.Popen([sys.executable, "-m", "hearth", "serve", "--background"],
                                 stdout=out, stderr=out)
    try:
        deadline = time.time() + 30
        while not web.helper_path().exists():
            assert child.poll() is None and time.time() < deadline, log.read_text()
            time.sleep(0.05)
        info = json.loads(web.helper_path().read_text())
        child.send_signal(signal.SIGHUP)                  # a closed terminal
        time.sleep(0.5)
        assert child.poll() is None and web.helper_path().exists()
        with httpx.Client(trust_env=False, timeout=5) as http:
            assert http.get(f"http://127.0.0.1:{info['port']}/api/ping",
                            headers={"x-hearth-token": info["token"]}).json()["ok"]
        child.send_signal(signal.SIGTERM)
        child.wait(20)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert not web.helper_path().exists()


def test_launchctl_that_doesnt_answer_is_a_refusal_not_a_crash(tools, hearth_home, monkeypatch,
                                                               capsys):
    class Slow(FakeTools):
        def __call__(self, args, **kw):
            if args[1:2] in (["bootstrap"], ["load"]) and "dashboard" in str(args[-1]):
                raise subprocess.TimeoutExpired(args, 20)       # launchd hangs on the helper
            return super().__call__(args, **kw)
    slow = Slow()
    monkeypatch.setattr(subprocess, "run", slow)
    assert agents.launchctl(["bootstrap", "gui/1", "/x/ai.hearth.dashboard.plist"]).returncode \
        == 124
    assert cli.main(["app", "install"]) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err and "ai.hearth.dashboard" in err
    assert menubar.agent_path().exists()                              # the app is set up


@needs_swift
def test_the_confirm_button_comes_alive_after_a_moment(harness, hearth_home):
    with Store() as store:
        doc = good_doc(store)
    first, second = doc["cards"][0]["id"], doc["cards"][1]["id"]
    [m] = ask(harness, "menu", [{"status": doc, "live": healthy(), "interaction": {
        "flows": {str(first): "confirming", str(second): "confirming-ready"}}}], tz="UTC")
    assert m["confirm_ready"] == [second]


# --- from the final check (F4) --------------------------------------------------------------------

def test_the_page_says_when_the_config_is_broken_and_keeps_a_refusal(hearth_home):
    config.write_default()
    client = TestClient_live()
    auth = {"x-hearth-token": TOKEN32}
    assert client.get("/api/state", headers=auth).json()["config_error"] is None
    good = config.config_path().read_text()
    config.config_path().write_text("[llm.cloud]\nenabled = False\n")
    assert "config.toml" in client.get("/api/state", headers=auth).json()["config_error"]
    config.config_path().write_text(good)
    assert client.get("/api/state", headers=auth).json()["config_error"] is None
    page = (Path(__file__).parents[1] / "hearth" / "web" / "static" / "app.js").read_text()
    assert "state.config_error" in page and "runRefused" in page
    assert "Date.now() - lastInput" not in page and "performance.now() - lastInput" in page


def test_even_errors_and_wrong_hosts_refuse_to_be_framed(hearth_home, monkeypatch):
    from hearth import cards

    monkeypatch.setattr(cards, "dismiss", lambda *a, **k: 1 / 0)
    client = web_client(config.load(), hosts=frozenset({"127.0.0.1:51234"}))
    auth = {"x-hearth-token": TOKEN32, "host": "127.0.0.1:51234"}
    for got in (client.get("/api/ping", headers={**auth, "host": "evil.example"}),
                client.post("/api/cards/1/dismiss", headers=auth)):
        assert got.status_code in (421, 500)
        assert got.headers["x-frame-options"] == "DENY"


def test_a_log_that_cant_be_written_never_changes_an_outcome(hearth_home, tmp_path,
                                                             monkeypatch):
    import builtins

    from hearth.web import app as web

    monkeypatch.setattr(actions.Runner, "from_config",
                        classmethod(lambda cls, cfg, dry_run=False, **kw: cls(kb_dir=tmp_path,
                                                                            dry_run=dry_run)))
    real_print = builtins.print

    def dead_terminal(*a, **kw):
        if kw.get("flush"):
            raise OSError(5, "Input/output error")
        return real_print(*a, **kw)
    monkeypatch.setattr(builtins, "print", dead_terminal)
    web._log_event("fire", 1, "done")                               # doesn't raise
    client = web_client(config.load(), events=lambda *a: 1 / 0)    # a broken log, even
    auth = {"x-hearth-token": TOKEN32}
    with Store() as store:
        card = note_card(store)
    shown = client.get("/api/cards", headers=auth).json()[0]["confirm"]
    assert client.post(f"/api/cards/{card}/fire?expect={shown}", headers=auth).json()["ok"]
    assert client.post("/api/run?steps=kb", headers=auth).json()["ok"]


def test_the_helper_keeps_working_after_its_terminal_closes(hearth_home):
    import pty
    import signal

    import httpx

    from hearth import cards
    from hearth.web import app as web

    config.write_default()
    with Store() as store:
        card = note_card(store)
        shown = cards.confirm_digest(store.get_card(card), actions.Runner.from_config(
            config.load()))
    master, slave = pty.openpty()
    child = subprocess.Popen([sys.executable, "-m", "hearth", "serve", "--background"],
                             stdout=slave, stderr=slave, stdin=subprocess.DEVNULL)
    os.close(slave)
    try:
        deadline = time.time() + 30
        while not web.helper_path().exists():
            assert child.poll() is None and time.time() < deadline
            time.sleep(0.05)
        info = json.loads(web.helper_path().read_text())
        os.close(master)                               # the terminal is gone
        child.send_signal(signal.SIGHUP)
        time.sleep(0.3)
        assert child.poll() is None
        base, auth = f"http://127.0.0.1:{info['port']}", {"x-hearth-token": info["token"]}
        with httpx.Client(trust_env=False, timeout=20) as http:
            fired = http.post(f"{base}/api/cards/{card}/fire?expect={shown}", headers=auth)
            assert fired.status_code == 200 and fired.json()["ok"], fired.text
        with Store() as store:
            assert store.get_card(card)["status"] == "done"
        child.send_signal(signal.SIGTERM)
        child.wait(20)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert not web.helper_path().exists()


@needs_swift
def test_a_confirmation_lapses_if_the_clock_goes_back(harness):
    d = "a" * 64
    got = flow(harness, {"op": "ask", "digest": d, "now": 1000},
               {"op": "seen", "current": d, "now": 999.5},            # tiny jitter: fine
               {"op": "seen", "current": d, "now": 400})              # the clock went back
    assert [g["phase"] for g in got] == ["confirming", "confirming", "expired"]


# --- a card macOS blocked stays waiting -----------------------------------------------------------

def blocked_runner(tmp_path, interactive=False):
    class Refused(actions.Runner):
        def osascript(self, script, args, app="the app"):
            message, _ = actions._apple_error("execution error: Not authorized. (-1743)", app,
                                              interactive=self.interactive)
            raise actions.Blocked(message)
    return Refused(kb_dir=tmp_path, interactive=interactive)


def reminder_card(store, fp="r1"):
    return store.add_card(title="Book the dentist", why="Mentioned twice",
                          action_type="create_reminder",
                          params={"title": "Book the dentist", "due": "2026-10-05 09:00"},
                          sources=[], fingerprint=fp, expires_at=time.time() + 86400)


def test_a_card_macos_blocked_stays_waiting(hearth_home, tmp_path, monkeypatch):
    from hearth import cards

    monkeypatch.delenv("TERM_PROGRAM", raising=False)          # as under launchd
    with Store() as store:
        card = reminder_card(store)
        with pytest.raises(actions.Blocked) as refused:
            cards.fire(store, card, blocked_runner(tmp_path))
        assert "in a terminal" in str(refused.value)
        assert f"hearth cards fire {card}" in str(refused.value)
        fresh = store.get_card(card)
        assert fresh["status"] == "pending" and fresh["claimed_at"] is None
        assert [row["outcome"].split(":")[0] for row in store.recent("audit", 5)] == ["blocked"]
        published = json.loads(status.status_path().read_text())
        assert [c["id"] for c in published["cards"]] == [card]      # still in the menu
        # It runs from a terminal, where the permission belongs to the terminal.
        assert "reminder" in cards.fire(store, card, AllowedRunner(tmp_path))
        assert store.get_card(card)["status"] == "done"


class AllowedRunner(actions.Runner):
    """A terminal's permission covers it: the same card then runs."""

    def osascript(self, script, args, app="the app"):
        return "ok"


def test_the_dashboard_and_menu_say_a_blocked_card_is_still_waiting(hearth_home, tmp_path,
                                                                    monkeypatch, capsys):
    from hearth.web import app as web

    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.setattr(actions.Runner, "from_config",
                        classmethod(lambda cls, cfg, dry_run=False, **kw: blocked_runner(tmp_path)))
    client = web_client(config.load(), events=web._log_event)
    auth = {"x-hearth-token": TOKEN32}
    with Store() as store:
        card = reminder_card(store)
    shown = client.get("/api/cards", headers=auth).json()[0]["confirm"]
    refused = client.post(f"/api/cards/{card}/fire?expect={shown}", headers=auth)
    assert refused.status_code == 400 and refused.json()["blocked"] is True
    assert "in a terminal" in refused.json()["error"]
    assert [c["id"] for c in client.get("/api/cards", headers=auth).json()] == [card]
    assert f"fire card={card} blocked" in capsys.readouterr().out


def test_retry_gives_an_old_card_a_fresh_lease(hearth_home, tmp_path):
    from hearth import cards

    with Store() as store:
        card = store.add_card(title="Book the dentist", why="w", action_type="create_reminder",
                              params={"title": "Book the dentist"}, sources=[], fingerprint="old",
                              expires_at=time.time() - 86400)      # it failed days ago

        class Broken(actions.Runner):
            def osascript(self, script, args, app="the app"):
                raise actions.ActionError("Reminders isn't running")
        with pytest.raises(actions.ActionError):
            cards.fire(store, card, Broken(kb_dir=tmp_path))
    assert cli.main(["cards", "retry", str(card)]) == 0
    with Store() as store:
        assert store.get_card(card)["status"] == "pending"       # not swept away as expired
        assert [c["id"] for c in store.list_cards("pending")] == [card]
    assert [c["id"] for c in json.loads(status.status_path().read_text())["cards"]] == [card]


def test_a_card_that_may_have_run_is_not_put_back_without_a_word(hearth_home, tmp_path,
                                                                 monkeypatch, capsys):
    from hearth import cards

    with Store() as store:
        card = reminder_card(store)

        def timeout(args, **kw):
            raise subprocess.TimeoutExpired(args, actions.TIMEOUT)
        monkeypatch.setattr(actions.subprocess, "run", timeout)
        with pytest.raises(actions.Uncertain):
            cards.fire(store, card, actions.Runner(kb_dir=tmp_path))
    assert cli.main(["cards", "list", "--failed"]) == 0
    listed = capsys.readouterr().out
    assert "may already have run" in listed
    assert listed.count("did not respond") == 1          # said once, not twice
    assert cli.main(["cards", "retry", str(card)]) == 1
    assert "Check the app first" in capsys.readouterr().err
    with Store() as store:
        assert store.get_card(card)["status"] == "failed"
    assert cli.main(["cards", "retry", str(card), "--yes"]) == 0
    with Store() as store:
        assert store.get_card(card)["status"] == "pending"


def test_the_terminal_is_told_what_to_do_without_being_sent_to_a_terminal(hearth_home, tmp_path,
                                                                          monkeypatch, capsys):
    from hearth import cards

    monkeypatch.delenv("TERM_PROGRAM", raising=False)       # a plain shell, no terminal hints
    with Store() as store:
        card = reminder_card(store)

    def refused(args, **kw):
        return subprocess.CompletedProcess(args, 1, "", "execution error: Not authorized (-1743)")
    monkeypatch.setattr(actions.subprocess, "run", refused)
    assert cli.main(["cards", "fire", str(card), "--yes"]) == 1
    said = capsys.readouterr().err
    assert "Allow" in said and "Automation" in said
    assert "Run this one in a terminal" not in said     # you are at one
    assert "The card is still waiting." in said
    assert "hearth cards fire" not in said              # which is what you just ran
    with Store() as store:
        assert store.get_card(card)["status"] == "pending"
    del cards


def test_hearth_cards_retry_puts_a_failed_card_back(hearth_home, tmp_path, monkeypatch, capsys):
    from hearth import cards

    with Store() as store:
        card = reminder_card(store)

        class Broken(actions.Runner):
            def osascript(self, script, args, app="the app"):
                raise actions.ActionError("Reminders isn't running")
        with pytest.raises(actions.ActionError):
            cards.fire(store, card, Broken(kb_dir=tmp_path))
        assert store.get_card(card)["status"] == "failed"
    assert cli.main(["cards", "list", "--failed"]) == 0
    listed = capsys.readouterr().out
    assert "1 card(s) failed" in listed and "Reminders isn't running" in listed
    assert cli.main(["cards", "retry", str(card)]) == 0
    assert "waiting again" in capsys.readouterr().out
    with Store() as store:
        assert store.get_card(card)["status"] == "pending"
        assert json.loads(status.status_path().read_text())["cards"][0]["id"] == card
    assert cli.main(["cards", "retry", str(card)]) == 1          # it isn't failed any more
    assert "not failed" in capsys.readouterr().err


@needs_swift
def test_the_menu_says_what_came_of_a_card_in_the_right_place(harness):
    got = ask(harness, "outcome", [
        {"name": "Dentist", "still_waiting": True, "status": 400,
         "body": '{"ok": false, "blocked": true, "error": "macOS won\'t let Hearth\'s helper."}'},
        {"name": "Dentist", "still_waiting": False, "status": 400,
         "body": '{"ok": false, "error": "Reminders isn\'t running"}'},
        {"name": "Notes", "still_waiting": False, "status": 200,
         "body": '{"ok": true, "result": "saved"}'},
        {"name": "Dentist", "still_waiting": False, "status": 400,
         "body": '{"ok": false, "maybe_ran": true, "error": "It may have run: Reminders '
                 'stopped part-way."}'},
        {"name": "Dentist", "still_waiting": True, "lost": True},
        {"name": "Dentist", "still_waiting": True, "down": True}])
    blocked, failed, done, maybe, lost, down = got
    assert blocked["phase"] == "failed" and blocked["notices"] == []      # said on the card
    assert failed["phase"] == "gone" and failed["notices"] == ["Dentist didn't run: Reminders "
                                                               "isn't running"]
    assert done["notices"] == ["Notes: saved"] and done["phase"] == "gone"
    # Never "didn't run" about something that may have: the reminder may already be there.
    assert maybe["phase"] == "gone" and maybe["notices"] == ["Dentist: It may have run: "
                                                             "Reminders stopped part-way."]
    assert lost["phase"] == "gone" and "may have run" in lost["notices"][0]
    assert down["phase"] == "failed" and down["helper_down"] is True      # nothing was sent


def test_an_action_that_may_have_run_says_so_everywhere(hearth_home, tmp_path, monkeypatch,
                                                        capsys):
    from hearth import cards

    with Store() as store:
        card = reminder_card(store)

    def part_way(args, **kw):
        return subprocess.CompletedProcess(args, 1, "",
                                           f"{actions.REACHED}\nerror: Reminders quit (-609)")
    monkeypatch.setattr(actions.subprocess, "run", part_way)
    # The terminal is told it may have run, not that it didn't.
    assert cli.main(["cards", "fire", str(card), "--yes"]) == 1
    said = capsys.readouterr().err
    assert said.startswith("May have run:") and "stopped part-way" in said
    with Store() as store:
        assert store.get_card(card)["result"].startswith(cards.MAYBE_RAN)
    # And so is the dashboard (and through it, the menu).
    monkeypatch.setattr(actions.Runner, "from_config",
                        classmethod(lambda cls, cfg, dry_run=False, **kw: cls(kb_dir=tmp_path,
                                                                              dry_run=dry_run)))
    assert cli.main(["cards", "retry", str(card), "--yes"]) == 0
    client = web_client(config.load())
    auth = {"x-hearth-token": TOKEN32}
    shown = client.get("/api/cards", headers=auth).json()[0]["confirm"]
    answered = client.post(f"/api/cards/{card}/fire?expect={shown}", headers=auth)
    assert answered.status_code == 400 and answered.json()["maybe_ran"] is True
    assert answered.json()["error"].startswith("It may have run")
    with Store() as store:
        assert store.get_card(card)["status"] == "failed"


def test_a_card_that_stopped_part_way_tells_the_menu_so_too(hearth_home, tmp_path, monkeypatch):
    """Anything else going wrong mid-action (not an ActionError) leaves the card marked as
    maybe-run: the helper's answer has to say the same, or the menu would call it a failure."""
    from hearth import cards

    with Store() as store:
        card = reminder_card(store)

    class Stops(actions.Runner):
        def osascript(self, script, args, app="the app"):
            raise RuntimeError("something else entirely")

    monkeypatch.setattr(actions.Runner, "from_config",
                        classmethod(lambda cls, cfg, dry_run=False, **kw: Stops(kb_dir=tmp_path)))
    client = web_client(config.load())
    auth = {"x-hearth-token": TOKEN32}
    shown = client.get("/api/cards", headers=auth).json()[0]["confirm"]
    answered = client.post(f"/api/cards/{card}/fire?expect={shown}", headers=auth)
    assert answered.status_code == 500 and answered.json()["maybe_ran"] is True
    assert answered.json()["error"].startswith("It may have run")
    assert "something else entirely" not in answered.text          # fixed words only
    with Store() as store:
        assert store.get_card(card)["result"].startswith(cards.MAYBE_RAN)


def test_a_blocked_card_keeps_its_place_even_if_its_week_ran_out(hearth_home, tmp_path,
                                                                 monkeypatch):
    from hearth import cards

    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    with Store() as store:
        card = store.add_card(title="Book the dentist", why="w", action_type="create_reminder",
                              params={"title": "Book the dentist"}, sources=[], fingerprint="old",
                              expires_at=time.time() - 60)          # its week ran out
        with pytest.raises(actions.Blocked):
            cards.fire(store, card, blocked_runner(tmp_path))
        fresh = store.get_card(card)
        assert fresh["status"] == "pending" and fresh["expires_at"] > time.time()
        assert [c["id"] for c in store.list_cards("pending")] == [card]
    assert [c["id"] for c in json.loads(status.status_path().read_text())["cards"]] == [card]


def test_a_dashboard_you_started_yourself_says_so(hearth_home, tmp_path, monkeypatch):
    from hearth.web import app as web

    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(actions.Runner, "from_config",
                        classmethod(lambda cls, cfg, dry_run=False, interactive=False: (
                            blocked_runner(tmp_path) if not interactive
                            else blocked_runner(tmp_path, interactive=True))))
    with Store() as store:
        card = reminder_card(store)
    from fastapi.testclient import TestClient

    from test_kb import FakeWriterModel
    auth = {"x-hearth-token": TOKEN32}
    mine = TestClient(web.create_app(config.load(), TOKEN32, model_factory=FakeWriterModel,
                                     interactive=True))
    shown = mine.get("/api/cards", headers=auth).json()[0]["confirm"]
    said = mine.post(f"/api/cards/{card}/fire?expect={shown}", headers=auth).json()["error"]
    assert "iTerm" in said and "background helper" not in said


def test_a_dashboard_you_run_yourself_is_marked_as_yours(hearth_home, monkeypatch, capsys):
    import uvicorn

    from hearth.web import app as web

    seen = {}
    monkeypatch.setattr(web, "create_app", lambda *a, **kw: seen.update(kw) or object())
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    web.serve(config.load(), port=8765)
    assert seen["interactive"] is True                 # you started it, from a terminal
    assert seen["hosts"] == frozenset({"127.0.0.1:8765", "localhost:8765"})
    capsys.readouterr()
