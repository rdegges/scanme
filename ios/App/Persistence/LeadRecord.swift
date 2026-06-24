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

    // Sync bookkeeping
    var statusRaw: String
    var attempts: Int
    var lastError: String?
    var serverLeadID: UUID?
    var syncedAt: Date?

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
        sourceType: String = "manual"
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
        self.statusRaw = SyncStatus.pending.rawValue
        self.attempts = 0
    }

    var status: SyncStatus {
        get { SyncStatus(rawValue: statusRaw) ?? .pending }
        set { statusRaw = newValue.rawValue }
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
            optedIn: optedIn
        )
    }
}
