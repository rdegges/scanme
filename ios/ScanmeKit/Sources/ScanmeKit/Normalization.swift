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

    /// Whether the server's validator (`EmailStr`, pydantic's email-validator) accepts a typed
    /// email. Catches "alex@", "alex@acme", and phone-keyboard typos like "alex,b@acme.com" before
    /// Save, so the server does not reject the lead with a 422 after the form has closed. The rules
    /// mirror email-validator without a deliverability check:
    /// - at most 254 characters, one "@", a local part of at most 64;
    /// - an unquoted local part: ASCII atext or any non-ASCII character, dots only between them;
    /// - a dotted domain of labels of letters (any script), digits, and inner hyphens, at most 63
    ///   each; an "xn--" label must be valid punycode;
    /// - the domain ends in a letter (so "acme.co1" and "1.2.3.4" fail, "acme.c" passes), and is
    ///   not a special-use name (.local, .test, .invalid, .localhost, .onion, .arpa).
    public static func isPlausibleEmail(_ value: String) -> Bool {
        guard value.count <= 254 else { return false }
        let parts = value.split(separator: "@", omittingEmptySubsequences: false)
        guard parts.count == 2, let local = parts.first, let domain = parts.last,
              !local.isEmpty, local.count <= 64,
              !local.hasPrefix("."), !local.hasSuffix("."), !local.contains(".."),
              local.unicodeScalars.allSatisfy({ !$0.isASCII || $0 == "." || atext.contains($0) })
        else { return false }
        let labels = domain.lowercased().split(separator: ".", omittingEmptySubsequences: false)
        guard labels.count >= 2, let top = labels.last, top.last?.isLetter == true,
              !specialUseDomains.contains(String(top)) else { return false }
        return labels.allSatisfy { label in
            guard !label.isEmpty, label.count <= 63, !label.hasPrefix("-"), !label.hasSuffix("-"),
                  label.allSatisfy({ $0.isLetter || $0.isNumber || $0 == "-" }) else { return false }
            return !label.hasPrefix("xn--") || isValidPunycodeLabel(label.dropFirst(4))
        }
    }

    /// RFC 5322 atext: the ASCII characters an unquoted local part may hold besides dots.
    private static let atext = Set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'*+-/=?^_`{|}~"
        .unicodeScalars)

    /// Top-level names email-validator refuses (RFC 6761 and friends).
    private static let specialUseDomains: Set<String> = ["arpa", "invalid", "local", "localhost", "onion", "test"]

    /// An "xn--" label is an internationalized name: its rest must decode (RFC 3492) to a name
    /// with at least one non-ASCII character, made only of letters, digits, marks, and hyphens.
    static func isValidPunycodeLabel(_ encoded: Substring) -> Bool {
        guard let decoded = punycodeDecode(String(encoded)), !decoded.isEmpty,
              decoded.contains(where: { !$0.isASCII }) else { return false }
        return decoded.allSatisfy { scalar in
            scalar == "-" || CharacterSet.letters.contains(scalar) || CharacterSet.decimalDigits.contains(scalar)
                || CharacterSet.nonBaseCharacters.contains(scalar)
        }
    }

    /// RFC 3492 decoding. Nil for input that is not well-formed punycode.
    static func punycodeDecode(_ input: String) -> [Unicode.Scalar]? {
        let base = 36, tMin = 1, tMax = 26, skew = 38, damp = 700
        var output: [Unicode.Scalar] = []
        let chars = Array(input.unicodeScalars)
        let split = chars.lastIndex(of: "-") ?? -1
        if split > 0 {
            for c in chars[..<split] {
                guard c.isASCII else { return nil }
                output.append(c)
            }
        }
        func digit(_ c: Unicode.Scalar) -> Int? {
            switch c.value {
            case 0x30...0x39: Int(c.value) - 22        // 0-9 -> 26-35
            case 0x41...0x5A: Int(c.value) - 0x41      // A-Z -> 0-25
            case 0x61...0x7A: Int(c.value) - 0x61      // a-z -> 0-25
            default: nil
            }
        }
        var n = 0x80, i = 0, bias = 72, first = true
        var index = split > 0 ? split + 1 : 0
        while index < chars.count {
            let oldI = i
            var w = 1, k = base
            while true {
                guard index < chars.count, let d = digit(chars[index]) else { return nil }
                index += 1
                guard d <= (Int.max - i) / w else { return nil }
                i += d * w
                let t = k <= bias ? tMin : (k >= bias + tMax ? tMax : k - bias)
                if d < t { break }
                guard w <= Int.max / (base - t) else { return nil }
                w *= base - t
                k += base
            }
            let count = output.count + 1
            var delta = first ? (i - oldI) / damp : (i - oldI) / 2
            first = false
            delta += delta / count
            var kk = 0
            while delta > ((base - tMin) * tMax) / 2 {
                delta /= base - tMin
                kk += base
            }
            bias = kk + (base - tMin + 1) * delta / (delta + skew)
            // Bound the code point before adding: a long digit run would overflow `n` and trap.
            guard i / count <= 0x10FFFF - n else { return nil }
            n += i / count
            i %= count
            guard let scalar = Unicode.Scalar(n) else { return nil }
            output.insert(scalar, at: i)
            i += 1
        }
        return output
    }
}
