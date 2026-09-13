import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

@MainActor
final class SyncRecoveryTests: XCTestCase {
    func testFakePhotoDetailsSurviveHotFlagEditsAndAllowExplicitClears() async throws {
        let api = FakeAPI()
        let event = try await api.createEvent(EventCreate(name: "Photo edits", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z"))
        let record = LeadRecord(eventID: event.id, sourceType: "photo")
        record.imageObjectKey = "synthetic/badge.jpg"
        let accepted = try await api.ingestLead(eventId: event.id, lead: record.toLeadCreate())
        let extracted = try await api.lead(accepted.id)
        XCTAssertEqual(extracted.firstName, "Ada")

        var hot = LeadPatch()
        hot.hotFlag = .set(true)
        let updated = try await api.patchLead(accepted.id, hot)
        XCTAssertTrue(updated.hotFlag)
        XCTAssertEqual(updated.firstName, extracted.firstName)
        XCTAssertEqual(updated.email, extracted.email)
        XCTAssertEqual(updated.company, extracted.company)

        var clear = LeadPatch()
        clear.email = .set(nil)
        _ = try await api.patchLead(accepted.id, clear)
        let reread = try await api.lead(accepted.id)
        XCTAssertNil(reread.email, "a subsequent read must not refill an explicit clear")
        XCTAssertEqual(reread.firstName, "Ada")
    }

    func testFailedEditRestoresOnlyItsRecordAndPendingChanges() throws {
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let context = container.mainContext
        let lead = LeadRecord(eventID: UUID(), firstName: "Ada", notes: "Earlier unsynced note")
        let other = LeadRecord(eventID: lead.eventID, firstName: "Grace")
        context.insert(lead)
        context.insert(other)
        lead.needsReview = true
        lead.markDirty(.notes)
        try context.save()
        other.company = "Another pending edit"

        XCTAssertThrowsError(try CapturePersistence.update(lead, in: context, persist: { _ in
            throw CocoaError(.fileWriteOutOfSpace)
        }) {
            lead.firstName = "Changed"
            lead.hotFlag = true
            lead.notes = nil
            lead.needsReview = false
            lead.markDirty(.firstName, .needsReview)
        })

        XCTAssertEqual(lead.firstName, "Ada")
        XCTAssertFalse(lead.hotFlag)
        XCTAssertEqual(lead.notes, "Earlier unsynced note")
        XCTAssertTrue(lead.needsReview)
        XCTAssertEqual(lead.dirtyFields, [.notes])
        XCTAssertTrue(lead.pendingEditSync)
        XCTAssertEqual(other.company, "Another pending edit", "do not roll back another lead")
    }

    func testInterruptedIngestResumesWithOriginalIdempotencyKey() async throws {
        let api = FakeAPI()
        let event = try await api.createEvent(EventCreate(name: "Recovery", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z"))
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let context = container.mainContext
        let record = LeadRecord(eventID: event.id, firstName: "Ada")
        context.insert(record)
        record.status = .syncing
        try context.save()
        // The server accepted the request, but the process died before saving the response.
        let accepted = try await api.ingestLead(eventId: event.id, lead: record.toLeadCreate())
        let originalKey = record.clientUUID

        let restarted = SyncService(api: api, context: context)
        XCTAssertEqual(record.status, .pending)
        await restarted.syncPending()

        XCTAssertEqual(record.status, .synced)
        XCTAssertEqual(record.clientUUID, originalKey)
        XCTAssertEqual(record.serverLeadID, accepted.id)
        let server = try await api.listLeads(eventId: event.id)
        XCTAssertEqual(server.count, 1, "recovery must not create a second lead")
    }

    func testSyncedAndTerminalFailuresAreNotResetOnLaunch() throws {
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let context = container.mainContext
        let synced = LeadRecord(eventID: UUID(), firstName: "Ada")
        let rejected = LeadRecord(eventID: UUID(), firstName: "Grace")
        synced.status = .synced
        rejected.status = .failed
        rejected.nonRetryable = true
        context.insert(synced)
        context.insert(rejected)
        try context.save()
        _ = SyncService(api: FakeAPI(), context: context)
        XCTAssertEqual(synced.status, .synced)
        XCTAssertEqual(rejected.status, .failed)
        XCTAssertTrue(rejected.nonRetryable)
    }
}
