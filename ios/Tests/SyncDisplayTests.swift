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
}
