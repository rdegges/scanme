import ScanmeKit
import SwiftData
import XCTest
@testable import Scanme

/// "Queued" is a promise that auto-sync will send the lead without the rep. These tests hold the
/// display (`LeadRecord.syncDisplay`) against what the real `SyncService` does with the same
/// record, so the two retry budgets cannot drift apart unnoticed.
@MainActor
final class SyncDisplayTests: XCTestCase {
    // The container must outlive its context: SwiftData traps if a context's container is freed.
    private var containers: [ModelContainer] = []

    private func store() throws -> ModelContext {
        let container = try ModelContainer(for: LeadRecord.self, configurations: ModelConfiguration(isStoredInMemoryOnly: true))
        containers.append(container)
        return container.mainContext
    }

    func testQueuedExactlyWhenAutoSyncSendsTheLead() async throws {
        let budget = RetryPolicy().maxAttempts
        for attempts in [0, 1, budget - 2, budget - 1, budget, budget + 5] {
            for nonRetryable in [false, true] {
                let context = try store()
                let record = LeadRecord(eventID: UUID(), firstName: "Ada")
                record.status = .failed
                record.attempts = attempts
                record.nonRetryable = nonRetryable
                record.nextAttemptAt = nil  // past any backoff gate
                context.insert(record)
                try context.save()
                let sync = SyncService(api: FakeAPI(ingestFault: .unavailable), context: context)
                let shown = record.syncDisplay

                await sync.syncPending()

                let sent = record.attempts != attempts
                XCTAssertEqual(shown == .queued, sent,
                               "attempts \(attempts), nonRetryable \(nonRetryable): shown \(shown), sent \(sent)")
            }
        }
    }

    /// One lead walks the whole budget against a server that keeps returning 503.
    func testRetryBudgetReadsQueuedUntilSpentThenFailedAndManualRetryRequeues() async throws {
        let context = try store()
        let record = LeadRecord(eventID: UUID(), firstName: "Ada")
        context.insert(record)
        try context.save()
        let sync = SyncService(api: FakeAPI(ingestFault: .unavailable), context: context)
        let budget = RetryPolicy().maxAttempts

        for attempt in 1...budget {
            record.nextAttemptAt = nil  // skip the backoff wait
            await sync.syncPending()
            XCTAssertEqual(record.attempts, attempt)
            XCTAssertEqual(record.status, .failed, "the stored status stays failed")
            if attempt < budget {
                XCTAssertEqual(record.syncDisplay, .queued, "attempt \(attempt)")
                XCTAssertEqual(sync.pendingCount, 1, "attempt \(attempt)")
                XCTAssertEqual(sync.failedCount, 0, "attempt \(attempt)")
            }
        }
        XCTAssertEqual(record.syncDisplay, .failed, "a spent budget needs the rep")
        XCTAssertEqual(sync.pendingCount, 0)
        XCTAssertEqual(sync.failedCount, 1)

        record.nextAttemptAt = nil
        await sync.syncPending()
        XCTAssertEqual(record.attempts, budget, "auto-sync no longer sends a lead that reads Failed")

        await sync.retry(record)
        XCTAssertEqual(record.attempts, 1, "a manual retry starts a fresh budget")
        XCTAssertEqual(record.syncDisplay, .queued)
        XCTAssertEqual(sync.pendingCount, 1)
        XCTAssertEqual(sync.failedCount, 0)
    }

    /// The real send path classifies each error; the display follows that classification.
    func testEachIngestFaultReadsTheWayItWillBeHandled() async throws {
        let cases: [(FakeAPI.IngestFault, SyncDisplay, String)] = [
            (.unreachable, .queued, "a transport error"),
            (.unavailable, .queued, "a 503"),
            (.rejected, .failed, "a 422"),
        ]
        for (fault, expected, name) in cases {
            let context = try store()
            let record = LeadRecord(eventID: UUID(), firstName: "Ada")
            context.insert(record)
            try context.save()
            let sync = SyncService(api: FakeAPI(ingestFault: fault), context: context)

            await sync.sync(record)

            XCTAssertEqual(record.status, .failed, "\(name): stored status")
            XCTAssertEqual(record.syncDisplay, expected, name)
            XCTAssertEqual(sync.pendingCount, expected == .queued ? 1 : 0, "\(name): queued count")
            XCTAssertEqual(sync.failedCount, expected == .failed ? 1 : 0, "\(name): failed count")
            XCTAssertFalse(record.lastError?.isEmpty ?? true, "\(name): the error is kept for the row")
        }
    }

