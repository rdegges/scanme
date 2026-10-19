import Foundation

/// What the lead screen shows for the server's email lookup. Pure, so ScanmeKitChecks covers
/// every state; the view only lays it out. `init?` returns nil when nothing should show: no
/// lookup, a skipped one, or a state this build does not know.
public struct EnrichmentPresentation: Sendable, Equatable {
    public enum Kind: Sendable, Equatable { case lookingUp, found, candidate, noEmail, failed }

    public let kind: Kind
    public let title: String
    /// Spoken instead of `title`: VoiceOver reads "·" and "%" poorly.
    public let accessibilityTitle: String
    public let detail: String?
    public let email: String?
    /// The rep may copy `email` into the form; Save then sends it like a typed edit.
    public let canUseEmail: Bool
    public let simulated: Bool

    public init?(_ enrichment: LeadEnrichment) {
        guard let state = enrichment.state else { return nil }
        simulated = enrichment.simulated
        let percent = Self.percent(enrichment.confidence)
        let reason = Self.sentence(reason: enrichment.reason, decision: enrichment.decision)
        let email = enrichment.email.flatMap { $0.isEmpty ? nil : $0 }
        switch state {
        case .skipped:
            return nil
        case .queued, .running:
            kind = .lookingUp
            title = "Looking up…"
            accessibilityTitle = "Looking up a work email"
            detail = "Finding a work email. The result shows here when it is ready."
            self.email = nil
            canUseEmail = false
        case .failed:
            kind = .failed
            title = "Lookup didn’t finish"
            accessibilityTitle = title
            detail = "Add the email yourself if you have it."
            self.email = nil
            canUseEmail = false
        case .notFound:
            kind = .noEmail
            title = "No work email found"
            accessibilityTitle = title
            detail = "Add the email yourself if you have it."
            self.email = nil
            canUseEmail = false
        case .done, .noChange:
            if let email, enrichment.written {
                let who = Self.providerList(enrichment.providers)
                let base = who.map { "Found by \($0)" } ?? "Email found"
                kind = .found
                title = percent.map { "\(base) · \($0)%" } ?? base
                accessibilityTitle = percent.map { "\(base), \($0) percent confidence" } ?? base
                detail = nil
                self.email = email
                canUseEmail = false
            } else if let email {
                kind = .candidate
                title = percent.map { "Possible match · \($0)%" } ?? "Possible match"
                accessibilityTitle = percent.map { "Possible match, \($0) percent confidence" } ?? "Possible match"
                let who = Self.providerList(enrichment.providers).map { "Found by \($0). " } ?? ""
                detail = who + (reason ?? "Check it before you use it.")
                self.email = email
                canUseEmail = !["email_in_use", "not_primary", "email_present"].contains(enrichment.reason)
            } else {
                kind = .noEmail
                title = "No work email found"
                accessibilityTitle = title
                detail = reason ?? "Add the email yourself if you have it."
                self.email = nil
                canUseEmail = false
            }
        }
    }

    /// 0...1 as a whole percent; nil when the server sent none.
    static func percent(_ confidence: Double?) -> Int? {
        guard let confidence, confidence.isFinite else { return nil }
        return Int((min(max(confidence, 0), 1) * 100).rounded())
    }

    /// "Sumble", "Sumble and Claude", "A, B and C"; nil for none. Order kept, repeats dropped.
    static func providerList(_ providers: [String]) -> String? {
        var seen = Set<String>()
        let names = providers.compactMap { raw -> String? in
            let key = raw.trimmingCharacters(in: .whitespaces).lowercased()
            guard !key.isEmpty, seen.insert(key).inserted else { return nil }
            switch key {
            case "sumble": return "Sumble"
            case "claude": return "Claude"
            default: return key.prefix(1).uppercased() + key.dropFirst()
            }
        }
        switch names.count {
        case 0: return nil
        case 1: return names[0]
        default: return names.dropLast().joined(separator: ", ") + " and " + names[names.count - 1]
        }
    }

    /// The server's reason code as one plain sentence. Unknown codes fall back on the decision.
    static func sentence(reason: String?, decision: String?) -> String? {
        switch reason {
        case "low_confidence": return "The match is not strong enough to add it for you."
        case "single_provider": return "Only one source found it. Check it before you use it."
        case "sumble_only": return "Only Sumble found it. Check it before you use it."
        case "unconfirmed_domain": return "The email domain does not match the company. Check it before you use it."
        case "providers_disagree": return "The sources found different emails. Check it before you use it."
        case "consumer_mail": return "Only a personal email turned up, so it was not added."
        case "email_in_use": return "Another lead at this event already has this email."
        case "insufficient_input": return "A lookup needs a first name, last name, and company."
        case "provider_forbidden", "provider_error": return "The lookup service did not answer."
        case "not_found": return "No source found a work email."
        case "email_present": return "The lead already has an email, so this one was not added."
        case "rep_edited": return "The email was cleared on purpose, so this one was not added. Check it before you use it."
        case "not_primary": return "This lead is a duplicate, so the email was not added."
        default: break
        }
        switch decision {
        case "single": return "Only one source found it. Check it before you use it."
        case "conflict": return "The sources found different emails. Check it before you use it."
        default: return nil
        }
    }
}
