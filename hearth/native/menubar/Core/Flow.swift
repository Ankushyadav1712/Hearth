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
        } else if now - since > CardFlow.ttl {
            phase = .expired
        }
    }

    mutating func finished(_ result: HelperResult) {
        guard phase == .working else { return }
        switch result {
        case .helperDown:
            phase = .failed("Hearth's helper didn't start, so nothing was run.")
        case .answered(let response) where response.ok:
            phase = .done(Clean.text(response.result ?? "Done."))
        case .answered(let response) where response.changed:
            phase = .changed
        case .answered(let response):
            phase = .failed(Clean.text(response.error ?? "It didn't run (\(response.status))."))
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

/// What the user has set going from the menu, alongside what status.json says.
struct Interaction: Equatable {
    static let noticeFor = 600.0

    var flows: [Int: CardFlow] = [:]
    var dismissing: Set<Int> = []
    var runNow: Activity = .idle
    var reload: Activity = .idle
    var helperDown = false
    var notices: [Notice] = []

    mutating func note(_ text: String, now: Double) {
        notices.append(Notice(text: Clean.text(text), at: now))
        notices = Array(notices.suffix(3))
    }
}
