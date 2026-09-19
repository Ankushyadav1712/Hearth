import AppKit
import SwiftUI

/// Hearth in the menu bar. Holds no macOS permission and never runs Python: it reads
/// ~/.hearth/menubar/status.json, which Hearth rewrites at every step of every run and after
/// every card change, and asks launchd whether the nightly job is loaded. What it does (run or
/// dismiss a card, run now, switch the nightly job back on) it asks Hearth's helper to do.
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
    private let helper: DashboardClient
    private var load: StatusLoad = .missing
    private var live: LiveFacts
    private var interaction = Interaction()
    private var watcher: FolderWatcher?
    private var timer: Timer?
    private var wakeObserver: NSObjectProtocol?

    init() {
        helper = DashboardClient(paths: paths)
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
        for id in interaction.flows.keys {
            interaction.flows[id]?.seen(current: digest(of: id), now: live.now)
        }
        let next = MenuState.build(load, live: live, paths: paths, clock: clock,
                                   interaction: interaction)
        if next != state { state = next }
    }

    /// The card's digest as status.json shows it now (nil: it isn't waiting any more).
    private func digest(of id: Int) -> String? {
        guard case .loaded(let doc) = load else { return nil }
        return doc.cards.first { $0.id == id }?.confirm
    }

    private func title(of id: Int) -> String {
        state.cards.first { $0.id == id }?.title ?? "Card \(id)"
    }

    private var now: Double { Date().timeIntervalSince1970 }

    // --- the buttons ----------------------------------------------------------------------

    func openNotes() {
        if case .open(let path) = state.notes { Opener.revealFolder(path) }
    }

    func showLog() { Opener.openLog(paths.nightlyLog) }

    func showHelperLog() { Opener.openLog(paths.helperLog) }

    func quit() { NSApp.terminate(nil) }

    /// Run… : ask once more, for exactly the card as shown.
    func askToRun(_ id: Int) {
        guard let shown = state.cards.first(where: { $0.id == id }) else { return }
        interaction.flows[id, default: CardFlow()].ask(digest: shown.confirm, now: now)
        rebuild()
        // The confirm button comes alive after a moment (see CardFlow.settle): show it then.
        DispatchQueue.main.asyncAfter(deadline: .now() + CardFlow.settle + 0.05) { [weak self] in
            MainActor.assumeIsolated { self?.rebuild() }
        }
    }

    func cancelRun(_ id: Int) {
        interaction.flows[id]?.cancel()
        rebuild()
    }

    /// The second click: the helper runs the card only if it is still exactly what was shown.
    func confirmRun(_ id: Int) {
        let name = title(of: id)
        guard let request = interaction.flows[id]?.confirm(card: id, current: digest(of: id),
                                                           now: now) else {
            rebuild()
            return
        }
        rebuild()
        helper.send(request) { [weak self] result in
            guard let self else { return }
            self.interaction.heard(result, now: self.now)
            self.interaction.flows[id]?.finished(result)
            switch (result, self.interaction.flows[id]?.phase) {
            case (.noAnswer, _):
                // It may well have run: the card has probably left the list already, so this
                // is said on its own line, not on the card.
                self.interaction.note("\(name): no answer from Hearth's helper, so it may have "
                                      + "run. Look for it before trying again.", now: self.now)
                self.interaction.flows[id] = nil
            case (_, .done(let what)?):
                self.interaction.note("\(name): \(what)", now: self.now)
                self.interaction.flows[id] = nil
            case (.answered, .failed(let why)?):
                // The helper said no, and marked the card failed: it has left the list.
                self.interaction.note("\(name) didn't run: \(why)", now: self.now)
                self.interaction.flows[id] = nil
            default:
                break                       // not sent, or changed: said on the card itself
            }
            self.reload()
        }
    }

    func dismiss(_ id: Int) {
        guard !interaction.dismissing.contains(id) else { return }
        let name = title(of: id)
        interaction.dismissing.insert(id)
        interaction.flows[id] = nil
        rebuild()
        helper.send(.dismiss(card: id)) { [weak self] result in
            guard let self else { return }
            self.interaction.dismissing.remove(id)
            self.interaction.heard(result, now: self.now)
            if result == .noAnswer {
                self.interaction.note("\(name): no answer from Hearth's helper, so it may have "
                                      + "been dismissed.", now: self.now)
            } else if case .failed(let why) = Activity.from(result, done: "") {
                self.interaction.note("\(name) wasn't dismissed: \(why)", now: self.now)
            }
            self.reload()
        }
    }

    func runNow() {
        guard state.canRunNow else { return }
        interaction.setRunNow(.working, now: now)
        rebuild()
        helper.send(.runNow) { [weak self] result in
            guard let self else { return }
            self.interaction.heard(result, now: self.now)
            self.interaction.setRunNow(Activity.from(result, done: "Started."), now: self.now)
            self.reload()
        }
    }

    func reloadNightly() {
        guard state.canReload else { return }
        interaction.setReload(.working, now: now)
        rebuild()
        helper.send(.reloadNightly) { [weak self] result in
            guard let self else { return }
            self.interaction.heard(result, now: self.now)
            self.interaction.setReload(Activity.from(result, done: "The nightly run is on again."),
                                       now: self.now)
            self.checkJob()
            self.reload()
        }
    }

    func openDashboard() {
        helper.dashboard { [weak self] found in
            guard let self else { return }
            if let found {
                self.interaction.heard(.answered(HelperResponse(status: 200, ok: true)),
                                       now: self.now)
                Opener.openDashboard(found)
            } else {
                self.interaction.helperMissing(now: self.now)
            }
            self.rebuild()
        }
    }
}
