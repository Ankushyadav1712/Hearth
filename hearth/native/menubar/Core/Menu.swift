import Foundation

/// What only the app can find out, at the moment it looks.
struct LiveFacts {
    var now: Double
    var nightlyPlist: Bool? = nil     // does the nightly job's plist exist (nil: unknown)
    var jobLoaded: Bool? = nil        // `launchctl print` succeeded (nil: not asked yet)
    var wokeAt: Double? = nil         // when the Mac last woke, if since the app started
    var logMtime: Double? = nil       // when nightly.log last changed
    var activeAlive: Bool? = nil      // is the recorded running run's process alive
    var appHash: String? = nil        // this app's HearthSourceHash
}

struct CardView: Equatable {
    var id: Int
    var title: String
    var why: String
    var verb: String
    var details: [Detail]
    var consequence: String
    var confirm: String               // the digest of exactly what this card will do

    struct Detail: Equatable {
        var label: String
        var value: String
    }
}

enum NotesTarget: Equatable {
    case open(String)       // an absolute path to show in Finder
    case protected          // inside Desktop, Documents, Downloads or iCloud Drive
    case none               // no notes folder yet, or no status to say where it is
}

/// Everything the menu shows, worked out from status.json and the live facts. Pure: the UI only
/// draws it, and the tests check it without any UI.
struct MenuState: Equatable {
    enum Icon: String {
        case ok, cards, running, attention
    }

    var icon: Icon
    var count: Int                    // waiting cards, shown next to the icon when above 0
    var header: [String]
    var summary: [String]
    var nextRun: String?
    var warnings: [Warning]
    var cards: [CardView]
    var more: Int                     // waiting cards not listed here
    var notes: NotesTarget
    var logAvailable = false          // nightly.log exists
    var flows: [Int: CardFlow.Phase] = [:]   // Run… and what came of it, per shown card
    var confirmReady: Set<Int> = []           // confirming, and past the settle time
    var dismissing: Set<Int> = []
    var runNow: Activity = .idle
    var canRunNow = false             // no run going, none being asked for
    var reload: Activity = .idle
    var canReload = false             // the nightly job is installed but not loaded
    var notices: [String] = []        // what the menu did lately

    static let maxCards = 20
    static let maxSummary = 4
    static let origins = ["nightly": "nightly job", "manual": "hearth run",
                          "dashboard": "dashboard", "menubar": "menu bar",
                          "ingest": "hearth ingest"]

    static let helperDown = Warning(
        id: "helper-down", level: "warn",
        text: "Hearth's helper didn't start, so the menu can't run anything right now.",
        fix: "If it's switched off in System Settings → General → Login Items & Extensions, "
            + "switch it on, or run `hearth app install`. Its log may say more.")

