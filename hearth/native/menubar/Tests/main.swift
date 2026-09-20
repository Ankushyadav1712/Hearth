import Foundation

// The menu-bar app's test harness: Core plus this file, nothing from System/ or UI/, so it can't
// run launchctl, open anything or touch the network. pytest builds it and talks to it in JSON
// (tests/test_menubar.py):
//
//   harness selftest            checks that need no input; prints failures, exits 1 on any
//   harness assess  < cases     the warnings for each {snapshot, live}, as status.assess gives
//   harness clean   < strings   Clean.text of each string
//   harness menu    < cases     the MenuState for each {status, live}
//   harness load    FILE...     what reading each file as status.json gives
//   harness format  < cases     Clock.when and Clock.stamp for each {ts, now}
//   harness running < cases     Liveness.running for each {active, now, published}
//   harness next    < cases     the next run for each {hour, minute, now}: {ts, day, time}
//   harness alive PID [SINCE]   whether that process could be a run that started at SINCE
//   harness helper FILE...      what reading each file as dashboard.json gives
//   harness requests < case     every request the menu can send the helper, as URLs
//   harness flow    < steps     one card's Run… flow, step by step
//   harness outcome < cases     what the menu says after a card ran (on the card, or a notice)
//
// Times are formatted in the process's time zone (TZ), like Python's time.localtime.

func readInput() -> Any {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    return (try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])) ?? NSNull()
}

func emit(_ value: Any) {
    let data = try! JSONSerialization.data(withJSONObject: value,
                                           options: [.sortedKeys, .fragmentsAllowed])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
}

func nullable(_ value: Any?) -> Any { value ?? NSNull() }

let clock = Clock(timeZone: .current)
let paths = Paths()

func live(_ json: JSON) -> LiveFacts {
    LiveFacts(now: json["now"].number ?? 0, nightlyPlist: json["nightly_plist"].bool,
              jobLoaded: json["job_loaded"].bool, wokeAt: json["woke_at"].number,
              logMtime: json["log_mtime"].number, activeAlive: json["active_alive"].bool,
              appHash: json["app_hash"].string)
}

/// The menu's own state for a test case (as Render/main.swift reads it).
func interaction(_ json: JSON, now: Double) -> Interaction {
    var out = Interaction()
    func activity(_ name: String?) -> Activity {
        switch name {
        case "working": return .working
        case "done": return .done("Done.")
        case "failed": return .failed("It didn't work.")
        default: return .idle
        }
    }
    if let flows = json["flows"].raw as? [String: String] {
        for (key, name) in flows {
            guard let id = Int(key) else { continue }
            var flow = CardFlow()
            if name == "confirming" { flow.phase = .confirming(digest: "", since: now) }
            if name == "confirming-ready" { flow.phase = .confirming(digest: "", since: now - 1) }
            if name == "working" { flow.phase = .working }
            out.flows[id] = flow
        }
    }
    out.setRunNow(activity(json["run_now"].string), now: json["run_now_at"].number ?? now)
    out.setReload(activity(json["reload"].string), now: json["reload_at"].number ?? now)
    if json["helper_down"].bool == true {
        out.helperMissing(now: json["helper_down_at"].number ?? now)
    }
    for notice in json["notices"].array {
        out.notices.append(Notice(text: notice["text"].string ?? "", at: notice["at"].number ?? 0))
    }
    return out
}

func phaseName(_ phase: CardFlow.Phase) -> String {
    switch phase {
    case .idle: return "idle"
    case .confirming: return "confirming"
    case .working: return "working"
    case .done: return "done"
    case .failed: return "failed"
    case .changed: return "changed"
    case .expired: return "expired"
    }
}

