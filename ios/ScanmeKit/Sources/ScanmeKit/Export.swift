import Foundation

/// What an admin hands off after the event. CSV is the Marketo template and includes only leads
/// with an email; JSON is the complete record of every primary lead.
public enum ExportFormat: String, CaseIterable, Sendable, Identifiable {
    case csv, json

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .csv: "CSV (Marketo template)"
        case .json: "JSON (every field)"
        }
    }

    public var detail: String {
        switch self {
        case .csv: "The upload template. Only leads with an email address."
        case .json: "Every field of every lead, including those without an email."
        }
    }

    public var fileExtension: String { rawValue }
}

public enum Export {
    /// The server path for one event's export.
    public static func path(eventId: UUID, format: ExportFormat) -> String {
        "v1/events/\(eventId.uuidString)/export?format=\(format.rawValue)"
    }

    /// A file name the share sheet and a laptop will both like: the event name reduced to
    /// letters, digits, and dashes, plus the day, plus the format.
    public static func filename(eventName: String, format: ExportFormat, on date: Date = .now) -> String {
        var slug = ""
        var pendingDash = false
        for ch in eventName.folding(options: [.diacriticInsensitive, .caseInsensitive], locale: nil).lowercased() {
            if ch.isASCII, ch.isLetter || ch.isNumber {
                if pendingDash, !slug.isEmpty { slug.append("-") }
                pendingDash = false
                slug.append(ch)
            } else {
                pendingDash = true
            }
        }
        if slug.isEmpty { slug = "event" }
        let day = ISO8601DateFormatter.dayString(date)
        return "scanme-\(String(slug.prefix(40)))-\(day).\(format.fileExtension)"
    }

    /// How many leads the server put in an export body: CSV data rows after the header (a quoted
    /// field may hold line breaks, as notes do), or the JSON body's `count`. Nil when the body
    /// cannot be read, so the app never shows a count it did not take from the file.
    public static func leadCount(in data: Data, format: ExportFormat) -> Int? {
        switch format {
        case .json:
            struct Body: Decodable { let count: Int }
            return (try? JSONDecoder().decode(Body.self, from: data))?.count
        case .csv:
            guard let text = String(data: data, encoding: .utf8) else { return nil }
            var records = 0, inQuotes = false, recordHasText = false
            for ch in text.unicodeScalars {
                switch ch {
                case "\"": inQuotes.toggle(); recordHasText = true
                case "\n", "\r":
                    if inQuotes { continue }  // a line break inside a quoted field
                    if recordHasText { records += 1 }
                    recordHasText = false
                default: recordHasText = true
                }
            }
            if recordHasText { records += 1 }
            return max(0, records - 1)  // the header row is not a lead
        }
    }
}

/// Export files live in one temp folder and are removed as soon as the share sheet is gone. A lead
/// export is a bulk PII extract: it must not linger on a personal phone.
public enum ExportFiles {
    public static let directory: URL = FileManager.default.temporaryDirectory
        .appendingPathComponent("scanme-exports", isDirectory: true)

    public static func write(_ data: Data, named name: String) throws -> URL {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let url = directory.appendingPathComponent(name)
        // Complete protection: unreadable while the phone is locked, on top of being short-lived.
        try data.write(to: url, options: [.atomic, .completeFileProtection])
        return url
    }

    public static func removeAll() {
        try? FileManager.default.removeItem(at: directory)
    }

    public static var isEmpty: Bool {
        ((try? FileManager.default.contentsOfDirectory(atPath: directory.path)) ?? []).isEmpty
    }
}

private extension ISO8601DateFormatter {
    /// The day as the marketer sees it on their phone, not in UTC.
    static func dayString(_ date: Date) -> String {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withFullDate]
        f.timeZone = .current
        return f.string(from: date)
    }
}
