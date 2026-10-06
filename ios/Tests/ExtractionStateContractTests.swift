import Foundation
import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// The phone parses the server's `extraction_state` strings straight into `ExtractionState`.
/// These tests read the server's own definition and the real wire shape, so a renamed or added
/// server state fails here instead of silently dropping a lead's extracted fields.
@MainActor
final class ExtractionStateContractTests: XCTestCase {
    /// Reads `EXTRACTION_STATES` from server/app/models.py in this checkout rather than a copied
    /// list, so the two sides cannot drift apart unnoticed.
    func testEveryStateInTheServerModelParsesOnThePhone() throws {
        let models = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("server/app/models.py")
        let source = try String(contentsOf: models, encoding: .utf8)
        let tuple = try XCTUnwrap(
            source.firstMatch(of: /EXTRACTION_STATES\s*=\s*\(([^)]*)\)/)?.output.1,
            "EXTRACTION_STATES not found in \(models.path)"
        )
        let states = tuple.matches(of: /"([^"]+)"/).map { String($0.output.1) }
        XCTAssertGreaterThanOrEqual(states.count, 4, "Parsed too few server states: \(states)")
        for wire in states {
            let parsed = ExtractionState(rawValue: wire)
            XCTAssertNotNil(parsed, "server extraction_state \"\(wire)\" has no phone state")
            XCTAssertEqual(parsed?.rawValue, wire, "phone must write back the server's spelling")
        }
    }

    /// A teammate's photo lead the phone has never seen arrives through a pull as server JSON.
    /// Decoded with the API client's snake_case rules, it must keep its review state and name.
    func testPulledNeedsReviewLeadFromServerJSONKeepsItsStateAndName() throws {
        let json = Data("""
        {"id":"\(UUID())","client_uuid":"\(UUID())","event_id":"\(UUID())",
         "captured_by":"\(UUID())","email":"ada@analyticalengines.example","first_name":"Ada",
         "last_name":"Lovelace","company":"Analytical Engines","job_title":null,"country":null,
         "notes":null,"hot_flag":false,"scorable":true,"source_type":"photo",
         "extraction_state":"needs_review","needs_review":true,
         "consent_basis":"legitimate_interest","consent_method":"event_default",
         "dedup_state":"primary","captured_at":"2026-09-07T10:00:00Z",
         "created_at":"2026-09-07T10:00:00Z","updated_at":"2026-09-07T10:00:05Z"}
        """.utf8)
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let lead = try decoder.decode(LeadOut.self, from: json)
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let record = LeadRecord.from(lead)
        container.mainContext.insert(record)
        try container.mainContext.save()
        XCTAssertEqual(record.extractionStateRaw, "needs_review")
        XCTAssertEqual(record.extractionState, .needsReview)
        XCTAssertTrue(record.needsReview)
        XCTAssertEqual(record.firstName, "Ada")
        XCTAssertEqual(record.lastName, "Lovelace")
        XCTAssertTrue(record.hasCaptureImage, "a photo lead keeps its original-photo affordance")
    }

    /// A needs_review extraction must not overwrite a field the rep already typed (rep-edits-win),
    /// and must still fill the ones the rep left empty. Before this state parsed, nothing merged.
    func testNeedsReviewExtractionFillsOnlyTheFieldsTheRepLeftEmpty() async throws {
        let api = FakeAPI(extractionNeedsReview: true)
        let event = try await api.createEvent(EventCreate(name: "Review edits", timezone: "UTC", startsAt: "2026-09-07"))
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let file = try ImageStore.write(Data("fictional original".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let record = LeadRecord(eventID: event.id, sourceType: "photo", imageLocalPath: file.path)
        record.company = "Typed By Rep"
        container.mainContext.insert(record)
        try container.mainContext.save()
        let sync = SyncService(api: api, context: container.mainContext)
        await sync.sync(record)
        XCTAssertEqual(record.status, .synced)
        XCTAssertEqual(record.extractionState, .needsReview)
        XCTAssertEqual(record.company, "Typed By Rep", "the rep's own value wins over the extraction")
        XCTAssertEqual(record.firstName, "Ada", "empty fields are still filled from the extraction")
        XCTAssertEqual(record.email, "ada@analyticalengines.example")
        XCTAssertTrue(record.needsReview)
    }

    /// The default fake still finishes extraction as `done` with no review flag: the new
    /// needs_review switch must not leak into every other test that relies on the done path.
    func testDefaultExtractionStillEndsDoneWithoutReview() async throws {
        let api = FakeAPI()
        let event = try await api.createEvent(EventCreate(name: "Done", timezone: "UTC", startsAt: "2026-09-07"))
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        let file = try ImageStore.write(Data("fictional original".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let record = LeadRecord(eventID: event.id, sourceType: "photo", imageLocalPath: file.path)
        container.mainContext.insert(record)
        try container.mainContext.save()
        let sync = SyncService(api: api, context: container.mainContext)
        await sync.sync(record)
        XCTAssertEqual(record.extractionState, .done)
        XCTAssertFalse(record.needsReview)
        XCTAssertEqual(record.firstName, "Ada")
    }
}
