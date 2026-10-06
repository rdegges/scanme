import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// A ScanmeAPI over the real FakeAPI whose `listLeads` can (a) take the server's answer first and
/// park before returning it, so a pull stays in flight while the test calls again, or (b) fail
/// like a booth with no signal or a view whose task was cancelled.
private actor PullControlAPI: ScanmeAPI {
    enum Mode: Sendable {
        case passThrough, parkFirstResponse, parkFirstIngestResponse, fail(any Error & Sendable)
        /// The first list call parks with the server's answer; every later one fails.
        case parkFirstResponseThenFail(any Error & Sendable)
    }

    private let base: FakeAPI
    private let mode: Mode
    private var listCalls = 0
    private var ingestCalls = 0
    private var arrived = false
    private var arrivalWaiters: [CheckedContinuation<Void, Never>] = []
    private var parked: CheckedContinuation<Void, Never>?

    init(base: FakeAPI, mode: Mode) {
        self.base = base
        self.mode = mode
    }

    func listLeadsCallCount() -> Int { listCalls }

    func ingestCallCount() -> Int { ingestCalls }

    func waitUntilFirstResponseIsParked() async {
        if arrived { return }
        await withCheckedContinuation { arrivalWaiters.append($0) }
    }

    func release() {
        parked?.resume()
        parked = nil
    }

    private func parkHere() async {
        arrived = true
        let waiters = arrivalWaiters
        arrivalWaiters = []
        for waiter in waiters { waiter.resume() }
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            parked = continuation
        }
    }

    func listLeads(eventId: UUID) async throws -> LeadListResponse {
        listCalls += 1
        switch mode {
        case .passThrough, .parkFirstIngestResponse:
            return try await base.listLeads(eventId: eventId)
        case .fail(let error):
            throw error
        case .parkFirstResponse:
            // The server answers now; the answer reaches the app later (a slow network leg).
            let response = try await base.listLeads(eventId: eventId)
            guard listCalls == 1 else { return response }
            await parkHere()
            return response
        case .parkFirstResponseThenFail(let error):
            guard listCalls == 1 else { throw error }
            let response = try await base.listLeads(eventId: eventId)
            await parkHere()
            return response
        }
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
        ingestCalls += 1
        // The server stores the lead now; the reply reaches the app later.
        let accepted = try await base.ingestLead(eventId: eventId, lead: lead)
        if case .parkFirstIngestResponse = mode, ingestCalls == 1 { await parkHere() }
        return accepted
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

/// The event screen now pulls the event's leads on every appear (PR #131), alongside the lead
/// list's own pull and the capture flow's send. These pin the `SyncService.pullLeads` behavior
/// that arrangement leans on: overlapping pulls, failed or cancelled pulls, and a pull that lands
/// while the rep's own capture is still being sent.
@MainActor
final class EventScreenPullTests: XCTestCase {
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

    private func makeEvent(_ api: any ScanmeAPI, _ name: String) async throws -> UUID {
        try await api.createEvent(EventCreate(name: name, timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")).id
    }

    /// The event screen's pull is in flight with a snapshot that still holds the teammate's lead;
    /// the rep opens Leads. The lead list's pull sends no read beside it: it waits, and its own
    /// read (the teammate deleted the lead) lands after the old one, so the lead does not stay.
    func testLeadListPullDuringTheEventScreensPullWaitsAndReadsAgain() async throws {
        let api = PullControlAPI(base: FakeAPI(teammate: .vanishes), mode: .parkFirstResponse)
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Overlap")

        let eventScreenPull = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitUntilFirstResponseIsParked()
        let leadListPull = Task {
            await sync.pullLeads(eventID: eventID)
            return (try? self.leads(context, eventID: eventID).count) ?? -1
        }
        try await Task.sleep(for: .milliseconds(100))  // the lead list's call arrives
        let whileParked = await api.listLeadsCallCount()
        XCTAssertEqual(whileParked, 1, "no second read while the first is in flight")

        await api.release()
        let seen = await leadListPull.value
        await eventScreenPull.value

        XCTAssertEqual(seen, 0, "the lead list returns with its own, newer read applied")
        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "the older read must not leave a deleted lead")
        let calls = await api.listLeadsCallCount()
        XCTAssertEqual(calls, 2)
    }

    /// The event screen's pull is in flight with the teammate's lead; the lead list's call joins
    /// it, and the rerun it asked for fails (offline, or cancelled). Reads for one event no
    /// longer overlap, so a newer failed read can only follow the good one: it changes nothing,
    /// and the lead the first read brought in stays.
    func testFailedRerunChangesNothingAndTheFirstAnswerStands() async throws {
        let api = PullControlAPI(base: FakeAPI(teammate: .present), mode: .parkFirstResponseThenFail(CancellationError()))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Cancelled")

        let eventScreenPull = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitUntilFirstResponseIsParked()
        let leadListPull = Task { await sync.pullLeads(eventID: eventID) }  // its rerun will fail
        try await Task.sleep(for: .milliseconds(100))  // the lead list's call arrives

        await api.release()
        await leadListPull.value
        await eventScreenPull.value

        let stored = try leads(context, eventID: eventID)
        XCTAssertEqual(stored.count, 1, "Captured = 1: the older pull's teammate lead lands")
        XCTAssertEqual(stored.first?.firstName, "Grace")
        let calls = await api.listLeadsCallCount()
        XCTAssertEqual(calls, 2)
    }

    /// The event screen's pull leaves before the rep's photo capture reaches the server, so its
    /// complete snapshot lacks the capture. The capture's ingest lands first and gives the record
    /// a server id; the late snapshot cannot prove that lead was deleted, so it must not remove
    /// the record or its photo.
    func testPullSnapshotTakenBeforeTheCapturesIngestDoesNotRemoveIt() async throws {
        let fake = FakeAPI()
        let api = PullControlAPI(base: fake, mode: .parkFirstResponse)
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Own photo")
        let file = try ImageStore.write(Data("fictional badge".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let capture = LeadRecord(eventID: eventID, sourceType: "photo", imageLocalPath: file.path)
        context.insert(capture)
        try context.save()

        let eventScreenPull = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitUntilFirstResponseIsParked()  // the server's answer holds no lead
        await sync.sync(capture)                     // CaptureView's save: the ingest lands
        XCTAssertEqual(capture.status, .synced)
        XCTAssertNotNil(capture.serverLeadID)

        await api.release()
        await eventScreenPull.value

        let stored = try leads(context, eventID: eventID)
        XCTAssertEqual(stored.count, 1, "the rep's capture is still on the device")
        XCTAssertEqual(stored.first?.clientUUID, capture.clientUUID)
        XCTAssertEqual(stored.first?.status, .synced)
        XCTAssertEqual(stored.first?.imageLocalPath, file.path)
        XCTAssertTrue(FileManager.default.fileExists(atPath: file.path), "the photo stays on disk")
    }

    /// Control for the overlap test: the same parked snapshot, with no newer pull, does land.
    /// Without it the test above could pass because the parked response is never applied at all.
    func testParkedPullStillAppliesWhenNoNewerPullStarted() async throws {
        let api = PullControlAPI(base: FakeAPI(teammate: .vanishes), mode: .parkFirstResponse)
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "No overlap")

        let pull = Task { await sync.pullLeads(eventID: eventID) }
        await api.waitUntilFirstResponseIsParked()
        await api.release()
        await pull.value

        let stored = try leads(context, eventID: eventID)
        XCTAssertEqual(stored.count, 1)
        XCTAssertEqual(stored.first?.firstName, "Grace")
        XCTAssertEqual(stored.first?.hotFlag, true)
    }

    /// Offline at the booth (or the event screen's task cancelled by navigating away): the pull
    /// fails and every lead this phone holds, synced or not, is still there to count.
    func testFailedOrCancelledPullKeepsEveryLocalLead() async throws {
        let failures: [(String, any Error & Sendable)] = [
            ("offline", URLError(.notConnectedToInternet)),
            ("timed out", URLError(.timedOut)),
            ("cancelled", CancellationError()),
            ("server error", APIError(status: 503, message: "server unavailable")),
        ]
        for (label, failure) in failures {
            let fake = FakeAPI()
            let api = PullControlAPI(base: fake, mode: .fail(failure))
            // A fresh store per case; the local keeps its container alive until the case ends.
            let store = try ModelContainer(
                for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true)
            )
            let context = store.mainContext
            let sync = SyncService(api: api, context: context)
            let eventID = try await makeEvent(api, "Offline \(label)")

            let synced = LeadRecord(eventID: eventID, firstName: "Synced", hotFlag: true)
            context.insert(synced)
            let accepted = try await fake.ingestLead(eventId: eventID, lead: synced.toLeadCreate())
            synced.serverLeadID = accepted.id
            synced.status = .synced
            context.insert(LeadRecord(eventID: eventID, firstName: "Unsynced"))
            try context.save()

            await sync.pullLeads(eventID: eventID)

            let names = try leads(context, eventID: eventID).compactMap(\.firstName).sorted()
            XCTAssertEqual(names, ["Synced", "Unsynced"], "\(label): a failed pull changes nothing")
            XCTAssertEqual(synced.status, .synced, label)
            XCTAssertEqual(synced.hotFlag, true, label)
        }
    }

    /// The rep saves a capture and lands back on the event screen, whose pull can return before the
    /// ingest response does: the server already holds the lead, the device does not know its server
    /// id yet. The pull must adopt the capture, not add a second copy, and the late send must not
    /// add one either: At a glance counts one lead.
    func testPullDuringTheCapturesOwnSendCountsTheLeadOnce() async throws {
        let fake = FakeAPI()
        let api = PullControlAPI(base: fake, mode: .parkFirstIngestResponse)
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Own capture")

        let capture = LeadRecord(eventID: eventID, firstName: "Ada", lastName: "Lovelace", company: "Engines")
        context.insert(capture)
        try context.save()
        let send = Task { await sync.sync(capture) }  // CaptureView's save
        await api.waitUntilFirstResponseIsParked()     // the server has it; the reply is in flight
        XCTAssertNil(capture.serverLeadID)

        await sync.pullLeads(eventID: eventID)         // the event screen appears again and pulls
        XCTAssertEqual(try leads(context, eventID: eventID).count, 1,
                       "the pull adopts the in-flight capture instead of duplicating it")

        await api.release()
        await send.value

        let stored = try leads(context, eventID: eventID)
        XCTAssertEqual(stored.count, 1, "the late ingest reply does not add a second copy")
        XCTAssertEqual(stored.first?.clientUUID, capture.clientUUID)
        XCTAssertEqual(capture.status, .synced)
        XCTAssertNotNil(capture.serverLeadID)
        let onServer = try await fake.listLeads(eventId: eventID)
        XCTAssertEqual(onServer.count, 1)
        XCTAssertEqual(onServer.leads.first?.id, capture.serverLeadID, "the device points at the server's lead")
        let ingests = await api.ingestCallCount()
        XCTAssertEqual(ingests, 1, "no re-send: the lead went up once")
    }

    /// A capture whose ingest has not reached the server yet is absent from a complete pull; it
    /// is unsynced, so it stays (and still counts) next to the teammate's lead the pull brings in.
    func testCompletePullKeepsAnUnsentCaptureBesideTheTeammatesLead() async throws {
        let fake = FakeAPI(teammate: .present)
        let context = container.mainContext
        let sync = SyncService(api: fake, context: context)
        let eventID = try await makeEvent(fake, "Unsent capture")
        context.insert(LeadRecord(eventID: eventID, firstName: "Ada"))
        try context.save()

        await sync.pullLeads(eventID: eventID)
        await sync.pullLeads(eventID: eventID)  // the screen appearing again pulls again

        let names = try leads(context, eventID: eventID).compactMap(\.firstName).sorted()
        XCTAssertEqual(names, ["Ada", "Grace"], "repeat pulls neither drop the unsent capture nor duplicate the teammate")
    }
}