    static func build(_ load: StatusLoad, live: LiveFacts, paths: Paths, clock: Clock,
                      interaction given: Interaction = Interaction()) -> MenuState {
        let now = live.now
        let interaction = given.current(now: now)
        let notices = interaction.notices.map(\.text)
        guard case .loaded(var doc) = load else {
            var warnings = Health.statusProblem(load).map { [$0] } ?? []
            if interaction.helperDown { warnings.append(helperDown) }
            return MenuState(icon: .attention, count: 0, header: [], summary: [],
                             nextRun: nil, warnings: warnings, cards: [], more: 0,
                             notes: .none, logAvailable: live.logMtime != nil,
                             notices: notices)
        }
        // Live facts win over the snapshot: a run whose process is gone didn't finish (Hearth
        // would have said so), so it counts as interrupted, as `hearth status` counts it; and the
        // nightly job's plist is looked at now.
        if live.activeAlive == false, let gone = doc.active {
            doc.interrupted += 1
            if let since = gone.since { doc.interruptedAt = max(doc.interruptedAt ?? since, since) }
            doc.active = nil
        }
        if let plist = live.nightlyPlist { doc.schedule.installed = plist }
        let jobLoaded: Bool? = doc.schedule.installed ? live.jobLoaded : nil

        var warnings = Health.assess(doc, jobLoaded: jobLoaded, now: now, wokeAt: live.wokeAt,
                                     logMtime: live.logMtime, logPath: paths.nightlyLog.path,
                                     clock: clock)
        if let outdated = Health.appOutdated(published: doc.appSource, mine: live.appHash) {
            warnings.append(outdated)
        }
        if interaction.helperDown {
            warnings = Health.sorted(warnings + [helperDown])
        }
        warnings = warnings.map {
            Warning(id: $0.id, level: $0.level, text: Clean.text($0.text), fix: Clean.text($0.fix))
        }

        var header: [String] = []
        if let active = doc.active {
            var line = "Running now"
            if let origin = active.origin.flatMap({ origins[$0] }) { line += ": \(origin)" }
            if let since = active.since { line += ", since \(clock.time(since))" }
            if let step = active.step, !step.isEmpty { line += " · \(Clean.text(step))" }
            header.append(line)
        }
        var summary: [String] = []
        if let last = doc.last {
            var parts = ["Last run: " + ((last.finishedAt ?? last.startedAt)
                                          .map { clock.when($0, now: now) } ?? "?")]
            if let origin = origins[last.origin] { parts.append(origin) }
            if let status = last.status {
                let reason = last.reason.map { " (\(Clean.text($0)))" } ?? ""
                parts.append(Clean.text(status) + reason)
            }
            header.append(parts.joined(separator: " · "))
            summary = last.summary.prefix(maxSummary).map(Clean.text).filter { !$0.isEmpty }
        } else if doc.active == nil {
            header.append("Last run: none yet")
        }

        var nextRun: String?
        if doc.schedule.installed, let hour = doc.schedule.hour {
            if jobLoaded == false {
                nextRun = "Nightly run: not loaded"
            } else if let next = clock.next(hour: hour, minute: doc.schedule.minute ?? 0,
                                            after: now) {
                nextRun = "Next nightly run: \(clock.day(next, now: now)) \(clock.time(next))"
                    + (doc.schedule.requireAC ? " (on AC power)" : "")
            }
        }

        let visible = doc.cards.filter { card in card.expiresAt.map { $0 >= now } ?? true }
        let shown = Array(visible.prefix(maxCards))
        let unlisted = max(0, (doc.cardCount ?? doc.cards.count) - doc.cards.count)
        let more = unlisted + (visible.count - shown.count)
        let count = shown.count + more

        let hasError = warnings.contains { $0.level == "error" }
        let hasWarn = warnings.contains { $0.level == "warn" }
        let icon: Icon = hasError ? .attention : doc.active != nil ? .running
            : hasWarn ? .attention : count > 0 ? .cards : .ok

        let notes: NotesTarget
        if doc.kbProtected {
            notes = .protected
        } else if doc.kbExists, let path = doc.kbPath, plainFolder(path) {
            notes = .open(path)
        } else {
            notes = .none
        }

        let ids = Set(shown.map(\.id))
        return MenuState(icon: icon, count: count, header: header, summary: summary,
                         nextRun: nextRun, warnings: warnings,
                         cards: shown.map { view($0, now: now, clock: clock) }, more: more,
                         notes: notes, logAvailable: live.logMtime != nil,
                         flows: interaction.flows.filter { ids.contains($0.key) }
                             .mapValues(\.phase),
                         confirmReady: Set(interaction.flows.compactMap { id, flow in
                             guard ids.contains(id),
                                   case .confirming(_, let since) = flow.phase,
                                   now - since >= CardFlow.settle else { return nil }
                             return id
                         }),
                         dismissing: interaction.dismissing.intersection(ids),
                         runNow: interaction.runNow,
                         canRunNow: doc.active == nil && interaction.runNow != .working,
                         reload: interaction.reload,
                         canReload: warnings.contains { $0.id == "job-not-loaded" }
                             && interaction.reload != .working,
                         notices: notices)
    }

    /// Could this be the notes folder? An absolute path, no "..", and not something Finder
    /// would treat as an app or a document to open (it's only ever shown, never opened).
    static func plainFolder(_ path: String) -> Bool {
        let parts = path.split(separator: "/")
        guard path.hasPrefix("/"), !parts.contains(".."), !parts.contains("."),
              !path.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7F }),
              let last = parts.last else { return false }
        let ext = (String(last) as NSString).pathExtension.lowercased()
        return ext.isEmpty || !packageExtensions.contains(ext)
    }

    /// Is this (resolved) path in a folder macOS protects, whatever its letter case or route?
    /// Hearth says so in status.json; this is the app's own second look before revealing.
    static func insideProtected(_ path: String, home: String) -> Bool {
        func plain(_ p: String) -> String {
            var p = p.lowercased()
            if p.hasPrefix("/system/volumes/data/") { p.removeFirst("/system/volumes/data".count) }
            return p.hasSuffix("/") ? String(p.dropLast()) : p
        }
        let target = plain(path)
        return ["Desktop", "Documents", "Downloads", "Library/Mobile Documents"].contains { name in
            let folder = plain(home + "/" + name)
            return target == folder || target.hasPrefix(folder + "/")
        }
    }

    static let packageExtensions: Set<String> = [
        "app", "command", "tool", "terminal", "workflow", "action", "scpt", "scptd",
        "applescript", "pkg", "mpkg", "bundle", "plugin", "prefpane", "webloc", "inetloc",
        "fileloc", "shortcut", "sh", "url"]

    static func view(_ card: Card, now: Double, clock: Clock) -> CardView {
        var details = card.preview.map {
            CardView.Detail(label: Clean.text($0.label), value: Clean.text($0.value))
        }
        if let host = card.linkHost {
            details.append(.init(label: "Goes to", value: Clean.text(host)))
        }
        if !card.from.isEmpty {
            details.append(.init(label: "From",
                                 value: card.from.map(Clean.text).joined(separator: ", ")))
        }
        if let expires = card.expiresAt {
            details.append(.init(label: "Expires", value: clock.when(expires, now: now)))
        }
        return CardView(id: card.id, title: Clean.text(card.title), why: Clean.text(card.why),
                        verb: Clean.text(card.verb), details: details,
                        consequence: Clean.text(card.consequence), confirm: card.confirm)
    }
}
