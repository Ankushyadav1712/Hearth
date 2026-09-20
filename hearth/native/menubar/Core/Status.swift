import Foundation

/// A JSON value read leniently: a field that is missing or of the wrong type reads as nil,
/// never as a reason to reject the whole file. Unknown fields are simply never looked at.
struct JSON {
    let raw: Any?

    init(_ raw: Any?) { self.raw = raw }

    subscript(key: String) -> JSON { JSON((raw as? [String: Any])?[key]) }

    var isObject: Bool { raw is [String: Any] }
    var array: [JSON] { (raw as? [Any])?.map(JSON.init) ?? [] }
    var string: String? { raw as? String }

    /// A number; JSON's true and false are not numbers here.
    var number: Double? {
        guard let n = raw as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() else { return nil }
        let value = n.doubleValue
        return value.isFinite ? value : nil
    }

    var int: Int? {
        guard let value = number, value == value.rounded(), abs(value) < 1e15 else { return nil }
        return Int(value)
    }

    var isNull: Bool { raw == nil || raw is NSNull }

    var bool: Bool? {
        guard let n = raw as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() else { return nil }
        return n.boolValue
    }
}

struct Warning: Equatable {
    var id: String
    var level: String      // error | warn | info
    var text: String
    var fix: String

    init(id: String, level: String, text: String, fix: String = "") {
        self.id = id
        self.level = level
        self.text = text
        self.fix = fix
    }

    init?(_ json: JSON) {
        guard let id = json["id"].string, let level = json["level"].string,
              let text = json["text"].string else { return nil }
        self.init(id: id, level: level, text: text, fix: json["fix"].string ?? "")
    }

    var dictionary: [String: String] { ["id": id, "level": level, "text": text, "fix": fix] }
}

struct RunInfo {
    var origin: String
    var startedAt: Double?
    var finishedAt: Double?
    var status: String?
    var reason: String?
    var summary: [String]

    init?(_ json: JSON) {
        guard json.isObject else { return nil }
        origin = json["origin"].string ?? ""
        startedAt = json["started_at"].number
        finishedAt = json["finished_at"].number
        status = json["status"].string
        reason = json["reason"].string
        summary = json["summary"].array.compactMap(\.string)
    }
}

struct ActiveRun {
    var pid: Int?
    var origin: String?
    var step: String?
    var since: Double?

    init?(_ json: JSON) {
        guard json.isObject else { return nil }
        pid = json["pid"].int
        origin = json["origin"].string
        step = json["step"].string
        since = json["since"].number
    }
}

struct Schedule {
    var installed = false
    var hour: Int?
    var minute: Int?
    var requireAC = false

    init(_ json: JSON) {
        installed = json["installed"].bool ?? false
        hour = json["hour"].int
        minute = json["minute"].int
        requireAC = json["require_ac_power"].bool ?? false
    }
}

struct Card {
    var id: Int
    var title: String
    var why: String
    var action: String
    var verb: String
    var preview: [(label: String, value: String)]
    var consequence: String
    var linkHost: String?
    var from: [String]
    var createdAt: Double?
    var expiresAt: Double?
    var confirm: String

    init?(_ json: JSON) {
        guard let id = json["id"].int, let title = json["title"].string,
              let action = json["action"].string else { return nil }
        self.id = id
        self.title = title
        self.action = action
        why = json["why"].string ?? ""
        verb = json["verb"].string ?? ""
        preview = json["preview"].array.compactMap { pair in
            let parts = pair.array
            guard parts.count == 2, let label = parts[0].string, let value = parts[1].string
            else { return nil }
            return (label, value)
        }
        consequence = json["consequence"].string ?? ""
        linkHost = json["link_host"].string
        from = json["from"].array.compactMap(\.string)
        createdAt = json["created_at"].number
        expiresAt = json["expires_at"].number
        confirm = json["confirm"].string ?? ""
    }
}

/// status.json, schema 1, as Hearth's Python side writes it (status.snapshot). Fields added later
/// keep schema 1 and are ignored here; a newer schema is refused as a whole.
struct StatusDoc {
    static let schema = 1

    var schema: Int
    var generatedAt: Double?
    var appSource: String?
    var kbPath: String?
    var kbExists = false
    var kbProtected = false
    var schedule: Schedule
    var active: ActiveRun?
    var last: RunInfo?
    var lastSuccessAt: Double?
    var lastNightly: RunInfo?
    var nightlyBaseAt: Double?
    var interrupted: Int
    var interruptedAt: Double?
    var attention: [Warning]
    var cardCount: Int?
    var cards: [Card]
    var claimed: [(id: Int, at: Double)]      // cards taken for running: ids and times only

    init(_ json: JSON) {
        schema = json["schema"].int ?? 0
        generatedAt = json["generated_at"].number
        appSource = json["app_source"].string
        let kb = json["kb"]
        kbPath = kb["path"].string
        kbExists = kb["exists"].bool ?? false
        kbProtected = kb["protected"].bool ?? false
        schedule = Schedule(json["schedule"])
        let run = json["run"]
        active = ActiveRun(run["active"])
        last = RunInfo(run["last"])
        lastSuccessAt = run["last_success_at"].number
        lastNightly = RunInfo(run["last_nightly"])
        nightlyBaseAt = run["nightly_base_at"].number
        interrupted = run["interrupted"].int ?? 0
        interruptedAt = run["interrupted_at"].number
        attention = json["attention"].array.compactMap(Warning.init)
        cardCount = json["counts"]["cards"].int
        cards = json["cards"].array.compactMap(Card.init)
        claimed = json["claimed"].array.compactMap { card in
            guard let id = card["id"].int, let at = card["claimed_at"].number else { return nil }
            return (id, at)
        }
    }
}

/// What reading status.json gave.
enum StatusLoad {
    case loaded(StatusDoc)
    case missing
    case unreadable(String)
    case newer(Int)

    static func read(_ url: URL) -> StatusLoad {
        switch SafeFile.read(url) {
        case .failure(.missing): return .missing
        case .failure(let problem): return .unreadable(problem.words)
        case .success(let data): return parse(data)
        }
    }

    static func parse(_ data: Data) -> StatusLoad {
        guard let object = try? JSONSerialization.jsonObject(with: data),
              object is [String: Any] else { return .unreadable("it isn't a status document") }
        let doc = StatusDoc(JSON(object))
        if doc.schema > StatusDoc.schema { return .newer(doc.schema) }
        if doc.schema < 1 { return .unreadable("it isn't a status document") }
        return .loaded(doc)
    }
}
