import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// A ScanmeAPI that parks one chosen call until the test releases it, so a response can be made to
/// land *after* a sign-out wipe. Everything else is the real FakeAPI, so the lead being fetched is a
/// genuine extracted photo lead (canned "Ada") — a merge that wrongly runs is visible in the record.
private actor LateResponseAPI: ScanmeAPI {
    enum Gate: Sendable { case lead, extractionStatus, listLeads, patchLead }

    private let base: FakeAPI
    private let gate: Gate
    private var arrived = false
    private var released = false
    private var arrivalWaiters: [CheckedContinuation<Void, Never>] = []
    private var parked: CheckedContinuation<Void, Never>?

    init(base: FakeAPI = FakeAPI(), gate: Gate) {
        self.base = base
        self.gate = gate
    }

    /// Suspends the caller until the gated request has been entered and is parked mid-flight.
    func waitUntilCallArrives() async {
        if arrived { return }
        await withCheckedContinuation { arrivalWaiters.append($0) }
    }

    /// Arm the gate again for a second parked call in the same test.
    func reopenGate() {
        arrived = false
        released = false
    }

    /// Let the parked response come back.
    func release() {
        released = true
        parked?.resume()
        parked = nil
    }

    private func park(_ which: Gate) async {
        guard which == gate else { return }
        arrived = true
        let waiters = arrivalWaiters
        arrivalWaiters = []
        for waiter in waiters { waiter.resume() }
        guard !released else { return }
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            parked = continuation
        }
    }

    // The two gated calls.
    func lead(_ id: UUID) async throws -> LeadOut {
        await park(.lead)
        return try await base.lead(id)
    }

    func extractionStatus(leadId: UUID) async throws -> ExtractionStatusOut {
        await park(.extractionStatus)
        return try await base.extractionStatus(leadId: leadId)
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
    func listLeads(eventId: UUID) async throws -> LeadListResponse {
        await park(.listLeads)
        return try await base.listLeads(eventId: eventId)
    }
    func leadImage(_ id: UUID) async throws -> Data { try await base.leadImage(id) }
    func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut {
        await park(.patchLead)
        return try await base.patchLead(id, patch)
    }
    func deleteLead(_ id: UUID) async throws { try await base.deleteLead(id) }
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

/// A sync response that comes back after the rep signed out (or after a different account took the
/// phone) must never be written to the device. The awaits inside SyncService are exactly where the
/// sign-out wipe can interleave, so these tests park the response at each await and wipe in between.
@MainActor
final class SyncSealedSessionTests: XCTestCase {
    /// Held for the test's lifetime: a `ModelContext` whose container has been released takes the
    /// process down on the first fetch.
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

    private func makeContext() throws -> ModelContext {
        container.mainContext
    }

    /// A synced photo lead the server can still return extracted fields for.
    private func seedSyncedPhotoLead(
        api: LateResponseAPI, context: ModelContext
    ) async throws -> (record: LeadRecord, eventID: UUID) {
        let event = try await api.createEvent(
            EventCreate(name: "Sealed session", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        )
        let record = LeadRecord(eventID: event.id, sourceType: "photo")
        record.imageObjectKey = "synthetic/badge.jpg"
        context.insert(record)
        let accepted = try await api.ingestLead(eventId: event.id, lead: record.toLeadCreate())
        record.serverLeadID = accepted.id
        record.status = .synced
        record.extractionState = .pending
        try context.save()
        return (record, event.id)
    }

    private func leadCount(_ context: ModelContext) throws -> Int {
        try context.fetchCount(FetchDescriptor<LeadRecord>())
    }

    /// Control: the same parked response, with no sign-out, must merge. Without this the three
    /// negative tests below could pass because the harness never reaches the merge at all.
    func testLateLeadResponseStillMergesWhenTheSessionIsIntact() async throws {
        let api = LateResponseAPI(gate: .lead)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let (record, _) = try await seedSyncedPhotoLead(api: api, context: context)

        let refresh = Task { await sync.refreshFromServer(record) }
        await api.waitUntilCallArrives()
        await api.release()
        await refresh.value

        XCTAssertEqual(record.firstName, "Ada", "the extraction must fill an empty field on a live session")
        XCTAssertEqual(record.extractionState, .done)
        XCTAssertEqual(try leadCount(context), 1)
    }

    func testRefreshResponseArrivingAfterSignOutIsDiscarded() async throws {
        let api = LateResponseAPI(gate: .lead)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let (record, _) = try await seedSyncedPhotoLead(api: api, context: context)

        let refresh = Task { await sync.refreshFromServer(record) }
        await api.waitUntilCallArrives()
        // The rep signs out while the fetch is in flight.
        XCTAssertTrue(sync.wipeLocalData())
        await api.release()
        await refresh.value

        XCTAssertEqual(try leadCount(context), 0, "a late response must not put a wiped lead back")
        XCTAssertFalse(context.hasChanges, "a late response must not leave unsaved writes on a wiped store")
        XCTAssertNil(record.firstName, "the wiped record must not be filled from the late response")
    }

    /// The real sign-out path: `claimDevice` wipes and then immediately `unseal()`s for the account
    /// signing in, so by the time the previous account's response lands the service is unsealed
    /// again. Only the per-record check can stop the write here.
    func testRefreshResponseArrivingAfterAnotherAccountSignsInIsDiscarded() async throws {
        let api = LateResponseAPI(gate: .lead)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let (record, _) = try await seedSyncedPhotoLead(api: api, context: context)

        let refresh = Task { await sync.refreshFromServer(record) }
        await api.waitUntilCallArrives()
        XCTAssertTrue(sync.wipeLocalData())
        sync.unseal()  // a different account claims the phone
        await api.release()
        await refresh.value

        XCTAssertEqual(try leadCount(context), 0, "the previous account's lead must not land in this account's store")
        XCTAssertFalse(context.hasChanges)
        XCTAssertNil(record.firstName)
    }

    /// The post-capture extraction poll: same hazard, one await deeper.
    func testExtractionPollResponseArrivingAfterSignOutIsDiscarded() async throws {
        let api = LateResponseAPI(gate: .lead)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let event = try await api.createEvent(
            EventCreate(name: "Capture then sign out", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        )
        let record = LeadRecord(eventID: event.id, sourceType: "photo")
        record.imageObjectKey = "synthetic/badge.jpg"
        context.insert(record)
        try context.save()

        // sync() ingests, sees extraction pending, and polls; the lead fetch parks mid-poll.
        let capture = Task { await sync.sync(record) }
        await api.waitUntilCallArrives()
        XCTAssertTrue(sync.wipeLocalData())
        await api.release()
        await capture.value

        XCTAssertEqual(try leadCount(context), 0, "a late extraction result must not re-create the lead")
        XCTAssertFalse(context.hasChanges)
        XCTAssertNil(record.firstName)
        let stillOnServer = try await api.listLeads(eventId: event.id)
        XCTAssertEqual(stillOnServer.count, 1, "the wipe is device-only; the server keeps the lead")
    }

    /// The status poll itself parks: the guard at the top of each poll iteration has to stop the
    /// loop, otherwise it keeps polling (and writing) for an account that is gone.
    func testExtractionStatusResponseArrivingAfterSignOutIsDiscarded() async throws {
        let api = LateResponseAPI(gate: .extractionStatus)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let event = try await api.createEvent(
            EventCreate(name: "Status parked", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        )
        let record = LeadRecord(eventID: event.id, sourceType: "photo")
        record.imageObjectKey = "synthetic/badge.jpg"
        context.insert(record)
        try context.save()

        let capture = Task { await sync.sync(record) }
        await api.waitUntilCallArrives()
        XCTAssertTrue(sync.wipeLocalData())
        await api.release()
        await capture.value

        XCTAssertEqual(try leadCount(context), 0)
        XCTAssertFalse(context.hasChanges)
        XCTAssertNil(record.firstName)
    }

    /// `syncPending` must not start sending for a signed-out device at all.
    func testSyncPendingDoesNothingWhileSealed() async throws {
        let api = LateResponseAPI(gate: .lead)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let event = try await api.createEvent(
            EventCreate(name: "Sealed queue", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        )
        let record = LeadRecord(eventID: event.id, firstName: "Ada")
        context.insert(record)
        try context.save()
        XCTAssertTrue(sync.wipeLocalData())

        await sync.syncPending()

        let onServer = try await api.listLeads(eventId: event.id)
        XCTAssertEqual(onServer.count, 0, "a wiped device must not upload the previous account's queue")
        XCTAssertEqual(try leadCount(context), 0)
    }

    /// `pullLeads` guards its write-back with the pull generation rather than `sealed`; a wipe has
    /// to invalidate an in-flight pull the same way, or a teammate's leads land on a signed-out phone.
    func testPullResponseArrivingAfterSignOutInsertsNothing() async throws {
        let api = LateResponseAPI(base: FakeAPI(teammate: .present), gate: .listLeads)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let event = try await api.createEvent(
            EventCreate(name: "Pull parked", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        )

        let pull = Task { await sync.pullLeads(eventID: event.id) }
        await api.waitUntilCallArrives()
        XCTAssertTrue(sync.wipeLocalData())
        sync.unseal()  // the next account is already signed in when the old response lands
        await api.release()
        await pull.value

        XCTAssertEqual(try leadCount(context), 0, "a late pull must not seed the next account's device")
        XCTAssertFalse(context.hasChanges)
    }

    /// Control for the pull: with the session intact the same parked response does reconcile.
    func testPullResponseStillReconcilesWhenTheSessionIsIntact() async throws {
        let api = LateResponseAPI(base: FakeAPI(teammate: .present), gate: .listLeads)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let event = try await api.createEvent(
            EventCreate(name: "Pull live", timezone: "UTC", startsAt: "2026-09-07T10:00:00Z")
        )

        let pull = Task { await sync.pullLeads(eventID: event.id) }
        await api.waitUntilCallArrives()
        await api.release()
        await pull.value

        XCTAssertEqual(try leadCount(context), 1, "the teammate's lead must arrive on a live session")
    }

    /// A PATCH reply that lands after the wipe must not write the server's copy back either.
    func testEditResponseArrivingAfterSignOutIsDiscarded() async throws {
        let api = LateResponseAPI(gate: .patchLead)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let (record, _) = try await seedSyncedPhotoLead(api: api, context: context)
        record.company = "Analytical Engines"
        record.markDirty(.company)
        try context.save()

        let edit = Task { await sync.syncEdit(record) }
        await api.waitUntilCallArrives()
        XCTAssertTrue(sync.wipeLocalData())
        await api.release()
        await edit.value

        XCTAssertEqual(try leadCount(context), 0)
        XCTAssertFalse(context.hasChanges)
    }

    /// The fence must expire with the old session, not the service: the account that signs in next
    /// captures and syncs normally, extraction merge included.
    func testCaptureAfterTheNextAccountSignsInStillSyncsAndMerges() async throws {
        let api = LateResponseAPI(gate: .lead)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let (stale, _) = try await seedSyncedPhotoLead(api: api, context: context)

        let refresh = Task { await sync.refreshFromServer(stale) }
        await api.waitUntilCallArrives()
        XCTAssertTrue(sync.wipeLocalData())
        sync.unseal()
        await api.release()
        await refresh.value
        XCTAssertEqual(try leadCount(context), 0)

        // The new account captures a badge on the same device.
        await api.reopenGate()
        let event = try await api.createEvent(
            EventCreate(name: "Next account", timezone: "UTC", startsAt: "2026-09-08T10:00:00Z")
        )
        let fresh = LeadRecord(eventID: event.id, sourceType: "photo")
        fresh.imageObjectKey = "synthetic/badge.jpg"
        context.insert(fresh)
        try context.save()
        let capture = Task { await sync.sync(fresh) }
        await api.waitUntilCallArrives()
        await api.release()
        await capture.value

        XCTAssertEqual(fresh.status, .synced)
        XCTAssertEqual(fresh.firstName, "Ada", "the new session must still merge its extraction")
        XCTAssertEqual(fresh.extractionState, .done)
        XCTAssertEqual(try leadCount(context), 1)
    }

    /// Control for the edit test: with the session intact the parked PATCH reply is applied and the
    /// field stops being dirty.
    func testEditResponseStillAppliesWhenTheSessionIsIntact() async throws {
        let api = LateResponseAPI(gate: .patchLead)
        let context = try makeContext()
        let sync = SyncService(api: api, context: context)
        let (record, _) = try await seedSyncedPhotoLead(api: api, context: context)
        record.company = "Analytical Engines"
        record.markDirty(.company)
        try context.save()

        let edit = Task { await sync.syncEdit(record) }
        await api.waitUntilCallArrives()
        await api.release()
        await edit.value

        XCTAssertFalse(record.pendingEditSync, "a delivered edit must stop being queued")
        XCTAssertTrue(record.dirtyFields.isEmpty)
        XCTAssertEqual(record.company, "Analytical Engines")
        XCTAssertEqual(try leadCount(context), 1)
    }
}