func menuJSON(_ state: MenuState) -> [String: Any] {
    let notes: String
    switch state.notes {
    case .open(let path): notes = "open:" + path
    case .protected: notes = "protected"
    case .none: notes = "none"
    }
    return [
        "icon": state.icon.rawValue, "count": state.count, "header": state.header,
        "summary": state.summary, "next": nullable(state.nextRun),
        "warnings": state.warnings.map(\.dictionary),
        "cards": state.cards.map { card in
            ["id": card.id, "title": card.title, "why": card.why, "verb": card.verb,
             "details": card.details.map { [$0.label, $0.value] },
             "consequence": card.consequence] as [String: Any]
        },
        "more": state.more, "notes": notes, "log": state.logAvailable,
        "flows": Dictionary(uniqueKeysWithValues: state.flows.map { (String($0.key), phaseName($0.value)) }),
        "can_run_now": state.canRunNow, "can_reload": state.canReload,
        "confirm_ready": state.confirmReady.sorted(),
        "notices": state.notices,
    ]
}

// --- self-checks ------------------------------------------------------------------------------

var failures: [String] = []

func check(_ ok: Bool, _ what: String, line: Int = #line) {
    if !ok { failures.append("line \(line): \(what)") }
}

func selftest() {
    // Lenient decoding: unknown fields are ignored, wrong types read as missing.
    let odd = """
    {"schema": 1, "future_field": {"x": 1}, "schedule": {"installed": "yes", "hour": 3.5},
     "run": {"last": {"origin": "nightly", "status": "ok", "summary": ["a", 2]},
             "interrupted": true, "last_success_at": "soon"},
     "attention": [{"id": "x", "level": "warn", "text": "t"}, {"id": 5}],
     "cards": [{"id": 1, "title": "T", "action": "create_note", "preview": [["A", "b"], ["c"]]},
               {"title": "no id"}]}
    """
    guard case .loaded(let doc) = StatusLoad.parse(odd.data(using: .utf8)!) else {
        return check(false, "a document with odd fields still loads")
    }
    check(!doc.schedule.installed && doc.schedule.hour == nil, "wrong types read as missing")
    check(doc.last?.summary == ["a"] && doc.interrupted == 0 && doc.lastSuccessAt == nil,
          "wrong types inside run read as missing")
    check(doc.attention.count == 1 && doc.attention[0].fix == "", "malformed warnings skipped")
    check(doc.cards.count == 1 && doc.cards[0].preview.count == 1, "malformed cards skipped")

    // Schemas: newer is refused as a whole, missing fields are fine, garbage is unreadable.
    if case .newer(2) = StatusLoad.parse(#"{"schema": 2}"#.data(using: .utf8)!) {} else {
        check(false, "schema 2 is newer")
    }
    if case .loaded = StatusLoad.parse(#"{"schema": 1}"#.data(using: .utf8)!) {} else {
        check(false, "a minimal document loads")
    }
    for bad in ["[1, 2]", "{\"schema\": \"1\"}", "not json", ""] {
        if case .unreadable = StatusLoad.parse(bad.data(using: .utf8)!) {} else {
            check(false, "unreadable: \(bad)")
        }
    }

    // Cleaning: the rules that must hold whatever Python's side does.
    check(Clean.text("Pay\u{202E} the\u{200B} bill\u{E000}") == "Pay the bill", "bidi/zw/pua")
    check(Clean.text("See\u{FFFC}\u{FE01} you") == "See you", "object replacement + selector")
    check(Clean.text("a\u{200D}b") == "ab", "joiner between Latin letters")
    check(Clean.text("\u{1F468}\u{200D}\u{1F469}") == "\u{1F468}\u{200D}\u{1F469}", "ZWJ emoji")
    check(Clean.text("नमस्\u{200D}ते") == "नमस्\u{200D}ते", "Hindi half form")
    check(Clean.text("17\t250\r\n") == "17 250\n", "tab and CRLF")
    check(Clean.pictographic("\u{2764}") && !Clean.pictographic("a"), "pictographic table")

    // Warnings keep their order within a level.
    let sorted = Health.sorted([Warning(id: "a", level: "warn", text: ""),
                                Warning(id: "b", level: "info", text: ""),
                                Warning(id: "c", level: "error", text: ""),
                                Warning(id: "d", level: "warn", text: "")])
    check(sorted.map(\.id) == ["c", "a", "d", "b"], "stable sort by level")

    // Formatting in an explicit zone.
    let london = Clock(timeZone: TimeZone(identifier: "Europe/London")!)
    let now = 1790000000.0                          // Mon 21 Sep 2026 15:13 in London
    check(london.when(now - 3600, now: now) == "Today 14:13", "today")
    check(london.when(now - 86400, now: now) == "Yesterday 15:13", "yesterday")
    check(london.when(now + 86400, now: now) == "Tomorrow 15:13", "tomorrow")
    check(london.when(now - 3 * 86400, now: now) == "Fri 15:13", "weekday")
    check(london.when(now - 30 * 86400, now: now) == "22 Aug 15:13", "date")
    check(london.when(now - 400 * 86400, now: now) == "17 Aug 2025", "date with year")
    check(london.stamp(now) == "Mon 21 Sep 15:13", "stamp")
    check(ago(27 * 3600) == "27 h" && ago(72 * 3600) == "3 days", "ago")

    // The menu: no status file means attention and nothing else.
    let missing = MenuState.build(.missing, live: LiveFacts(now: now), paths: paths, clock: london)
    check(missing.icon == .attention && missing.warnings.map(\.id) == ["status-missing"],
          "missing status")
    let newer = MenuState.build(.newer(2), live: LiveFacts(now: now), paths: paths, clock: london)
    check(newer.warnings.map(\.id) == ["status-newer"], "newer status")
}

