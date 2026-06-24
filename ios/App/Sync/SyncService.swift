import Foundation
import Observation
import ScanmeKit
import SwiftData

/// Drains the offline lead queue to the backend (BUILD_PLAN §11). Every send carries the
/// record's `clientUUID` as the Idempotency-Key, so retries are safe. v1 syncs in the
/// foreground on launch / reconnect / after each capture; a file-backed background
/// `URLSession` for image uploads is the M1 production path.
@MainActor
@Observable
final class SyncService {
    private let api: any ScanmeAPI
    private let context: ModelContext
    private let policy = RetryPolicy()
    private(set) var isSyncing = false
    private(set) var pendingCount = 0

    init(api: any ScanmeAPI, context: ModelContext) {
        self.api = api
        self.context = context
        refreshPendingCount()
    }

    func refreshPendingCount() {
        let synced = SyncStatus.synced.rawValue
        let descriptor = FetchDescriptor<LeadRecord>(predicate: #Predicate { $0.statusRaw != synced })
        pendingCount = (try? context.fetchCount(descriptor)) ?? 0
    }

    /// Send all not-yet-synced records that are still within their retry budget, oldest first.
    func syncPending() async {
        guard !isSyncing else { return }
        isSyncing = true
        defer { isSyncing = false }

        let synced = SyncStatus.synced.rawValue
        var descriptor = FetchDescriptor<LeadRecord>(
            predicate: #Predicate { $0.statusRaw != synced },
            sortBy: [SortDescriptor(\.capturedAt, order: .forward)]
        )
        descriptor.fetchLimit = 200
        guard let due = try? context.fetch(descriptor) else { return }

        for record in due where policy.shouldRetry(afterAttempt: record.attempts) {
            await send(record)
        }
        refreshPendingCount()
    }

    /// Sync a single record immediately (called right after capture for instant feedback).
    func sync(_ record: LeadRecord) async {
        await send(record)
        refreshPendingCount()
    }

    private func send(_ record: LeadRecord) async {
        record.status = .syncing
        record.attempts += 1
        try? context.save()
        do {
            let out = try await api.ingestLead(eventId: record.eventID, lead: record.toLeadCreate())
            record.status = .synced
            record.serverLeadID = out.id
            record.syncedAt = .now
            record.lastError = nil
        } catch let error as APIError {
            record.status = .failed
            record.lastError = "\(error.status): \(error.message)"
        } catch {
            record.status = .failed
            record.lastError = error.localizedDescription
        }
        try? context.save()
    }
}
