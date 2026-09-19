import Foundation

/// Is the run that status.json says is going still going? Its process must exist, belong to this
/// user, and have started no later than the run did: a pid that has since been reused by another
/// process (after a restart, say) doesn't count.
enum Liveness {
    static let unknownFor = 24.0 * 3600      // a run recorded without a pid is believed this long

    /// Nil when it can't be told: a run recorded without a pid (Hearth looked just as it
    /// began), believed for a day from when it began, or failing that from when status.json
    /// was written.
    static func running(_ active: ActiveRun, now: Double, published: Double?) -> Bool? {
        guard let pid = active.pid else {
            let seen = active.since ?? published
            return (seen.map { now - $0 < unknownFor } ?? false) ? nil : false
        }
        return processRuns(pid: pid, since: active.since)
    }

    static func processRuns(pid: Int, since: Double?) -> Bool {
        guard pid > 0, pid <= Int(Int32.max) else { return false }
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, Int32(pid)]
        guard sysctl(&mib, u_int(mib.count), &info, &size, nil, 0) == 0, size > 0 else {
            return false                                      // no such process
        }
        guard info.kp_proc.p_stat != SZOMB, info.kp_eproc.e_ucred.cr_uid == getuid() else {
            return false
        }
        let started = info.kp_proc.p_un.__p_starttime
        let startedAt = Double(started.tv_sec) + Double(started.tv_usec) / 1e6
        return since.map { startedAt <= $0 + 2 } ?? true
    }
}
