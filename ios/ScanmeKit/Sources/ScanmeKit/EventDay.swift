import Foundation

/// Date-only event values. UTC here is a stable carrier for calendar components, not an
/// event time. Pickers must use this calendar/zone so travel and DST never shift the day.
public enum EventDay {
    public static var calendar: Calendar {
        var value = Calendar(identifier: .gregorian)
        value.timeZone = TimeZone(secondsFromGMT: 0)!
        return value
    }

    private static func formatter() -> DateFormatter {
        let value = DateFormatter()
        value.locale = Locale(identifier: "en_US_POSIX")
        value.calendar = calendar
        value.timeZone = calendar.timeZone
        value.dateFormat = "yyyy-MM-dd"
        value.isLenient = false
        return value
    }

    public static func string(_ date: Date) -> String { formatter().string(from: date) }

    public static func parse(_ value: String, timezone: String) -> Date? {
        let day = formatter()
        if value.count == 10, let parsed = day.date(from: value), day.string(from: parsed) == value {
            return parsed
        }
        // Read caches and older servers during the pre-release upgrade.
        let iso = ISO8601DateFormatter()
        iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        guard let instant = iso.date(from: value) ?? ISO8601DateFormatter().date(from: value) else { return nil }
        day.timeZone = TimeZone(identifier: timezone) ?? calendar.timeZone
        return formatter().date(from: day.string(from: instant))
    }

    public static func today(timezone: TimeZone = .current) -> Date {
        let f = formatter()
        f.timeZone = timezone
        return formatter().date(from: f.string(from: .now))!
    }

    public static func next(_ date: Date) -> Date { calendar.date(byAdding: .day, value: 1, to: date)! }

    public static func duration(start: Date, end: Date?) -> String {
        let days = max(1, (calendar.dateComponents([.day], from: start, to: end ?? start).day ?? 0) + 1)
        return days == 1 ? "Single-day event" : "\(days)-day event"
    }

    public static func summary(start: String, end: String?, timezone: String) -> String {
        guard let first = parse(start, timezone: timezone) else { return start }
        let last = end.flatMap { parse($0, timezone: timezone) }
        let f = DateFormatter()
        f.locale = .autoupdatingCurrent
        f.calendar = calendar
        f.timeZone = calendar.timeZone
        f.dateStyle = .medium
        f.timeStyle = .none
        let range = last.map { $0 > first ? "\(f.string(from: first)) – \(f.string(from: $0))" : f.string(from: first) }
            ?? f.string(from: first)
        return "\(range) · \(duration(start: first, end: last))"
    }
}
