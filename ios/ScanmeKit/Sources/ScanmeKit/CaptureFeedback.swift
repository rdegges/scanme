import Foundation

/// What the server did with one capture, as the capture strip reports it. Read from the lead the
/// server returns (and, for a photo, its extraction status) after the capture has synced.
public enum CaptureOutcome: Sendable, Equatable {
    /// A lead of its own, read normally (or still waiting for review).
    case saved
    /// The server already had this person at the event: a manual or QR capture came back as the
    /// existing lead (another client uuid), or a photo was stored as a `duplicate`. Totals count
    /// the person once.
    case merged
    /// The AI read the photo and found no contact details at all: likely a logo, a mug, a floor.
    case notABadge
    /// The photo could not be read (the AI refused it or the read failed). The rep should check it.
    case unreadable

    /// Contact fields the server's extraction can fill. A lead with none of them has nothing to
    /// follow up on.
    static func hasContact(_ lead: LeadOut) -> Bool {
        [lead.email, lead.firstName, lead.lastName, lead.company, lead.jobTitle, lead.phoneRaw]
            .contains { !($0?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true) }
    }

    /// The rule: a duplicate wins (it is the same person whatever the photo says); then a photo
    /// whose extraction job finished ("done") with no contact field is not a badge, and one whose
    /// job was refused or failed with no contact field is unreadable. Anything else, including an
    /// extraction still running, is a normal capture. `status` is nil for manual and QR captures.
    public static func classify(lead: LeadOut, status: ExtractionStatusOut?, localClientUUID: UUID) -> CaptureOutcome {
        if lead.clientUuid != localClientUUID || lead.dedupState == "duplicate" { return .merged }
        guard let status, status.extractionState != "pending", !hasContact(lead) else { return .saved }
        switch status.jobState {
        case "done": return .notABadge
        case "refused", "failed": return .unreadable
        default: return .saved
        }
    }

    /// The outcome to show now. "Not a badge" and "unreadable" describe a lead with nothing on it,
    /// so they end once anyone fills in a contact field (the rep entering it by hand, or a pull).
    public static func current(_ stored: CaptureOutcome?, localHasContact: Bool) -> CaptureOutcome {
        guard let stored else { return .saved }
        switch stored {
        case .notABadge, .unreadable: return localHasContact ? .saved : stored
        case .saved, .merged: return stored
        }
    }
}

/// Plain words for the sync errors a rep sees. `SyncService` stores "<status>: <server detail>"
/// (or "edit not synced (<status>): <detail>") in `lastError`; the server's detail is written for
/// developers ("request failed", "lead rejected"), so the list shows what happened and what to do.
/// The list shows this text in red only once automatic retries have stopped, so every retryable
/// case tells the rep to retry by hand.
public enum SyncErrorText {
    static let retry = "Swipe left and tap Retry."

    public static func forRep(_ stored: String) -> String {
        let edit = stored.hasPrefix("edit not synced")
        guard let status = statusCode(in: stored) else { return stored }
        // No HTTP status at all ("-1: no HTTP response", a bad upload URL): the request never
        // reached the server.
        if status <= 0 {
            return edit ? "Your last edit wasn't saved. Couldn't reach the server. \(retry)"
                        : "Couldn't reach the server. \(retry)"
        }
        let what = edit ? "Your last edit wasn't saved to the server." : "This lead wasn't saved to the server."
        let why: String = switch status {
        case 400, 422: "Some details weren't accepted. Open the lead, check the email and answers, then save."
        case 403: "Your account can't make this change. Ask an admin."
        case 404: "The event or lead no longer exists on the server."
        // The same send still running on the server is a 409 too; only a real conflict names the email.
        case 409 where stored.contains("in flight"): retry
        case 409: "Another lead at this event already uses this email. Open the lead and check it."
        case 413: "The photo is too large to upload."
        case 429, 500...599: "The server is busy. \(retry)"
        default: retry
        }
        return "\(what) \(why)"
    }

    /// The HTTP status at the start of a stored error ("422: …", "-1: …", or "edit not synced (422): …").
    static func statusCode(in stored: String) -> Int? {
        let digits: Substring
        if stored.hasPrefix("edit not synced ("), let close = stored.firstIndex(of: ")") {
            digits = stored[stored.index(stored.startIndex, offsetBy: "edit not synced (".count)..<close]
        } else if let colon = stored.firstIndex(of: ":") {
            digits = stored[..<colon]
        } else {
            return nil
        }
        // Zero or below is SyncService's "no HTTP status" (-1); 1-99 and 600+ are not statuses.
        guard let code = Int(digits), code <= 0 || (100...599).contains(code) else { return nil }
        return code
    }
}
