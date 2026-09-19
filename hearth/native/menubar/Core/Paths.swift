import Foundation

/// Where Hearth keeps things. Worked out here from HEARTH_HOME or HOME, the same way Hearth's
/// Python side does it (config.data_dir), and never read from a file: status.json can't point
/// the app anywhere else.
struct Paths {
    let home: URL        // the user's home folder: LaunchAgents live under it
    let dataDir: URL     // ~/.hearth, or $HEARTH_HOME/.hearth

    init(environment: [String: String] = ProcessInfo.processInfo.environment) {
        let home = Paths.absolute(environment["HOME"]) ?? NSHomeDirectory()
        self.home = URL(fileURLWithPath: home, isDirectory: true)
        let base = Paths.absolute(environment["HEARTH_HOME"]) ?? home
        dataDir = URL(fileURLWithPath: base, isDirectory: true)
            .appendingPathComponent(".hearth", isDirectory: true)
    }

    private static func absolute(_ value: String?) -> String? {
        guard let value, !value.isEmpty else { return nil }
        let expanded = (value as NSString).expandingTildeInPath
        return expanded.hasPrefix("/") ? expanded : nil
    }

    var statusDir: URL { dataDir.appendingPathComponent("menubar", isDirectory: true) }
    var statusFile: URL { statusDir.appendingPathComponent("status.json") }
    var logsDir: URL { dataDir.appendingPathComponent("logs", isDirectory: true) }
    var nightlyLog: URL { logsDir.appendingPathComponent("nightly.log") }
    var helperLog: URL { logsDir.appendingPathComponent("dashboard.log") }
    var helperFile: URL { statusDir.appendingPathComponent("dashboard.json") }
    var appDir: URL { dataDir.appendingPathComponent("app", isDirectory: true) }
    var instanceLock: URL { appDir.appendingPathComponent("menubar.lock") }
    var nightlyPlist: URL {
        home.appendingPathComponent("Library/LaunchAgents/\(Labels.nightly).plist")
    }
}

/// The launchd jobs the app may ask about. Constants: never built from input.
enum Labels {
    static let nightly = "ai.hearth.nightly"
    static let helper = "ai.hearth.dashboard"
}
