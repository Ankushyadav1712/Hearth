import AppKit

/// Everything the app shows outside itself, and nothing else: the notes folder in Finder and
/// Hearth's log. No URL from a file is ever opened.
enum Opener {
    /// Show the notes folder in a Finder window. Finder lists it, not the app, and selecting a
    /// folder never launches anything that is in it.
    static func revealFolder(_ path: String) {
        guard MenuState.plainFolder(path) else { return }
        var st = stat()
        guard lstat(path, &st) == 0, (st.st_mode & S_IFMT) == S_IFDIR else { return }  // no links
        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: path)
    }

    /// Open Hearth's log (a path the app works out itself) in the app for logs, if it is a
    /// plain file of this user's: never a link or a folder.
    static func openLog(_ url: URL) {
        guard SafeFile.modified(url) != nil else { return }
        NSWorkspace.shared.open(url)
    }
}
