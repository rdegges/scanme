import Foundation
import Observation
import ScanmeKit
import SwiftData

/// Holds the editable state for a single manual lead capture (BUILD_PLAN §10).
/// Capture is offline-first: this model only builds and persists a `LeadRecord`;
/// it never touches the network. The view fires `sync.sync(_:)` after dismiss.
@MainActor
@Observable
final class CaptureModel {
    var firstName = ""
    var lastName = ""
    var company = ""
    var email = ""
    var jobTitle = ""
    var phone = ""
    var country = ""
    var notes = ""
    var hot = false
    var optedIn = false

    /// Whether anything worth saving has been entered (avoids persisting empty drafts).
    var hasContent: Bool {
        Normalize.email(email) != nil
            || Normalize.name(firstName) != nil
            || Normalize.name(lastName) != nil
            || Normalize.name(company) != nil
            || Normalize.text(jobTitle) != nil
            || Normalize.text(phone) != nil
            || Normalize.text(country) != nil
            || Normalize.text(notes) != nil
    }

    /// Build the on-device record. Normalization is light + lossless (see `Normalize`);
    /// the raw value is preserved upstream by the backend.
    func makeRecord(eventID: UUID) -> LeadRecord {
        LeadRecord(
            eventID: eventID,
            email: Normalize.email(email),
            firstName: Normalize.name(firstName),
            lastName: Normalize.name(lastName),
            company: Normalize.name(company),
            jobTitle: Normalize.text(jobTitle),
            phoneRaw: Normalize.text(phone),
            country: Normalize.text(country),
            notes: Normalize.text(notes),
            hotFlag: hot,
            optedIn: optedIn
        )
    }
}
