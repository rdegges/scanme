import Foundation

/// Light, lossless, client-side normalization for capture preview (BUILD_PLAN §10/§20).
/// Heavy canonicalization (company-suffix stripping, Marketo dropdown mapping, dedup) is
/// deliberately deferred downstream — this only trims, collapses whitespace, and tidies
/// obvious casing so the rep sees a clean draft. The raw value is always preserved upstream.
public enum Normalize {
    /// Trim + collapse internal whitespace; returns nil for empty/whitespace-only input.
    public static func text(_ value: String?) -> String? {
        guard let value else { return nil }
        let collapsed = value
            .components(separatedBy: .whitespacesAndNewlines)
            .filter { !$0.isEmpty }
            .joined(separator: " ")
        return collapsed.isEmpty ? nil : collapsed
    }

    /// Title-case a person/company name conservatively (only fully-UPPER or fully-lower
    /// tokens are recased, so "McDonald", "PhD", "IBM" are left alone).
    public static func name(_ value: String?) -> String? {
        guard let collapsed = text(value) else { return nil }
        let tokens = collapsed.split(separator: " ").map { token -> String in
            let s = String(token)
            // Only recase fully-lowercase tokens. Anything with an uppercase letter
            // (IBM, NASA, McDonald, PhD, iPhone) is left exactly as captured.
            if s == s.lowercased() {
                return s.prefix(1).uppercased() + s.dropFirst()
            }
            return s
        }
        return tokens.joined(separator: " ")
    }

    /// Lowercase + trim an email; nil if empty.
    public static func email(_ value: String?) -> String? {
        guard let t = text(value) else { return nil }
        return t.lowercased()
    }
}
