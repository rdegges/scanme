import Foundation

/// An operation passed to `withTimeLimit` did not finish within its limit.
public struct TimedOut: Error, Equatable, Sendable {
    public let limit: Duration
}

/// Runs `operation` and returns its result, or throws `TimedOut` once `limit` has passed,
/// whichever comes first. If the calling task is cancelled first, it throws `CancellationError`.
///
/// Unlike a task group, this returns at the limit even when the operation ignores cancellation
/// and never returns. A photo-library load does that when the system ends the photo picker
/// mid-load. The operation is then cancelled and left to finish on its own; its late result is
/// dropped.
public func withTimeLimit<T: Sendable>(
    _ limit: Duration, _ operation: @escaping @Sendable () async throws -> T
) async throws -> T {
    let race = FirstToFinish<T>()
    return try await withTaskCancellationHandler {
        try await withCheckedThrowingContinuation { continuation in
            race.start(continuation, limit: limit, operation)
        }
    } onCancel: {
        race.finish(.failure(CancellationError()))
    }
}

/// Resumes the caller once, with whichever result comes first, and then cancels the others.
private final class FirstToFinish<T: Sendable>: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<T, Error>?
    private var tasks: [Task<Void, Never>] = []
    private var finished = false

    func start(_ continuation: CheckedContinuation<T, Error>, limit: Duration,
               _ operation: @escaping @Sendable () async throws -> T) {
        let cancelledBeforeStart = lock.withLock {
            if finished { return true }
            self.continuation = continuation
            return false
        }
        if cancelledBeforeStart { return continuation.resume(throwing: CancellationError()) }
        let work = Task {
            do { self.finish(.success(try await operation())) } catch { self.finish(.failure(error)) }
        }
        let timer = Task {
            do { try await Task.sleep(for: limit) } catch { return }
            self.finish(.failure(TimedOut(limit: limit)))
        }
        let alreadyFinished = lock.withLock {
            if !finished { tasks = [work, timer] }
            return finished
        }
        if alreadyFinished { work.cancel(); timer.cancel() }
    }

    func finish(_ result: Result<T, Error>) {
        let (continuation, tasks) = lock.withLock { () -> (CheckedContinuation<T, Error>?, [Task<Void, Never>]) in
            guard !finished else { return (nil, []) }
            finished = true
            defer { self.continuation = nil; self.tasks = [] }
            return (self.continuation, self.tasks)
        }
        continuation?.resume(with: result)
        for task in tasks { task.cancel() }
    }
}
