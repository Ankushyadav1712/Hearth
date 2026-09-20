import Foundation

/// The menu's helper (`hearth serve --background`), as it describes itself in dashboard.json.
/// Every field is checked, and nothing else from the file is used: the app only ever talks to
/// 127.0.0.1, on a port from 1024 to 65535, with a 32-character token.
struct DashboardInfo: Equatable {
    static let host = "127.0.0.1"
    static let schema = 1

    let pid: Int
    let port: Int
    let token: String
    let startedAt: Double?

    init?(_ json: JSON) {
        guard json["schema"].int == DashboardInfo.schema, let pid = json["pid"].int, pid > 0,
              let port = json["port"].int, (1024...65535).contains(port),
              let token = json["token"].string, DashboardInfo.validToken(token) else { return nil }
        if !json["host"].isNull, json["host"].string != DashboardInfo.host { return nil }
        self.pid = pid
        self.port = port
        self.token = token
        startedAt = json["started_at"].number
    }

    /// Is this answer to a ping from the helper this file describes (not some other program
    /// that has since taken its port)?
    func answers(_ pong: HelperResponse) -> Bool {
        pong.status == 200 && pong.ok && pong.pid == pid
    }

    static func read(_ url: URL) -> DashboardInfo? {
        guard case .success(let data) = SafeFile.read(url, maxBytes: 4096),
              let object = try? JSONSerialization.jsonObject(with: data) else { return nil }
        return DashboardInfo(JSON(object))
    }

    static func validToken(_ token: String) -> Bool {
        token.unicodeScalars.count == 32 && token.unicodeScalars.allSatisfy {
            $0.isASCII && (CharacterSet.alphanumerics.contains($0) || $0 == "-" || $0 == "_")
        }
    }

    /// Where a request goes: always http://127.0.0.1:<port>, one of the helper's own paths.
    func url(_ request: HelperRequest) -> URL? {
        address(path: request.path, query: request.query)
    }

    /// The dashboard page, signed in with the token (for Open dashboard).
    var page: URL? { address(path: "/", query: [("t", token)]) }

    private func address(path: String, query: [(String, String)]) -> URL? {
        var parts = URLComponents()
        parts.scheme = "http"
        parts.host = DashboardInfo.host
        parts.port = port
        parts.path = path
        parts.queryItems = query.isEmpty ? nil : query.map { URLQueryItem(name: $0.0, value: $0.1) }
        return parts.url
    }
}

/// Everything the menu can ask the helper. Card ids are integers and a confirmation is a
/// 64-character hex digest, so nothing from a card's text ever becomes part of a request.
enum HelperRequest: Equatable {
    case ping
    case fire(card: Int, expect: String, at: Int)
    case dismiss(card: Int)
    case runNow
    case reloadNightly

    /// A fire request, if the digest has the shape Hearth gives it.
    static func fire(card: Int, digest: String, at: Double) -> HelperRequest? {
        guard card > 0, digest.count == 64,
              digest.unicodeScalars.allSatisfy({ ("0"..."9").contains($0) || ("a"..."f").contains($0) })
        else { return nil }
        return .fire(card: card, expect: digest, at: Int(at))
    }

    var method: String {
        if case .ping = self { return "GET" }
        return "POST"
    }

    var path: String {
        switch self {
        case .ping: return "/api/ping"
        case .fire(let card, _, _): return "/api/cards/\(card)/fire"
        case .dismiss(let card): return "/api/cards/\(card)/dismiss"
        case .runNow: return "/api/run"
        case .reloadNightly: return "/api/schedule/reload"
        }
    }

    var query: [(String, String)] {
        switch self {
        case .fire(_, let expect, let at): return [("expect", expect), ("at", String(at))]
        case .runNow: return [("origin", "menubar")]
        default: return []
        }
    }

    /// Seconds to wait for the answer: a card's action may ask macOS for a permission first.
    var timeout: Double {
        switch self {
        case .ping: return 3
        case .fire: return 60
        default: return 20
        }
    }
}

/// What the helper answered.
struct HelperResponse: Equatable {
    var status: Int
    var ok: Bool
    var error: String?
    var changed: Bool
    var result: String?
    var pid: Int?
    /// The action got as far as the app before it failed, so it may already be there.
    var maybeRan: Bool

    init(status: Int, ok: Bool, error: String? = nil, changed: Bool = false, result: String? = nil,
         pid: Int? = nil, maybeRan: Bool = false) {
        self.status = status
        self.ok = ok
        self.error = error
        self.changed = changed
        self.result = result
        self.pid = pid
        self.maybeRan = maybeRan
    }

    /// Only the helper's own "ok": true is a success: any other page, even a 200, is not.
    init(status: Int, body: Data?) {
        let json = JSON(body.flatMap { try? JSONSerialization.jsonObject(with: $0) })
        self.init(status: status, ok: status == 200 && json["ok"].bool == true,
                  error: json["error"].string ?? json["detail"].string,
                  changed: status == 409 && json["changed"].bool == true,
                  result: json["result"].string, pid: json["pid"].int,
                  maybeRan: !(status == 200) && json["maybe_ran"].bool == true)
    }
}

enum HelperResult: Equatable {
    case answered(HelperResponse)
    case helperDown                  // not reached: nothing was sent
    case noAnswer                    // sent, but no answer came: it may have been done

    /// Whatever went wrong, the action may already have happened: no answer came back, or the
    /// helper said the app had answered before it failed. Never say "didn't run" about these.
    var mayHaveRun: Bool {
        switch self {
        case .helperDown: return false
        case .noAnswer: return true
        case .answered(let response): return response.maybeRan
        }
    }
}
