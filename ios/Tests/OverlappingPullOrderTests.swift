import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// A ScanmeAPI over the real FakeAPI where every `listLeads` call takes the server's answer at
/// once and then parks until the test releases that call. Two pulls can then reach the server in
/// one order and land on the device in either order.
private actor ParkEveryListAPI: ScanmeAPI {
    private let base: FakeAPI
    private var listCalls = 0
    private var parked: [Int: CheckedContinuation<Void, Never>] = [:]
    private var parkWaiters: [Int: [CheckedContinuation<Void, Never>]] = [:]

    init(base: FakeAPI) { self.base = base }

    /// Returns once list call `call` (1-based) holds the server's answer and is parked.
    func waitUntilParked(call: Int) async {
        if parked[call] != nil { return }
        await withCheckedContinuation { parkWaiters[call, default: []].append($0) }
    }

    func release(call: Int) {
        parked.removeValue(forKey: call)?.resume()
    }

    func listLeads(eventId: UUID) async throws -> LeadListResponse {
        listCalls += 1
        let call = listCalls
        let response = try await base.listLeads(eventId: eventId)  // the server answers now
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            parked[call] = continuation
            parkWaiters.removeValue(forKey: call)?.forEach { $0.resume() }
        }
        return response  // and the answer reaches the app when released
    }

    // Straight pass-through below.
    func setUnauthorizedHandler(_ handler: (@Sendable (APIError) -> Void)?) async {
        await base.setUnauthorizedHandler(handler)
    }
    func authConfig() async throws -> AuthConfigResponse { try await base.authConfig() }
    func devSignIn(email: String) async throws -> TokenResponse { try await base.devSignIn(email: email) }
    func oidcSignIn(code: String, codeVerifier: String) async throws -> TokenResponse {
        try await base.oidcSignIn(code: code, codeVerifier: codeVerifier)
    }
    func emailStart(email: String) async throws -> EmailStartResponse { try await base.emailStart(email: email) }
    func emailVerify(authRequestId: UUID, code: String) async throws -> TokenResponse {
        try await base.emailVerify(authRequestId: authRequestId, code: code)
    }
    func refresh() async throws -> TokenResponse { try await base.refresh() }
    func me() async throws -> MeResponse { try await base.me() }
    func company() async throws -> CompanyOut { try await base.company() }
    func listEvents() async throws -> [EventOut] { try await base.listEvents() }
    func createEvent(_ event: EventCreate) async throws -> EventOut { try await base.createEvent(event) }
    func event(_ id: UUID) async throws -> EventDetail { try await base.event(id) }
    func addCustomField(eventId: UUID, field: CustomFieldCreate) async throws -> CustomFieldOut {
        try await base.addCustomField(eventId: eventId, field: field)
    }
    func patchEvent(_ id: UUID, _ patch: EventPatch) async throws -> EventOut { try await base.patchEvent(id, patch) }
    func deleteCustomField(eventId: UUID, fieldId: UUID) async throws {
        try await base.deleteCustomField(eventId: eventId, fieldId: fieldId)
    }
    func listUsers() async throws -> [UserOut] { try await base.listUsers() }
    func patchUser(_ id: UUID, _ patch: UserPatch) async throws -> UserOut { try await base.patchUser(id, patch) }
    func exportLeads(eventId: UUID, format: ExportFormat) async throws -> Data {
        try await base.exportLeads(eventId: eventId, format: format)
    }
    func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut {
        try await base.ingestLead(eventId: eventId, lead: lead)
    }
    func lead(_ id: UUID) async throws -> LeadOut { try await base.lead(id) }
    func leadImage(_ id: UUID) async throws -> Data { try await base.leadImage(id) }
    func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut { try await base.patchLead(id, patch) }
    func deleteLead(_ id: UUID) async throws { try await base.deleteLead(id) }
    func extractionStatus(leadId: UUID) async throws -> ExtractionStatusOut {
        try await base.extractionStatus(leadId: leadId)
    }
    func presignUpload(contentType: String, ext: String) async throws -> UploadResponse {
        try await base.presignUpload(contentType: contentType, ext: ext)
    }
    func uploadImage(to url: URL, fileURL: URL, contentType: String) async throws {
        try await base.uploadImage(to: url, fileURL: fileURL, contentType: contentType)
    }
    func eventStats(eventId: UUID) async throws -> EventStatsOut { try await base.eventStats(eventId: eventId) }
    func myStats(eventId: UUID) async throws -> PersonalStatsOut { try await base.myStats(eventId: eventId) }
    func leaderboard(eventId: UUID) async throws -> LeaderboardResponse { try await base.leaderboard(eventId: eventId) }
}

