import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// A server whose GET /v1/leads/{id} walks through a scripted series of answers (the last one
/// repeats), and which records every PATCH. Everything else is the real FakeAPI.
private actor ScriptedLookupAPI: ScanmeAPI {
    private let base = FakeAPI()
    private var script: [LeadOut] = []
    private(set) var leadCalls = 0
    private(set) var patches: [LeadPatch] = []
    /// Errors thrown instead of an answer, by 0-based GET call number.
    private var failures: [Int: any Error] = [:]
    /// How long each GET takes to answer, so a test can act while one is in flight.
    private var latency: Duration = .zero

    func play(_ answers: [LeadOut]) { script = answers }
    func fail(call: Int, with error: any Error) { failures[call] = error }
    func answerAfter(_ delay: Duration) { latency = delay }

    func lead(_ id: UUID) async throws -> LeadOut {
        let call = leadCalls
        leadCalls += 1
        if latency > .zero { try? await Task.sleep(for: latency) }
        if let error = failures[call] { throw error }
        guard !script.isEmpty else { throw APIError(status: 404, message: "lead not found") }
        // Answers are consumed by successful reads only, so a failed read does not skip a step.
        let served = (0..<call).filter { failures[$0] == nil }.count
        return script[min(served, script.count - 1)]
    }

    func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut {
        patches.append(patch)
        guard let current = script.last else { throw APIError(status: 404, message: "lead not found") }
        func pick(_ p: Patch<String>, _ value: String?) -> String? {
            if case .set(let v) = p { return v }
            return value
        }
        return serverLead(
            id: current.id, client: current.clientUuid, event: current.eventId,
            email: pick(patch.email, current.email), notes: pick(patch.notes, current.notes),
            enrichment: current.enrichment, updatedAt: "2026-10-18T12:00:00Z"
        )
    }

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
    func listLeads(eventId: UUID) async throws -> LeadListResponse { try await base.listLeads(eventId: eventId) }
    func leadImage(_ id: UUID) async throws -> Data { try await base.leadImage(id) }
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

private func serverLead(
    id: UUID, client: UUID, event: UUID, email: String? = nil, notes: String? = nil,
    enrichment: LeadEnrichment?, updatedAt: String = "2026-10-18T10:00:00Z"
) -> LeadOut {
    LeadOut(
        id: id, clientUuid: client, eventId: event, capturedBy: UUID(), email: email, firstName: "Ada",
        lastName: "Lovelace", company: "Analytical Engines", jobTitle: nil, country: nil, notes: notes,
        hotFlag: false, scorable: true, sourceType: "manual", extractionState: nil, needsReview: false,
        consentBasis: "legitimate_interest", consentMethod: "event_default", dedupState: "primary",
        capturedAt: "2026-10-18T10:00:00Z", createdAt: "2026-10-18T10:00:00Z", updatedAt: updatedAt,
        enrichment: enrichment
    )
}

private let running = LeadEnrichment(state: "running", simulated: true)
private let writtenEmail = "ada@analytical.example"
private let written = LeadEnrichment(
    state: "done", decision: "agreed", email: writtenEmail, confidence: 0.93, providers: ["sumble", "claude"],
    reason: "providers_agree", written: true, simulated: true, finishedAt: "2026-10-18T10:01:00Z"
)
private let candidate = LeadEnrichment(
    state: "done", decision: "single", email: writtenEmail, confidence: 0.86, providers: ["claude"],
    reason: "unconfirmed_domain", written: false, simulated: true, finishedAt: "2026-10-18T10:01:00Z"
)

/// The app receives the server's email lookup through the lead sync: a watcher reads the lead until
/// the lookup ends and applies it like a pull, so the result shows with no manual refresh and never
/// overwrites a field the rep changed here.
@MainActor
final class EnrichmentSyncTests: XCTestCase {
    private var container: ModelContainer!

    override func setUpWithError() throws {
        container = try ModelContainer(
            for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true)
        )
    }

    override func tearDown() {
        container = nil
    }

    /// A synced manual lead without an email whose lookup the server has queued.
    private func seedLookup(_ context: ModelContext) throws -> (record: LeadRecord, serverID: UUID) {
        let record = LeadRecord(eventID: UUID(), firstName: "Ada", lastName: "Lovelace", company: "Analytical Engines")
        let serverID = UUID()
        record.serverLeadID = serverID
        record.status = .synced
        record.serverUpdatedAt = "2026-10-18T10:00:00Z"
        record.enrichment = LeadEnrichment(state: "queued")
        context.insert(record)
        try context.save()
        return (record, serverID)
    }

    private func answers(_ record: LeadRecord, _ id: UUID, _ steps: [(String?, LeadEnrichment, String)]) -> [LeadOut] {
        steps.map { serverLead(id: id, client: record.clientUUID, event: record.eventID, email: $0.0,
                               enrichment: $0.1, updatedAt: $0.2) }
    }

    private func service(_ api: any ScanmeAPI, limit: Duration = .seconds(10)) -> SyncService {
        SyncService(api: api, context: container.mainContext,
                    enrichmentPollInterval: .milliseconds(20), enrichmentWatchLimit: limit)
    }

    func testWatcherAppliesTheWrittenEmailAndStopsWhenTheLookupEnds() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play(answers(record, id, [
            (nil, running, "2026-10-18T10:00:00Z"), (nil, running, "2026-10-18T10:00:00Z"),
            (writtenEmail, written, "2026-10-18T10:01:00Z"),
        ]))
        let sync = service(api)

        sync.watchEnrichment(record)
        let watch = try XCTUnwrap(sync.enrichmentWatch(for: id), "a queued lookup starts a watcher")
        await watch.value

        XCTAssertEqual(record.email, writtenEmail, "the server's write reaches the record with no refresh")
        XCTAssertEqual(record.enrichment, written)
        XCTAssertEqual(record.serverUpdatedAt, "2026-10-18T10:01:00Z")
        XCTAssertNil(sync.enrichmentWatch(for: id), "the watcher ends with the lookup")
        let calls = await api.leadCalls
        XCTAssertEqual(calls, 3, "it stops asking once the lookup is done")
        sync.watchEnrichment(record)
        XCTAssertNil(sync.enrichmentWatch(for: id), "a finished lookup is not watched again")
        XCTAssertFalse(record.pendingEditSync, "a server write is not a local edit")
        XCTAssertTrue(record.dirtyFields.isEmpty)
    }

    func testOneWatcherPerLead() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play(answers(record, id, [(nil, running, "2026-10-18T10:00:00Z"), (writtenEmail, written, "2026-10-18T10:01:00Z")]))
        let sync = service(api)

        sync.watchEnrichment(record)
        let first = try XCTUnwrap(sync.enrichmentWatch(for: id))
        sync.watchEnrichment(record)
        sync.watchEnrichment(record)
        XCTAssertEqual(sync.enrichmentWatch(for: id), first, "a second sighting joins the running watcher")
        await first.value
        let calls = await api.leadCalls
        XCTAssertEqual(calls, 2, "one watcher asked; three would have asked more")
    }

    func testWatcherGivesUpAfterTheLimitAndIsNotRestartedUntilRelaunch() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play(answers(record, id, [(nil, running, "2026-10-18T10:00:00Z")]))
        let sync = service(api, limit: .milliseconds(200))

        sync.watchEnrichment(record)
        let watch = try XCTUnwrap(sync.enrichmentWatch(for: id))
        await watch.value
        XCTAssertNil(sync.enrichmentWatch(for: id), "the watcher stops at its time limit")
        XCTAssertEqual(record.enrichment?.state, .running, "the record still shows the server's last state")
        let calls = await api.leadCalls
        XCTAssertGreaterThan(calls, 0)
        XCTAssertLessThan(calls, 20, "about limit / interval reads, not an unbounded loop")

        await sync.syncPending()
        sync.watchEnrichment(record)
        XCTAssertNil(sync.enrichmentWatch(for: id), "a lookup that ran out of time is not watched again this launch")

        // A relaunch (a new SyncService over the same store) resumes it from syncPending.
        await api.play(answers(record, id, [(writtenEmail, written, "2026-10-18T10:01:00Z")]))
        let relaunched = service(api)
        await relaunched.syncPending()
        let resumed = try XCTUnwrap(relaunched.enrichmentWatch(for: id), "syncPending resumes the lookup on launch")
        await resumed.value
        XCTAssertEqual(record.email, writtenEmail)
    }

    func testWipeCancelsTheWatcherAndRemovesTheLookupWithTheRecord() async throws {
        let api = ScriptedLookupAPI()
        let context = container.mainContext
        let (record, id) = try seedLookup(context)
        await api.play(answers(record, id, [(nil, running, "2026-10-18T10:00:00Z")]))
        let sync = service(api)

        sync.watchEnrichment(record)
        let watch = try XCTUnwrap(sync.enrichmentWatch(for: id))
        while await api.leadCalls == 0 { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertTrue(sync.wipeLocalData())
        XCTAssertNil(sync.enrichmentWatch(for: id), "a wipe drops every watcher")
        await watch.value
        let afterWipe = await api.leadCalls
        try await Task.sleep(for: .milliseconds(150))
        let later = await api.leadCalls
        XCTAssertEqual(later, afterWipe, "a cancelled watcher asks nothing more")
        XCTAssertEqual(try context.fetchCount(FetchDescriptor<LeadRecord>()), 0, "the lookup goes with its record")
        XCTAssertFalse(context.hasChanges, "nothing was written back after the wipe")

        // The next account must not see a resumed watcher or the old lookup.
        sync.unseal()
        await sync.syncPending()
        XCTAssertNil(sync.enrichmentWatch(for: id))
    }

    func testSavingAnotherFieldAfterAServerWriteDoesNotSendTheEmail() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play(answers(record, id, [(writtenEmail, written, "2026-10-18T10:01:00Z")]))
        let sync = service(api)
        sync.watchEnrichment(record)
        await sync.enrichmentWatch(for: id)?.value
        XCTAssertEqual(record.email, writtenEmail)

        // The rep adds a note, as LeadDetailView's Save does for one changed field.
        record.notes = "Asked for pricing"
        record.markDirty(.notes)
        await sync.syncEdit(record)

        let patches = await api.patches
        XCTAssertEqual(patches.count, 1)
        XCTAssertEqual(patches.first?.email, Patch<String>.unset, "the server's email is never sent back")
        XCTAssertEqual(patches.first?.notes, Patch<String>.set("Asked for pricing"))
        XCTAssertEqual(record.email, writtenEmail)
        XCTAssertFalse(record.pendingEditSync)
    }

    func testRepDirtyEmailWinsOverTheServerWrite() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        // The rep typed an email offline before the lookup landed.
        record.email = "ada@personal-choice.example"
        record.markDirty(.email)
        await api.play(answers(record, id, [(writtenEmail, written, "2026-10-18T10:01:00Z")]))
        let sync = service(api)
        sync.watchEnrichment(record)
        await sync.enrichmentWatch(for: id)?.value

        XCTAssertEqual(record.email, "ada@personal-choice.example", "an unsynced rep email is never overwritten")
        XCTAssertEqual(record.enrichment, written, "the lookup itself still shows")
        await sync.syncEdit(record)
        let patches = await api.patches
        XCTAssertEqual(patches.last?.email, Patch<String>.set("ada@personal-choice.example"), "the rep's email goes out")
    }

    func testUsedCandidateIsSentAsTheRepsEmailEdit() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play(answers(record, id, [(nil, candidate, "2026-10-18T10:00:00Z")]))
        let sync = service(api)
        sync.watchEnrichment(record)
        await sync.enrichmentWatch(for: id)?.value
        XCTAssertNil(record.email, "a review candidate is not written")
        XCTAssertEqual(EnrichmentPresentation(try XCTUnwrap(record.enrichment))?.canUseEmail, true)

        // "Use this email" fills the draft; Save writes the edited field and marks it dirty.
        record.email = try XCTUnwrap(record.enrichment?.email)
        record.markDirty(.email)
        await sync.syncEdit(record)

        let patches = await api.patches
        var expected = LeadPatch()
        expected.email = .set(writtenEmail)
        XCTAssertEqual(patches, [expected], "exactly the email goes out, as an edit")
        XCTAssertFalse(record.pendingEditSync)
    }

    func testPullStartsTheWatcherAndTheResultLands() async throws {
        let api = FakeAPI(teammate: .present, enrichment: .written, enrichmentDelay: .milliseconds(300))
        let event = try await api.createEvent(EventCreate(name: "Lookup", timezone: "UTC", startsAt: "2026-10-18"))
        let sync = service(api)

        await sync.pullLeads(eventID: event.id)
        let record = try XCTUnwrap(try container.mainContext.fetch(FetchDescriptor<LeadRecord>()).first)
        XCTAssertNil(record.email)
        XCTAssertEqual(record.enrichment?.state, .running, "the pull brings the lookup's state")
        let watch = try XCTUnwrap(sync.enrichmentWatch(for: try XCTUnwrap(record.serverLeadID)),
                                  "a pull that sees a running lookup starts the watcher")
        await watch.value
        XCTAssertEqual(record.email, "grace.hopper@usnavy.example")
        XCTAssertEqual(record.enrichment?.written, true)
    }

    func testIngestAnswerStartsTheWatcher() async throws {
        let api = FakeAPI(enrichment: .written, enrichmentDelay: .milliseconds(200))
        let event = try await api.createEvent(EventCreate(name: "Booth", timezone: "UTC", startsAt: "2026-10-18"))
        let context = container.mainContext
        let record = LeadRecord(eventID: event.id, firstName: "Jo", lastName: "Lee", company: "North Wind")
        context.insert(record)
        try context.save()
        let sync = service(api)

        await sync.sync(record)
        XCTAssertEqual(record.enrichment?.state, .queued, "the ingest answer carries the queued lookup")
        let watch = try XCTUnwrap(sync.enrichmentWatch(for: try XCTUnwrap(record.serverLeadID)))
        await watch.value
        XCTAssertEqual(record.email, "jo.lee@northwind.example")
    }

    func testRefreshKeepsTheLookupAndAnOlderAnswerDoesNotRollItBack() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        record.serverUpdatedAt = "2026-10-18T10:01:00Z"
        record.email = writtenEmail
        record.enrichment = written
        // A response that left the server before the write.
        await api.play(answers(record, id, [(nil, running, "2026-10-18T10:00:00Z")]))
        let sync = service(api)
        await sync.refreshFromServer(record)
        XCTAssertEqual(record.enrichment, written, "an older snapshot does not bring the lookup back to running")
        XCTAssertEqual(record.email, writtenEmail)
        XCTAssertNil(sync.enrichmentWatch(for: id))
    }

    // MARK: - Watcher error paths and start conditions (tester additions)

    func testTransientErrorsDoNotEndTheWatch() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play(answers(record, id, [(writtenEmail, written, "2026-10-18T10:01:00Z")]))
        await api.fail(call: 0, with: APIError(status: 503, message: "unavailable"))
        await api.fail(call: 1, with: URLError(.notConnectedToInternet))
        let sync = service(api)

        sync.watchEnrichment(record)
        await sync.enrichmentWatch(for: id)?.value

        XCTAssertEqual(record.email, writtenEmail, "a 503 and an offline read are retried on the next tick")
        let calls = await api.leadCalls
        XCTAssertEqual(calls, 3, "two failed reads, then the one that lands")
    }

    func testUnauthorizedEndsTheWatchButAllowsANewOneAfterSignIn() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play(answers(record, id, [(writtenEmail, written, "2026-10-18T10:01:00Z")]))
        await api.fail(call: 0, with: APIError(status: 401, message: "token expired"))
        let sync = service(api)

        sync.watchEnrichment(record)
        await sync.enrichmentWatch(for: id)?.value
        XCTAssertNil(sync.enrichmentWatch(for: id), "a 401 ends the watch")
        XCTAssertEqual(record.enrichment?.state, .queued, "nothing is applied from a rejected read")
        XCTAssertNil(record.email)

        // After re-auth the next sighting (a pull or refresh) watches it again: a 401 is not a timeout.
        sync.watchEnrichment(record)
        let again = try XCTUnwrap(sync.enrichmentWatch(for: id), "a 401 does not mark the lookup as expired")
        await again.value
        XCTAssertEqual(record.email, writtenEmail)
    }

    func testNotFoundEndsTheWatchWithoutTouchingTheRecord() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play([])  // every read answers 404
        let sync = service(api)

        sync.watchEnrichment(record)
        await sync.enrichmentWatch(for: id)?.value
        let calls = await api.leadCalls
        XCTAssertEqual(calls, 1, "a 404 stops the watch at once")
        XCTAssertEqual(record.enrichment?.state, .queued)
        XCTAssertEqual(record.status, .synced)
    }

    func testWatcherStartsOnlyForASyncedLeadWhoseLookupIsInFlight() async throws {
        let api = ScriptedLookupAPI()
        let context = container.mainContext
        let sync = service(api)
        func make(_ configure: (LeadRecord) -> Void) throws -> LeadRecord {
            let record = LeadRecord(eventID: UUID(), firstName: "Ada", lastName: "Lovelace", company: "AE")
            record.serverLeadID = UUID()
            record.status = .synced
            record.enrichment = LeadEnrichment(state: "running")
            configure(record)
            context.insert(record)
            try context.save()
            return record
        }
        let cases: [(String, LeadRecord)] = [
            ("not sent yet", try make { $0.status = .pending }),
            ("failed send", try make { $0.status = .failed }),
            ("mid-send", try make { $0.status = .syncing }),
            ("no server id", try make { $0.serverLeadID = nil }),
            ("no lookup", try make { $0.enrichment = nil }),
            ("lookup done", try make { $0.enrichment = written }),
            ("lookup failed", try make { $0.enrichment = LeadEnrichment(state: "failed") }),
            ("skipped", try make { $0.enrichment = LeadEnrichment(state: "skipped") }),
            ("unknown state", try make { $0.enrichment = LeadEnrichment(state: "paused_for_billing") }),
        ]
        for (name, record) in cases {
            sync.watchEnrichment(record)
            if let id = record.serverLeadID {
                XCTAssertNil(sync.enrichmentWatch(for: id), "\(name): no watcher")
            }
        }
        let calls = await api.leadCalls
        XCTAssertEqual(calls, 0, "no read for any lead that is not watched")
    }

    func testAnOlderAnswerDuringTheWatchIsIgnoredAndTheWatchGoesOn() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        record.serverUpdatedAt = "2026-10-18T10:00:30Z"
        try container.mainContext.save()
        // A cached or lagging replica answers with a snapshot from before what is already applied.
        let stale = LeadEnrichment(state: "done", decision: "agreed", email: "stale@old.example", confidence: 0.9,
                                   providers: ["sumble"], written: true)
        await api.play(answers(record, id, [
            ("stale@old.example", stale, "2026-10-18T10:00:00Z"),
            (writtenEmail, written, "2026-10-18T10:01:00Z"),
        ]))
        let sync = service(api)

        sync.watchEnrichment(record)
        await sync.enrichmentWatch(for: id)?.value
        XCTAssertEqual(record.email, writtenEmail, "the stale snapshot never reaches the record")
        XCTAssertEqual(record.enrichment, written)
        let calls = await api.leadCalls
        XCTAssertEqual(calls, 2, "an ignored answer does not end the watch")
    }

    func testRecordRemovedWhileAReadIsInFlightIsNotWrittenBack() async throws {
        let api = ScriptedLookupAPI()
        let context = container.mainContext
        let (record, id) = try seedLookup(context)
        await api.play(answers(record, id, [(writtenEmail, written, "2026-10-18T10:01:00Z")]))
        await api.answerAfter(.milliseconds(200))
        let sync = service(api)

        sync.watchEnrichment(record)
        let watch = try XCTUnwrap(sync.enrichmentWatch(for: id))
        while await api.leadCalls == 0 { try await Task.sleep(for: .milliseconds(5)) }
        // A pull removes the lead (a teammate deleted it) while the watcher's read is in flight.
        context.delete(record)
        try context.save()
        await watch.value

        XCTAssertEqual(try context.fetchCount(FetchDescriptor<LeadRecord>()), 0, "the removed lead stays removed")
        XCTAssertFalse(context.hasChanges, "the late answer writes nothing")
        let calls = await api.leadCalls
        XCTAssertEqual(calls, 1, "the watch ends with its record")
    }

    // MARK: - Watcher cap: sync paths start at most three, an open lead screen always gets one

    /// Ten leads whose lookups stay running, ingested straight to the fake server and pulled once.
    private func pullTenInFlight() async throws -> (sync: SyncService, records: [LeadRecord]) {
        let api = FakeAPI(enrichment: .written, enrichmentDelay: .seconds(120))
        let event = try await api.createEvent(EventCreate(name: "Busy booth", timezone: "UTC", startsAt: "2026-10-18"))
        for n in 0..<10 {
            _ = try await api.ingestLead(eventId: event.id, lead: LeadCreate(
                capturedAt: "2026-10-18T10:00:00Z", firstName: "Rep\(n)", lastName: "Lead", company: "North Wind"))
        }
        let sync = service(api, limit: .seconds(120))
        await sync.pullLeads(eventID: event.id)
        let records = try container.mainContext.fetch(FetchDescriptor<LeadRecord>())
        XCTAssertEqual(records.count, 10)
        XCTAssertTrue(records.allSatisfy { $0.enrichment?.isInFlight == true }, "every pulled lookup is running")
        return (sync, records)
    }

    private func watched(_ sync: SyncService, _ records: [LeadRecord]) -> [LeadRecord] {
        records.filter { $0.serverLeadID.flatMap(sync.enrichmentWatch(for:)) != nil }
    }

    func testOnePullOfTenInFlightLeadsStartsExactlyThreeWatchers() async throws {
        let (sync, records) = try await pullTenInFlight()
        XCTAssertEqual(watched(sync, records).count, 3, "a pull starts at most three background watchers")
        XCTAssertTrue(sync.wipeLocalData())
    }

    func testOpeningAFourthLeadStartsItsWatcherPastTheCap() async throws {
        let (sync, records) = try await pullTenInFlight()
        XCTAssertEqual(watched(sync, records).count, 3)
        let fourth = try XCTUnwrap(records.first { $0.serverLeadID.flatMap(sync.enrichmentWatch(for:)) == nil })
        sync.watchEnrichment(fourth)
        XCTAssertNil(sync.enrichmentWatch(for: try XCTUnwrap(fourth.serverLeadID)), "a sync path stays under the cap")

        await sync.refreshFromServer(fourth)
        XCTAssertNotNil(sync.enrichmentWatch(for: try XCTUnwrap(fourth.serverLeadID)),
                        "the lead screen opening watches its lead even with three running")
        XCTAssertEqual(watched(sync, records).count, 4)
        XCTAssertTrue(sync.wipeLocalData())
    }

    func testOpeningALeadWhoseWatchExpiredStartsANewWatcher() async throws {
        let api = ScriptedLookupAPI()
        let (record, id) = try seedLookup(container.mainContext)
        await api.play(answers(record, id, [(nil, running, "2026-10-18T10:00:00Z")]))
        let sync = service(api, limit: .milliseconds(200))
        sync.watchEnrichment(record)
        await sync.enrichmentWatch(for: id)?.value
        sync.watchEnrichment(record)
        XCTAssertNil(sync.enrichmentWatch(for: id), "precondition: the watch expired and sync paths skip it")

        // The lookup is still running when the rep opens the lead, then it lands.
        await sync.refreshFromServer(record)
        let again = try XCTUnwrap(sync.enrichmentWatch(for: id), "opening the lead watches it again")
        await api.play(answers(record, id, [(writtenEmail, written, "2026-10-18T10:01:00Z")]))
        await again.value
        XCTAssertEqual(record.email, writtenEmail)
    }
}

