import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// A ScanmeAPI over the real FakeAPI where every `listLeads` call takes the server's answer at
/// once and then parks until the test releases that call. A pull can then be held in flight while
/// the test makes more calls, and the test can count the reads that reach the server.
private actor ParkEveryListAPI: ScanmeAPI {
    private let base: FakeAPI
    private var listCalls = 0
    private var inFlight = 0
    private var maxInFlight = 0
    private var gateOpen = false
    private var parked: [Int: CheckedContinuation<Void, Never>] = [:]

    init(base: FakeAPI) { self.base = base }

    private var failing: Set<Int> = []

    func listCallCount() -> Int { listCalls }

    /// List call `call` (1-based) throws a network error once released, as when the rep is offline.
    func fail(call: Int) { failing.insert(call) }

    /// The most list calls that were between request and reply at one time.
    func maxInFlightCount() -> Int { maxInFlight }

    /// True once list call `call` (1-based) holds the server's answer and is parked; false if
    /// that does not happen within `timeout`, so a broken build fails instead of hanging.
    func waitUntilParked(call: Int, timeout: Duration = .seconds(5)) async -> Bool {
        let deadline = ContinuousClock.now + timeout
        while parked[call] == nil {
            guard ContinuousClock.now < deadline else { return false }
            try? await Task.sleep(for: .milliseconds(5))
        }
        return true
    }

    func release(call: Int) {
        parked.removeValue(forKey: call)?.resume()
    }

    /// Releases every parked call and lets later calls through at once.
    func openGate() {
        gateOpen = true
        parked.values.forEach { $0.resume() }
        parked.removeAll()
    }

    func listLeads(eventId: UUID) async throws -> LeadListResponse {
        listCalls += 1
        let call = listCalls
        inFlight += 1
        maxInFlight = max(maxInFlight, inFlight)
        defer { inFlight -= 1 }
        let response = try await base.listLeads(eventId: eventId)  // the server answers now
        if !gateOpen {
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                parked[call] = continuation
            }
        }
        try Task.checkCancellation()  // like URLSession: a cancelled request throws
        if failing.contains(call) { throw URLError(.notConnectedToInternet) }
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

/// A read that started later lands first: call 1 parks BEFORE the server reads; call 2 reads at once, then parks.
/// With overlapping pulls the later-started pull was read first (as after a 401 refresh+retry on
/// call 1). With one read per event in flight, call 2 is the rerun and reads after call 1 lands.
private actor ReorderAPI: ScanmeAPI {
    let base: FakeAPI
    private var calls = 0
    private var gates: [Int: CheckedContinuation<Void, Never>] = [:]
    init(base: FakeAPI) { self.base = base }
    func waitParked(_ n: Int, timeout: Duration = .seconds(5)) async -> Bool {
        let deadline = ContinuousClock.now + timeout
        while gates[n] == nil {
            guard ContinuousClock.now < deadline else { return false }
            try? await Task.sleep(for: .milliseconds(5))
        }
        return true
    }
    func release(_ n: Int) { gates.removeValue(forKey: n)?.resume() }
    private func park(_ n: Int) async {
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            gates[n] = c
        }
    }
    func listLeads(eventId: UUID) async throws -> LeadListResponse {
        calls += 1
        let n = calls
        if n == 1 { await park(1); return try await base.listLeads(eventId: eventId) }
        let r = try await base.listLeads(eventId: eventId)
        await park(n)
        return r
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
/// after opening an event (PR #131), and pull to refresh can land on either. `SyncService` keeps
/// one server read per event in flight; a call made meanwhile joins it and gets one more read.
/// These pin that rule and the store it leaves behind.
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

    private struct NotParked: Error {}

    /// Set by a caller when its `pullLeads` returns.
    private final class Returned { var value = false }

    private func leads(_ context: ModelContext, eventID: UUID) throws -> [LeadRecord] {
        try context.fetch(FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.eventID == eventID }))
    }

    private func makeEvent(_ api: ParkEveryListAPI, _ name: String) async throws -> UUID {
        try await api.createEvent(EventCreate(name: name, timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")).id
    }

    /// Fails the test (instead of hanging it) when list call `call` never reaches the server.
    private func expectParked(
        _ api: ParkEveryListAPI, call: Int, file: StaticString = #filePath, line: UInt = #line
    ) async throws {
        guard await api.waitUntilParked(call: call) else {
            XCTFail("list call \(call) never reached the server", file: file, line: line)
            throw NotParked()
        }
    }

    /// Lets tasks just started reach `pullLeads`. A call that joins a running pull sends nothing,
    /// so the API cannot signal that it arrived.
    private func letCallersArrive() async throws {
        try await Task.sleep(for: .milliseconds(100))
    }

    /// Runs pull `call` to the server and parks it there.
    private func startParkedPull(
        _ sync: SyncService, _ api: ParkEveryListAPI, eventID: UUID, call: Int
    ) async throws -> Task<Void, Never> {
        let pull = Task { await sync.pullLeads(eventID: eventID) }
        try await expectParked(api, call: call)
        return pull
    }

    // MARK: - Single flight

    /// (a) The lead list and pull to refresh call while the event screen's read is parked. None
    /// of them may send a read of its own beside it.
    func testASecondCallWhileAPullIsParkedIssuesNoConcurrentRead() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let sync = SyncService(api: api, context: container.mainContext)
        let eventID = try await makeEvent(api, "No overlap")

        let first = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let joiners = (0..<3).map { _ in Task { await sync.pullLeads(eventID: eventID) } }
        try await letCallersArrive()
        let whileParked = await api.listCallCount()
        XCTAssertEqual(whileParked, 1, "no read leaves while the first one is in flight")

        await api.openGate()
        await first.value
        for joiner in joiners { await joiner.value }
        let maxInFlight = await api.maxInFlightCount()
        XCTAssertEqual(maxInFlight, 1, "reads for one event never overlap")
    }

    /// (b) However many calls come in while the read is parked, exactly one more read follows it.
    /// Once every caller is back, the next call starts a fresh pull with its own read.
    func testExactlyOneRerunFollowsHoweverManyCallsCameInMidFlight() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .vanishes))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "One rerun")

        let first = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let joiners = (0..<5).map { _ in Task { await sync.pullLeads(eventID: eventID) } }
        try await letCallersArrive()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        await api.release(call: 2)
        await first.value
        let calls = await api.listCallCount()
        XCTAssertEqual(calls, 2, "one rerun for all five callers, not one each")

        await api.openGate()
        for joiner in joiners { await joiner.value }
        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "the rerun's newer answer has the last word")

        await sync.pullLeads(eventID: eventID)  // idle again: a new call reads again
        let afterIdle = await api.listCallCount()
        XCTAssertEqual(afterIdle, 3)
    }

    /// (c) Pull to refresh while the event screen's read is parked must not return with that
    /// older answer: it returns only once the rerun, which left after the call, is applied.
    func testTheSecondCallerReturnsOnlyAfterTheRerunIsApplied() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .vanishes))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Waits for rerun")

        let first = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let returned = Returned()
        let refresh = Task {
            await sync.pullLeads(eventID: eventID)
            returned.value = true
            return (try? self.leads(context, eventID: eventID).compactMap(\.firstName)) ?? ["fetch failed"]
        }
        try await letCallersArrive()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        XCTAssertEqual(try leads(context, eventID: eventID).compactMap(\.firstName), ["Grace"], "read 1 applied first")
        XCTAssertFalse(returned.value, "the second caller still waits for the rerun")

        await api.release(call: 2)
        let seen = await refresh.value
        XCTAssertEqual(seen, [], "it returns with the rerun's answer (the teammate deleted the lead) applied")
        await first.value
    }

    /// A call that arrives while the rerun is parked gets a read of its own after it: the loop
    /// checks again after every read.
    func testACallDuringTheRerunGetsOneMoreRead() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .vanishesAfter(2)))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Three callers")

        let first = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let second = Task { await sync.pullLeads(eventID: eventID) }
        try await letCallersArrive()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        let third = Task {
            await sync.pullLeads(eventID: eventID)
            return (try? self.leads(context, eventID: eventID).count) ?? -1
        }
        try await letCallersArrive()
        await api.release(call: 2)
        try await expectParked(api, call: 3)
        XCTAssertEqual(try leads(context, eventID: eventID).compactMap(\.firstName), ["Grace"], "read 2 still held the lead")
        await api.release(call: 3)

        let seen = await third.value
        XCTAssertEqual(seen, 0, "the third caller returns with read 3 (lead gone) applied")
        await first.value
        await second.value
        let calls = await api.listCallCount()
        XCTAssertEqual(calls, 3)
    }

    /// The event screen's task ends (the rep navigates away) while its read is parked and the
    /// lead list waits on it. The shared read must still land for the lead list.
    func testCancellingOneCallerDoesNotCancelTheSharedPull() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Cancelled caller")

        let eventScreen = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let leadList = Task { await sync.pullLeads(eventID: eventID) }
        try await letCallersArrive()
        eventScreen.cancel()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        XCTAssertEqual(try leads(context, eventID: eventID).compactMap(\.firstName), ["Grace"], "read 1 landed")
        await api.release(call: 2)
        await leadList.value
        await eventScreen.value

        XCTAssertEqual(try leads(context, eventID: eventID).compactMap(\.firstName), ["Grace"])
        let calls = await api.listCallCount()
        XCTAssertEqual(calls, 2)
    }

    /// (f) Sign-out wipes the device while a read is parked and another call waits on it, and the
    /// next account signs in before the old read lands. The old answer inserts nothing, and the
    /// rerun the old session asked for does not run.
    func testWipeMidFlightInsertsNothingAndRunsNoRerun() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Wiped")

        let first = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let second = Task { await sync.pullLeads(eventID: eventID) }
        try await letCallersArrive()
        XCTAssertTrue(sync.wipeLocalData())
        sync.unseal()
        await api.release(call: 1)
        let rerun = await api.waitUntilParked(call: 2, timeout: .milliseconds(500))
        XCTAssertFalse(rerun, "no rerun after the wipe")

        await api.openGate()
        await first.value
        await second.value
        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "nothing lands on the next account's device")
        let calls = await api.listCallCount()
        XCTAssertEqual(calls, 1)
    }

    // MARK: - What the store ends with

    /// (d) The teammate deleted their lead between the two server reads. The first answer (with
    /// the lead) lands, then the rerun's complete answer (without it). The device must end where
    /// the server is: no lead.
    func testOlderAnswerLandingFirstDoesNotOutliveTheNewerCompleteAnswer() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .vanishes))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "In order")

        let older = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let newer = Task { await sync.pullLeads(eventID: eventID) }
        try await letCallersArrive()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        await api.release(call: 2)
        await older.value
        await newer.value

        XCTAssertEqual(
            try leads(context, eventID: eventID).compactMap(\.firstName), [],
            "the newer complete answer says the teammate's lead is gone; At a glance must not count it"
        )
    }

    /// Both answers hold the teammate's lead: the first creates it, the rerun must update that
    /// record, not insert a second copy.
    func testTwoInOrderAnswersWithTheSameLeadStoreItOnce() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Same lead")

        let older = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let newer = Task { await sync.pullLeads(eventID: eventID) }
        try await letCallersArrive()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        await api.release(call: 2)
        await older.value
        await newer.value

        let stored = try leads(context, eventID: eventID)
        XCTAssertEqual(stored.count, 1, "Captured = 1, not 2")
        XCTAssertEqual(stored.first?.firstName, "Grace")
        XCTAssertEqual(Set(stored.compactMap(\.serverLeadID)).count, 1)
    }

    // MARK: - The rep's own capture

    /// The rep's photo capture is ingested while a pull is parked with a server read taken before
    /// the ingest, and a second call waits on that pull. The parked complete answer cannot prove
    /// the capture deleted, and the rerun reads after the ingest, so the capture and its photo
    /// stay.
    func testCaptureIngestedWhileAPullIsParkedSurvivesItsAnswerAndTheRerun() async throws {
        let api = ParkEveryListAPI(base: FakeAPI())
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Own capture")
        let file = try ImageStore.write(Data("fictional badge".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let capture = LeadRecord(eventID: eventID, sourceType: "photo", imageLocalPath: file.path)
        context.insert(capture)
        try context.save()

        let older = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let newer = Task { await sync.pullLeads(eventID: eventID) }
        try await letCallersArrive()
        await sync.sync(capture)  // the ingest lands after the parked server read
        XCTAssertNotNil(capture.serverLeadID)
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        await api.release(call: 2)
        await older.value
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
        let eventID = try await makeEvent(api, "Spared then deleted")
        let file = try ImageStore.write(Data("fictional badge".utf8), name: "test-\(UUID()).jpg")
        defer { ImageStore.delete(path: file.path) }
        let capture = LeadRecord(eventID: eventID, sourceType: "photo", imageLocalPath: file.path)
        context.insert(capture)
        try context.save()

        let spared = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        await sync.sync(capture)
        let serverID = try XCTUnwrap(capture.serverLeadID)
        await api.release(call: 1)
        await spared.value
        XCTAssertEqual(try leads(context, eventID: eventID).count, 1, "precondition: the late answer spared it")

        try await fake.deleteLead(serverID)
        let next = try await startParkedPull(sync, api, eventID: eventID, call: 2)
        await api.release(call: 2)
        await next.value

        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "a pull that knew the capture proves it deleted")
        XCTAssertFalse(FileManager.default.fileExists(atPath: file.path), "its photo comes off disk with the row")
    }

    // MARK: - Single flight edges (acceptance-gate tester coverage, PR #8)

    /// Between a wipe and the next sign-in the device is sealed: a pull sends no read and leaves
    /// no running pull behind for later calls to wait on.
    func testPullWhileSealedSendsNoReadAndLeavesNothingRunning() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        await api.openGate()
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Sealed")

        XCTAssertTrue(sync.wipeLocalData())
        await sync.pullLeads(eventID: eventID)
        let whileSealed = await api.listCallCount()
        XCTAssertEqual(whileSealed, 0, "a sealed device asks the server nothing")

        sync.unseal()
        await sync.pullLeads(eventID: eventID)
        let afterUnseal = await api.listCallCount()
        XCTAssertEqual(afterUnseal, 1, "the next account's first pull reads")
        XCTAssertEqual(try leads(context, eventID: eventID).compactMap(\.firstName), ["Grace"])
    }

    /// The old account's read is still parked when the next account signs in and opens the same
    /// event. That call joins the stale pull, so it must still get a read of its own that applies
    /// under the new session: returning with the dropped stale answer would leave the screen empty.
    func testNextAccountsCallDuringAStaleReadGetsItsOwnRead() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Stale read")

        let stale = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        XCTAssertTrue(sync.wipeLocalData())
        sync.unseal()
        let returned = Returned()
        let nextAccount = Task {
            await sync.pullLeads(eventID: eventID)
            returned.value = true
            return (try? self.leads(context, eventID: eventID).compactMap(\.firstName)) ?? ["fetch failed"]
        }
        try await letCallersArrive()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "the stale answer inserts nothing")
        XCTAssertFalse(returned.value, "the new account's call waits for its own read")

        await api.release(call: 2)
        let seen = await nextAccount.value
        await stale.value
        XCTAssertEqual(seen, ["Grace"], "it returns with a read made for the new session applied")
    }

    /// The running read fails (offline) while another call waits on it. The waiting caller still
    /// gets the read it asked for, and that read's answer lands.
    func testAJoinerStillGetsItsReadWhenTheRunningReadFails() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        await api.fail(call: 1)
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "First read fails")

        let first = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let joiner = Task {
            await sync.pullLeads(eventID: eventID)
            return (try? self.leads(context, eventID: eventID).compactMap(\.firstName)) ?? ["fetch failed"]
        }
        try await letCallersArrive()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        XCTAssertEqual(try leads(context, eventID: eventID).count, 0, "the failed read changed nothing")
        await api.release(call: 2)

        let seen = await joiner.value
        await first.value
        XCTAssertEqual(seen, ["Grace"])
    }

    /// A failed read that nobody joined is not retried in a loop: one call, one read.
    func testAFailedReadNobodyJoinedIsNotRetried() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        await api.fail(call: 1)
        await api.openGate()
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "No retry loop")

        await sync.pullLeads(eventID: eventID)
        let calls = await api.listCallCount()
        XCTAssertEqual(calls, 1)
        XCTAssertEqual(try leads(context, eventID: eventID).count, 0)

        await sync.pullLeads(eventID: eventID)  // the next call reads again
        let afterNext = await api.listCallCount()
        XCTAssertEqual(afterNext, 2)
        XCTAssertEqual(try leads(context, eventID: eventID).compactMap(\.firstName), ["Grace"])
    }

    /// Single flight is per event: a parked read for one event must not hold back another
    /// event's pull (the rep switches events while the first one's read is slow).
    func testAParkedReadForOneEventDoesNotBlockAnotherEvent() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let slowEvent = try await makeEvent(api, "Slow")
        let otherEvent = try await makeEvent(api, "Other")

        let slow = try await startParkedPull(sync, api, eventID: slowEvent, call: 1)
        let other = try await startParkedPull(sync, api, eventID: otherEvent, call: 2)
        await api.release(call: 2)
        await other.value
        XCTAssertEqual(try leads(context, eventID: otherEvent).compactMap(\.firstName), ["Grace"],
                       "the other event's pull finished while the slow read was still parked")
        XCTAssertEqual(try leads(context, eventID: slowEvent).count, 0)

        await api.release(call: 1)
        await slow.value
        XCTAssertEqual(try leads(context, eventID: slowEvent).compactMap(\.firstName), ["Grace"])
        let calls = await api.listCallCount()
        XCTAssertEqual(calls, 2, "no rerun: nobody joined either pull")
    }

    /// Every caller's task is cancelled while the shared read is parked (the rep left both
    /// screens). The read still finishes, and the event is free again: the next call reads.
    func testCancellingEveryCallerStillFreesTheEventForTheNextPull() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "All cancelled")

        let first = try await startParkedPull(sync, api, eventID: eventID, call: 1)
        let joiner = Task { await sync.pullLeads(eventID: eventID) }
        try await letCallersArrive()
        first.cancel()
        joiner.cancel()
        await api.release(call: 1)
        try await expectParked(api, call: 2)
        await api.release(call: 2)
        await first.value
        await joiner.value
        XCTAssertEqual(try leads(context, eventID: eventID).compactMap(\.firstName), ["Grace"])

        await api.openGate()
        await sync.pullLeads(eventID: eventID)
        let calls = await api.listCallCount()
        XCTAssertEqual(calls, 3, "the event's pull slot was released")
        XCTAssertEqual(try leads(context, eventID: eventID).count, 1, "Captured = 1 after three reads")
    }

    /// Many callers at once with no parking: reads never overlap, every caller returns, there is
    /// never more than one read per caller, and the store holds the lead once.
    func testABurstOfCallersNeverOverlapsReads() async throws {
        let api = ParkEveryListAPI(base: FakeAPI(teammate: .present))
        await api.openGate()
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await makeEvent(api, "Burst")

        let callers = 200
        await withTaskGroup(of: Void.self) { group in
            for _ in 0..<callers { group.addTask { await sync.pullLeads(eventID: eventID) } }
        }
        let maxInFlight = await api.maxInFlightCount()
        let calls = await api.listCallCount()
        XCTAssertEqual(maxInFlight, 1, "reads for one event never overlap")
        XCTAssertGreaterThanOrEqual(calls, 1)
        XCTAssertLessThanOrEqual(calls, callers, "at most one read per caller")
        XCTAssertEqual(try leads(context, eventID: eventID).count, 1)

        await sync.pullLeads(eventID: eventID)
        let afterBurst = await api.listCallCount()
        XCTAssertEqual(afterBurst, calls + 1, "the burst left no running pull behind")
    }

    func testALaterStartedReadLandingFirstKeepsTheLiveLead() async throws {
        let fake = FakeAPI()
        let api = ReorderAPI(base: fake)
        let context = container.mainContext
        let sync = SyncService(api: api, context: context)
        let eventID = try await api.createEvent(EventCreate(name: "R", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")).id
        let p1 = Task { await sync.pullLeads(eventID: eventID) }
        let firstParked = await api.waitParked(1)
        XCTAssertTrue(firstParked)
        let p2 = Task { await sync.pullLeads(eventID: eventID) }  // joins P1; sends no read yet
        _ = try await fake.ingestLead(eventId: eventID, lead: LeadRecord(eventID: eventID, firstName: "Tess").toLeadCreate())
        await api.release(1)                          // P1 read now: has Tess; lands first
        let rerunParked = await api.waitParked(2)     // the rerun for P2 reads after P1 landed
        XCTAssertTrue(rerunParked)
        await api.release(2); await p1.value; await p2.value
        let onServer = try await fake.listLeads(eventId: eventID).count
        let local = try context.fetch(FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.eventID == eventID })).count
        XCTAssertEqual(onServer, 1)
        XCTAssertEqual(local, 1, "the server holds Tess, so the device must too")
    }
}