/// The event screen's pull and the lead list's pull overlap whenever the rep taps Leads right
/// after opening an event (PR #131). These cover the in-order landing (older answer first, the
/// usual case) that EventScreenPullTests does not: the newer complete answer must have the last
/// word on what the server holds.
@MainActor
final class OverlappingPullOrderTests: XCTestCase {
    /// Held for the test's lifetime: a `ModelContext` whose container is released crashes on fetch.
    private var container: ModelContainer!

    override func setUpWithError() throws {
        container = try ModelContainer(
            for: LeadRecord.self,
            configurations: ModelConfiguration(isStoredInMemoryOnly: true)
        )
    }

    override func tearDown() {
        container = nil
    }

    private func leads(_ context: ModelContext, eventID: UUID) throws -> [LeadRecord] {
        try context.fetch(FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.eventID == eventID }))
    }

    /// Starts two pulls whose server answers are taken in order (call 1, then call 2) and parks
    /// both before either reaches the device.
    private func startTwoParkedPulls(
        _ sync: SyncService, _ api: ParkEveryListAPI, eventID: UUID
    ) async -> (Task<Void, Never>, Task<Void, Never>) {
        let eventScreenPull = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitUntilParked(call: 1)
        let leadListPull = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitUntilParked(call: 2)
        return (eventScreenPull, leadListPull)
    }

    /// Defect proof (invariant, not a policy choice): the teammate deleted their lead between the
    /// two server reads. The older answer (with the lead) lands first, then the newer complete
    /// answer (without it). Every response was applied in server order, so the device must end
    /// where the server is: no lead. At a30dee1 the older answer was dropped and this held.
    func testOlderAnswerLandingFirstDoesNotOutliveTheNewerCompleteAnswer() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .vanishes))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(
            EventCreate(name: "In order", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        ).id

        let (older, newer) = await startTwoParkedPulls(sync, api, eventID: eventID)
        await api.release(call: 1)
        await older.value  // whether this answer applies is policy; only the end state is asserted
        await api.release(call: 2)
        await newer.value

        XCTAssertEqual(
            try leads(context, eventID: eventID).compactMap(\.firstName), [],
            "the newer complete answer says the teammate's lead is gone; At a glance must not count it"
        )
    }

    /// The ghost from the test above is not permanent: the next pull, which knew the lead when it
    /// left, removes it. Pins that the store converges once no pull overlaps.
    func testTheNextPullRemovesALeadAnOverlappingPullCouldNotProveDeleted() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .vanishes))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(
            EventCreate(name: "Converges", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        ).id

        let (older, newer) = await startTwoParkedPulls(sync, api, eventID: eventID)
        await api.release(call: 1)
        await older.value
        await api.release(call: 2)
        await newer.value

        let third = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitUntilParked(call: 3)
        await api.release(call: 3)
        await third.value
        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "a non-overlapping pull settles the store")
    }

    /// Both answers hold the teammate's lead and land in order: the older one creates it, the
    /// newer one must update that record, not insert a second copy.
    func testTwoInOrderAnswersWithTheSameLeadStoreItOnce() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(
            EventCreate(name: "Same lead", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        ).id

        let (older, newer) = await startTwoParkedPulls(sync, api, eventID: eventID)
        await api.release(call: 1)
        await older.value
        await api.release(call: 2)
        await newer.value

        let stored = try leads(context, eventID: eventID)
        XCTAssertEqual(stored.count, 1, "Captured = 1, not 2")
        XCTAssertEqual(stored.first?.firstName, "Grace")
        XCTAssertEqual(Set(stored.compactMap(\.serverLeadID)).count, 1)
    }

    /// Out-of-order landing with the same lead in both answers: the newer one creates it and the
    /// older one is dropped, so there is still exactly one record.
    func testTwoOutOfOrderAnswersWithTheSameLeadStoreItOnce() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(
            EventCreate(name: "Same lead late", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        ).id

        let (older, newer) = await startTwoParkedPulls(sync, api, eventID: eventID)
        await api.release(call: 2)
        await newer.value
        await api.release(call: 1)
        await older.value

        XCTAssertEqual(try leads(context, eventID: eventID).count, 1)
    }

    // MARK: - Second rework (bb33897): which leads a late answer may remove

    /// Runs pull `call` to the server and parks it there.
    private func startParkedPull(
        _ sync: SyncService, _ api: ParkEveryListAPI, eventID: UUID, call: Int
    ) async -> Task<Void, Never> {
        let pull = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitUntilParked(call: call)
        return pull
    }

    /// Three pulls overlap (event screen, lead list, pull-to-refresh). The server holds the
    /// teammate's lead for reads 1 and 2 and has lost it by read 3. Landing 1, then 3, then 2: the
    /// newest answer applied last says "gone", so the middle answer, older than one already
    /// applied, must not bring the lead back.
    func testAnswerOlderThanAnAppliedOneIsDroppedWhenThreePullsOverlap() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .vanishesAfter(2)))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(
            EventCreate(name: "Three pulls", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        ).id

        let first = await startParkedPull(sync, api, eventID: eventID, call: 1)
        let second = await startParkedPull(sync, api, eventID: eventID, call: 2)
        let third = await startParkedPull(sync, api, eventID: eventID, call: 3)

        await api.release(call: 1)
        await first.value
        XCTAssertEqual(try leads(context, eventID: eventID).compactMap(\.firstName), ["Grace"], "read 1 holds the lead")
        await api.release(call: 3)
        await third.value
        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "read 3, the newest, says it is gone")
        await api.release(call: 2)
        await second.value

        XCTAssertEqual(
            try leads(context, eventID: eventID).count, 0,
            "read 2 is older than the applied read 3; it must not resurrect the teammate's deleted lead"
        )
    }

    /// The rep's photo capture is ingested while two overlapping pulls are parked, both holding
    /// server reads taken before the ingest. Neither complete answer can prove the capture was
    /// deleted, so landing in order must leave the capture and its photo in place.
    func testCaptureIngestedWhileTwoPullsAreParkedSurvivesBothAnswers() async throws {
        let api = ParkEveryListAPI(base: FakeAPI())
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(
            EventCreate(name: "Own capture", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        ).id
        let file = try ImageStore.write(Data("fictional badge".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let capture = LeadRecord(eventID: eventID, sourceType: "photo", imageLocalPath: file.path)
        context.insert(capture)
        try context.save()

        let (older, newer) = await startTwoParkedPulls(sync, api, eventID: eventID)
        await sync.sync(capture)  // the ingest lands after both server reads
        XCTAssertNotNil(capture.serverLeadID)
        await api.release(call: 1)
        await older.value
        await api.release(call: 2)
        await newer.value

        let stored = try leads(context, eventID: eventID)
        XCTAssertEqual(stored.map(\.clientUUID), [capture.clientUUID], "the rep's capture is still on the device")
        XCTAssertEqual(stored.first?.imageLocalPath, file.path)
        XCTAssertTrue(FileManager.default.fileExists(atPath: file.path), "the photo stays on disk")
    }

    /// The exemption above is only for answers that left before the ingest. Once the server
    /// really deletes the capture (an admin removed it), the next pull, which knew the capture
    /// when it left, must remove the record and its photo, or the store never converges.
    func testCaptureSparedByAnOverlappingPullIsRemovedOnceTheServerDeletesIt() async throws {
        let fake = FakeAPI()
        let api = ParkEveryListAPI(base: fake)
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(
            EventCreate(name: "Spared then deleted", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        ).id
        let file = try ImageStore.write(Data("fictional badge".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let capture = LeadRecord(eventID: eventID, sourceType: "photo", imageLocalPath: file.path)
        context.insert(capture)
        try context.save()

        let spared = await startParkedPull(sync, api, eventID: eventID, call: 1)
        await sync.sync(capture)
        let serverID = try XCTUnwrap(capture.serverLeadID)
        await api.release(call: 1)
        await spared.value
        XCTAssertEqual(try leads(context, eventID: eventID).count, 1, "precondition: the late answer spared it")

        try await fake.deleteLead(serverID)
        let next = await startParkedPull(sync, api, eventID: eventID, call: 2)
        await api.release(call: 2)
        await next.value

        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "a pull that knew the capture proves it deleted")
        XCTAssertFalse(FileManager.default.fileExists(atPath: file.path), "its photo comes off disk with the row")
    }
}
