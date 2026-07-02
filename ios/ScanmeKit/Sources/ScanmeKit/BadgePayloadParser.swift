import Foundation

/// Structured contact parsed from a scanned badge/QR/barcode payload (ELEVATION_PLAN Wave 2).
/// Conference badges most often encode either a contact card (vCard/MECARD — common on business
/// cards and smaller-show QR badges) or an opaque attendee id; this pulls out what's usable and
/// preserves the raw payload either way for later reconciliation.
public struct ParsedBadge: Sendable, Equatable {
    public var firstName: String?
    public var lastName: String?
    public var fullName: String?
    public var email: String?
    public var company: String?
    public var jobTitle: String?
    public var phone: String?
    public var linkedinURL: String?
    /// The format we detected: `vcard` | `mecard` | `mailto` | `tel` | `url` | `email` | `text`.
    public var symbology: String
    public var rawPayload: String

    /// Enough to save a real lead without server OCR (name or email present). Opaque ids are not.
    public var isActionable: Bool {
        email != nil || fullName != nil || firstName != nil || lastName != nil
    }
}

public enum BadgePayloadParser {
    /// Parse a scanned code payload into structured contact fields. Pure + synchronous.
    public static func parse(_ payload: String) -> ParsedBadge {
        let raw = payload.trimmingCharacters(in: .whitespacesAndNewlines)
        let upper = raw.uppercased()

        if upper.hasPrefix("BEGIN:VCARD") { return parseVCard(raw) }
        if upper.hasPrefix("MECARD:") { return parseMECARD(raw) }
        if upper.hasPrefix("MAILTO:") {
            let addr = String(raw.dropFirst("mailto:".count)).split(separator: "?").first.map(String.init) ?? ""
            return base(raw, "mailto", email: cleanEmail(addr))
        }
        if upper.hasPrefix("TEL:") {
            return base(raw, "tel", phone: String(raw.dropFirst("tel:".count)))
        }
        if upper.hasPrefix("HTTP://") || upper.hasPrefix("HTTPS://") {
            return base(raw, "url", linkedinURL: upper.contains("LINKEDIN.") ? raw : nil)
        }
        if looksLikeEmail(raw) { return base(raw, "email", email: cleanEmail(raw)) }
        return base(raw, "text")
    }

    // MARK: - vCard

    private static func parseVCard(_ raw: String) -> ParsedBadge {
        var b = base(raw, "vcard")
        for rawLine in raw.replacingOccurrences(of: "\r\n", with: "\n").split(separator: "\n") {
            let line = String(rawLine)
            guard let colon = line.firstIndex(of: ":") else { continue }
            // The property name may carry parameters: `EMAIL;TYPE=WORK` → take the bit before ';'.
            let prop = String(line[..<colon]).split(separator: ";").first.map(String.init)?.uppercased() ?? ""
            let value = String(line[line.index(after: colon)...]).trimmingCharacters(in: .whitespaces)
            if value.isEmpty { continue }
            switch prop {
            case "FN": b.fullName = value
            case "N":
                // Structured: Family;Given;Additional;Prefix;Suffix
                let parts = value.split(separator: ";", omittingEmptySubsequences: false).map(String.init)
                b.lastName = parts.first.flatMap { $0.isEmpty ? nil : $0 }
                if parts.count > 1, !parts[1].isEmpty { b.firstName = parts[1] }
            case "EMAIL": if b.email == nil { b.email = cleanEmail(value) }
            case "ORG": b.company = value.split(separator: ";").first.map(String.init) ?? value
            case "TITLE": b.jobTitle = value
            case "TEL": if b.phone == nil { b.phone = value }
            case "URL": if value.uppercased().contains("LINKEDIN.") { b.linkedinURL = value }
            default: break
            }
        }
        if b.fullName == nil, let f = b.firstName, let l = b.lastName { b.fullName = "\(f) \(l)" }
        return b
    }

    // MARK: - MECARD

    private static func parseMECARD(_ raw: String) -> ParsedBadge {
        var b = base(raw, "mecard")
        let body = String(raw.dropFirst("MECARD:".count))
        // Fields are `KEY:value;` — split on ';' but a value can itself hold no ';'. Good enough for badges.
        for field in body.split(separator: ";") {
            guard let colon = field.firstIndex(of: ":") else { continue }
            let key = String(field[..<colon]).uppercased()
            let value = String(field[field.index(after: colon)...]).trimmingCharacters(in: .whitespaces)
            if value.isEmpty { continue }
            switch key {
            case "N":
                // "Last,First"
                let parts = value.split(separator: ",", omittingEmptySubsequences: false).map(String.init)
                b.lastName = parts.first.flatMap { $0.isEmpty ? nil : $0 }
                if parts.count > 1, !parts[1].isEmpty { b.firstName = parts[1] }
            case "EMAIL": if b.email == nil { b.email = cleanEmail(value) }
            case "TEL": if b.phone == nil { b.phone = value }
            case "ORG": b.company = value
            case "URL": if value.uppercased().contains("LINKEDIN.") { b.linkedinURL = value }
            default: break
            }
        }
        if b.fullName == nil, let f = b.firstName, let l = b.lastName { b.fullName = "\(f) \(l)" }
        return b
    }

    // MARK: - Helpers

    private static func base(
        _ raw: String, _ symbology: String,
        email: String? = nil, phone: String? = nil, linkedinURL: String? = nil
    ) -> ParsedBadge {
        ParsedBadge(email: email, phone: phone, linkedinURL: linkedinURL, symbology: symbology, rawPayload: raw)
    }

    private static func looksLikeEmail(_ s: String) -> Bool {
        guard !s.contains(where: \.isWhitespace) else { return false }
        let parts = s.split(separator: "@", omittingEmptySubsequences: false)
        return parts.count == 2 && !parts[0].isEmpty && parts[1].contains(".") && !parts[1].hasSuffix(".")
    }

    private static func cleanEmail(_ s: String) -> String? {
        let e = s.trimmingCharacters(in: .whitespaces).lowercased()
        return looksLikeEmail(e) ? e : nil
    }
}
