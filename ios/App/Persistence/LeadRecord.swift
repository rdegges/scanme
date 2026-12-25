import Foundation
import ScanmeKit
import SwiftData

/// On-device source of truth for a captured lead (BUILD_PLAN §6.3). Every capture writes one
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

    // Photo capture + server-side extraction (BUILD_PLAN §6.2). The image is stored on disk and
    // uploaded out-of-band; `extractionStateRaw` tracks the async Claude extraction.
    var imageLocalPath: String?
    var imageObjectKey: String?
    var hasCaptureImage: Bool = false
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

    // Shared lead list (every teammate sees and edits every lead). Who captured and last edited
    // this lead, as the server reports them, and the server's last-modified stamp. Default nil so
    // an existing on-disk store lightweight-migrates.
    var capturedBy: UUID? = nil
    var capturedByName: String? = nil
    var updatedBy: UUID? = nil
    var updatedByName: String? = nil
    var serverUpdatedAt: String? = nil
    // Captured by teammates' clients (this app has no LinkedIn field yet); mirrored so a pull
    // keeps the shared record whole. Default nil so an existing store lightweight-migrates.
    var linkedinUrl: String? = nil
    // Server field keys the rep changed here and has not synced yet (JSON array). A PATCH sends
    // only these, so two reps editing different fields of one lead never clobber each other, and
    // a pull never overwrites an unsynced local edit.
    var dirtyFieldsJSON: String? = nil
    // The server's email lookup for this lead (`LeadOut.enrichment`), as JSON so the model stays
    // flat. Server-owned and display-only: it is never sent back. Default nil so an existing
    // on-disk store lightweight-migrates.
    var enrichmentJSON: String? = nil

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

    /// What the rep sees: a failure auto-sync will still retry reads as queued (see `SyncDisplay`).
    var syncDisplay: SyncDisplay {
        SyncDisplay(status: status, attempts: attempts, nonRetryable: nonRetryable,
                    hasUnsentEdits: dirtyFieldsJSON != nil, editSyncPending: pendingEditSync)
    }

    /// The `lastError` the SyncService stores when a 401 survives the token refresh. The lead stays
    /// pending, but the rep must sign in again before it can sync.
    static let signInExpiredMessage = "Sign-in expired — sign in again to sync."

    /// True when `lastError` asks the rep to act. Keyed on the sign-in error itself, not on a
    /// pending status: a retryable error survives a reset to pending on the next launch.
    var lastErrorNeedsRep: Bool { syncDisplay == .failed || lastError == LeadRecord.signInExpiredMessage }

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
            linkedinUrl: linkedinUrl,
            notes: notes,
            hotFlag: hotFlag,
            badgeRawPayload: badgeRawPayload,
            badgeSymbology: badgeSymbology,
            imageObjectKey: imageObjectKey,
            optedIn: optedIn,
            customValues: customValues
        )
    }

    /// The server's email lookup, round-tripped through `enrichmentJSON`.
    var enrichment: LeadEnrichment? {
        get {
            guard let json = enrichmentJSON, let data = json.data(using: .utf8) else { return nil }
            return try? JSONDecoder().decode(LeadEnrichment.self, from: data)
        }
        set {
            let json = newValue.flatMap { (try? JSONEncoder().encode($0)).flatMap { String(data: $0, encoding: .utf8) } }
            if json != enrichmentJSON { enrichmentJSON = json }
        }
    }

    var dirtyFields: Set<LeadField> {
        get {
            guard let json = dirtyFieldsJSON, let data = json.data(using: .utf8) else { return [] }
            return Set(((try? JSONDecoder().decode([String].self, from: data)) ?? []).compactMap(LeadField.init))
        }
        set {
            dirtyFieldsJSON = newValue.isEmpty
                ? nil
                : (try? JSONEncoder().encode(newValue.map(\.rawValue).sorted()))
                    .flatMap { String(data: $0, encoding: .utf8) }
        }
    }

    /// Record that the rep changed these server fields locally; the next sync PATCHes exactly them.
    /// The flag is set even mid-ingest: the PATCH is a no-op until the lead has a server id, and
    /// `SyncService.send` flushes it as soon as the ingest returns one.
    func markDirty(_ fields: LeadField...) {
        dirtyFields.formUnion(fields)
        pendingEditSync = true
    }

    /// Copy one editable field's value from another record (folding a duplicate's edit in).
    func copy(_ field: LeadField, from other: LeadRecord) {
        switch field {
        case .email: email = other.email
        case .firstName: firstName = other.firstName
        case .lastName: lastName = other.lastName
        case .company: company = other.company
        case .jobTitle: jobTitle = other.jobTitle
        case .phoneRaw: phoneRaw = other.phoneRaw
        case .country: country = other.country
        case .linkedinUrl: linkedinUrl = other.linkedinUrl
        case .notes: notes = other.notes
        case .hotFlag: hotFlag = other.hotFlag
        case .needsReview: needsReview = other.needsReview
        case .customValues: customValues = other.customValues
        }
    }

    /// False when `stamp` is older than the server state already applied here: a response that
    /// left the server before a later one we have seen must not roll the record back.
    func isCurrent(_ stamp: String?) -> Bool {
        guard let stamp, let incoming = Self.parseISO(stamp),
              let current = serverUpdatedAt.flatMap(Self.parseISO) else { return true }
        return incoming >= current
    }

    private static func parseISO(_ s: String) -> Date? {
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return fractional.date(from: s) ?? ISO8601DateFormatter().date(from: s)
    }

    /// The PATCH for this lead: only the fields the rep changed (see `LeadPatch.init(_:needsReview:dirty:)`).
    func toLeadPatch() -> LeadPatch {
        LeadPatch(toLeadCreate(), needsReview: needsReview, dirty: dirtyFields)
    }

    /// Overwrite this record's server-owned fields from a pulled lead, except the ones the rep
    /// changed locally and has not synced. Nulls are applied: a teammate clearing a field on the
    /// server clears it here. A response older than what is already applied is ignored.
    func apply(_ lead: LeadOut, preserving dirty: Set<LeadField>) {
        guard isCurrent(lead.updatedAt) else { return }
        hasCaptureImage = lead.hasCaptureImage ?? (lead.sourceType == "photo" || lead.extractionState != nil)
        func put<T>(_ field: LeadField, _ keyPath: ReferenceWritableKeyPath<LeadRecord, T>, _ value: T) {
            if !dirty.contains(field) { self[keyPath: keyPath] = value }
        }
        put(.email, \.email, lead.email)
        put(.firstName, \.firstName, lead.firstName)
        put(.lastName, \.lastName, lead.lastName)
        put(.company, \.company, lead.company)
        put(.jobTitle, \.jobTitle, lead.jobTitle)
        put(.phoneRaw, \.phoneRaw, lead.phoneRaw)
        put(.country, \.country, lead.country)
        put(.linkedinUrl, \.linkedinUrl, lead.linkedinUrl)
        put(.notes, \.notes, lead.notes)
        put(.hotFlag, \.hotFlag, lead.hotFlag)
        put(.needsReview, \.needsReview, lead.needsReview)
        if !dirty.contains(.customValues), let values = lead.customValues {
            customValues = values.map { LeadCustomValueIn(fieldId: $0.fieldId, key: $0.key, value: $0.value) }
        }
        capturedBy = lead.capturedBy
        capturedByName = lead.capturedByName
        updatedBy = lead.updatedBy
        updatedByName = lead.updatedByName
        serverUpdatedAt = lead.updatedAt
        if let state = lead.extractionState { extractionState = ExtractionState(rawValue: state) }
        enrichment = lead.enrichment
        serverLeadID = lead.id
        status = .synced
    }

    /// A lead this device has never seen (captured by a teammate), as a synced local record.
    static func from(_ lead: LeadOut) -> LeadRecord {
        let record = LeadRecord(
            clientUUID: lead.clientUuid, eventID: lead.eventId,
            capturedAt: ISO8601DateFormatter().date(from: lead.capturedAt) ?? .now,
            sourceType: lead.sourceType
        )
        record.apply(lead, preserving: [])
        record.syncedAt = .now
        return record
    }
}

/// The async server-side extraction lifecycle for a photo-captured lead. Raw values are the
/// server's `extraction_state` strings, so they parse straight from the API.
enum ExtractionState: String, Sendable {
    case pending        // image uploaded; Claude extraction queued/running
    case done           // extracted + merged
    case needsReview = "needs_review"  // extracted but incomplete/low-confidence — needs a human
    case failed         // extraction failed (kept for retry)
}
