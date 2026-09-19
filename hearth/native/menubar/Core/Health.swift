import Foundation

/// The warning rules that depend on the clock or on something being alive. The same rules, and
/// the same words, as status.assess in Hearth's Python side: tests run both on the same
/// fixtures (tests/fixtures/status) and compare the results.
enum Health {
    static let overdue = 26.0 * 3600          // no successful run of any kind for this long
    static let nightlyMissing = 50.0 * 3600   // the nightly job hasn't even tried for this long
    static let crashGrace = 300.0             // nightly.log written this long after the attempt
    static let wakeGrace = 180.0              // launchd runs a missed 03:00 job at wake
    static let stuckAfter = 600.0             // a card claimed this long ago never finished
    static let levels = ["error": 0, "warn": 1, "info": 2]

    /// Warnings for the snapshot, given what can only be known live: whether the nightly job is
    /// loaded (nil when there's no plist), when the Mac last woke, when nightly.log last changed.
    /// Error first, then warn, then info; the order within a level is kept.
    static func assess(_ doc: StatusDoc, jobLoaded: Bool?, now: Double, wokeAt: Double?,
                       logMtime: Double?, logPath: String, clock: Clock) -> [Warning] {
        var out = doc.attention
        let schedule = doc.schedule

        if schedule.installed && jobLoaded == false {
            out.append(Warning(id: "job-not-loaded", level: "error",
                               text: "The nightly job is installed but not loaded, so it won't run.",
                               fix: "hearth schedule install"))
        }
        if !schedule.installed {
            out.append(Warning(id: "job-off", level: "warn", text: "No nightly run is scheduled.",
                               fix: "hearth schedule install"))
        }

        let quiet = doc.active != nil || (wokeAt.map { now - $0 < wakeGrace } ?? false)
        if !quiet {
            let lastOK = doc.lastSuccessAt
            if lastOK == nil || now - lastOK! > overdue {
                let reason = doc.lastNightly?.reason
                let why = (reason?.isEmpty == false ? reason : nil) ?? doc.lastNightly?.status
                let since = lastOK.map { "for \(ago(now - $0))" } ?? "yet"
                let attempt = (why?.isEmpty == false) ? " (last nightly attempt: \(why!))" : ""
                out.append(Warning(id: "overdue", level: "warn",
                                   text: "No successful run \(since)\(attempt).",
                                   fix: "hearth run"))
            }
            let base = doc.nightlyBaseAt
            if schedule.installed && jobLoaded != false
                && (base == nil || now - base! > nightlyMissing) {
                out.append(Warning(id: "nightly-missing", level: "warn",
                                   text: "The nightly job hasn't started in over 2 days.",
                                   fix: "Look at \(logPath), then `hearth run`."))
            }
            // Only against a nightly attempt recorded by this version (see status.assess).
            if let logMtime, let finished = doc.lastNightly?.finishedAt,
               logMtime > finished + crashGrace {
                out.append(Warning(id: "nightly-crashed", level: "warn",
                                   text: "The nightly job started but stopped before recording a run.",
                                   fix: "Look at \(logPath)."))
            }
        }
        if doc.interrupted != 0 {
            let when = doc.interruptedAt.flatMap(clock.stamp).map { " (started \($0))" } ?? ""
            out.append(Warning(id: "interrupted", level: "warn",
                               text: "A run was interrupted before it finished\(when).",
                               fix: "hearth run"))
        }
        let stuck = doc.claimed.filter { now - $0.at > stuckAfter }.map(\.id).sorted()
        if stuck.count == 1 {
            out.append(Warning(id: "card-stuck", level: "warn",
                               text: "Card \(stuck[0]) started running over 10 minutes ago and never finished.",
                               fix: "Check Reminders, Calendar or Mail for it, then `hearth cards dismiss \(stuck[0])`."))
        } else if !stuck.isEmpty {
            let ids = stuck.map(String.init).joined(separator: ", ")
            out.append(Warning(id: "card-stuck", level: "warn",
                               text: "Cards \(ids) started running over 10 minutes ago and never finished.",
                               fix: "Check Reminders, Calendar or Mail for them, then dismiss each with `hearth cards dismiss <id>`."))
        }
        return sorted(out)
    }

    /// Stable: warnings of the same level keep their order.
    static func sorted(_ warnings: [Warning]) -> [Warning] {
        warnings.enumerated()
            .sorted { a, b in
                let la = levels[a.element.level] ?? 3, lb = levels[b.element.level] ?? 3
                return la != lb ? la < lb : a.offset < b.offset
            }
            .map(\.element)
    }

    // --- what only the app can know ---------------------------------------------------------

    static func statusProblem(_ load: StatusLoad) -> Warning? {
        switch load {
        case .loaded:
            return nil
        case .missing:
            return Warning(id: "status-missing", level: "warn",
                           text: "Hearth hasn't written its status yet.", fix: "hearth status")
        case .unreadable(let why):
            return Warning(id: "status-missing", level: "warn",
                           text: "Hearth's status file can't be used: \(why).",
                           fix: "hearth status")
        case .newer:
            return Warning(id: "status-newer", level: "warn",
                           text: "Hearth is newer than this menu-bar app.",
                           fix: "hearth app install")
        }
    }

    static func appOutdated(published: String?, mine: String?) -> Warning? {
        guard let published, let mine, published != mine else { return nil }
        return Warning(id: "app-outdated", level: "info",
                       text: "A newer menu-bar app is available.", fix: "hearth app install")
    }
}