    /// An expired session leaves the lead pending with a sign-in prompt; it is queued, not failed.
    func testSignInExpiredLeadCountsAsQueued() throws {
        let context = try store()
        let record = LeadRecord(eventID: UUID(), firstName: "Ada")
        record.status = .pending
        record.lastError = "Sign-in expired — sign in again to sync."
        context.insert(record)
        try context.save()
        let sync = SyncService(api: FakeAPI(), context: context)
        XCTAssertEqual(record.syncDisplay, .queued)
        XCTAssertEqual(sync.pendingCount, 1)
        XCTAssertEqual(sync.failedCount, 0)
    }

    /// The row shows `lastError` in red only when the rep must act: a failure auto-sync will not
    /// retry, or the sign-in prompt. A pending status alone is not that signal.
    func testLastErrorNeedsRepOnlyForFailuresAndTheSignInPrompt() async throws {
        // (1) A transport failure, interrupted mid-retry and reset to pending on the next launch.
        let interruptedContext = try store()
        let interrupted = LeadRecord(eventID: UUID(), firstName: "Ada")
        interruptedContext.insert(interrupted)
        try interruptedContext.save()
        await SyncService(api: FakeAPI(ingestFault: .unreachable), context: interruptedContext).sync(interrupted)
        XCTAssertEqual(interrupted.attempts, 1)
        interrupted.status = .syncing
        try interruptedContext.save()
        _ = SyncService(api: FakeAPI(), context: interruptedContext)
        XCTAssertEqual(interrupted.status, .pending)
        XCTAssertFalse(interrupted.lastError?.isEmpty ?? true, "the transport error is kept")
        XCTAssertFalse(interrupted.lastErrorNeedsRep, "a retried transport error")

        // (2) A 401 that survived the token refresh leaves the lead pending with the sign-in prompt.
        let expiredContext = try store()
        let expiringAPI = FakeAPI(authFault: .expiredAfterFirstLead)
        let event = try await expiringAPI.createEvent(EventCreate(name: "Expiry", timezone: "UTC", startsAt: "2026-09-07"))
        let first = LeadRecord(eventID: event.id, firstName: "Ada")
        let expired = LeadRecord(eventID: event.id, firstName: "Grace")
        expiredContext.insert(first)
        expiredContext.insert(expired)
        try expiredContext.save()
        let expiredSync = SyncService(api: expiringAPI, context: expiredContext)
        await expiredSync.sync(first)  // succeeds, then the token dies
        XCTAssertEqual(first.status, .synced)
        await expiredSync.sync(expired)
        XCTAssertEqual(expired.status, .pending)
        XCTAssertEqual(expired.lastError, LeadRecord.signInExpiredMessage)
        XCTAssertTrue(expired.lastErrorNeedsRep, "the sign-in prompt")

        // (3) A 422 the server will keep returning; (4) a 503 still within the retry budget.
        let cases: [(FakeAPI.IngestFault, Bool, String)] = [
            (.rejected, true, "a non-retryable 422"),
            (.unavailable, false, "a retryable 503 within budget"),
        ]
        for (fault, needsRep, name) in cases {
            let context = try store()
            let record = LeadRecord(eventID: UUID(), firstName: "Ada")
            context.insert(record)
            try context.save()
            await SyncService(api: FakeAPI(ingestFault: fault), context: context).sync(record)
            XCTAssertEqual(record.status, .failed, "\(name): stored status")
            XCTAssertEqual(record.nonRetryable, fault == .rejected, "\(name): classification")
            XCTAssertEqual(record.lastErrorNeedsRep, needsRep, name)
        }
    }
}
