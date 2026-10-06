import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

@MainActor
final class EventPhotoTests: XCTestCase {
    func testExpiredOrphanUploadRecoversFromTheProtectedOriginal() async throws {
        let api = FakeAPI(expirePhotoUpload: true)
        let event = try await api.createEvent(EventCreate(name: "Recovery", timezone: "UTC", startsAt: "2026-09-07"))
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let bytes = Data("fictional original".utf8)
        let file = try ImageStore.write(bytes, name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let record = LeadRecord(eventID: event.id, sourceType: "photo", imageLocalPath: file.path)
        container.mainContext.insert(record)
        try container.mainContext.save()
        let sync = SyncService(api: api, context: container.mainContext)
        await sync.sync(record)
        XCTAssertEqual(record.status, .failed)
        XCTAssertFalse(record.nonRetryable)
        XCTAssertNil(record.imageObjectKey)
        await sync.sync(record)
        XCTAssertEqual(record.status, .synced)
        let id = try XCTUnwrap(record.serverLeadID)
        let original = try await api.leadImage(id)
        XCTAssertEqual(original, bytes)
        let leads = try await api.listLeads(eventId: event.id)
        XCTAssertEqual(leads.count, 1)
    }

    func testCalendarDaysDoNotShiftWithTravelAndCountDSTDaysInclusively() throws {
        for zone in ["UTC", "America/Los_Angeles", "Pacific/Auckland", "Pacific/Honolulu"] {
            let start = try XCTUnwrap(EventDay.parse("2026-11-01", timezone: zone))
            XCTAssertEqual(EventDay.string(start), "2026-11-01")
            XCTAssertEqual(EventDay.duration(start: start, end: nil), "Single-day event")
            XCTAssertEqual(EventDay.duration(start: start, end: EventDay.next(start)), "2-day event")
        }
        let legacy = try XCTUnwrap(EventDay.parse("2026-09-08T01:00:00Z", timezone: "America/Los_Angeles"))
        XCTAssertEqual(EventDay.string(legacy), "2026-09-07")
        XCTAssertNil(EventDay.parse("2026-02-30", timezone: "UTC"))
    }

    func testEventDraftMetadataAndExplicitSingleDayClearRoundTrip() async throws {
        let api = FakeAPI()
        var draft = EventFormDraft()
        draft.name = "Community Day"
        draft.description = " Meet developers. "
        draft.campaignName = " FY27 Community "
        XCTAssertTrue(draft.valid)
        XCTAssertNil(draft.create.endsAt)
        draft.multiDay = true
        let created = try await api.createEvent(draft.create)
        XCTAssertEqual(created.description, "Meet developers.")
        XCTAssertEqual(created.campaignName, "FY27 Community")
        let export = try await api.exportLeads(eventId: created.id, format: .json)
        let exported = try XCTUnwrap(JSONSerialization.jsonObject(with: export) as? [String: Any])
        XCTAssertEqual(exported["campaign_name"] as? String, "FY27 Community")
        XCTAssertTrue(EventFormDraft(created).changes(from: created).isEmpty)
        var edit = EventFormDraft(created)
        edit.multiDay = false
        edit.description = ""
        edit.campaignName = ""
        edit.timezone = "Pacific/Auckland"
        let patch = edit.changes(from: created)
        XCTAssertEqual(patch.endsAt, .set(nil))
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: encoder.encode(patch)) as? [String: Any])
        XCTAssertTrue(body["ends_at"] is NSNull)
        XCTAssertTrue(body["campaign_name"] is NSNull)
        XCTAssertTrue(body["description"] is NSNull)
        let saved = try await api.patchEvent(created.id, patch)
        XCTAssertEqual(saved.startsAt, created.startsAt)
        XCTAssertNil(saved.endsAt)
        XCTAssertNil(saved.description)
        XCTAssertNil(saved.campaignName)
        let detail = try await api.event(created.id)
        XCTAssertNil(detail.endsAt)
    }

    func testOriginalLocalPhotoSurvivesSuccessfulExtractionAndPull() async throws {
        let api = FakeAPI()
        let event = try await api.createEvent(EventCreate(name: "Review", timezone: "UTC", startsAt: "2026-09-07"))
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let file = try ImageStore.write(Data("fictional original".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let record = LeadRecord(eventID: event.id, sourceType: "photo", imageLocalPath: file.path)
        container.mainContext.insert(record)
        try container.mainContext.save()
        let sync = SyncService(api: api, context: container.mainContext)
        await sync.sync(record)
        XCTAssertEqual(record.status, .synced)
        XCTAssertEqual(record.extractionState, .done)
        XCTAssertFalse(record.needsReview)
        await sync.pullLeads(eventID: event.id)
        XCTAssertEqual(record.imageLocalPath, file.path)
        XCTAssertEqual(try Data(contentsOf: file), Data("fictional original".utf8))
    }

    /// The server ends extraction as `needs_review` for a low-confidence badge or a missing
    /// required answer. The extracted fields must still merge, and a later pull must keep the state.
    func testNeedsReviewExtractionMergesTheExtractedFields() async throws {
        let api = FakeAPI(extractionNeedsReview: true)
        let event = try await api.createEvent(EventCreate(name: "Review", timezone: "UTC", startsAt: "2026-09-07"))
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let file = try ImageStore.write(Data("fictional original".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let record = LeadRecord(eventID: event.id, sourceType: "photo", imageLocalPath: file.path)
        container.mainContext.insert(record)
        try container.mainContext.save()
        let sync = SyncService(api: api, context: container.mainContext)
        await sync.sync(record)
        XCTAssertEqual(record.status, .synced)
        XCTAssertEqual(record.firstName, "Ada")
        XCTAssertEqual(record.lastName, "Lovelace")
        XCTAssertEqual(record.extractionState, .needsReview)
        XCTAssertTrue(record.needsReview)
        await sync.pullLeads(eventID: event.id)
        XCTAssertEqual(record.extractionState, .needsReview, "a pull must not clear the review state")
        await sync.refreshFromServer(record)
        XCTAssertEqual(record.extractionState, .needsReview, "opening the lead must not clear it either")
    }

    /// Every `extraction_state` the server sends (server/app/models.py EXTRACTION_STATES) maps to a state.
    func testEveryServerExtractionStateIsKnown() {
        for wire in ["pending", "done", "needs_review", "failed"] {
            XCTAssertEqual(ExtractionState(rawValue: wire)?.rawValue, wire, "server state \(wire)")
        }
    }
}
