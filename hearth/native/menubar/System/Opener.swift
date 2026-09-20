import AppKit

/// Everything the app shows outside itself, and nothing else: the notes folder in Finder and
/// Hearth's log. No URL from a file is ever opened.
enum Opener {
    /// Show the notes folder in a Finder window. Finder lists it, not the app, and selecting a
    /// folder never launches anything that is in it.
    static func revealFolder(_ written: String) {
        // Where it really is (a linked notes folder works), and a real folder there: not an
        // app, a script bundle or any other package, whatever its name says.
        guard MenuState.plainFolder(written), let real = realpath(written, nil) else { return }
        let path = String(cString: real)
        free(real)
        let values = try? URL(fileURLWithPath: path, isDirectory: true)
            .resourceValues(forKeys: [.isDirectoryKey, .isPackageKey])
        guard MenuState.plainFolder(path), values?.isDirectory == true,
              values?.isPackage == false,
              !MenuState.insideProtected(path, home: Paths().home.path) else { return }
        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: path)
    }

    /// Open one of Hearth's logs (a path the app works out itself) in the app for logs, if it
    /// is a plain file of this user's: never a link or a folder.
    static func openLog(_ url: URL) {
        guard SafeFile.modified(url) != nil else { return }
        NSWorkspace.shared.open(url)
    }

    /// Open the dashboard in the browser: the helper's own local address, signed in with its
    /// token (DashboardInfo only ever makes http://127.0.0.1:<port>/ addresses).
    static func openDashboard(_ helper: DashboardInfo) {
        guard let page = helper.page, page.host == DashboardInfo.host else { return }
        NSWorkspace.shared.open(page)
    }
}