// --- commands -----------------------------------------------------------------------------------

let arguments = CommandLine.arguments
switch arguments.count > 1 ? arguments[1] : "" {
case "selftest":
    selftest()
    if failures.isEmpty {
        print("ok")
    } else {
        failures.forEach { print($0) }
        exit(1)
    }
case "assess":
    let cases = JSON(readInput()).array
    emit(cases.map { item -> [[String: String]] in
        let facts = item["live"]
        return Health.assess(StatusDoc(item["snapshot"]), jobLoaded: facts["job_loaded"].bool,
                             now: facts["now"].number ?? 0, wokeAt: facts["woke_at"].number,
                             logMtime: facts["log_mtime"].number, logPath: paths.nightlyLog.path,
                             clock: clock).map(\.dictionary)
    })
case "clean":
    emit(JSON(readInput()).array.map { Clean.text($0.string ?? "") })
case "menu":
    emit(JSON(readInput()).array.map { item -> [String: Any] in
        let load: StatusLoad = item["status"].isObject
            ? StatusLoad.parse(try! JSONSerialization.data(withJSONObject: item["status"].raw!))
            : .missing
        let facts = live(item["live"])
        return menuJSON(MenuState.build(load, live: facts, paths: paths, clock: clock,
                                        interaction: interaction(item["interaction"],
                                                                 now: facts.now)))
    })
case "load":
    emit(arguments.dropFirst(2).map { path -> String in
        switch StatusLoad.read(URL(fileURLWithPath: path)) {
        case .loaded: return "loaded"
        case .missing: return "missing"
        case .newer(let schema): return "newer \(schema)"
        case .unreadable(let why): return "unreadable: \(why)"
        }
    })
case "format":
    emit(JSON(readInput()).array.map { item -> [String: Any] in
        let ts = item["ts"].number ?? 0, now = item["now"].number ?? 0
        return ["when": clock.when(ts, now: now), "stamp": nullable(clock.stamp(ts))]
    })
case "running":
    emit(JSON(readInput()).array.map { item -> Any in
        nullable(ActiveRun(item["active"]).flatMap {
            Liveness.running($0, now: item["now"].number ?? 0, published: item["published"].number)
        })
    })
case "next":
    emit(JSON(readInput()).array.map { item -> Any in
        let now = item["now"].number ?? 0
        guard let ts = clock.next(hour: item["hour"].int ?? -1, minute: item["minute"].int ?? -1,
                                  after: now) else { return NSNull() }
        return ["ts": ts, "day": clock.day(ts, now: now), "time": clock.time(ts)] as [String: Any]
    })
case "protected":
    emit(JSON(readInput()).array.map { item -> Any in
        MenuState.insideProtected(item["path"].string ?? "", home: item["home"].string ?? "")
    })
case "helper":
    emit(arguments.dropFirst(2).map { path -> Any in
        guard let found = DashboardInfo.read(URL(fileURLWithPath: path)) else { return NSNull() }
        return ["pid": found.pid, "port": found.port, "token": found.token] as [String: Any]
    })
case "requests":
    // {helper: {...dashboard.json...}, card, digest, at}: every request the menu can send.
    let input = JSON(readInput())
    guard let found = DashboardInfo(input["helper"]) else {
        emit(NSNull())
        break
    }
    let card = input["card"].int ?? 0
    let fire = HelperRequest.fire(card: card, digest: input["digest"].string ?? "",
                                  at: input["at"].number ?? 0)
    let all: [HelperRequest?] = [.ping, fire, .dismiss(card: card), .runNow, .reloadNightly]
    emit(all.map { request -> Any in
        guard let request, let url = found.url(request) else { return NSNull() }
        return ["method": request.method, "url": url.absoluteString,
                "timeout": request.timeout] as [String: Any]
    } + [nullable(found.page?.absoluteString)])
case "flow":
    // A list of steps on one card's flow; after each: the phase, and the request if one is sent.
    var flow = CardFlow()
    emit(JSON(readInput()).array.map { step -> Any in
        let now = step["now"].number ?? 0
        var request: HelperRequest?
        switch step["op"].string ?? "" {
        case "ask": flow.ask(digest: step["digest"].string ?? "", now: now)
        case "cancel": flow.cancel()
        case "confirm":
            request = flow.confirm(card: step["card"].int ?? 1, current: step["current"].string,
                                   now: now)
        case "seen": flow.seen(current: step["current"].string, now: now)
        case "answer":
            let result: HelperResult = step["down"].bool == true ? .helperDown
                : step["lost"].bool == true ? .noAnswer
                : .answered(HelperResponse(status: step["status"].int ?? 200,
                                           body: step["body"].string?.data(using: .utf8)))
            flow.finished(result)
        default: break
        }
        let phase: String
        switch flow.phase {
        case .idle: phase = "idle"
        case .confirming: phase = "confirming"
        case .working: phase = "working"
        case .done(let what): phase = "done: " + what
        case .failed(let why): phase = "failed: " + why
        case .changed: phase = "changed"
        case .expired: phase = "expired"
        }
        var out: [String: Any] = ["phase": phase]
        if let request, let helper = DashboardInfo(JSON(["schema": 1, "pid": 1, "port": 8765,
                                                         "token": String(repeating: "a", count: 32)])),
           let url = helper.url(request) {
            out["request"] = request.method + " " + url.absoluteString
        }
        return out
    })
case "outcome":
    // [{name, still_waiting, status, body, down, lost}]: what the menu says after a card ran.
    emit(JSON(readInput()).array.map { item -> [String: Any] in
        var interaction = Interaction()
        var flow = CardFlow()
        flow.phase = .working
        interaction.flows[1] = flow
        let result: HelperResult = item["down"].bool == true ? .helperDown
            : item["lost"].bool == true ? .noAnswer
            : .answered(HelperResponse(status: item["status"].int ?? 200,
                                       body: item["body"].string?.data(using: .utf8)))
        interaction.finished(card: 1, named: item["name"].string ?? "Card", result,
                             stillWaiting: item["still_waiting"].bool ?? false, now: 100)
        return ["phase": interaction.flows[1].map { phaseName($0.phase) } ?? "gone",
                "notices": interaction.notices.map(\.text),
                "helper_down": interaction.helperDown]
    })
case "pong":
    // [{helper, status, body}]: would the app take this answer for its helper?
    emit(JSON(readInput()).array.map { item -> Any in
        guard let helper = DashboardInfo(item["helper"]) else { return false }
        return helper.answers(HelperResponse(status: item["status"].int ?? 0,
                                             body: item["body"].string?.data(using: .utf8)))
    })
case "alive":
    let since = arguments.count > 3 ? Double(arguments[3]) : nil
    emit(Liveness.processRuns(pid: Int(arguments.count > 2 ? arguments[2] : "") ?? 0,
                              since: since))
default:
    print("usage: harness selftest | assess | clean | menu | load FILE... | format | alive PID")
    exit(2)
}
