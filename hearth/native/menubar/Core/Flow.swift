import Foundation

/// One card's way from shown to done: Details, then Run… (which asks once more, with the
/// action's own name on the button), then the request. A confirmation is good for two minutes,
/// and only for the version of the card it was given for.
struct CardFlow: Equatable {
    enum Phase: Equatable {
        case idle
        case confirming(digest: String, since: Double)
        case working
        case done(String)
        case failed(String)
        case changed          // the card changed (or went) since it was shown: look again
        case expired          // the confirmation is more than two minutes old
    }

    static let ttl = 120.0
    /// The confirm button takes the place of Run…, so the rest of a quick double or triple
    /// click would land on it: a confirmation counts only after a moment to read the button.
    static let settle = 0.6

    var phase: Phase = .idle

    /// Run… was pressed on the card as shown (its digest).
    mutating func ask(digest: String, now: Double) {
        if phase == .working { return }
        phase = .confirming(digest: digest, since: now)
    }

    mutating func cancel() {
        if case .confirming = phase { phase = .idle }
    }

    /// The confirm button: the request to send, or nil when there is nothing to confirm, the
    /// confirmation is too old, or the card is no longer the one that was shown.
    mutating func confirm(card: Int, current: String?, now: Double) -> HelperRequest? {
        guard case .confirming(let digest, let since) = phase else { return nil }
        guard now - since <= CardFlow.ttl, now >= since - 30 else {
            phase = .expired
            return nil
        }
        guard now - since >= CardFlow.settle else { return nil }      // still confirming
        guard let current, current == digest,
              let request = HelperRequest.fire(card: card, digest: digest, at: now) else {
            phase = .changed
            return nil
        }
        phase = .working
        return request
    }

    /// The card as status.json shows it now (nil: no longer waiting). A confirmation given for
    /// another version of the card, or one that is too old, lapses.
    mutating func seen(current: String?, now: Double) {
        guard case .confirming(let digest, let since) = phase else { return }
        if current != digest {
            phase = .changed
        } else if now - since > CardFlow.ttl || now < since - 1 {
            phase = .expired              // too old, or the clock went back: ask again
        }
    }

    mutating func finished(_ result: HelperResult) {
        guard phase == .working else { return }
        switch result {
        case .helperDown:
            phase = .failed("Hearth's helper didn't start, so nothing was run.")
        case .noAnswer:
            phase = .failed("no answer from Hearth's helper, so it may have run: look for it "
                            + "before trying again.")
        case .answered(let response) where response.ok:
            phase = .done(Clean.text(response.result ?? "Done."))
        case .answered(let response) where response.changed:
            phase = .changed
        case .answered(let response):
            let fallback = response.maybeRan ? "It may have run (\(response.status))."
                                             : "It didn't run (\(response.status))."
            phase = .failed(Clean.text(response.error ?? fallback))
        }
    }
}

/// Run now, Dismiss, and turning the nightly run back on: one request each, and what came of it.
enum Activity: Equatable {
    case idle
    case working
    case done(String)
    case failed(String)

    static func from(_ result: HelperResult, done: String) -> Activity {
        switch result {
        case .helperDown:
            return .failed("Hearth's helper didn't start.")
        case .noAnswer:
            return .failed("No answer from Hearth's helper: it may have been done.")
        case .answered(let response) where response.ok:
            return .done(done)
        case .answered(let response):
            return .failed(Clean.text(response.error ?? "It didn't work (\(response.status))."))
        }
    }
}

/// Something the menu did, kept for a few minutes: a card that ran or failed leaves the list
/// of waiting cards, so what came of it is said here.
struct Notice: Equatable {
    var text: String
    var at: Double
}

/// What the user has set going from the menu, alongside what status.json says. Outcomes are
/// shown for a while, then go: the menu shouldn't say "Started." an hour later.
struct Interaction: Equatable {
    static let noticeFor = 600.0
    static let outcomeFor = 120.0
    static let helperDownFor = 300.0

    var flows: [Int: CardFlow] = [:]
    var dismissing: Set<Int> = []
    private(set) var runNow: Activity = .idle
    private(set) var reload: Activity = .idle
    private(set) var helperDown = false
    var notices: [Notice] = []
    private(set) var runNowAt = 0.0
    private(set) var reloadAt = 0.0
    private(set) var helperDownAt = 0.0

    mutating func setRunNow(_ activity: Activity, now: Double) {
        runNow = activity
        runNowAt = now
    }

    mutating func setReload(_ activity: Activity, now: Double) {
        reload = activity
        reloadAt = now
    }

    /// After every request: was the helper there? (Only "not reached" says it wasn't.)
    mutating func heard(_ result: HelperResult, now: Double) {
        helperDown = result == .helperDown
        if helperDown { helperDownAt = now }
    }

    mutating func helperMissing(now: Double) {
        helperDown = true
        helperDownAt = now
    }

    /// As it should be shown at `now`: finished outcomes and a helper-down warning fade.
    func current(now: Double) -> Interaction {
        var out = self
        func fade(_ activity: Activity, since: Double) -> Activity {
            switch activity {
            case .done, .failed: return now - since > Interaction.outcomeFor ? .idle : activity
            default: return activity
            }
        }
        out.runNow = fade(runNow, since: runNowAt)
        out.reload = fade(reload, since: reloadAt)
        out.helperDown = helperDown && now - helperDownAt <= Interaction.helperDownFor
        out.notices = notices.filter { now - $0.at < Interaction.noticeFor }
        return out
    }

    mutating func note(_ text: String, now: Double) {
        notices.append(Notice(text: Clean.text(text), at: now))
        notices = Array(notices.suffix(3))
    }

    /// What came of running a card: said on the card while it is still waiting (macOS refusing
    /// a permission leaves it there), and on its own line once it has left the list.
    mutating func finished(card id: Int, named name: String, _ result: HelperResult,
                           stillWaiting: Bool, now: Double) {
        heard(result, now: now)
        flows[id]?.finished(result)
        if stillWaiting && !result.mayHaveRun { return }      // it's said on the card itself
        switch flows[id]?.phase {
        case .done(let what)?:
            note("\(name): \(what)", now: now)
        case .failed(let why)? where result.mayHaveRun:
            // It may already be there: the line says so, and never "didn't run".
            note("\(name): \(why)", now: now)
        case .failed(let why)?:
            note("\(name) didn't run: \(why)", now: now)
        default:
            return                                   // not sent, or changed: said on the card
        }
        flows[id] = nil
    }
}
