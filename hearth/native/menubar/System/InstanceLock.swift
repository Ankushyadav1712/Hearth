import Foundation

/// One copy of the app at a time. A second copy exits quietly, with status 0, so launchd
/// doesn't count it as a crash. The lock lasts as long as the process: a crash never leaves it
/// held.
enum InstanceLock {
    private static var held: Int32 = -1

    static func acquireOrExit(_ url: URL) {
        mkdir(url.deletingLastPathComponent().path, 0o700)
        let fd = open(url.path, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { return }        // can't lock: better to run than to show nothing
        if flock(fd, LOCK_EX | LOCK_NB) != 0 {
            close(fd)
            exit(0)
        }
        held = fd
    }
}

/// Is this process still there? Signal 0 checks without sending anything.
func processAlive(_ pid: Int) -> Bool {
    guard pid > 0, pid <= Int(Int32.max) else { return false }
    return kill(pid_t(pid), 0) == 0 || errno == EPERM
}
