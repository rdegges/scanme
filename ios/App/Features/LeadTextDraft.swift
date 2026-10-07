import Foundation
import ScanmeKit

/// The lead screen's text fields, and the record values they were last seeded from. The screen
/// can open before extraction lands, so a blank field is not a choice the rep made: Save writes
/// only the fields the rep changed here, and values that reach the record while the screen is
/// open fill the fields the rep has not changed (rep edits win).
struct LeadTextDraft {
    private var seeded: [LeadField: String]
    private var text: [LeadField: String]

    /// `record` holds the record's current value for each field the screen edits.
    init(record: [LeadField: String?]) {
        seeded = record.mapValues { $0 ?? "" }
        text = seeded
    }

    subscript(field: LeadField) -> String {
        get { text[field] ?? "" }
        set { text[field] = newValue }
    }

    /// Typing a field back to its seeded value undoes the edit.
    func isEdited(_ field: LeadField) -> Bool {
        self[field] != (seeded[field] ?? "")
    }

    /// Take the record's current values into every field the rep has not edited.
    mutating func absorb(record: [LeadField: String?]) {
        for (field, value) in record where !isEdited(field) {
            seeded[field] = value ?? ""
            text[field] = value ?? ""
        }
    }

    /// What Save writes: each edited field, trimmed, and nil for a field the rep cleared.
    var edits: [LeadField: String?] {
        var out: [LeadField: String?] = [:]
        for field in text.keys where isEdited(field) {
            let trimmed = self[field].trimmingCharacters(in: .whitespaces)
            out.updateValue(trimmed.isEmpty ? nil : trimmed, forKey: field)
        }
        return out
    }
}
