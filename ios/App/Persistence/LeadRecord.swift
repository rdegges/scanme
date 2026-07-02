import Foundation
import ScanmeKit
import SwiftData

/// On-device source of truth for a captured lead (BUILD_PLAN §11). Every capture writes one
/// of these immediately and offline; the SyncService drains them to the backend with retries.
/// `clientUUID` is the stable id + Idempotency-Key, unique on-device.
@Model
final class LeadRecord {
    @Attribute(.unique) var clientUUID: UUID
    var eventID: UUID
    var capturedAt: Date

    // Captured fields
    var email: String?
    var firstName: String?
    var lastName: String?
    var company: String?
    var jobTitle: String?
    var phoneRaw: String?
    var country: String?
    var notes: String?
    var hotFlag: Bool
    var optedIn: Bool
    var sourceType: String

    // Photo capture + server-side extraction (M1 §15). The image is stored on disk and
    // uploaded out-of-band; `extractionStateRaw` tracks the async Claude extraction.
    var imageLocalPath: String?
    var imageObjectKey: String?
    var extractionStateRaw: String?
    // QR/barcode fast-path (Wave 2): the raw scanned payload + detected symbology, preserved even
    // when it's an opaque attendee id (for later reconciliation). Default nil for migration safety.
    var badgeRawPayload: String? = nil
    var badgeSymbology: String? = nil
    // Defaults so SwiftData can lightweight-migrate an existing on-disk store (these fields
    // are new this release) without failing container creation.
    var needsReview: Bool = false
    // Set when the rep edits an already-synced lead — the SyncService PATCHes it to the server
    // (re-ingesting would 422 on the idempotency key), so edits survive offline + retry.
    var pendingEditSync: Bool = false

    // Sync bookkeeping
    var statusRaw: String
    var attempts: Int
    var lastError: String?
    var serverLeadID: UUID?
    var syncedAt: Date?
    // Backoff gate: the earliest a retryable failure may be re-attempted. Prevents a burst of
    // pull-to-refresh / foreground cycles from burning the whole attempt budget in seconds (I1).
    var nextAttemptAt: Date? = nil
    // A non-retryable client error (4xx except 429, e.g. a 422 the server will always reject).
    // Auto-sync skips these so they don't loop to the attempt cliff; the rep retries manually (I1).
    var nonRetryable: Bool = false

    // Event custom-field answers, stored as JSON so the SwiftData model stays flat (default nil so
    // an existing on-disk store lightweight-migrates). The backend, leaderboard (+custom term), and
    // export all consume these — the app just hadn't been sending them (feature-gap #4).
    var customValuesJSON: String? = nil

    init(
        clientUUID: UUID = UUID(),
        eventID: UUID,
        capturedAt: Date = .now,
        email: String? = nil,
        firstName: String? = nil,
        lastName: String? = nil,
        company: String? = nil,
        jobTitle: String? = nil,
        phoneRaw: String? = nil,
        country: String? = nil,
        notes: String? = nil,
        hotFlag: Bool = false,
        optedIn: Bool = false,
        sourceType: String = "manual",
        imageLocalPath: String? = nil
    ) {
        self.clientUUID = clientUUID
        self.eventID = eventID
        self.capturedAt = capturedAt
        self.email = email
        self.firstName = firstName
        self.lastName = lastName
        self.company = company
        self.jobTitle = jobTitle
        self.phoneRaw = phoneRaw
        self.country = country
        self.notes = notes
        self.hotFlag = hotFlag
        self.optedIn = optedIn
        self.sourceType = sourceType
        self.imageLocalPath = imageLocalPath
        self.imageObjectKey = nil
        self.extractionStateRaw = imageLocalPath != nil ? ExtractionState.pending.rawValue : nil
        self.needsReview = false
        self.statusRaw = SyncStatus.pending.rawValue
        self.attempts = 0
    }

    var status: SyncStatus {
        get { SyncStatus(rawValue: statusRaw) ?? .pending }
        set { statusRaw = newValue.rawValue }
    }

    var extractionState: ExtractionState? {
        get { extractionStateRaw.flatMap(ExtractionState.init(rawValue:)) }
        set { extractionStateRaw = newValue?.rawValue }
    }

    /// Event custom-field answers as typed DTOs (round-tripped through `customValuesJSON`).
    var customValues: [LeadCustomValueIn] {
        get {
            guard let json = customValuesJSON, let data = json.data(using: .utf8) else { return [] }
            return (try? JSONDecoder().decode([LeadCustomValueIn].self, from: data)) ?? []
        }
        set {
            customValuesJSON = (try? JSONEncoder().encode(newValue))
                .flatMap { String(data: $0, encoding: .utf8) }
        }
    }

    /// Map the on-device record to the ScanmeKit ingest DTO.
    func toLeadCreate() -> LeadCreate {
        LeadCreate(
            clientUuid: clientUUID,
            capturedAt: ISO8601DateFormatter().string(from: capturedAt),
            sourceType: sourceType,
            email: email,
            firstName: firstName,
            lastName: lastName,
            company: company,
            jobTitle: jobTitle,
            phoneRaw: phoneRaw,
            country: country,
            notes: notes,
            hotFlag: hotFlag,
            badgeRawPayload: badgeRawPayload,
            badgeSymbology: badgeSymbology,
            imageObjectKey: imageObjectKey,
            optedIn: optedIn,
            customValues: customValues
        )
    }

    /// Current editable values for a PATCH (rep reviewed/corrected the lead).
    func toLeadPatch() -> LeadPatch {
        LeadPatch(
            email: email, firstName: firstName, lastName: lastName, company: company,
            jobTitle: jobTitle, phoneRaw: phoneRaw, country: country, notes: notes,
            hotFlag: hotFlag, needsReview: needsReview
        )
    }
}

/// The async server-side extraction lifecycle for a photo-captured lead.
enum ExtractionState: String, Sendable {
    case pending        // image uploaded; Claude extraction queued/running
    case done           // extracted + merged
    case needsReview    // extracted but incomplete/low-confidence — needs a human
    case failed         // extraction failed (kept for retry)
}
