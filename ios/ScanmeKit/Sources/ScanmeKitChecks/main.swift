import Foundation

import ScanmeKit

#if canImport(FoundationNetworking)
    import FoundationNetworking
#endif

// MARK: - tiny assertion harness (XCTest/swift-testing are Xcode-only)

final class Checks {
    var passed = 0
    var failed = 0

    func ok(_ condition: Bool, _ message: String, _ line: Int = #line) {
        if condition {
            passed += 1
        } else {
            failed += 1
            print("  ✗ FAIL [line \(line)]: \(message)")
        }
    }

    func eq<T: Equatable>(_ a: T, _ b: T, _ message: String, _ line: Int = #line) {
        ok(a == b, "\(message) (got \(a), want \(b))", line)
    }

    func summary() -> Never {
        print("\n\(passed) passed, \(failed) failed")
        exit(failed == 0 ? 0 : 1)
    }
}

// `nonisolated(unsafe)`: top-level code is `@MainActor` under Swift 6, but the check helpers
// and the URLProtocol mock (which runs on a URLSession background thread) need to touch `c`.
// Requests run serially here — the main actor is parked awaiting each one while its mock
// handler runs — so there's no real concurrent access; this opts out of the isolation check.
nonisolated(unsafe) let c = Checks()

// MARK: - Normalization

func normalizationChecks() {
    print("Normalization")
    c.eq(Normalize.text("  Ada   Lovelace \n"), "Ada Lovelace", "text trims + collapses")
    c.ok(Normalize.text("   ") == nil, "blank text -> nil")
    c.eq(Normalize.name("ada lovelace"), "Ada Lovelace", "name title-cases lowercase tokens")
    c.eq(Normalize.name("acme corp"), "Acme Corp", "name company")
    c.eq(Normalize.name("IBM"), "IBM", "name preserves acronyms")
    c.eq(Normalize.name("McDonald"), "McDonald", "name preserves mixed case")
    c.eq(Normalize.email("  Ada@Example.IO "), "ada@example.io", "email lowercases + trims")
}

// MARK: - Retry policy + sync state machine

func syncChecks() {
    print("SyncQueue")
    let p = RetryPolicy(base: 1, maxDelay: 60, maxAttempts: 12)
    c.eq(p.delay(forAttempt: 1, jitterFraction: 0), 1, "attempt 1 -> base")
    c.eq(p.delay(forAttempt: 4, jitterFraction: 0), 8, "attempt 4 -> 2^3")
    c.eq(p.delay(forAttempt: 20, jitterFraction: 0), 60, "capped at maxDelay")
    c.eq(p.delay(forAttempt: 1, jitterFraction: 0.5), 1.5, "jitter adds up to one base")

    let p3 = RetryPolicy(maxAttempts: 3)
    c.ok(p3.shouldRetry(afterAttempt: 2), "retry within budget")
    c.ok(!p3.shouldRetry(afterAttempt: 3), "no retry past budget")

    var item = SyncItem(lead: LeadCreate(capturedAt: "2026-05-04T10:00:00-07:00", email: "a@b.io"))
    c.eq(item.status, SyncStatus.pending, "starts pending")
    c.eq(item.idempotencyKey, item.lead.clientUuid, "idempotency key = client uuid")
    item.markSyncing()
    c.eq(item.attempts, 1, "syncing increments attempts")
    item.markFailed("down")
    c.eq(item.status, SyncStatus.failed, "failed status")
    let sid = UUID()
    item.markSynced(serverLeadId: sid)
    c.eq(item.status, SyncStatus.synced, "synced status")
    c.eq(item.serverLeadId, sid, "synced records server id")
    c.ok(item.lastError == nil, "synced clears error")

    func lead() -> LeadCreate { LeadCreate(capturedAt: "2026-05-04T10:00:00-07:00") }
    let pending = SyncItem(lead: lead())
    var synced = SyncItem(lead: lead()); synced.markSynced(serverLeadId: UUID())
    var failedRetryable = SyncItem(lead: lead()); failedRetryable.markSyncing(); failedRetryable.markFailed("e")
    let due = SyncPlanner.dueItems([pending, synced, failedRetryable], policy: RetryPolicy(maxAttempts: 3))
    c.eq(due.count, 2, "planner returns pending + retryable, skips synced")
}

// MARK: - API client (mock URLProtocol)

final class MockURLProtocol: URLProtocol {
    // Set on the main actor before each awaited request, read on the URLSession worker thread
    // while the awaiting main actor is parked — serial, so opt out of the isolation check.
    nonisolated(unsafe) static var handler: ((URLRequest) throws -> (HTTPURLResponse, Data))?
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        guard let handler = MockURLProtocol.handler else {
            client?.urlProtocol(self, didFailWithError: APIError(status: -1, message: "no handler"))
            return
        }
        do {
            let (response, data) = try handler(request)
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }
    override func stopLoading() {}
}

