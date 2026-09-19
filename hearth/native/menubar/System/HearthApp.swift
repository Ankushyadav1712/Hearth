import AppKit
import SwiftUI

/// Hearth in the menu bar. Holds no macOS permission and never runs Python: it reads
/// ~/.hearth/menubar/status.json, which Hearth rewrites at every step of every run and after
/// every card change, and asks launchd whether the nightly job is loaded.
@main
struct HearthMenuApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var model = AppModel()

    init() {
        InstanceLock.acquireOrExit(Paths().instanceLock)
    }

    var body: some Scene {
        MenuBarExtra {
            MenuView(state: model.state, actions: model)
        } label: {
            MenuIcon(state: model.state)
        }
        .menuBarExtraStyle(.window)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationWillFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)          // no Dock icon, no menu of its own
    }
}

/// Keeps the menu up to date: status.json when it changes (a folder watch, and a minute timer
/// in case a change is missed), the nightly job's state every minute, and the time of the last
/// wake.
@MainActor
final class AppModel: ObservableObject, MenuActions {
    @Published private(set) var state: MenuState

    private let paths = Paths()
    private let clock = Clock(timeZone: .autoupdatingCurrent)
    private var load: StatusLoad = .missing
    private var live: LiveFacts
    private var watcher: FolderWatcher?
    private var timer: Timer?
    private var wakeObserver: NSObjectProtocol?

    init() {
        live = LiveFacts(now: Date().timeIntervalSince1970,
                         appHash: Bundle.main.object(forInfoDictionaryKey: "HearthSourceHash")
                             as? String)
        state = MenuState.build(.missing, live: live, paths: paths, clock: clock)
        watcher = FolderWatcher(folder: paths.statusDir) { [weak self] in
            MainActor.assumeIsolated { self?.reload() }
        }
        let timer = Timer(timeInterval: 60, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated { self?.woke() }
        }
        tick()
    }

    private func tick() {
        watcher?.ensure()
        reload()
        checkJob()
    }

    private func woke() {
        live.wokeAt = Date().timeIntervalSince1970
        tick()
    }

    private func reload() {
        load = StatusLoad.read(paths.statusFile)
        rebuild()
    }

    private func checkJob() {
        guard SafeFile.exists(paths.nightlyPlist) else {
            live.jobLoaded = nil
            rebuild()
            return
        }
        Launchctl.isLoaded(Labels.nightly) { [weak self] loaded in
            self?.live.jobLoaded = loaded
            self?.rebuild()
        }
    }

    private func rebuild() {
        live.now = Date().timeIntervalSince1970
        live.nightlyPlist = SafeFile.exists(paths.nightlyPlist)
        live.logMtime = SafeFile.modified(paths.nightlyLog)
        if case .loaded(let doc) = load, let active = doc.active {
            live.activeAlive = Liveness.running(active, now: live.now, published: doc.generatedAt)
        } else {
            live.activeAlive = nil
        }
        let next = MenuState.build(load, live: live, paths: paths, clock: clock)
        if next != state { state = next }
    }

    // --- the buttons ----------------------------------------------------------------------

    func openNotes() {
        if case .open(let path) = state.notes { Opener.revealFolder(path) }
    }

    func showLog() { Opener.openLog(paths.nightlyLog) }

    func quit() { NSApp.terminate(nil) }
}
