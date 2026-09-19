import Foundation

/// Calls back when anything in a folder changes: Hearth replaces status.json atomically, which
/// shows up as a change to its folder. If the folder itself is removed or replaced, the watch
/// is dropped and `ensure()` (called by the app's minute timer) starts a new one.
final class FolderWatcher {
    private let folder: URL
    private let onChange: () -> Void
    private var source: DispatchSourceFileSystemObject?

    init(folder: URL, onChange: @escaping () -> Void) {
        self.folder = folder
        self.onChange = onChange
        ensure()
    }

    deinit { source?.cancel() }

    func ensure() {
        guard source == nil else { return }
        let fd = open(folder.path, O_EVTONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { return }
        let source = DispatchSource.makeFileSystemObjectSource(
            fileDescriptor: fd, eventMask: [.write, .delete, .rename, .revoke, .link, .attrib],
            queue: .main)
        source.setEventHandler { [weak self, weak source] in
            guard let self, let source else { return }
            if !source.data.isDisjoint(with: [.delete, .rename, .revoke]) {
                source.cancel()
                self.source = nil
                self.ensure()
            }
            self.onChange()
        }
        source.setCancelHandler { close(fd) }
        source.resume()
        self.source = source
    }
}