func makeClient(_ tokens: TokenStoring) -> APIClient {
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [MockURLProtocol.self]
    return APIClient(baseURL: URL(string: "https://api.test")!, tokens: tokens, session: URLSession(configuration: config))
}

func ok200(_ json: String, _ req: URLRequest) -> (HTTPURLResponse, Data) {
    (HTTPURLResponse(url: req.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!, Data(json.utf8))
}

@MainActor
func apiChecks() async {
    print("APIClient")

    // emailVerify stores tokens
    let store = InMemoryTokenStore()
    MockURLProtocol.handler = { req in
        c.ok(req.url!.path.hasSuffix("/v1/auth/email/verify"), "verify path")
        return ok200(#"{"access_token":"acc","refresh_token":"ref","token_type":"bearer","expires_in":900}"#, req)
    }
    do {
        let t = try await makeClient(store).emailVerify(authRequestId: UUID(), code: "123456")
        c.eq(t.accessToken, "acc", "verify returns access token")
        c.eq(store.accessToken, "acc", "verify stores access token")
        c.eq(store.refreshToken, "ref", "verify stores refresh token")
    } catch { c.ok(false, "emailVerify threw: \(error)") }

    // createTeam adopts tenant token
    let store2 = InMemoryTokenStore(accessToken: "user-token", refreshToken: "ref")
    let teamId = UUID()
    MockURLProtocol.handler = { req in
        c.eq(req.value(forHTTPHeaderField: "Authorization"), "Bearer user-token", "team create uses user token")
        let json = """
        {"team":{"id":"\(teamId)","name":"Snyk","slug":"snyk-abc","leaderboard_enabled":true},
         "role":"owner","access_token":"tenant-token","expires_in":900}
        """
        return ok200(json, req)
    }
    do {
        let r = try await makeClient(store2).createTeam(name: "Snyk")
        c.eq(r.role, "owner", "team role owner")
        c.eq(r.team.id, teamId, "team id decoded")
        c.eq(store2.accessToken, "tenant-token", "adopts tenant-scoped token")
    } catch { c.ok(false, "createTeam threw: \(error)") }

    // ingestLead sends Idempotency-Key
    let store3 = InMemoryTokenStore(accessToken: "t", refreshToken: "r")
    let eventId = UUID()
    let lead = LeadCreate(capturedAt: "2026-05-04T10:00:00-07:00", email: "ada@x.io", firstName: "Ada")
    MockURLProtocol.handler = { req in
        c.eq(req.value(forHTTPHeaderField: "Idempotency-Key"), lead.clientUuid.uuidString, "idempotency-key header")
        c.ok(req.url!.path.hasSuffix("/v1/events/\(eventId)/leads"), "ingest path event-scoped")
        let json = """
        {"id":"\(UUID())","client_uuid":"\(lead.clientUuid)","event_id":"\(eventId)",
         "captured_by":"\(UUID())","email":"ada@x.io","first_name":"Ada","last_name":null,
         "company":null,"job_title":null,"country":null,"notes":null,"hot_flag":false,
         "scorable":true,"source_type":"manual","extraction_state":null,"needs_review":false,
         "consent_basis":"legitimate_interest","consent_method":"event_default","dedup_state":"primary",
         "captured_at":"2026-05-04T10:00:00-07:00","created_at":"2026-05-04T17:00:00Z"}
        """
        return ok200(json, req)
    }
    do {
        let out = try await makeClient(store3).ingestLead(eventId: eventId, lead: lead)
        c.eq(out.firstName, "Ada", "ingest decodes lead")
        c.ok(out.scorable, "ingest lead scorable")
    } catch { c.ok(false, "ingestLead threw: \(error)") }

    // non-2xx -> APIError with detail
    MockURLProtocol.handler = { req in
        (HTTPURLResponse(url: req.url!, statusCode: 401, httpVersion: nil, headerFields: nil)!,
         Data(#"{"detail":"incorrect code"}"#.utf8))
    }
    do {
        _ = try await makeClient(InMemoryTokenStore()).emailVerify(authRequestId: UUID(), code: "000000")
        c.ok(false, "expected APIError on 401")
    } catch let e as APIError {
        c.eq(e.status, 401, "APIError status")
        c.eq(e.message, "incorrect code", "APIError message from detail")
    } catch { c.ok(false, "unexpected error: \(error)") }
}

// MARK: - run

normalizationChecks()
syncChecks()
await apiChecks()
c.summary()
