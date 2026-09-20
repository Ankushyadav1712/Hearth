import Foundation

/// The only program the app ever runs: /bin/launchctl, to ask whether the nightly job is loaded
/// (`print`) and to start the menu's helper (`kickstart`), for two constant labels; never a
/// shell, never Python, never osascript. Anything that acts runs in the helper.
enum Launchctl {
    static let timeout = 10.0

    /// Is the job loaded? Nil when launchctl couldn't be asked. `done` runs on the main thread.
    static func isLoaded(_ label: String, done: @escaping @MainActor (Bool?) -> Void) {
        guard label == Labels.nightly else {
            DispatchQueue.main.async { MainActor.assumeIsolated { done(nil) } }
            return
        }
        DispatchQueue.global(qos: .utility).async {
            let loaded = run(["print", "gui/\(getuid())/\(Labels.nightly)"])
            DispatchQueue.main.async { MainActor.assumeIsolated { done(loaded) } }
        }
    }

    /// Start the helper (`hearth serve --background`), waiting for launchctl to answer. A
    /// helper that is already running is left as it is. Call it off the main thread.
    static func startHelper() -> Bool {
        run(["kickstart", "gui/\(getuid())/\(Labels.helper)"]) == true
    }

    private static func run(_ arguments: [String]) -> Bool? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        process.arguments = arguments
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        let finished = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in finished.signal() }
        do {
            try process.run()
        } catch {
            return nil
        }
        if finished.wait(timeout: .now() + timeout) == .timedOut {
            process.terminate()
            return nil
        }
        return process.terminationStatus == 0
    }
}
