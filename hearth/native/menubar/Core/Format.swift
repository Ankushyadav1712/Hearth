import Foundation

/// Times as the menu shows them, always in an explicit time zone (tests pass their own).
struct Clock {
    var timeZone: TimeZone

    private var calendar: Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = timeZone
        return calendar
    }

    private func format(_ pattern: String, _ ts: Double) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = timeZone
        formatter.dateFormat = pattern
        return formatter.string(from: Date(timeIntervalSince1970: ts))
    }

    /// Whole days from `now`'s day to `ts`'s day (negative in the past). Counted on the
    /// calendar dates, not between instants: on a day whose midnight is skipped (DST starts at
    /// 00:00 in Chile, Cuba, Lebanon...), the day is 23 hours long.
    func dayOffset(_ ts: Double, now: Double) -> Int {
        let calendar = self.calendar
        let parts: Set<Calendar.Component> = [.year, .month, .day]
        var utc = Calendar(identifier: .gregorian)
        utc.timeZone = TimeZone(identifier: "UTC")!
        guard let a = utc.date(from: calendar.dateComponents(parts, from: Date(timeIntervalSince1970: now))),
              let b = utc.date(from: calendar.dateComponents(parts, from: Date(timeIntervalSince1970: ts)))
        else { return 0 }
        return utc.dateComponents([.day], from: a, to: b).day ?? 0
    }

    /// "Today 03:02", "Yesterday 03:02", "Tomorrow 09:00", "Mon 03:02" within a week,
    /// else "21 Sep 03:02" (with the year when it isn't this year's).
    func when(_ ts: Double, now: Double) -> String {
        guard abs(ts) < 1e11 else { return "?" }
        let time = format("HH:mm", ts)
        switch dayOffset(ts, now: now) {
        case 0: return "Today \(time)"
        case -1: return "Yesterday \(time)"
        case 1: return "Tomorrow \(time)"
        case -6...6: return "\(format("EEE", ts)) \(time)"
        default:
            let sameYear = format("yyyy", ts) == format("yyyy", now)
            return format(sameYear ? "d MMM HH:mm" : "d MMM yyyy", ts)
        }
    }

    /// "Mon 21 Sep 03:00", as Python's time.strftime("%a %d %b %H:%M") writes it.
    func stamp(_ ts: Double) -> String? {
        guard abs(ts) < 1e11 else { return nil }
        return format("EEE dd MMM HH:mm", ts)
    }

    /// "03:00", for a start time.
    func time(_ ts: Double) -> String { format("HH:mm", ts) }

    /// The next time the clock reads hour:minute after `now`.
    func next(hour: Int, minute: Int, after now: Double) -> Double? {
        guard (0...23).contains(hour), (0...59).contains(minute) else { return nil }
        let date = Date(timeIntervalSince1970: now)
        let match = DateComponents(hour: hour, minute: minute, second: 0)
        return calendar.nextDate(after: date, matching: match, matchingPolicy: .nextTime)?
            .timeIntervalSince1970
    }
}

/// Hours or days, as Hearth's Python side writes them (status._ago): "27 h", "3 days".
func ago(_ seconds: Double) -> String {
    let hours = seconds / 3600
    return hours < 48 ? String(format: "%.0f h", hours) : String(format: "%.0f days", hours / 24)
}