/// The store schema shipped before `enrichmentJSON` existed, copied from LeadRecord at that time.
/// A store it wrote must open with the current model: a failed migration leaves the app without
/// its container (ScanmeApp shows "Local storage unavailable").
private enum StoreBeforeEnrichment {
    @Model
    final class LeadRecord {
        @Attribute(.unique) var clientUUID: UUID
        var eventID: UUID
        var capturedAt: Date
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
        var imageLocalPath: String?
        var imageObjectKey: String?
        var hasCaptureImage: Bool = false
        var extractionStateRaw: String?
        var badgeRawPayload: String? = nil
        var badgeSymbology: String? = nil
        var needsReview: Bool = false
        var pendingEditSync: Bool = false
        var statusRaw: String
        var attempts: Int
        var lastError: String?
        var serverLeadID: UUID?
        var syncedAt: Date?
        var nextAttemptAt: Date? = nil
        var nonRetryable: Bool = false
        var customValuesJSON: String? = nil
        var capturedBy: UUID? = nil
        var capturedByName: String? = nil
        var updatedBy: UUID? = nil
        var updatedByName: String? = nil
        var serverUpdatedAt: String? = nil
        var linkedinUrl: String? = nil
        var dirtyFieldsJSON: String? = nil

        init(clientUUID: UUID, eventID: UUID, firstName: String) {
            self.clientUUID = clientUUID
            self.eventID = eventID
            self.capturedAt = .now
            self.firstName = firstName
            self.hotFlag = false
            self.optedIn = false
            self.sourceType = "manual"
            self.statusRaw = "synced"
            self.attempts = 0
        }
    }
}

