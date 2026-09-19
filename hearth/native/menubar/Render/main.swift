import AppKit
import SwiftUI

// Draws the menu for test states without running the app: Core, the views and this file,
// nothing from System/. pytest builds it and calls
//
//   render CASES.json OUT_DIR
//
// where CASES.json is a list of {name, status, live}. For each case it writes NAME.png (the
// panel, every card's details open) and NAME-icon.png, and prints the byte sizes as JSON.

final class NoActions: MenuActions {
    func openNotes() {}
    func showLog() {}
    func quit() {}
}

@MainActor
func png<V: View>(_ view: V) -> Data? {
    let renderer = ImageRenderer(content: view)
    renderer.scale = 2
    guard let image = renderer.nsImage, let tiff = image.tiffRepresentation,
          let bitmap = NSBitmapImageRep(data: tiff) else { return nil }
    return bitmap.representation(using: .png, properties: [:])
}

let arguments = CommandLine.arguments
guard arguments.count == 3,
      let data = FileManager.default.contents(atPath: arguments[1]),
      let cases = try? JSONSerialization.jsonObject(with: data) as? [Any] else {
    print("usage: render CASES.json OUT_DIR")
    exit(2)
}
let out = URL(fileURLWithPath: arguments[2], isDirectory: true)
let clock = Clock(timeZone: .current)
let paths = Paths()

MainActor.assumeIsolated {
    var sizes: [String: Int] = [:]
    for item in cases.map(JSON.init) {
        guard let name = item["name"].string else { continue }
        let facts = item["live"]
        let live = LiveFacts(now: facts["now"].number ?? 0,
                             nightlyPlist: facts["nightly_plist"].bool,
                             jobLoaded: facts["job_loaded"].bool,
                             wokeAt: facts["woke_at"].number, logMtime: facts["log_mtime"].number,
                             activeAlive: facts["active_alive"].bool,
                             appHash: facts["app_hash"].string)
        let load: StatusLoad = item["status"].isObject
            ? StatusLoad.parse(try! JSONSerialization.data(withJSONObject: item["status"].raw!))
            : .missing
        let state = MenuState.build(load, live: live, paths: paths, clock: clock)
        let panel = OpenDetails(state: state)
        for (suffix, image) in [("", png(panel)), ("-icon", png(MenuIcon(state: state).padding(4)))] {
            guard let image else { continue }
            let file = out.appendingPathComponent("\(name)\(suffix).png")
            if (try? image.write(to: file)) != nil { sizes["\(name)\(suffix)"] = image.count }
        }
    }
    let json = try! JSONSerialization.data(withJSONObject: sizes, options: [.sortedKeys])
    print(String(data: json, encoding: .utf8)!)
}

/// The panel with every card's details open, so the render shows everything a card can show.
struct OpenDetails: View {
    let state: MenuState
    var body: some View {
        MenuView(state: state, actions: NoActions(), scrolls: false, open: Set(state.cards.map(\.id)))
            .background(Color(nsColor: .windowBackgroundColor))
    }
}
