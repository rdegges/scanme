import Foundation

/// Per-lead sync state surfaced in the UI (BUILD_PLAN §6.3).
public enum SyncStatus: String, Codable, Sendable {
    case pending    // captured locally, not yet sent
    case syncing    // in flight
    case synced     // server confirmed
    case failed     // last attempt errored; will retry per RetryPolicy
}

/// Exponential backoff with jitter for the offline sync engine. The `jitterFraction`
/// parameter is injectable so the schedule is deterministic in tests.
public struct RetryPolicy: Sendable, Equatable {
    public let base: TimeInterval
    public let maxDelay: TimeInterval
    public let maxAttempts: Int

    public init(base: TimeInterval = 1, maxDelay: TimeInterval = 300, maxAttempts: Int = 12) {
        self.base = base
        self.maxDelay = maxDelay
        self.maxAttempts = maxAttempts
    }

    /// Delay before the given 1-based attempt. `jitterFraction` in [0,1) adds up to one
    /// extra `base` of jitter on top of the capped exponential term.
    public func delay(forAttempt attempt: Int, jitterFraction: Double = Double.random(in: 0..<1)) -> TimeInterval {
        guard attempt >= 1 else { return 0 }
        let exponential = base * pow(2.0, Double(attempt - 1))
        let capped = min(maxDelay, exponential)
        return capped + base * max(0, min(jitterFraction, 1))
    }

    public func shouldRetry(afterAttempt attempt: Int) -> Bool {
        attempt < maxAttempts
    }
}

/// How a lead's sync state reads to the rep. It differs from the stored `SyncStatus` in one
/// place: a `.failed` lead that auto-sync will still retry (a transport error, a 5xx, a 429) is
/// queued, because it is safe on the phone and goes out without the rep doing anything. Failed
/// is kept for leads that need the rep: the server rejected the lead (`nonRetryable`), the retry
/// budget is spent, or the server refused an edit to it (a stalled edit). The stored status stays
/// `.failed` either way, so the manual retry stays available.
public enum SyncDisplay: Sendable, Equatable {
    case queued, syncing, synced, failed

    /// Takes the record's own sync fields. A stalled edit is unsent edited fields with no edit
    /// sync pending. `policy` must be the one auto-sync uses, so "budget spent" means the same here.
    public init(
        status: SyncStatus, attempts: Int, nonRetryable: Bool,
        hasUnsentEdits: Bool, editSyncPending: Bool, policy: RetryPolicy = RetryPolicy()
    ) {
        if hasUnsentEdits && !editSyncPending {
            self = .failed
            return
        }
        switch status {
        case .pending: self = .queued
        case .syncing: self = .syncing
        case .synced: self = .synced
        case .failed:
            self = !nonRetryable && policy.shouldRetry(afterAttempt: attempts) ? .queued : .failed
        }
    }
}

/// A queued capture and its sync bookkeeping. The device persists this (SwiftData in the
/// app); ScanmeKit owns the pure state transitions so they're unit-testable.
public struct SyncItem: Sendable, Equatable {
    public let lead: LeadCreate
    public var status: SyncStatus
    public var attempts: Int
    public var lastError: String?
    public var serverLeadId: UUID?

    public init(lead: LeadCreate, status: SyncStatus = .pending, attempts: Int = 0, lastError: String? = nil, serverLeadId: UUID? = nil) {
        self.lead = lead
        self.status = status
        self.attempts = attempts
        self.lastError = lastError
        self.serverLeadId = serverLeadId
    }

    /// The Idempotency-Key for every retry of this capture (stable = the client UUID).
    public var idempotencyKey: UUID { lead.clientUuid }

    public mutating func markSyncing() {
        status = .syncing
        attempts += 1
    }

    public mutating func markSynced(serverLeadId: UUID) {
        status = .synced
        self.serverLeadId = serverLeadId
        lastError = nil
    }

    public mutating func markFailed(_ error: String) {
        status = .failed
        lastError = error
    }
}

/// Selects the next batch of work from a queue: items that are pending or failed (and
/// still within the retry budget), oldest first. Items already syncing/synced are skipped.
public enum SyncPlanner {
    public static func dueItems(_ items: [SyncItem], policy: RetryPolicy) -> [SyncItem] {
        items.filter { item in
            switch item.status {
            case .pending:
                return true
            case .failed:
                return policy.shouldRetry(afterAttempt: item.attempts)
            case .syncing, .synced:
                return false
            }
        }
    }

    public static func pendingCount(_ items: [SyncItem]) -> Int {
        items.filter { $0.status == .pending || $0.status == .failed || $0.status == .syncing }.count
    }
}