@MainActor
final class EnrichmentStoreMigrationTests: XCTestCase {
    func testStoreWrittenBeforeEnrichmentOpensWithTheCurrentModel() throws {
        let dir = FileManager.default.temporaryDirectory.appending(path: "enrichment-migration-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let url = dir.appending(path: "leads.store")
        let clientUUID = UUID(), eventID = UUID(), serverID = UUID()

        do {
            let old = try ModelContainer(
                for: Schema([StoreBeforeEnrichment.LeadRecord.self]), configurations: ModelConfiguration(url: url)
            )
            let record = StoreBeforeEnrichment.LeadRecord(clientUUID: clientUUID, eventID: eventID, firstName: "Ada")
            record.serverLeadID = serverID
            record.notes = "Unsynced note"
            record.dirtyFieldsJSON = #"["notes"]"#
            record.pendingEditSync = true
            old.mainContext.insert(record)
            try old.mainContext.save()
        }

        do {
            let current = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(url: url))
            let records = try current.mainContext.fetch(FetchDescriptor<LeadRecord>())
            XCTAssertEqual(records.count, 1, "the lead written by the earlier build is still there")
            let record = try XCTUnwrap(records.first)
            XCTAssertEqual(record.clientUUID, clientUUID)
            XCTAssertEqual(record.serverLeadID, serverID)
            XCTAssertEqual(record.notes, "Unsynced note")
            XCTAssertEqual(record.dirtyFields, [.notes], "an unsynced edit survives the upgrade")
            XCTAssertNil(record.enrichment, "an upgraded lead has no lookup until the server sends one")
            record.enrichment = written
            try current.mainContext.save()
        }

        let reopened = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(url: url))
        let record = try XCTUnwrap(try reopened.mainContext.fetch(FetchDescriptor<LeadRecord>()).first)
        XCTAssertEqual(record.enrichment, written, "the lookup persists across launches")
    }
}
