import Foundation
import Observation
import ScanmeKit
import SwiftData

/// Holds the editable state for a single manual lead capture (BUILD_PLAN §6.1).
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

    /// The event's custom-field definitions and the rep's answers (fieldId → raw string value).
    /// Wired through so a configured qualifier ("Product interest", "Timeline") can actually be
    /// answered — the backend, leaderboard, and export already accept these (feature-gap #4).
    var customFields: [CustomFieldOut] = []
    var customValues: [UUID: String] = [:]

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
            || !filledCustomValues.isEmpty
    }

    /// Required questions the rep has not answered yet. Enforced here because the server does not:
    /// an admin who marks a qualifier required means it.
    var missingRequired: [CustomFieldOut] {
        customFields.filter { field in
            field.required && (customValues[field.id]?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true)
        }
    }

    var canSave: Bool { hasContent && missingRequired.isEmpty }

    /// A typed email the server would reject ("alex@"). Empty is fine: email is optional. Save
    /// checks this and keeps the form open, because a rejected lead would sit Failed after it closed.
    var emailIsInvalid: Bool {
        Normalize.email(email).map { !Normalize.isPlausibleEmail($0) } ?? false
    }

    /// Non-empty custom answers as ingest DTOs, keyed to their field definition.
    var filledCustomValues: [LeadCustomValueIn] {
        customFields.compactMap { field in
            guard let raw = customValues[field.id]?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !raw.isEmpty else { return nil }
            return LeadCustomValueIn(fieldId: field.id, key: field.key, value: raw)
        }
    }

    /// Build the on-device record. Normalization is light + lossless (see `Normalize`);
    /// the raw value is preserved upstream by the backend.
    func makeRecord(eventID: UUID) -> LeadRecord {
        let record = LeadRecord(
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
        record.customValues = filledCustomValues
        return record
    }
}
