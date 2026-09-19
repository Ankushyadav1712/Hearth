import Foundation

enum FileProblem: Error, Equatable {
    case missing
    case notRegular      // a folder, a link, a pipe...
    case foreignOwner    // not owned by this user
    case unsafeMode      // writable by the group or by others
    case tooLarge
    case unreadable

    var words: String {
        switch self {
        case .missing: return "it doesn't exist"
        case .notRegular: return "it isn't a plain file"
        case .foreignOwner: return "it belongs to another user"
        case .unsafeMode: return "other users can change it"
        case .tooLarge: return "it is too large"
        case .unreadable: return "it can't be read"
        }
    }
}

/// Reading Hearth's files without being fooled: the file must be a regular file (a symlink is
/// refused, not followed), owned by this user, writable by nobody else, and small.
enum SafeFile {
    static let maxBytes = 1 << 20

    static func read(_ url: URL, maxBytes: Int = SafeFile.maxBytes) -> Result<Data, FileProblem> {
        // O_NONBLOCK: a pipe planted in the file's place can't hang the app.
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        if fd < 0 {
            switch errno {
            case ENOENT, ENOTDIR: return .failure(.missing)
            case ELOOP: return .failure(.notRegular)
            default: return .failure(.unreadable)
            }
        }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0 else { return .failure(.unreadable) }
        if let problem = check(st, maxBytes: maxBytes) { return .failure(problem) }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 64 * 1024)
        while true {
            let n = buffer.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress, $0.count) }
            if n < 0 {
                if errno == EINTR { continue }
                return .failure(.unreadable)
            }
            if n == 0 { break }
            data.append(contentsOf: buffer[0..<n])
            if data.count > maxBytes { return .failure(.tooLarge) }
        }
        return .success(data)
    }

    /// When the file last changed, if it is one of ours (the same checks, without reading it).
    static func modified(_ url: URL) -> Double? {
        var st = stat()
        guard lstat(url.path, &st) == 0, check(st, maxBytes: Int.max) == nil else { return nil }
        return Double(st.st_mtimespec.tv_sec) + Double(st.st_mtimespec.tv_nsec) / 1e9
    }

    /// Does a plain file (not a link) exist here? Nothing about its content.
    static func exists(_ url: URL) -> Bool {
        var st = stat()
        return lstat(url.path, &st) == 0 && (st.st_mode & S_IFMT) == S_IFREG
    }

    private static func check(_ st: stat, maxBytes: Int) -> FileProblem? {
        guard (st.st_mode & S_IFMT) == S_IFREG else { return .notRegular }
        guard st.st_uid == getuid() else { return .foreignOwner }
        guard st.st_mode & 0o022 == 0 else { return .unsafeMode }
        guard st.st_size <= maxBytes else { return .tooLarge }
        return nil
    }
}
