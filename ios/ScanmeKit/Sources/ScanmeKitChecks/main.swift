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
// Serial requests (main actor parked awaiting each), so a plain counter is safe here.
nonisolated(unsafe) var authRefreshMeCalls = 0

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

    // What the rep sees: a failure auto-sync will retry is queued; only what needs the rep is failed.
    func display(
        _ status: SyncStatus, attempts: Int = 1, nonRetryable: Bool = false,
        unsentEdits: Bool = false, editPending: Bool = false
    ) -> SyncDisplay {
        SyncDisplay(status: status, attempts: attempts, nonRetryable: nonRetryable,
                    hasUnsentEdits: unsentEdits, editSyncPending: editPending, policy: RetryPolicy())
    }
    c.eq(display(.failed), .queued, "a retryable transport error is queued, not failed")
    c.eq(display(.failed, attempts: 11), .queued, "still queued with one attempt of the budget left")
    c.eq(display(.failed, nonRetryable: true), .failed, "a 4xx rejection is failed")
    c.eq(display(.failed, attempts: 12), .failed, "a spent retry budget (12 attempts) is failed")
    c.eq(display(.synced, unsentEdits: true), .failed, "a stalled edit is failed")
    c.eq(display(.synced, unsentEdits: true, editPending: true), .synced, "an edit still syncing is not failed")
    c.eq(display(.pending, attempts: 0), .queued, "pending is queued")
    c.eq(display(.syncing), .syncing, "in flight is syncing")
    c.eq(display(.synced, attempts: 0), .synced, "synced is synced")
    c.eq(SyncDisplay(status: .failed, attempts: 3, nonRetryable: false, hasUnsentEdits: false,
                     editSyncPending: false, policy: RetryPolicy(maxAttempts: 3)), .failed,
         "the budget comes from the policy auto-sync uses")

    // Boundaries: the display flips exactly where `RetryPolicy.shouldRetry` does, for any budget.
    for budget in [0, 1, 2, 12] {
        let policy = RetryPolicy(maxAttempts: budget)
        for attempts in [0, budget - 1, budget, budget + 1] where attempts >= 0 {
            let shown = SyncDisplay(status: .failed, attempts: attempts, nonRetryable: false, hasUnsentEdits: false,
                                    editSyncPending: false, policy: policy)
            c.eq(shown == .queued, policy.shouldRetry(afterAttempt: attempts),
                 "budget \(budget), \(attempts) attempts: queued exactly when auto-sync retries")
        }
    }
    c.eq(display(.failed, attempts: 0, nonRetryable: true), .failed, "a rejection is failed even on attempt zero")
    c.eq(display(.failed, attempts: 1, nonRetryable: true, unsentEdits: true, editPending: true), .failed,
         "a pending edit does not hide a rejected ingest")
    c.eq(display(.failed, unsentEdits: true, editPending: true), .queued,
         "a retried ingest carrying a queued edit is still queued")
    for status in [SyncStatus.pending, .syncing, .failed, .synced] {
        c.eq(display(status, unsentEdits: true), .failed, "a stalled edit reads failed whatever the ingest status (\(status))")
        c.eq(display(status, unsentEdits: false, editPending: true), display(status),
             "editPending without unsent edits changes nothing (\(status))")
    }
    // The stored status never reads as Failed on its own: only nonRetryable, the budget, or a stalled edit do.
    for status in [SyncStatus.pending, .syncing, .synced] {
        c.ok(display(status, attempts: 99, nonRetryable: true) != .failed,
             "\(status) with stale failure bookkeeping is not failed")
    }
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
func authFlowChecks() async {
    print("APIClient auth flows")
    // authConfig is public: no bearer even when tokens exist.
    let store = InMemoryTokenStore(accessToken: "old", refreshToken: "oldr")
    MockURLProtocol.handler = { req in
        c.ok(req.url!.path.hasSuffix("/v1/auth/config"), "config path")
        c.eq(req.value(forHTTPHeaderField: "Authorization"), nil, "config request carries no bearer")
        return ok200(#"{"org_name":"Acme","privacy_policy_url":null,"email_otp":true,"dev_bypass":false,"oidc":{"issuer":"https://i","client_id":"c","authorization_endpoint":"https://i/a","redirect_uri":"scanme://oidc/callback","scopes":["openid"]}}"#, req)
    }
    do {
        let cfg = try await makeClient(store).authConfig()
        c.eq(cfg.orgName, "Acme", "config decodes org name")
        c.eq(cfg.oidc?.clientId, "c", "config decodes the oidc block")
    } catch { c.ok(false, "authConfig threw: \(error)") }

    // devSignIn and oidcSignIn both persist the returned session tokens.
    for (name, call) in [
        ("devSignIn", { (client: APIClient) async throws -> TokenResponse in try await client.devSignIn(email: "rep@example.com") }),
        ("oidcSignIn", { (client: APIClient) async throws -> TokenResponse in try await client.oidcSignIn(code: "abc", codeVerifier: "v") }),
    ] {
        let fresh = InMemoryTokenStore()
        MockURLProtocol.handler = { req in
            c.ok(req.url!.path.hasSuffix(name == "devSignIn" ? "/v1/auth/dev" : "/v1/auth/oidc"), "\(name) path")
            c.eq(req.httpMethod, "POST", "\(name) is a POST")
            c.eq(req.value(forHTTPHeaderField: "Authorization"), nil, "\(name) sends no bearer")
            return ok200(#"{"access_token":"acc2","refresh_token":"ref2","token_type":"bearer","expires_in":900}"#, req)
        }
        do {
            _ = try await call(makeClient(fresh))
            c.eq(fresh.accessToken, "acc2", "\(name) stored the access token")
            c.eq(fresh.refreshToken, "ref2", "\(name) stored the refresh token")
        } catch { c.ok(false, "\(name) threw: \(error)") }
    }
}

final class FiredBox: @unchecked Sendable { var error: APIError? }

/// A disabled account whose access token already lapsed answers the first request with a plain
/// expiry and the refresh with `account_disabled`. The client must surface the second, and tell
/// the app through the unauthorized handler.
@MainActor
func deadSessionChecks() async {
    print("APIClient dead sessions")
    func unauthorized(_ detail: String, _ req: URLRequest) -> (HTTPURLResponse, Data) {
        (HTTPURLResponse(url: req.url!, statusCode: 401, httpVersion: nil, headerFields: nil)!,
         Data(#"{"detail":"\#(detail)"}"#.utf8))
    }
    let store = InMemoryTokenStore(accessToken: "stale", refreshToken: "r")
    MockURLProtocol.handler = { req in
        if req.url!.path.hasSuffix("/v1/auth/refresh") { return unauthorized("account_disabled", req) }
        return unauthorized("invalid or expired token", req)
    }
    let client = makeClient(store)
    let fired = FiredBox()
    client.setUnauthorizedHandler { fired.error = $0 }
    do {
        _ = try await client.me()
        c.ok(false, "me() must throw for a disabled account")
    } catch let e as APIError {
        c.ok(e.isAccountDisabled, "the refresh's account_disabled wins over the original expiry")
    } catch { c.ok(false, "unexpected error: \(error)") }
    c.ok(fired.error?.isAccountDisabled == true, "the app is told the account is disabled, not just expired")

    // A plain expiry (refresh also expired) is reported as such.
    let store2 = InMemoryTokenStore(accessToken: "stale", refreshToken: "r")
    MockURLProtocol.handler = { req in unauthorized(req.url!.path.hasSuffix("/v1/auth/refresh") ? "invalid refresh token" : "invalid or expired token", req) }
    let client2 = makeClient(store2)
    let fired2 = FiredBox()
    client2.setUnauthorizedHandler { fired2.error = $0 }
    _ = try? await client2.me()
    c.ok(fired2.error != nil && fired2.error?.isAccountDisabled == false, "an ordinary expiry is reported as an expiry")

    // A temporary refresh outage must keep the offline session and its refresh token.
    for status in [429, 503] {
        let temporaryStore = InMemoryTokenStore(accessToken: "stale", refreshToken: "still-valid")
        MockURLProtocol.handler = { req in
            if req.url!.path.hasSuffix("/v1/auth/refresh") {
                return (HTTPURLResponse(url: req.url!, statusCode: status, httpVersion: nil, headerFields: nil)!,
                        Data(#"{"detail":"temporarily unavailable"}"#.utf8))
            }
            return unauthorized("invalid or expired token", req)
        }
        let temporaryClient = makeClient(temporaryStore)
        let reported = FiredBox()
        temporaryClient.setUnauthorizedHandler { reported.error = $0 }
        do {
            _ = try await temporaryClient.me()
            c.ok(false, "refresh outage must throw")
        } catch let error as APIError {
            c.eq(error.status, status, "refresh outage keeps its retryable status")
        } catch { c.ok(false, "unexpected refresh error") }
        c.ok(reported.error == nil, "refresh outage must not sign the marketer out")
        c.eq(temporaryStore.refreshToken, "still-valid", "refresh token survives outage")
    }

    // A late refresh must not resurrect credentials after a marketer signs out.
    let signingOut = InMemoryTokenStore(accessToken: "old", refreshToken: "old-refresh")
    MockURLProtocol.handler = { req in
        signingOut.clear()
        return ok200(#"{"access_token":"late","refresh_token":"late-refresh","token_type":"bearer","expires_in":900}"#, req)
    }
    do {
        _ = try await makeClient(signingOut).refresh()
        c.ok(false, "late refresh must be cancelled")
    } catch is CancellationError { c.ok(true, "late refresh is cancelled") }
    catch { c.ok(false, "unexpected late refresh error") }
    c.ok(signingOut.accessToken == nil && signingOut.refreshToken == nil, "sign-out wins over an in-flight refresh")

    // An authenticated response that arrives after sign-out must not hydrate old team data.
    let leaving = InMemoryTokenStore(accessToken: "old", refreshToken: "old-refresh")
    MockURLProtocol.handler = { req in
        leaving.clear()
        return ok200("[]", req)
    }
    do {
        _ = try await makeClient(leaving).listEvents()
        c.ok(false, "late team data must be cancelled")
    } catch is CancellationError { c.ok(true, "late team data is discarded") }
    catch { c.ok(false, "unexpected late data error") }
}

/// The export request as the server sees it: the format must travel as a query, not as a
/// percent-escaped path segment, or every real export 404s.
@MainActor
func exportRequestChecks() async {
    print("APIClient export request")
    let store = InMemoryTokenStore(accessToken: "t", refreshToken: "r")
    MockURLProtocol.handler = { req in
        c.ok(req.url!.path.hasSuffix("/export"), "export path ends at /export, got \(req.url!.path)")
        c.eq(req.url!.query, "format=csv", "the format is a query string")
        c.eq(req.value(forHTTPHeaderField: "Authorization"), "Bearer t", "the export is authorized")
        return ok200("a,b\n1,2\n", req)
    }
    do {
        let data = try await makeClient(store).exportLeads(eventId: UUID(), format: .csv)
        c.eq(String(decoding: data, as: UTF8.self), "a,b\n1,2\n", "the raw body comes back untouched")
    } catch { c.ok(false, "exportLeads threw: \(error)") }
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

    // 401 on an authorized call auto-refreshes the token once and retries (so the app doesn't
    // silently de-auth when the short-lived access token expires mid-session).
    let store5 = InMemoryTokenStore(accessToken: "expired", refreshToken: "r")
    authRefreshMeCalls = 0
    MockURLProtocol.handler = { req in
        let path = req.url!.path
        if path.hasSuffix("/v1/auth/refresh") {
            return ok200(#"{"access_token":"acc2","refresh_token":"ref2","token_type":"bearer","expires_in":900}"#, req)
        }
        // /v1/me: 401 the first time (expired token), 200 on the retry after refresh.
        authRefreshMeCalls += 1
        if authRefreshMeCalls == 1 {
            return (HTTPURLResponse(url: req.url!, statusCode: 401, httpVersion: nil, headerFields: nil)!,
                    Data(#"{"detail":"token expired"}"#.utf8))
        }
        c.eq(req.value(forHTTPHeaderField: "Authorization"), "Bearer acc2", "retry carries the refreshed token")
        return ok200(#"{"id":"\#(UUID())","email":"rep@x.io","full_name":null,"role":"owner","org_name":"Test"}"#, req)
    }
    do {
        let me = try await makeClient(store5).me()
        c.eq(me.email, "rep@x.io", "me() succeeds after auto-refresh on 401")
        c.eq(store5.accessToken, "acc2", "401 triggered a token refresh")
        c.eq(authRefreshMeCalls, 2, "me() retried exactly once after refreshing")
    } catch { c.ok(false, "me() auto-refresh threw: \(error)") }
}

func badgeParserChecks() {
    // vCard
    let vcard = """
    BEGIN:VCARD
    VERSION:3.0
    FN:Ada Lovelace
    N:Lovelace;Ada;;;
    ORG:Analytical Engines;R&D
    TITLE:Chief Mathematician
    EMAIL;TYPE=WORK:ada@analyticalengines.example
    TEL;TYPE=CELL:+1-555-0100
    URL:https://www.linkedin.com/in/ada
    END:VCARD
    """
    let v = BadgePayloadParser.parse(vcard)
    c.eq(v.symbology, "vcard", "vcard detected")
    c.eq(v.fullName, "Ada Lovelace", "vcard FN")
    c.eq(v.firstName, "Ada", "vcard N given")
    c.eq(v.lastName, "Lovelace", "vcard N family")
    c.eq(v.email, "ada@analyticalengines.example", "vcard email (params + lowercase)")
    c.eq(v.company, "Analytical Engines", "vcard ORG first component")
    c.eq(v.jobTitle, "Chief Mathematician", "vcard title")
    c.eq(v.phone, "+1-555-0100", "vcard tel")
    c.ok(v.linkedinURL?.contains("linkedin") == true, "vcard linkedin url")
    c.ok(v.isActionable, "vcard is actionable")

    // MECARD
    let m = BadgePayloadParser.parse("MECARD:N:Stone,Bob;TEL:5551234;EMAIL:bob@ex.io;ORG:Acme;;")
    c.eq(m.symbology, "mecard", "mecard detected")
    c.eq(m.firstName, "Bob", "mecard given")
    c.eq(m.lastName, "Stone", "mecard family")
    c.eq(m.email, "bob@ex.io", "mecard email")
    c.eq(m.company, "Acme", "mecard org")
    c.eq(m.fullName, "Bob Stone", "mecard synthesized full name")

    // mailto / tel / plain email / opaque
    c.eq(BadgePayloadParser.parse("mailto:Jane@Corp.COM?subject=hi").email, "jane@corp.com", "mailto lowercased")
    c.eq(BadgePayloadParser.parse("tel:+1 555 0000").phone, "+1 555 0000", "tel")
    c.eq(BadgePayloadParser.parse("dev@example.com").symbology, "email", "bare email detected")
    let opaque = BadgePayloadParser.parse("ATT-9F3E-2213")
    c.eq(opaque.symbology, "text", "opaque id -> text")
    c.ok(!opaque.isActionable, "opaque id is not actionable")
    c.eq(opaque.rawPayload, "ATT-9F3E-2213", "opaque payload preserved")
}

// MARK: - API contract: the server's golden responses (contracts/api/) through the real client

/// contracts/api/ at the repository root, found from this file, so the check runs from any
/// working directory (CI runs it from ios/ScanmeKit). SCANME_CONTRACTS_DIR overrides it.
func contractsDirectory() -> URL {
    if let dir = ProcessInfo.processInfo.environment["SCANME_CONTRACTS_DIR"], !dir.isEmpty {
        return URL(fileURLWithPath: dir, isDirectory: true)
    }
    var root = URL(fileURLWithPath: #filePath)
    for _ in 0..<5 { root.deleteLastPathComponent() }  // main.swift, ScanmeKitChecks, Sources, ScanmeKit, ios
    return root.appendingPathComponent("contracts/api", isDirectory: true)
}

enum ContractID {
    static func id(_ n: Int) -> UUID { UUID(uuidString: String(format: "00000000-0000-4000-8000-%012d", n))! }
    static let owner = id(1), member = id(2), authRequest = id(11), event = id(21), field = id(31)
    static let leadManual = id(41), leadLookup = id(42), leadPhoto = id(43), clientManual = id(51)
    static let extractionJob = id(61)
}

/// Serve `body` for the next request, after checking that the client asked for `path` with `method`.
func serveContract(_ name: String, _ body: Data, path: String, method: String = "GET", status: Int = 200) {
    MockURLProtocol.handler = { req in
        c.eq(req.url!.path, path, "\(name): request path")
        c.eq(req.httpMethod, method, "\(name): request method")
        return (HTTPURLResponse(url: req.url!, statusCode: status, httpVersion: nil,
                                headerFields: ["Content-Type": "application/json"])!, body)
    }
}

@MainActor
func contractChecks() async {
    let dir = contractsDirectory()
    print("API contract (\(dir.path))")
    let authed = { InMemoryTokenStore(accessToken: "t", refreshToken: "r") }
    let event = "/v1/events/\(ContractID.event.uuidString)"
    let lead = "/v1/leads/\(ContractID.leadManual.uuidString)"
    func signedIn(_ name: String, _ store: InMemoryTokenStore, _ t: TokenResponse) {
        c.eq(t.tokenType, "bearer", "\(name): token type")
        c.eq(t.expiresIn, 900, "\(name): access token lifetime")
        c.eq(store.accessToken, "access-token", "\(name): stored the access token")
        c.eq(store.refreshToken, "refresh-token", "\(name): stored the refresh token")
    }
    func leadChecks(_ name: String, _ l: LeadOut) {
        c.eq(l.id, ContractID.leadManual, "\(name): id")
        c.eq(l.clientUuid, ContractID.clientManual, "\(name): client uuid")
        c.eq(l.eventId, ContractID.event, "\(name): event id")
        c.eq(l.capturedBy, ContractID.owner, "\(name): captured by")
        c.eq(l.email, "ada.quill@example.com", "\(name): email")
        c.eq(l.capturedAt, "2026-05-04T17:15:00Z", "\(name): captured at, in UTC")
        c.eq(l.linkedinUrl, "https://linkedin.example/in/ada-quill", "\(name): linkedin url")
        c.ok(l.hotFlag && l.scorable, "\(name): hot and scorable")
        c.eq(l.consentBasis, "consent", "\(name): consent basis")
        c.eq(l.customValues?.first?.value, .string("B"), "\(name): custom value")
        c.eq(l.hasCaptureImage, false, "\(name): no photo")
        c.ok(l.enrichment == nil, "\(name): no email lookup")
    }

    let checks: [String: @MainActor (Data) async throws -> Void] = [
        "auth_config": { body in
            serveContract("auth_config", body, path: "/v1/auth/config")
            let cfg = try await makeClient(InMemoryTokenStore()).authConfig()
            c.eq(cfg.orgName, "Example Expo Team", "auth_config: org name")
            c.eq(cfg.privacyPolicyUrl, "https://example.com/privacy", "auth_config: privacy link")
            c.ok(cfg.emailOtp && cfg.devBypass, "auth_config: email code and developer sign-in")
            c.eq(cfg.oidc?.clientId, "0oa-test-client", "auth_config: oidc client")
            c.eq(cfg.oidc?.redirectUri, "scanme://oidc/callback", "auth_config: oidc redirect")
            c.eq(cfg.oidc?.scopes, ["openid", "profile", "email"], "auth_config: oidc scopes")
        },
        "auth_dev": { body in
            serveContract("auth_dev", body, path: "/v1/auth/dev", method: "POST")
            let store = InMemoryTokenStore()
            signedIn("auth_dev", store, try await makeClient(store).devSignIn(email: "dev.rep@example.com"))
        },
        "auth_oidc": { body in
            serveContract("auth_oidc", body, path: "/v1/auth/oidc", method: "POST")
            let store = InMemoryTokenStore()
            signedIn("auth_oidc", store, try await makeClient(store).oidcSignIn(code: "good-code", codeVerifier: "v"))
        },
        "auth_email_start": { body in
            serveContract("auth_email_start", body, path: "/v1/auth/email/start", method: "POST")
            let start = try await makeClient(InMemoryTokenStore()).emailStart(email: "owner@example.com")
            c.eq(start.authRequestId, ContractID.authRequest, "auth_email_start: auth request id")
        },
        "auth_email_verify": { body in
            serveContract("auth_email_verify", body, path: "/v1/auth/email/verify", method: "POST")
            let store = InMemoryTokenStore()
            signedIn("auth_email_verify", store,
                     try await makeClient(store).emailVerify(authRequestId: ContractID.authRequest, code: "123456"))
        },
        "auth_refresh": { body in
            serveContract("auth_refresh", body, path: "/v1/auth/refresh", method: "POST")
            let store = InMemoryTokenStore(accessToken: "old", refreshToken: "r")
            signedIn("auth_refresh", store, try await makeClient(store).refresh())
        },
        "me": { body in
            serveContract("me", body, path: "/v1/me")
            let me = try await makeClient(authed()).me()
            c.eq(me.id, ContractID.owner, "me: id")
            c.eq(me.role, "owner", "me: role")
            c.eq(me.orgName, "Example Expo Team", "me: org name")
        },
        "company": { body in
            serveContract("company", body, path: "/v1/company")
            let co = try await makeClient(authed()).company()
            c.eq(co.displayName, "Example Expo Team", "company: display name")
            c.eq(co.supportEmail, "help@example.com", "company: support email")
            c.eq(co.defaultTimezone, "America/Los_Angeles", "company: default time zone")
            c.eq(co.revision, 1, "company: revision")
            c.ok(co.updatedAt != nil, "company: saved settings carry their time")
        },
        "events_list": { body in
            serveContract("events_list", body, path: "/v1/events")
            let events = try await makeClient(authed()).listEvents()
            c.eq(events.map(\.id), [ContractID.event], "events_list: ids")
            c.eq(events.first?.startsAt, "2026-05-04", "events_list: start day")
            c.eq(events.first?.campaignName, "expo-2026", "events_list: campaign")
        },
        "event_create": { body in
            serveContract("event_create", body, path: "/v1/events", method: "POST")
            let e = try await makeClient(authed()).createEvent(EventCreate(
                name: "Example Expo 2026", timezone: "America/Los_Angeles", startsAt: "2026-05-04"))
            c.eq(e.id, ContractID.event, "event_create: id")
            c.eq(e.endsAt, "2026-05-06", "event_create: end day")
            c.eq(e.createdBy, ContractID.owner, "event_create: created by")
            c.eq(e.description, "Booth 12, next to the lantern demo.", "event_create: description")
        },
        "event_detail": { body in
            serveContract("event_detail", body, path: event)
            let e = try await makeClient(authed()).event(ContractID.event)
            c.eq(e.location, "Hall B, Example Convention Center", "event_detail: location")
            c.eq(e.customFields.map(\.id), [ContractID.field], "event_detail: custom fields")
            c.eq(e.customFields.first?.options, ["A", "B"], "event_detail: options")
        },
        "custom_field_create": { body in
            serveContract("custom_field_create", body, path: "\(event)/custom-fields", method: "POST")
            let f = try await makeClient(authed()).addCustomField(eventId: ContractID.event, field: CustomFieldCreate(
                key: "booth_zone", label: "Booth zone", fieldType: "single_select", options: ["A", "B"]))
            c.eq(f.id, ContractID.field, "custom_field_create: id")
            c.eq(f.fieldType, CustomFieldType.singleSelect.rawValue, "custom_field_create: type")
            c.eq(f.scope, "lead", "custom_field_create: scope")
        },
        "event_patch": { body in
            serveContract("event_patch", body, path: event, method: "PATCH")
            let e = try await makeClient(authed()).patchEvent(
                ContractID.event, EventPatch(location: .set("Hall B, Example Convention Center")))
            c.eq(e.location, "Hall B, Example Convention Center", "event_patch: location")
            c.eq(e.status, "active", "event_patch: status")
        },
        "users_list": { body in
            serveContract("users_list", body, path: "/v1/users")
            let users = try await makeClient(authed()).listUsers()
            c.eq(users.map(\.role), ["owner", "member", "member"], "users_list: roles")
            c.eq(users.first?.id, ContractID.owner, "users_list: owner id")
            c.ok(users.allSatisfy { !$0.isDisabled }, "users_list: everyone active")
        },
        "user_patch": { body in
            serveContract("user_patch", body, path: "/v1/users/\(ContractID.member.uuidString)", method: "PATCH")
            let u = try await makeClient(authed()).patchUser(ContractID.member, UserPatch(role: "admin"))
            c.eq(u.role, "admin", "user_patch: role")
            c.eq(u.fullName, "Alice Liddell", "user_patch: name")
        },
        "lead_create": { body in
            serveContract("lead_create", body, path: "\(event)/leads", method: "POST")
            let out = try await makeClient(authed()).ingestLead(eventId: ContractID.event, lead: LeadCreate(
                clientUuid: ContractID.clientManual, capturedAt: "2026-05-04T10:15:00-07:00",
                email: "ada.quill@example.com"))
            leadChecks("lead_create", out)
            c.eq(out.notes, "Asked about the lantern demo", "lead_create: notes")
        },
        "leads_list": { body in
            serveContract("leads_list", body, path: "\(event)/leads")
            let list = try await makeClient(authed()).listLeads(eventId: ContractID.event)
            c.eq(list.count, 3, "leads_list: count")
            c.eq(list.leads.map(\.id), [ContractID.leadPhoto, ContractID.leadLookup, ContractID.leadManual],
                 "leads_list: newest capture first")
            let photo = list.leads.first
            c.eq(photo?.hasCaptureImage, true, "leads_list: the photo lead has its photo")
            c.eq(photo?.extractionState, "done", "leads_list: the photo lead is extracted")
            let found = list.leads.first { $0.id == ContractID.leadLookup }?.enrichment
            c.eq(found?.state, .done, "leads_list: the email lookup is done")
            c.ok(found?.written == true && found?.simulated == true, "leads_list: the lookup wrote a stub email")
            c.eq(found?.providers, ["sumble", "claude"], "leads_list: lookup providers")
            c.eq(found?.email, "bram.tollen@tollenmaps.example", "leads_list: lookup email")
            c.ok(found?.finishedAt != nil, "leads_list: lookup finish time")
        },
        "lead_get": { body in
            serveContract("lead_get", body, path: lead)
            let out = try await makeClient(authed()).lead(ContractID.leadManual)
            leadChecks("lead_get", out)
            c.eq(out.updatedBy, ContractID.member, "lead_get: updated by")
            c.eq(out.updatedByName, "Alice Liddell", "lead_get: updated by name")
            c.eq(out.capturedByName, "owner", "lead_get: captured by name")
        },
        "lead_patch": { body in
            serveContract("lead_patch", body, path: lead, method: "PATCH")
            var patch = LeadPatch()
            patch.notes = .set("Asked about the lantern demo, twice")
            let out = try await makeClient(authed()).patchLead(ContractID.leadManual, patch)
            leadChecks("lead_patch", out)
            c.eq(out.notes, "Asked about the lantern demo, twice", "lead_patch: notes")
        },
        "lead_extraction": { body in
            serveContract("lead_extraction", body,
                          path: "/v1/leads/\(ContractID.leadPhoto.uuidString)/extraction")
            let s = try await makeClient(authed()).extractionStatus(leadId: ContractID.leadPhoto)
            c.eq(s.jobId, ContractID.extractionJob, "lead_extraction: job id")
            c.eq(s.extractionState, "done", "lead_extraction: state")
            c.eq(s.jobState, "done", "lead_extraction: job state")
            c.eq(s.overallConfidence, 0.95, "lead_extraction: confidence")
            c.eq(s.attempts, 1, "lead_extraction: attempts")
        },
        "upload_create": { body in
            serveContract("upload_create", body, path: "/v1/uploads", method: "POST")
            let u = try await makeClient(authed()).presignUpload(contentType: "image/jpeg", ext: "jpg")
            c.ok(u.objectKey.hasPrefix("\(ContractID.owner.uuidString.lowercased())/"), "upload_create: key under the user")
            c.ok(URL(string: u.uploadUrl)?.scheme == "https", "upload_create: upload URL")
            c.eq(u.expiresIn, 300, "upload_create: lifetime")
        },
        "event_stats": { body in
            serveContract("event_stats", body, path: "\(event)/stats")
            let s = try await makeClient(authed()).eventStats(eventId: ContractID.event)
            c.eq(s.totalLeads, 3, "event_stats: total")
            c.eq(s.leadsOverTime.map { LeadsOverTimeBucket.hourLabel($0.hour) }, ["10", "11", "12"],
                 "event_stats: event-local hour labels")
            c.eq(s.byTeammate.map(\.userId), [ContractID.owner, ContractID.member], "event_stats: teammates")
            c.eq(s.byTeammate.first?.noteRate, 0.5, "event_stats: note rate")
        },
        "my_stats": { body in
            serveContract("my_stats", body, path: "\(event)/stats/me")
            let s = try await makeClient(authed()).myStats(eventId: ContractID.event)
            c.eq(s.userId, ContractID.owner, "my_stats: user")
            c.eq(s.myLeads, 2, "my_stats: leads")
            c.eq(s.myHotLeads, 1, "my_stats: hot leads")
        },
        "leaderboard": { body in
            serveContract("leaderboard", body, path: "\(event)/leaderboard")
            let b = try await makeClient(authed()).leaderboard(eventId: ContractID.event)
            c.ok(b.enabled, "leaderboard: enabled")
            c.eq(b.myRank, 1, "leaderboard: my rank")
            c.eq(b.weights.hot, 3, "leaderboard: hot weight")
            c.eq(b.mostLeads.map(\.rank), [1, 2], "leaderboard: ranks")
            c.eq(b.mostLeads.first?.userId, ContractID.owner, "leaderboard: leader")
        },
        "export_json": { body in
            serveContract("export_json", body, path: "\(event)/export")
            let data = try await makeClient(authed()).exportLeads(eventId: ContractID.event, format: .json)
            c.eq(Export.leadCount(in: data, format: .json), 3, "export_json: lead count")
        },
        "error_account_disabled": { body in
            serveContract("error_account_disabled", body, path: "/v1/me", status: 401)
            do {
                _ = try await makeClient(InMemoryTokenStore(accessToken: "t")).me()
                c.ok(false, "error_account_disabled: expected an APIError")
            } catch let e as APIError {
                c.ok(e.isAccountDisabled, "error_account_disabled: reads as a removed account (got \(e))")
            }
        },
        "error_capture_image_expired": { body in
            serveContract("error_capture_image_expired", body, path: "\(event)/leads", method: "POST", status: 422)
            do {
                _ = try await makeClient(authed()).ingestLead(eventId: ContractID.event, lead: LeadCreate(
                    capturedAt: "2026-05-04T12:30:00-07:00", sourceType: "photo", imageObjectKey: "k.jpg"))
                c.ok(false, "error_capture_image_expired: expected an APIError")
            } catch let e as APIError {
                c.ok(e.isCaptureImageExpired, "error_capture_image_expired: reads as an expired photo (got \(e))")
            }
        },
    ]

    // Every fixture has a check and every check has a fixture: a new or renamed file fails here.
    let files = (try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)) ?? []
    let names = files.filter { $0.pathExtension == "json" }.map { $0.deletingPathExtension().lastPathComponent }
    c.ok(!names.isEmpty, "contracts: no fixtures in \(dir.path)")
    c.eq(names.sorted(), checks.keys.sorted(), "contracts: fixtures and checks name the same responses")
    var decoded = 0
    for name in names.sorted() {
        guard let check = checks[name] else { continue }
        let before = c.failed
        do {
            try await check(try Data(contentsOf: dir.appendingPathComponent("\(name).json")))
        } catch {
            c.ok(false, "\(name): \(error)")
        }
        if c.failed == before {
            decoded += 1
            print("  decoded contracts/api/\(name).json")
        }
    }
    print("  \(decoded) of \(names.count) fixtures decoded")
}

// MARK: - run

normalizationChecks()
syncChecks()
badgeParserChecks()
await apiChecks()
await exportRequestChecks()
await deadSessionChecks()
await authFlowChecks()
await contractChecks()

// MARK: - PKCE / OIDC flow (RFC 7636 appendix B test vector)

print("PKCE")
c.eq(
    PKCE.challenge(for: "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
    "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    "S256 challenge matches the RFC 7636 test vector"
)
let generated = PKCE.generate()
c.ok((43...128).contains(generated.verifier.count), "verifier length within RFC bounds")
c.ok(generated.verifier.allSatisfy { "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~".contains($0) },
     "verifier uses only unreserved characters")
c.eq(generated.challenge, PKCE.challenge(for: generated.verifier), "generated challenge derives from its verifier")
c.ok(PKCE.generate().verifier != generated.verifier, "verifiers are random")
let oidcCfg = OIDCPublicConfig(
    issuer: "https://idp.example.com", clientId: "abc",
    authorizationEndpoint: "https://idp.example.com/v1/authorize",
    redirectUri: "scanme://oidc/callback", scopes: ["openid", "profile", "email"]
)
let fixed = PKCE(verifier: "v", challenge: "ch", state: "st")
let authorize = OIDCFlow.authorizeURL(config: oidcCfg, pkce: fixed)!
let q = Dictionary(uniqueKeysWithValues: URLComponents(url: authorize, resolvingAgainstBaseURL: false)!
    .queryItems!.map { ($0.name, $0.value ?? "") })
c.eq(q["response_type"], "code", "authorize URL asks for a code")
c.eq(q["client_id"], "abc", "authorize URL carries the client id")
c.eq(q["redirect_uri"], "scanme://oidc/callback", "authorize URL carries the redirect uri")
c.eq(q["scope"], "openid profile email", "scopes are space-joined")
c.eq(q["code_challenge"], "ch", "authorize URL carries the challenge")
c.eq(q["code_challenge_method"], "S256", "challenge method is S256")
c.eq(q["state"], "st", "authorize URL carries the state")
c.eq(OIDCFlow.callbackScheme(config: oidcCfg), "scanme", "callback scheme comes from the redirect uri")
c.eq(try? OIDCFlow.code(from: URL(string: "scanme://oidc/callback?code=xyz&state=st")!, expectedState: "st"), "xyz",
     "callback yields the code when the state matches")
c.ok((try? OIDCFlow.code(from: URL(string: "scanme://oidc/callback?code=xyz&state=other")!, expectedState: "st")) == nil,
     "callback with a foreign state is rejected")
c.ok((try? OIDCFlow.code(from: URL(string: "scanme://oidc/callback?state=st")!, expectedState: "st")) == nil,
     "callback without a code is rejected")
do {
    _ = try OIDCFlow.code(from: URL(string: "scanme://oidc/callback?error=access_denied&error_description=nope&state=st")!, expectedState: "st")
    c.ok(false, "provider error should throw")
} catch let e as OIDCFlowError {
    c.eq(e, .providerError("nope"), "provider error surfaces the description")
} catch { c.ok(false, "unexpected error type") }

c.ok((try? OIDCFlow.code(from: URL(string: "scanme://oidc/callback?error=x&error_description=ATTACKER&state=other")!, expectedState: "st")) == nil,
     "a provider error with a foreign state is rejected as a state mismatch, not shown")
do {
    _ = try OIDCFlow.code(from: URL(string: "scanme://oidc/callback?error=x&error_description=ATTACKER&state=other")!, expectedState: "st")
} catch let e as OIDCFlowError { c.eq(e, .stateMismatch, "state is checked before the error is trusted") } catch { c.ok(false, "unexpected") }
c.eq(OIDCFlow.callbackScheme(config: OIDCPublicConfig(issuer: "i", clientId: "c", authorizationEndpoint: "https://x/a",
     redirectUri: "https://app.example.com/callback", scopes: [])), nil, "a web redirect uri is not a custom-scheme callback")

// MARK: - LeadPatch encoding (only set fields; explicit null clears)

print("LeadPatch")
do {
    var patch = LeadPatch()
    patch.notes = .set(nil)
    patch.hotFlag = .set(true)
    let enc = JSONEncoder(); enc.keyEncodingStrategy = .convertToSnakeCase; enc.outputFormatting = .sortedKeys
    let json = String(decoding: try enc.encode(patch), as: UTF8.self)
    c.eq(json, "{\"hot_flag\":true,\"notes\":null}", "only set fields are encoded; cleared field is an explicit null")
    c.ok(LeadPatch().isEmpty, "an untouched patch is empty")
    c.ok(!patch.isEmpty, "a patch with set fields is not empty")
} catch { c.ok(false, "LeadPatch encoding threw: \(error)") }
do {
    let edited = LeadCreate(
        clientUuid: UUID(), capturedAt: "2026-09-04T10:00:00Z", sourceType: "badge_photo",
        email: "grace@navy.mil", firstName: "Grace", lastName: "Hopper", company: "US Navy",
        jobTitle: nil, phoneRaw: nil, country: nil, notes: nil, hotFlag: true,
        badgeRawPayload: nil, badgeSymbology: nil, imageObjectKey: nil, optedIn: false, customValues: []
    )
    let enc = JSONEncoder(); enc.keyEncodingStrategy = .convertToSnakeCase; enc.outputFormatting = .sortedKeys
    let onlyNotes = LeadPatch(edited, needsReview: false, dirty: [.notes])
    c.eq(String(decoding: try enc.encode(onlyNotes), as: UTF8.self), "{\"notes\":null}",
         "editing only notes sends only notes; clearing it sends an explicit null")
    let two = LeadPatch(edited, needsReview: true, dirty: [.company, .needsReview])
    c.eq(String(decoding: try enc.encode(two), as: UTF8.self), "{\"company\":\"US Navy\",\"needs_review\":true}",
         "only the dirty fields are sent, untouched fields (email, hot_flag) are not")
    c.ok(LeadPatch(edited, needsReview: false, dirty: []).isEmpty, "no dirty fields means an empty patch")
    c.eq(LeadField.customValues.rawValue, "custom_values", "field names are the server's PATCH keys")
} catch { c.ok(false, "dirty-only LeadPatch threw: \(error)") }

// MARK: - Lead list rules (filters, search, attribution)

print("LeadListRules")
do {
    let me = UUID(), grace = UUID()
    let mineUnsynced = LeadListItem(firstName: "Ada", lastName: "Lovelace", company: "Analytical Engines")
    let mineSynced = LeadListItem(firstName: "Ada", capturedBy: me, hotFlag: true)
    let hers = LeadListItem(firstName: "José", lastName: "Núñez", company: "US Navy", email: "jose@navy.mil",
                            capturedBy: grace, needsReview: true)
    c.ok(LeadListRules.matches(mineUnsynced, filter: .mine, me: me), "a not-yet-synced capture counts as mine")
    c.ok(LeadListRules.matches(mineSynced, filter: .mine, me: me), "a synced capture of mine is mine")
    c.ok(!LeadListRules.matches(hers, filter: .mine, me: me), "a teammate's lead is not mine")
    c.ok(LeadListRules.matches(hers, filter: .needsReview, me: me) && !LeadListRules.matches(mineSynced, filter: .needsReview, me: me), "needs review filter")
    c.ok(LeadListRules.matches(mineSynced, filter: .hot, me: me) && !LeadListRules.matches(hers, filter: .hot, me: me), "hot filter")
    c.ok(LeadListRules.matches(hers, filter: .all, me: nil), "all keeps everything")
    c.ok(LeadListRules.matches(hers, search: "  "), "blank search matches")
    c.ok(LeadListRules.matches(hers, search: "jose navy"), "every term must match; case and accents ignored")
    c.ok(!LeadListRules.matches(hers, search: "jose army"), "a term that matches nothing excludes the lead")
    c.ok(LeadListRules.matches(hers, search: "NAVY.MIL"), "email is searched")
    c.ok(LeadListRules.matches(LeadListItem(company: "ＡＣＭＥ"), search: "acme"), "full-width text matches its ASCII spelling")
    c.eq(LeadListRules.attribution(capturedBy: grace, capturedByName: "  ", updatedBy: nil, updatedByName: nil, me: me),
         "Captured by a teammate", "a missing capturer name never renders a blank")
    c.eq(LeadListRules.attribution(capturedBy: grace, capturedByName: nil, updatedBy: me, updatedByName: nil, me: me),
         "Captured by a teammate · edited by you", "my edit still shows when the server sent no names")
    c.eq(LeadListRules.attribution(capturedBy: nil, capturedByName: nil, updatedBy: nil, updatedByName: nil, me: me), nil,
         "my unsynced lead has no attribution line")
    c.eq(LeadListRules.attribution(capturedBy: me, capturedByName: "QA Rep", updatedBy: me, updatedByName: "QA Rep", me: me), nil,
         "my lead edited only by me has no attribution line")
    c.eq(LeadListRules.attribution(capturedBy: me, capturedByName: "QA Rep", updatedBy: grace, updatedByName: "Grace Hopper", me: me),
         "Edited by Grace Hopper", "a teammate editing my lead is called out")
    c.eq(LeadListRules.attribution(capturedBy: grace, capturedByName: "Grace Hopper", updatedBy: nil, updatedByName: nil, me: me),
         "Captured by Grace Hopper", "a teammate's lead names its capturer")
    c.eq(LeadListRules.attribution(capturedBy: grace, capturedByName: "Grace Hopper", updatedBy: me, updatedByName: "QA Rep", me: me),
         "Captured by Grace Hopper · edited by you", "my edit to a teammate's lead reads as 'you'")
}

// MARK: - Event admin rules

print("EventAdminRules")
do {
    c.ok(EventScope.active.matches(status: "active") && !EventScope.active.matches(status: "archived"), "Active shows active events")
    c.ok(EventScope.past.matches(status: "archived") && !EventScope.past.matches(status: "active"), "Past shows archived events")
    c.ok(Role.isAdmin("owner") && Role.isAdmin("admin"), "owners and admins manage events")
    c.ok(!Role.isAdmin("member") && !Role.isAdmin(nil), "members and signed-out do not")
    c.eq(CustomFieldKey.slug("Budget (USD)"), "budget_usd", "labels become snake_case keys")
    c.eq(CustomFieldKey.slug("  Décision maker?  "), "decision_maker", "accents fold, punctuation and edges drop")
    c.eq(CustomFieldKey.slug(String(repeating: "a", count: 100)).count, 80, "keys are capped at the server's 80")
    c.ok(CustomFieldType(rawValue: "single_select")?.hasOptions == true && CustomFieldType.text.hasOptions == false, "select types carry options")
    let enc = JSONEncoder(); enc.keyEncodingStrategy = .convertToSnakeCase; enc.outputFormatting = .sortedKeys
    c.eq(String(decoding: try enc.encode(EventPatch(status: "archived")), as: UTF8.self), #"{"status":"archived"}"#,
         "an event patch sends only the fields that are set")
    c.eq(String(decoding: try enc.encode(EventPatch(location: .set(nil))), as: UTF8.self), #"{"location":null}"#,
         "clearing the location sends an explicit null")
    c.ok(EventPatch().isEmpty && !EventPatch(name: "x").isEmpty, "an empty patch is detectable, so Save with no changes sends nothing")
} catch { c.ok(false, "EventAdminRules threw: \(error)") }

// MARK: - Team rules (mirror server/app/api/users.py)

print("TeamRules")
do {
    let me = UUID(), other = UUID()
    func user(_ id: UUID, _ role: String, disabled: Bool = false) -> UserOut {
        UserOut(id: id, email: "x@example.com", fullName: nil, role: role, disabledAt: disabled ? "2026-01-01T00:00:00Z" : nil,
                createdAt: "2026-01-01T00:00:00Z")
    }
    c.eq(TeamRules.actions(actorId: me, actorRole: "owner", target: user(me, "owner")), [], "nobody changes themselves")
    c.eq(TeamRules.actions(actorId: me, actorRole: "member", target: user(other, "member")), [], "members manage nobody")
    c.eq(TeamRules.actions(actorId: me, actorRole: "admin", target: user(other, "member")), [.makeAdmin, .deactivate],
         "an admin promotes or deactivates a member, and cannot transfer ownership")
    c.eq(TeamRules.actions(actorId: me, actorRole: "owner", target: user(other, "admin")), [.makeMember, .deactivate, .transferOwnership],
         "the owner can demote, deactivate, or hand ownership to an admin")
    c.eq(TeamRules.actions(actorId: me, actorRole: "admin", target: user(other, "owner")), [], "only the owner touches the owner, and never here")
    c.eq(TeamRules.actions(actorId: me, actorRole: "owner", target: user(other, "member", disabled: true)), [.reactivate],
         "a deactivated member can only be reactivated")
    c.eq(TeamRules.actions(actorId: me, actorRole: "owner", target: user(other, "admin", disabled: true)), [.reactivate, .reactivateAsMember],
         "a deactivated admin can come back as admin or, in one request, as member")
    c.eq(TeamAction.reactivateAsMember.patch, UserPatch(role: "member", disabled: false), "reactivate-as-member is one atomic patch")
    c.eq(TeamRules.actions(actorId: me, actorRole: "owner", target: user(other, "auditor")), [], "an unknown role gets no actions")
    c.eq(TeamRules.roleTitle("auditor"), "Auditor", "an unknown role shows as itself, not as Member")
    c.ok(Role.isAdmin("owner") && Role.isAdmin("admin") && !Role.isAdmin("member") && !Role.isAdmin(nil), "admins are owner and admin")
    c.eq(TeamAction.transferOwnership.patch, UserPatch(role: "owner"), "transfer is a role change to owner")
    c.eq(TeamAction.deactivate.patch, UserPatch(disabled: true), "deactivate flips the flag")
    c.ok(TeamAction.deactivate.needsConfirmation && TeamAction.transferOwnership.needsConfirmation && !TeamAction.makeAdmin.needsConfirmation,
         "access and ownership changes ask twice")
    let enc = JSONEncoder(); enc.keyEncodingStrategy = .convertToSnakeCase
    c.eq(String(decoding: try enc.encode(UserPatch(disabled: false)), as: UTF8.self), #"{"disabled":false}"#, "a user patch sends only what is set")
    c.eq(user(other, "member").displayName, "x@example.com", "a teammate without a name shows their email")
} catch { c.ok(false, "TeamRules threw: \(error)") }

// MARK: - Export (path, file name, temp files)

print("Export")
do {
    let id = UUID(uuidString: "00000000-0000-0000-0000-00000000E001")!
    c.eq(Export.path(eventId: id, format: .csv), "v1/events/00000000-0000-0000-0000-00000000E001/export?format=csv", "csv export path")
    c.eq(Export.path(eventId: id, format: .json), "v1/events/00000000-0000-0000-0000-00000000E001/export?format=json", "json export path")
    let day = Calendar.current.date(from: DateComponents(year: 2026, month: 9, day: 3, hour: 12))!  // local noon, Sept 3
    c.eq(Export.filename(eventName: "Café Expo: Booth #12 (West)", format: .csv, on: day), "scanme-cafe-expo-booth-12-west-2026-09-03.csv",
         "file names are ASCII, dashed, dated, and typed")
    c.eq(Export.filename(eventName: "🎉", format: .json, on: day), "scanme-event-2026-09-03.json", "an unusable name falls back")
    // The count shown after an export is the file's, not this phone's.
    let csv = "Email Address,Notes\r\nada@example.com,\"Met at booth\r\nwants a demo\"\r\ngrace@example.com,\"say \"\"hi\"\"\"\r\n"
    c.eq(Export.leadCount(in: Data(csv.utf8), format: .csv), 2, "csv lead count skips the header and quoted line breaks")
    c.eq(Export.leadCount(in: Data("Email Address,First Name".utf8), format: .csv), 0, "a header-only csv holds no lead")
    c.eq(Export.leadCount(in: Data("a\nb\nc".utf8), format: .csv), 2, "a csv without a trailing line break counts its last row")
    c.eq(Export.leadCount(in: Data(#"{"event_id":"x","count":21,"leads":[]}"#.utf8), format: .json), 21, "json lead count is the body's count")
    c.eq(Export.leadCount(in: Data("not json".utf8), format: .json), nil, "an unreadable body has no count")
    // Bytes from Python's csv.DictWriter (the server's writer, QUOTE_MINIMAL, \r\n rows): CRLF, LF and a
    // lone CR inside quoted notes, doubled quotes with a comma, unicode, a formula-like cell, an empty
    // last cell. Six leads.
    let pythonCSV = Data(base64Encoded: "RW1haWwgQWRkcmVzcyxGaXJzdCBOYW1lLE5vdGVzDQphZGFAZXhhbXBsZS5jb20sQWRhLCJNZXQgYXQgYm9vdGgNCndhbnRzIGEgZGVtbyINCmdyYWNlQGV4YW1wbGUuY29tLEdyYWNlLCJzYXkgIiJoaSIiLCB0aGVuCmxlYXZlIg0Ka0BleGFtcGxlLmNvbSxLYXRoZXJpbmUsImxvbmUNY2FycmlhZ2UiDQp6b8OrQGV4YW1wbGUuY29tLFpvw6ss5p2x5LqsIPCfjokNCmVAZXhhbXBsZS5jb20sLD0xKzENCmZAZXhhbXBsZS5jb20sRiwNCg==")!
    c.eq(Export.leadCount(in: pythonCSV, format: .csv), 6, "csv lead count matches Python csv.DictWriter output")
    c.eq(Export.leadCount(in: Data("\u{FEFF}Email Address\r\nada@example.com\r\n".utf8), format: .csv), 1, "a byte-order mark does not add a row")
    c.eq(Export.leadCount(in: Data("Email Address\r\nada@example.com\r\n\r\n\n".utf8), format: .csv), 1, "trailing blank lines are not leads")
    c.eq(Export.leadCount(in: Data("Email Address\rada@example.com\rgrace@example.com".utf8), format: .csv), 2, "CR-only line ends")
    c.eq(Export.leadCount(in: Data([0x45, 0x0A, 0xFF, 0xFE, 0x0A]), format: .csv), nil, "a csv that is not UTF-8 has no count")
    c.eq(Export.leadCount(in: Data(#"{"event_id":"x","leads":[]}"#.utf8), format: .json), nil, "json without a count has no count")
    c.eq(Export.leadCount(in: Data(#"{"count":"21"}"#.utf8), format: .json), nil, "a non-integer json count is not trusted")
    c.eq(Export.leadCount(in: Data(#"{"count":0,"leads":[]}"#.utf8), format: .json), 0, "an empty json export counts zero")
    ExportFiles.removeAll()
    let url = try ExportFiles.write(Data("a,b\n".utf8), named: "x.csv")
    c.ok(FileManager.default.fileExists(atPath: url.path) && !ExportFiles.isEmpty, "an export is written to the temp folder")
    ExportFiles.removeAll()
    c.ok(ExportFiles.isEmpty, "removeAll leaves nothing behind")
} catch { c.ok(false, "Export threw: \(error)") }

// MARK: - Lead permissions (mirror the server's delete rule)

print("LeadPermissions")
do {
    let me = UUID(), other = UUID()
    c.ok(LeadPermissions.canDelete(role: "member", capturedBy: me, me: me, synced: true), "the capturer may delete")
    c.ok(!LeadPermissions.canDelete(role: "member", capturedBy: other, me: me, synced: true), "a member may not delete a teammate's lead")
    c.ok(LeadPermissions.canDelete(role: "admin", capturedBy: other, me: me, synced: true), "an admin may delete anyone's lead")
    c.ok(LeadPermissions.canDelete(role: "member", capturedBy: nil, me: me, synced: false), "a lead only on this phone may always be discarded")
    c.ok(!LeadPermissions.canDelete(role: "member", capturedBy: nil, me: me, synced: true), "a synced lead with no attribution is not mine to delete")
}

// MARK: - LeadReconciler (pull + reconcile rules)

print("LeadReconciler")
func serverLead(_ id: UUID, client: UUID = UUID()) -> LeadOut {
    LeadOut(id: id, clientUuid: client, eventId: UUID(), capturedBy: UUID(), email: nil, firstName: nil,
            lastName: nil, company: nil, jobTitle: nil, country: nil, notes: nil, hotFlag: false, scorable: false,
            sourceType: "manual", extractionState: nil, needsReview: false, consentBasis: "legitimate_interest",
            consentMethod: "event_default", dedupState: "primary", capturedAt: "2026-05-04T09:00:00Z",
            createdAt: "2026-05-04T09:00:00Z")
}
let sidA = UUID(), sidB = UUID(), sidC = UUID()
let localA = LocalLeadSnapshot(clientUUID: UUID(), serverLeadID: sidA, dirtyFields: [.notes])
let localB = LocalLeadSnapshot(clientUUID: UUID(), serverLeadID: sidB, dirtyFields: [])
let unsyncedClient = UUID()
let localU = LocalLeadSnapshot(clientUUID: unsyncedClient, serverLeadID: nil, dirtyFields: [])
let leadA = serverLead(sidA), leadC = serverLead(sidC), leadU = serverLead(UUID(), client: unsyncedClient)

let plan = LeadReconciler.plan(local: [localA, localB, localU], server: [leadA, leadC, leadU], complete: true)
c.ok(plan.contains(.update(clientUUID: localA.clientUUID, with: leadA, preserving: [.notes])), "matched by server id, dirty field preserved")
c.ok(plan.contains(.create(leadC)), "an unknown server lead (a teammate's) is created")
c.ok(plan.contains(.remove(clientUUID: localB.clientUUID)), "a synced lead missing from a complete pull is removed")
c.ok(plan.contains(.update(clientUUID: unsyncedClient, with: leadU, preserving: [])), "an unsynced local is matched by client uuid when the server has it")
c.ok(!plan.contains { if case .remove(let id) = $0 { return id == unsyncedClient } else { return false } }, "an unsynced local is never removed")

let partial = LeadReconciler.plan(local: [localA, localB], server: [leadA], complete: false)
c.ok(!partial.contains { if case .remove = $0 { return true } else { return false } }, "an incomplete (filtered) pull removes nothing")
c.eq(LeadReconciler.plan(local: [localA, localB], server: nil, complete: true), [], "a failed pull does nothing")

let dupA = LocalLeadSnapshot(clientUUID: UUID(), serverLeadID: sidA, dirtyFields: [])
let dupPlan = LeadReconciler.plan(local: [localA, dupA], server: [leadA], complete: true)
c.ok(dupPlan.contains(.merge(duplicate: dupA.clientUUID, into: localA.clientUUID)), "two locals for one server id fold into the one with local changes")
c.eq(dupPlan.filter { if case .update = $0 { return true } else { return false } }.count, 1, "the survivor gets the single update")
let dupEdited = LocalLeadSnapshot(clientUUID: UUID(), serverLeadID: sidA, dirtyFields: [.company])
c.ok(LeadReconciler.plan(local: [localA, dupEdited], server: [leadA], complete: true)
        .contains(.merge(duplicate: dupEdited.clientUUID, into: localA.clientUUID)),
     "an edited duplicate still folds in (the app carries its edits over)")

// The server's lead list holds primary leads only (PR #128). A capture the server later marks a
// duplicate (OCR, or an email already on file) keeps its server id on this phone, so it has to
// leave through the complete-pull rule or the phone's count never matches stats and export.
do {
    let sidPrimary = UUID(), sidDuplicate = UUID()
    let mine = LocalLeadSnapshot(clientUUID: UUID(), serverLeadID: sidPrimary, dirtyFields: [])
    let myDuplicate = LocalLeadSnapshot(clientUUID: UUID(), serverLeadID: sidDuplicate, dirtyFields: [])
    let primaryOnly = [serverLead(sidPrimary, client: mine.clientUUID)]
    let pulled = LeadReconciler.plan(local: [mine, myDuplicate], server: primaryOnly, complete: true)
    c.ok(pulled.contains(.remove(clientUUID: myDuplicate.clientUUID)),
         "a synced local the server now lists out as a duplicate is removed on a complete pull")
    c.eq(pulled.filter { if case .remove = $0 { return true } else { return false } }.count, 1,
         "only the duplicate is removed")
    c.ok(pulled.contains(.update(clientUUID: mine.clientUUID, with: primaryOnly[0], preserving: [])),
         "the primary is kept and updated")
    c.ok(!LeadReconciler.plan(local: [mine, myDuplicate], server: primaryOnly, complete: false)
            .contains { if case .remove = $0 { return true } else { return false } },
         "an incomplete pull keeps the duplicate (not in this response is not gone)")

    // Characterization, not a contract: the remove rule ignores dirty fields, so a rep's unsynced
    // edit on a capture that became a duplicate is dropped with the record. See the PR #128 report.
    let editedDuplicate = LocalLeadSnapshot(clientUUID: UUID(), serverLeadID: sidDuplicate, dirtyFields: [.notes])
    c.ok(LeadReconciler.plan(local: [mine, editedDuplicate], server: primaryOnly, complete: true)
            .contains(.remove(clientUUID: editedDuplicate.clientUUID)),
         "today a duplicate with unsynced edits is removed too (edits are not carried to the primary)")
}

// MARK: - In-flight edits: only fields still holding the sent value become clean
print("LeadPatch.unchanged")
do {
    let sentState = LeadCreate(capturedAt: "2026-09-04T10:00:00Z", company: "US Navy", notes: "A")
    let laterState = LeadCreate(capturedAt: "2026-09-04T10:00:00Z", company: "US Navy", notes: "B")
    let clean = LeadPatch.unchanged([.notes, .company], before: sentState, beforeNeedsReview: false,
                                    after: laterState, afterNeedsReview: false)
    c.eq(clean, [.company], "a field edited again while the PATCH was in flight stays dirty")
    c.eq(LeadPatch.unchanged([.needsReview], before: sentState, beforeNeedsReview: false,
                             after: sentState, afterNeedsReview: true), [], "needs_review is compared too")
}

// MARK: - Custom values decode whatever JSON the server holds
print("JSONValue")
do {
    let dec = JSONDecoder(); dec.keyDecodingStrategy = .convertFromSnakeCase
    let json = #"[{"field_id":"00000000-0000-0000-0000-000000000001","key":"vip","value":false},"# +
        #"{"field_id":"00000000-0000-0000-0000-000000000002","key":"seats","value":3},"# +
        #"{"field_id":"00000000-0000-0000-0000-000000000003","key":"tags","value":["a","b"]},"# +
        #"{"field_id":"00000000-0000-0000-0000-000000000004","key":"note","value":"hi"}]"#
    let values = try dec.decode([LeadCustomValueOut].self, from: Data(json.utf8))
    c.eq(values.map { $0.value?.displayString }, ["false", "3", "a, b", "hi"],
         "a teammate's bool, number, or list value decodes instead of failing the whole list")
    let enc = JSONEncoder(); enc.keyEncodingStrategy = .convertToSnakeCase; enc.outputFormatting = .sortedKeys
    let mine = LeadCustomValueIn(fieldId: UUID(uuidString: "00000000-0000-0000-0000-000000000004")!, key: "note", value: "hi")
    c.eq(String(decoding: try enc.encode(mine), as: UTF8.self),
         #"{"field_id":"00000000-0000-0000-0000-000000000004","key":"note","value":"hi"}"#,
         "this app's own text answers still encode as plain strings")
} catch { c.ok(false, "JSONValue threw: \(error)") }

// MARK: - Company settings (GET /v1/company)
do {
    let dec = JSONDecoder(); dec.keyDecodingStrategy = .convertFromSnakeCase
    // Nothing saved yet: environment fallback at revision 0 with nulls for the optional fields.
    let fallback = #"{"display_name":"My Organization","privacy_policy_url":null,"support_email":null,"# +
        #""default_timezone":"UTC","default_leaderboard_enabled":true,"revision":0,"updated_at":null}"#
    let c0 = try dec.decode(CompanyOut.self, from: Data(fallback.utf8))
    c.eq(c0.displayName, "My Organization", "company fallback name decodes")
    c.ok(c0.supportEmail == nil && c0.privacyPolicyUrl == nil && c0.updatedAt == nil, "company nulls decode as nil")
    c.eq(c0.revision, 0, "company fallback is revision 0")
    let saved = #"{"display_name":"Acme Events","privacy_policy_url":"https://acme.example.com/p","# +
        #""support_email":"help@acme.example.com","default_timezone":"Europe/Berlin","# +
        #""default_leaderboard_enabled":false,"revision":3,"updated_at":"2026-09-11T10:00:00.123456+00:00"}"#
    let c3 = try dec.decode(CompanyOut.self, from: Data(saved.utf8))
    c.eq(c3.supportEmail, "help@acme.example.com", "company support email decodes")
    c.eq(c3.defaultLeaderboardEnabled, false, "company leaderboard default decodes")
    c.eq(c3.updatedAt, "2026-09-11T10:00:00.123456+00:00", "company updated_at kept as the server string")
    // The offline copy round-trips through the app's plain JSON cache encoder/decoder.
    let copy = try JSONDecoder().decode(CompanyOut.self, from: try JSONEncoder().encode(c3))
    c.eq(copy, c3, "company settings round-trip through the cache encoding")
    let fake = FakeAPI()
    _ = try await fake.devSignIn(email: "qa@scanme.app")
    c.eq(try await fake.company().displayName, "QA Org", "FakeAPI serves company details to the UI tests")
} catch { c.ok(false, "CompanyOut threw: \(error)") }

// MARK: - Company settings: what an older or newer server sends
do {
    let dec = JSONDecoder(); dec.keyDecodingStrategy = .convertFromSnakeCase
    // Forward compatibility: a later server adds fields this build has never heard of. The app
    // must keep working on the fields it knows, not refuse the whole payload and fall back to
    // a stale cache (or to no company at all).
    let newer = #"{"display_name":"Acme Events","privacy_policy_url":null,"support_email":null,"# +
        #""default_timezone":"UTC","default_leaderboard_enabled":true,"revision":4,"# +
        #""updated_at":"2026-09-11T10:00:00+00:00","default_consent_required":true,"# +
        #""brand_color":"teal","future_object":{"nested":[1,2,3]},"future_list":[]}"#
    let forward = try dec.decode(CompanyOut.self, from: Data(newer.utf8))
    c.eq(forward.displayName, "Acme Events", "an unknown extra key does not stop the decode")
    c.eq(forward.revision, 4, "the known fields still decode alongside unknown ones")
    c.eq(forward.updatedAt, "2026-09-11T10:00:00+00:00", "updated_at decodes when the server sends one")

    // Backward compatibility: an older deployment omits the optional keys entirely rather than
    // sending null. Optional properties must absorb that, or Settings shows nothing at all.
    let older = #"{"display_name":"Acme Events","default_timezone":"UTC","# +
        #""default_leaderboard_enabled":false,"revision":1}"#
    let sparse = try dec.decode(CompanyOut.self, from: Data(older.utf8))
    c.ok(sparse.updatedAt == nil && sparse.supportEmail == nil && sparse.privacyPolicyUrl == nil,
         "absent optional keys decode as nil, not as a failure")
    c.eq(sparse.defaultLeaderboardEnabled, false, "a false default survives an absent-key payload")

    // A required field that is missing or the wrong type must fail loudly. The company name is
    // shown on the sign-in screen and in the app header; a silent placeholder would be worse
    // than keeping the previous copy.
    for broken in [#"{"default_timezone":"UTC","default_leaderboard_enabled":true,"revision":1}"#,
                   #"{"display_name":null,"default_timezone":"UTC","default_leaderboard_enabled":true,"revision":1}"#,
                   #"{"display_name":"A","default_timezone":"UTC","default_leaderboard_enabled":"yes","revision":1}"#,
                   #"{"display_name":"A","default_timezone":"UTC","default_leaderboard_enabled":true,"revision":"1"}"#] {
        var threw = false
        do { _ = try dec.decode(CompanyOut.self, from: Data(broken.utf8)) } catch { threw = true }
        c.ok(threw, "a malformed company payload throws instead of inventing values: \(broken.prefix(40))")
    }

    // The name reaches the sign-in screen and the app header verbatim; nothing in the decoder
    // may normalize, truncate, or re-escape what the admins typed.
    for name in ["Acme \"><script>alert(1)</script> & Co", "Ålesund Møbler", "会社 イベント", "Acme 🎪 Events"] {
        let payload = try JSONEncoder().encode(
            CompanyOut(displayName: name, privacyPolicyUrl: nil, supportEmail: nil,
                       defaultTimezone: "UTC", defaultLeaderboardEnabled: true, revision: 9,
                       updatedAt: nil))
        let back = try JSONDecoder().decode(CompanyOut.self, from: payload)
        c.eq(back.displayName, name, "the offline cache keeps the company name exactly as saved")
    }
} catch { c.ok(false, "CompanyOut compatibility threw: \(error)") }

// MARK: - Event questions from a newer server (PR 8/9): retired marker and cache round trip
do {
    let dec = JSONDecoder(); dec.keyDecodingStrategy = .convertFromSnakeCase
    // The admin listing adds `deleted_at`; the capture form's payload carries it as null. Old
    // and new builds must decode both, and the cached copy must round-trip unchanged.
    let json = #"{"id":"00000000-0000-0000-0000-00000000000a","name":"E","timezone":"UTC","starts_at":"2027-05-03","ends_at":null,"# +
        #""location":null,"status":"active","consent_basis":"legitimate_interest","notice_version":"v1","# +
        #""created_by":"00000000-0000-0000-0000-0000000000aa","created_at":"2026-09-11T10:00:00+00:00","# +
        #""leaderboard_enabled":true,"configuration_revision":7,"custom_fields":["# +
        #"{"id":"00000000-0000-0000-0000-000000000001","key":"budget_usd","label":"Budget (USD)","field_type":"number","options":null,"required":true,"scope":"lead","sort_order":0,"deleted_at":null},"# +
        #"{"id":"00000000-0000-0000-0000-000000000002","key":"interest","label":"Interest","field_type":"single_select","options":["Pricing","Platform"],"required":false,"scope":"lead","sort_order":1}]}"#
    let detail = try dec.decode(EventDetail.self, from: Data(json.utf8))
    c.eq(detail.customFields.map { $0.key }, ["budget_usd", "interest"], "questions decode in server order with or without deleted_at")
    c.eq(detail.customFields[1].options, ["Pricing", "Platform"], "option order is preserved exactly")
    let copy = try JSONDecoder().decode(EventDetail.self, from: try JSONEncoder().encode(detail))
    c.eq(copy.customFields, detail.customFields, "the offline event cache keeps the question definitions byte-exact")
    // The same table as `SLUG_EXAMPLES` in server/app/core/events.py: both sides assert it, so a
    // drift in either slug rule fails on the side that changed.
    let slugExamples: [(String, String)] = [
        ("Budget (USD)", "budget_usd"),
        ("Café  Größe?", "cafe_grosse"),
        ("  Interest --- level  ", "interest_level"),
        ("東京 booth #2", "booth_2"),
        ("\u{FB01}ne print", "fine_print"),
        (String(repeating: "x", count: 90), String(repeating: "x", count: 80)),
    ]
    for (label, expected) in slugExamples {
        c.eq(CustomFieldKey.slug(label), expected, "the phone and the portal derive the same key for \(label.prefix(20))")
    }
} catch { c.ok(false, "EventDetail questions threw: \(error)") }


// MARK: - Calendar days survive travel, DST, and the legacy timestamp format
print("EventDay")
do {
    func day(_ value: String, _ zone: String = "America/Los_Angeles") -> String? {
        EventDay.parse(value, timezone: zone).map(EventDay.string)
    }
    c.eq(day("2026-11-01"), "2026-11-01", "a calendar day round-trips unchanged")
    c.ok(EventDay.parse("2026-02-30", timezone: "UTC") == nil, "an impossible day is rejected")
    c.ok(EventDay.parse("not a date", timezone: "UTC") == nil, "garbage is rejected")
    // The server stores the event-local day for a legacy instant (migration 0009); the app
    // must read the same day back, or a trip abroad would renumber an event.
    c.eq(day("2026-09-08T01:00:00Z"), "2026-09-07", "a late-night instant keeps the local day")
    c.eq(day("2026-09-07T23:00:00Z", "Pacific/Auckland"), "2026-09-08", "UTC+13 rolls forward")
    c.eq(day("2026-09-07T12:00:00.500Z"), "2026-09-07", "fractional seconds still parse")
    c.eq(day("2026-09-08T00:30:00Z", "Not/AZone"), "2026-09-08", "an unknown zone falls back to UTC, not the device zone")

    let start = EventDay.parse("2026-03-08", timezone: "America/Los_Angeles")!
    c.eq(EventDay.string(EventDay.next(start)), "2026-03-09", "next adds one calendar day (UTC calendar, no DST)")
    c.eq(EventDay.string(EventDay.next(EventDay.parse("2026-12-31", timezone: "UTC")!)),
         "2027-01-01", "the day after New Year's Eve is +1")
    c.eq(EventDay.duration(start: start, end: nil), "Single-day event", "no end date is one day")
    c.eq(EventDay.duration(start: start, end: start), "Single-day event", "same day is one day")
    c.eq(EventDay.duration(start: start, end: EventDay.next(start)), "2-day event",
         "a range counts both ends")
    c.eq(EventDay.duration(start: EventDay.next(start), end: start), "Single-day event",
         "an end before the start never shows a negative length")

    c.ok(EventDay.summary(start: "2026-11-01", end: "2026-11-03", timezone: "UTC")
        .hasSuffix("· 3-day event"), "the summary names the length")
    c.ok(!EventDay.summary(start: "2026-11-01", end: "2026-11-01", timezone: "UTC").contains("–"),
         "a single-day event shows one date, not a range")
    c.eq(EventDay.summary(start: "nonsense", end: nil, timezone: "UTC"), "nonsense",
         "an unreadable value is shown as-is instead of crashing")
    let east = EventDay.today(timezone: TimeZone(identifier: "Pacific/Kiritimati")!)
    let west = EventDay.today(timezone: TimeZone(identifier: "Pacific/Niue")!)
    c.ok(east >= west, "today is never earlier in a further-east timezone")
}

// MARK: - Stats hour labels show the event-local hour on any device zone
print("LeadsOverTimeBucket.hourLabel")
do {
    let deviceZone = NSTimeZone.default
    defer { NSTimeZone.default = deviceZone }
    // UTC-7 (a US West Coast demo, PDT in October), then UTC+9, then back to the first zone.
    for zone in ["America/Los_Angeles", "Asia/Tokyo", "America/Los_Angeles"] {
        NSTimeZone.default = TimeZone(identifier: zone)!
        c.eq(LeadsOverTimeBucket.hourLabel("2026-10-05T23:00:00"), "23",
             "an 11 PM event-local bucket is labeled 23 on a \(zone) device")
        c.eq(LeadsOverTimeBucket.hourLabel("2026-10-05T00:00:00"), "0",
             "a midnight bucket is labeled 0 on a \(zone) device")
        c.eq(LeadsOverTimeBucket.hourLabel("2026-03-08T02:00:00"), "2",
             "an hour the device zone skips for DST still shows on a \(zone) device")
    }
    c.eq(LeadsOverTimeBucket.hourLabel("not a time"), "not a time", "an unreadable value is shown as-is")
    c.eq(LeadsOverTimeBucket.hourLabel("2026-10-05T23:00"), "23",
         "a value without seconds falls back to the text between T and the first colon")
}


// MARK: - Stats hour labels: every hour, every kind of device zone
// The label must be the hour written in the event-local string, whatever zone the device is
// in. Sweep all 24 hours on ordinary, DST-change, leap, and year-end days under zones with
// whole, half, and quarter-hour offsets from UTC-11 to UTC+14.
print("LeadsOverTimeBucket.hourLabel (zone sweep)")
let zoneBeforeSweep = NSTimeZone.default.identifier
do {
    let deviceZone = NSTimeZone.default
    defer { NSTimeZone.default = deviceZone }
    let zones = ["UTC", "America/Los_Angeles", "America/New_York", "America/St_Johns", "Europe/London",
                 "Asia/Kolkata", "Asia/Kathmandu", "Australia/Lord_Howe", "Pacific/Chatham",
                 "Pacific/Kiritimati", "Pacific/Pago_Pago"]
    // Spring-forward and fall-back days in the US and EU, a leap day, and the last day of a year.
    let days = ["2026-10-05", "2026-03-08", "2026-11-01", "2026-03-29", "2026-10-25", "2028-02-29", "2026-12-31"]
    for zone in zones {
        let tz = TimeZone(identifier: zone)!
        NSTimeZone.default = tz
        // Without this, a sweep that silently stayed in one zone would prove nothing. The override
        // reaches Calendar.current and DateFormatter (the old bug's path), not TimeZone.current.
        c.eq(Calendar.current.timeZone.identifier, tz.identifier, "the device calendar really is in \(zone) for the sweep")
        var wrong: [String] = []
        for day in days {
            for h in 0..<24 {
                let hour = "\(day)T\(h < 10 ? "0" : "")\(h):00:00"
                let label = LeadsOverTimeBucket.hourLabel(hour)
                if label != "\(h)" { wrong.append("\(hour)->\(label)") }
            }
        }
        c.ok(wrong.isEmpty, "every event-local hour keeps its own label on a \(zone) device: \(wrong.prefix(4))")
    }
}
c.eq(NSTimeZone.default.identifier, zoneBeforeSweep, "the device zone is restored after the sweep")

// MARK: - Stats hour labels: odd values never crash and keep the hour digits
print("LeadsOverTimeBucket.hourLabel (odd values)")
do {
    c.eq(LeadsOverTimeBucket.hourLabel(""), "", "an empty value is shown as-is")
    c.eq(LeadsOverTimeBucket.hourLabel("2026-10-05T23:00:00.000"), "23",
         "fractional seconds still give the event-local hour")
    // Not a real date, so the strict parse refuses it; the hour digits still come through.
    c.eq(LeadsOverTimeBucket.hourLabel("2026-02-30T10:00:00"), "10", "an impossible date keeps its hour text")
    let long = String(repeating: "x", count: 100_000)
    c.eq(LeadsOverTimeBucket.hourLabel(long), long, "a very long unreadable value is returned unchanged")
}

// MARK: - Stats hour labels from a server stats body, through the real API client
@MainActor
func statsHourLabelAPIChecks() async {
    print("LeadsOverTimeBucket.hourLabel (APIClient + FakeAPI)")
    let deviceZone = NSTimeZone.default
    defer { NSTimeZone.default = deviceZone }
    // A Pacific-time device viewing an evening that runs past midnight, event-local. The bucket
    // shape is what the server's Pydantic model serializes for a naive datetime.
    NSTimeZone.default = TimeZone(identifier: "America/Los_Angeles")!
    let eventId = UUID()
    MockURLProtocol.handler = { req in
        c.ok(req.url!.path.hasSuffix("/v1/events/\(eventId.uuidString)/stats"), "stats path")
        return ok200(#"{"event_id":"\#(eventId.uuidString)","total_leads":6,"unique_reps":1,"hot_leads":0,"# +
            #""leads_with_notes":0,"note_rate":0.0,"leads_over_time":[{"hour":"2026-10-05T22:00:00","count":1},"# +
            #"{"hour":"2026-10-05T23:00:00","count":3},{"hour":"2026-10-06T00:00:00","count":2}],"# +
            #""by_teammate":[],"computed_at":"2026-10-06T07:05:00Z"}"#, req)
    }
    do {
        let stats = try await makeClient(InMemoryTokenStore(accessToken: "t", refreshToken: "r"))
            .eventStats(eventId: eventId)
        c.eq(stats.leadsOverTime.map { LeadsOverTimeBucket.hourLabel($0.hour) }, ["22", "23", "0"],
             "a server stats body is labeled with its event-local hours on a Pacific-time device")
    } catch { c.ok(false, "eventStats threw: \(error)") }

    // The UI tests' fake stats (10:00-12:00 event-local) must read the same on a UTC+14 device,
    // where reading them as UTC instants would show 0, 1, 2.
    NSTimeZone.default = TimeZone(identifier: "Pacific/Kiritimati")!
    do {
        let fake = FakeAPI()
        let event = try await fake.createEvent(EventCreate(name: "Hours", timezone: "UTC", startsAt: "2026-05-04"))
        let stats = try await fake.eventStats(eventId: event.id)
        c.eq(stats.leadsOverTime.map { LeadsOverTimeBucket.hourLabel($0.hour) }, ["10", "11", "12"],
             "FakeAPI stats keep their event-local hour labels on a UTC+14 device")
    } catch { c.ok(false, "FakeAPI eventStats threw: \(error)") }
}
await statsHourLabelAPIChecks()

// MARK: - FakeAPI teammate that deletes their lead after N list calls (pull-to-refresh UI test)
print("FakeAPI teammate")
do {
    let fake = FakeAPI(teammate: .vanishesAfter(2))
    let event = try await fake.createEvent(EventCreate(name: "Vanishing", timezone: "UTC", startsAt: "2026-09-07"))
    let counts = [try await fake.listLeads(eventId: event.id), try await fake.listLeads(eventId: event.id),
                  try await fake.listLeads(eventId: event.id), try await fake.listLeads(eventId: event.id)]
        .map { $0.leads.filter { $0.capturedBy == FakeAPI.teammateId }.count }
    c.eq(counts, [1, 1, 0, 0], "vanishesAfter(2): the teammate's lead is listed twice, then gone")
    let other = try await fake.createEvent(EventCreate(name: "Fresh", timezone: "UTC", startsAt: "2026-09-07"))
    c.eq(try await fake.listLeads(eventId: other.id).count, 1, "the call count is per event")
} catch { c.ok(false, "FakeAPI vanishesAfter threw: \(error)") }

// MARK: - FakeAPI extraction delay (the UI test seam for opening a lead mid-extraction)
print("FakeAPI extraction delay")
do {
    func photoLead() -> LeadCreate {
        var lead = LeadCreate(capturedAt: "2026-05-04T10:00:00-07:00", sourceType: "photo")
        lead.imageObjectKey = "captures/badge.jpg"
        return lead
    }

    // Default: no delay, so every existing UI test still sees extraction at once.
    let instant = FakeAPI()
    let instantEvent = try await instant.createEvent(EventCreate(name: "Instant", timezone: "UTC", startsAt: "2026-09-07"))
    let instantLead = try await instant.ingestLead(eventId: instantEvent.id, lead: photoLead())
    c.eq(try await instant.lead(instantLead.id).firstName, "Ada", "zero delay: extraction is visible right after ingest")

    let fake = FakeAPI(extractionDelay: .milliseconds(500))
    let event = try await fake.createEvent(EventCreate(name: "Delayed", timezone: "UTC", startsAt: "2026-09-07"))
    let ingested = try await fake.ingestLead(eventId: event.id, lead: photoLead())
    let early = try await fake.lead(ingested.id)
    c.ok(early.firstName == nil, "before the delay: the lead has no extracted name")
    c.eq(early.extractionState, "pending", "before the delay: the lead reads as pending")
    c.eq(try await fake.extractionStatus(leadId: ingested.id).extractionState, "pending",
         "before the delay: extraction status is pending")
    c.ok(try await fake.listLeads(eventId: event.id).leads.first { $0.id == ingested.id }?.firstName == nil,
         "before the delay: the list shows the lead unextracted too")

    // The rep edits one field before extraction lands. The PATCH must not stop the extraction.
    var patch = LeadPatch()
    patch.company = .set("Northwind")
    let patched = try await fake.patchLead(ingested.id, patch)
    c.eq(patched.company, "Northwind", "a PATCH before landing applies the rep's field")
    c.ok(patched.firstName == nil, "a PATCH before landing does not land extraction early")

    try await Task.sleep(for: .milliseconds(800))
    let landed = try await fake.lead(ingested.id)
    c.eq(landed.firstName, "Ada", "after the delay: extraction lands even though the rep saved first")
    c.eq(landed.email, "ada@analyticalengines.example", "after the delay: the extracted email lands")
    c.eq(landed.company, "Northwind", "rep edits win over the late extraction")
    c.eq(landed.extractionState, "done", "after the delay: the lead reads as done")
    c.eq(try await fake.extractionStatus(leadId: ingested.id).extractionState, "done",
         "after the delay: extraction status is done")

    // Once extraction has landed, a PATCH ends the simulation: a field the rep clears stays clear.
    var clear = LeadPatch()
    clear.firstName = .set(nil)
    _ = try await fake.patchLead(ingested.id, clear)
    c.ok(try await fake.lead(ingested.id).firstName == nil,
         "a clear saved after extraction landed is not refilled by the simulation")
} catch { c.ok(false, "FakeAPI extraction delay threw: \(error)") }

// MARK: - Demo polish: email shape, stats copy, chart buckets, capture outcomes, rep-facing errors
@MainActor
func demoPolishChecks() async {
    print("Normalize.isPlausibleEmail")
    for good in ["alex@acme.com", "a.b+tag@sub.acme.co.uk", "ana@münchen.de", "x@site.xn--p1ai", "o'neil@acme.io"] {
        c.ok(Normalize.isPlausibleEmail(good), "accepts \(good)")
    }
    for bad in ["alex@", "@acme.com", "alex", "alex@acme", "alex@acme.", "alex@.com", "alex@@acme.com",
                "al ex@acme.com", "alex@ac me.com", "alex@acme.c0m.123", "alex@-acme.com", ".alex@acme.com",
                "alex..b@acme.com"] {
        c.ok(!Normalize.isPlausibleEmail(bad), "rejects \(bad)")
    }

    print("StatsCopy")
    c.eq(StatsCopy.count(1, "lead"), "1 lead", "singular")
    c.eq(StatsCopy.count(0, "lead"), "0 leads", "zero is plural")
    c.eq(StatsCopy.count(2, "lead"), "2 leads", "plural")
    c.eq(StatsCopy.points(29), "29 pts", "score with its unit")
    c.eq(StatsCopy.spokenPoints(1), "1 point", "spoken singular")
    // The stats DTOs have no public initializers (they only come off the wire), so build them
    // from server-shaped JSON.
    func decode<T: Decodable>(_ json: String) -> T {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return try! d.decode(T.self, from: Data(json.utf8))  // swiftlint:disable:this force_try
    }
    func standing(_ rank: Int, _ id: UUID = UUID(), score: Int, leads: Int = 3, scorable: Int = 3, notes: Int = 1) -> LeaderboardStanding {
        decode(#"{"rank":\#(rank),"user_id":"\#(id.uuidString)","display_name":"Rep \#(rank)","total_leads":\#(leads),"#
               + #""scorable_leads":\#(scorable),"leads_with_notes":\#(notes),"hot_leads":0,"#
               + #""leads_with_custom_fields":0,"score":\#(score),"note_rate":null}"#)
    }
    func weights(_ s: Int, _ n: Int, _ h: Int, _ cu: Int) -> LeaderboardWeights {
        decode(#"{"scorable":\#(s),"notes":\#(n),"hot":\#(h),"custom":\#(cu)}"#)
    }
    func bucket(_ hour: String, _ count: Int) -> LeadsOverTimeBucket {
        decode(#"{"hour":"\#(hour)","count":\#(count)}"#)
    }
    // The screenshot board: 18, 16, 16 (tied #2), then me at #4 with 11.
    let me = UUID()
    let board = [standing(1, score: 18), standing(2, score: 16), standing(2, score: 16), standing(4, me, score: 11),
                 standing(5, score: 6)]
    c.ok(StatsCopy.isTied(board[1], in: board), "two reps on #2 are tied")
    c.ok(!StatsCopy.isTied(board[0], in: board), "#1 alone is not tied")
    c.eq(StatsCopy.rankAbove(4, in: board)?.rank, 2, "#4 chases #2, because no #3 exists after a tie")
    c.eq(StatsCopy.chaseLine(me: me, board: board), "6 pts to catch #2.", "the gap to the nearest rank above")
    c.eq(StatsCopy.chaseLine(me: board[0].userId, board: board), "2 pts ahead of #2. Keep it up!", "the lead")
    let tiedTop = [standing(1, me, score: 9), standing(1, score: 9)]
    c.eq(StatsCopy.chaseLine(me: me, board: tiedTop), "Tied for first. One more point takes the lead.", "tied leader")
    let sameScore = [standing(1, score: 9, notes: 3), standing(2, me, score: 9, notes: 1)]
    c.eq(StatsCopy.chaseLine(me: me, board: sameScore), "1 pt to catch #1.", "equal score behind on notes")
    c.eq(StatsCopy.chaseLine(me: UUID(), board: board), "Capture leads to join the board.", "not on the board")
    // The row reads the rep's primary leads (`total_leads`), the same number "Your event" shows,
    // not the scorable subset the old row showed ("6 leads" above, "4 leads" below).
    c.eq(StatsCopy.scoreDetail(standing(4, score: 11, leads: 6, scorable: 4, notes: 1)), "6 leads · 1 with notes",
         "rows count every lead, like /stats/me")
    c.eq(StatsCopy.scoreDetail(standing(4, score: 1, leads: 1, scorable: 1, notes: 0)), "1 lead · 0 with notes",
         "one lead is singular")
    c.eq(StatsCopy.pointsRule(weights(1, 2, 3, 2)),
         "How points work: 1 for each lead with an email, or a name and company, 2 for each lead with notes, "
            + "3 for each hot lead, 2 for each lead with an answered event question.",
         "the server's four weighted terms, in plain words")
    c.eq(StatsCopy.pointsRule(weights(1, 0, 3, 0)),
         "How points work: 1 for each lead with an email, or a name and company, 3 for each hot lead.",
         "a zero weight is left out")

    print("LeadsOverTimeBucket.barLabel")
    let oneDay = [bucket("2026-10-05T22:00:00", 1), bucket("2026-10-05T23:00:00", 2)]
    let twoDays = oneDay + [bucket("2026-10-06T22:00:00", 3)]
    c.ok(!LeadsOverTimeBucket.spansDays(oneDay), "one day")
    c.ok(LeadsOverTimeBucket.spansDays(twoDays), "two days")
    c.eq(oneDay.map { LeadsOverTimeBucket.barLabel($0.hour, multiDay: false) }, ["22", "23"], "one day: hours only")
    let labels = twoDays.map { LeadsOverTimeBucket.barLabel($0.hour, multiDay: true) }
    c.eq(labels, ["Oct 5, 22", "Oct 5, 23", "Oct 6, 22"], "two days: the day and the hour")
    c.eq(Set(labels).count, labels.count, "the same hour on two days never shares a label (or a bar)")
    let deviceZone = NSTimeZone.default
    NSTimeZone.default = TimeZone(identifier: "Pacific/Kiritimati")!
    c.eq(LeadsOverTimeBucket.dayLabel("2026-10-05T23:00:00"), "Oct 5", "the day does not move with the device zone")
    NSTimeZone.default = deviceZone
    do {
        let fake = FakeAPI(statsMultiDay: true)
        let event = try await fake.createEvent(EventCreate(name: "Days", timezone: "UTC", startsAt: "2026-05-04"))
        let stats = try await fake.eventStats(eventId: event.id)
        c.ok(LeadsOverTimeBucket.spansDays(stats.leadsOverTime), "FakeAPI multi-day stats span two days")
        c.eq(stats.leadsOverTime.map(\.count).reduce(0, +), stats.totalLeads, "the buckets add up to the total")
    } catch { c.ok(false, "multi-day stats threw: \(error)") }

    print("CaptureOutcome")
    let mineClient = UUID()
    func lead(client: UUID = mineClient, email: String? = nil, first: String? = nil, dedup: String = "primary") -> LeadOut {
        LeadOut(id: UUID(), clientUuid: client, eventId: UUID(), capturedBy: UUID(), email: email, firstName: first,
                lastName: nil, company: nil, jobTitle: nil, country: nil, notes: nil, hotFlag: false, scorable: false,
                sourceType: "photo", extractionState: "needs_review", needsReview: true,
                consentBasis: "legitimate_interest", consentMethod: "event_default", dedupState: dedup,
                capturedAt: "2026-05-04T09:00:00Z", createdAt: "2026-05-04T09:00:00Z")
    }
    func status(_ job: String?, _ state: String = "needs_review") -> ExtractionStatusOut {
        ExtractionStatusOut(leadId: UUID(), extractionState: state, needsReview: true, jobState: job)
    }
    c.eq(CaptureOutcome.classify(lead: lead(), status: status("done"), localClientUUID: mineClient), .notABadge,
         "a finished read with no contact field is not a badge")
    c.eq(CaptureOutcome.classify(lead: lead(first: "Ada"), status: status("done"), localClientUUID: mineClient), .saved,
         "a read with a name is a badge, even if it needs review")
    c.eq(CaptureOutcome.classify(lead: lead(), status: status("refused"), localClientUUID: mineClient), .unreadable,
         "a refused read is unreadable")
    c.eq(CaptureOutcome.classify(lead: lead(), status: status("failed"), localClientUUID: mineClient), .unreadable,
         "a failed read (no AI configured) is unreadable, never 'not a badge'")
    c.eq(CaptureOutcome.classify(lead: lead(), status: status("running", "pending"), localClientUUID: mineClient), .saved,
         "a read still running decides nothing")
    c.eq(CaptureOutcome.classify(lead: lead(client: UUID(), email: "a@b.io"), status: nil, localClientUUID: mineClient),
         .merged, "a manual capture answered with another client's lead was merged")
    c.eq(CaptureOutcome.classify(lead: lead(dedup: "duplicate"), status: status("done"), localClientUUID: mineClient),
         .merged, "a photo stored as a duplicate was merged, even with no fields")
    c.eq(CaptureOutcome.classify(lead: lead(email: "a@b.io"), status: nil, localClientUUID: mineClient), .saved,
         "a manual capture of its own is saved")
    do {
        let fake = FakeAPI(extractionNonBadge: true)
        let event = try await fake.createEvent(EventCreate(name: "Mug", timezone: "UTC", startsAt: "2026-05-04"))
        let client = UUID()
        let created = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
            clientUuid: client, capturedAt: "2026-05-04T10:00:00Z", sourceType: "photo", imageObjectKey: "mug.jpg"))
        let read = try await fake.lead(created.id)
        let st = try await fake.extractionStatus(leadId: created.id)
        c.eq(CaptureOutcome.classify(lead: read, status: st, localClientUUID: client), .notABadge,
             "FakeAPI non-badge mode reads as not a badge")
    } catch { c.ok(false, "non-badge fake threw: \(error)") }
    do {
        let fake = FakeAPI(dedupByEmail: true)
        let event = try await fake.createEvent(EventCreate(name: "Dupes", timezone: "UTC", startsAt: "2026-05-04"))
        let first = UUID(), second = UUID()
        _ = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
            clientUuid: first, capturedAt: "2026-05-04T10:00:00Z", email: "ada@acme.io"))
        let again = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
            clientUuid: second, capturedAt: "2026-05-04T10:01:00Z", email: "Ada@acme.io"))
        c.eq(CaptureOutcome.classify(lead: again, status: nil, localClientUUID: second), .merged,
             "FakeAPI dedup: the same email comes back as the first lead")
        c.eq(try await fake.listLeads(eventId: event.id).count, 1, "and the list counts the person once")
        let p1 = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
            clientUuid: UUID(), capturedAt: "2026-05-04T10:02:00Z", sourceType: "photo", imageObjectKey: "a.jpg"))
        let p2Client = UUID()
        let p2 = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
            clientUuid: p2Client, capturedAt: "2026-05-04T10:03:00Z", sourceType: "photo", imageObjectKey: "b.jpg"))
        c.eq(try await fake.lead(p1.id).dedupState, "primary", "the first photo of a badge is the primary")
        c.eq(CaptureOutcome.classify(lead: try await fake.lead(p2.id), status: try await fake.extractionStatus(leadId: p2.id),
                                     localClientUUID: p2Client), .merged, "a second photo of the same badge is merged")
        c.eq(try await fake.listLeads(eventId: event.id).count, 2, "the duplicate photo is not listed")
    } catch { c.ok(false, "dedup fake threw: \(error)") }

    c.eq(CaptureOutcome.current(.notABadge, localHasContact: true), .saved,
         "a not-a-badge capture the rep filled in by hand is a normal capture again")
    c.eq(CaptureOutcome.current(.unreadable, localHasContact: false), .unreadable, "still empty: still unreadable")
    c.eq(CaptureOutcome.current(.merged, localHasContact: true), .merged, "merged stays merged")
    c.eq(CaptureOutcome.current(nil, localHasContact: false), .saved, "not asked yet: a normal capture")

    c.ok(Normalize.isPlausibleEmail("alex@acme.c"), "a one-letter top-level name passes, as on the server")
    c.ok(Normalize.isPlausibleEmail("ana@xn--mnchen-3ya.de"), "a valid punycode label (münchen) passes")
    c.ok(Normalize.isPlausibleEmail("ana@xn--caf-dma.fr"), "a valid punycode label (café) passes")
    c.ok(!Normalize.isPlausibleEmail("a@xn--nx767205604493046e.com"),
         "punycode whose code point overflows is rejected, not a crash")
    let tiedScore = [standing(1, me, score: 9, notes: 3), standing(2, score: 9, notes: 1)]
    c.eq(StatsCopy.chaseLine(me: me, board: tiedScore), "Ahead of #2 on notes. Keep it up!",
         "a leader on equal points leads on notes")

    print("SyncErrorText")
    c.eq(SyncErrorText.forRep("422: request failed"),
         "This lead wasn't saved to the server. Some details weren't accepted. Open the lead, check the email and answers, then save.",
         "a 422 reads as plain words")
    c.ok(!SyncErrorText.forRep("422: request failed").contains("422"), "no status code is shown")
    c.eq(SyncErrorText.forRep("edit not synced (409): email taken"),
         "Your last edit wasn't saved to the server. Another lead at this event already uses this email. Open the lead and check it.",
         "an edit 409")
    c.eq(SyncErrorText.forRep(LeadRecordMessages.signIn), LeadRecordMessages.signIn, "an already plain message is kept")
    c.eq(SyncErrorText.forRep("Re-uploading the saved original photo…"), "Re-uploading the saved original photo…",
         "a progress note is kept")
    c.eq(SyncErrorText.forRep("-1: no HTTP response"), "Couldn't reach the server. Swipe left and tap Retry.",
         "no HTTP status reads as unreachable")
    c.eq(SyncErrorText.forRep("503: server unavailable"),
         "This lead wasn't saved to the server. The server is busy. Swipe left and tap Retry.",
         "a red 5xx row says to retry by hand")
    c.eq(SyncErrorText.forRep("409: request already in flight"),
         "This lead wasn't saved to the server. Swipe left and tap Retry.",
         "an in-flight 409 is not called a duplicate email")
    c.ok(SyncErrorText.forRep("409: duplicate lead").contains("already uses this email"), "a real conflict names the email")
}
/// The app's own plain messages (mirrored here: the app target is not importable from checks).
enum LeadRecordMessages { static let signIn = "Sign-in expired — sign in again to sync." }
await demoPolishChecks()

// MARK: - Demo polish, edge cases: server parity of the email check, leader copy, unmapped errors
@MainActor
func demoPolishEdgeChecks() {
    // The email check exists so a lead the server would reject with a 422 never leaves the form.
    // So every address it lets through must pass the server's validator (`EmailStr` on LeadCreate,
    // pydantic + email_validator). Verdicts below were read from the scanme-api image on 2026-10-18
    // (`TypeAdapter(EmailStr).validate_python`); re-read them if the server's validator changes.
    print("Normalize.isPlausibleEmail: server parity")
    let label64 = String(repeating: "b", count: 64), label63 = String(repeating: "b", count: 63)
    let overlong = String(repeating: "a", count: 64) + "@"
        + Array(repeating: String(repeating: "d", count: 63), count: 3).joined(separator: ".") + ".com"  // 260 chars
    let serverRejects = [
        // Special-use domains email_validator refuses even without a deliverability check.
        "alex@acme.local", "alex@acme.test", "alex@acme.invalid", "alex@host.localhost", "alex@acme.onion",
        "alex@1.in-addr.arpa",
        // Characters outside an unquoted local part: a comma or semicolon is an easy phone-keyboard typo.
        "alex,b@acme.com", "alex;b@acme.com", "a(b)@acme.com", "a<b@acme.com", "a\"b@acme.com", "a\\b@acme.com",
        "a[b]@acme.com",
        "alex@acme.co1", "alex@xn--bad.com", "alex@acme.com.", "alex@acme.co.uk.", "alex@a_b.com", "alex@1.2.3.4",
        "alex@\(label64).com", overlong,
    ]
    for bad in serverRejects {
        c.ok(!Normalize.isPlausibleEmail(bad), "the server rejects \(bad.prefix(48)), so Save must not accept it")
    }
    let serverAccepts = [
        "alex@acme.com", "ALEX@ACME.COM", "josé@acme.com", "😀@acme.com", "a!#$%&*+/=?^_`{|}~-@acme.com",
        "alex@ácme.com", "alex@acme.xn--p1ai", "alex@123.com", "alex@acme.123a", "alex@acme.example",
        "alex@\(label63).com",
    ]
    for good in serverAccepts {
        c.ok(Normalize.isPlausibleEmail(good), "the server accepts \(good.prefix(48)), so Save must too")
    }

    print("StatsCopy.chaseLine edges")
    func standing(_ rank: Int, _ id: UUID = UUID(), score: Int, notes: Int) -> LeaderboardStanding {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        let json = #"{"rank":\#(rank),"user_id":"\#(id.uuidString)","display_name":"Rep \#(rank)","total_leads":3,"#
            + #""scorable_leads":3,"leads_with_notes":\#(notes),"hot_leads":0,"leads_with_custom_fields":0,"#
            + #""score":\#(score),"note_rate":null}"#
        return try! d.decode(LeaderboardStanding.self, from: Data(json.utf8))  // swiftlint:disable:this force_try
    }
    // The server ranks by (score, notes), so a leader can share #2's score and lead on notes alone.
    let me = UUID()
    let aheadOnNotes = [standing(1, me, score: 9, notes: 3), standing(2, score: 9, notes: 1)]
    let line = StatsCopy.chaseLine(me: me, board: aheadOnNotes)
    c.ok(!line.hasPrefix("0 pts ahead"), "a leader who is ahead on notes is not '0 pts ahead' (got \(line))")
    c.eq(StatsCopy.chaseLine(me: me, board: [standing(1, me, score: 4, notes: 0)]), "Top of the board. Keep it up!",
         "alone on the board")
    c.eq(StatsCopy.chaseLine(me: me, board: [standing(1, score: 5, notes: 0), standing(2, me, score: 4, notes: 0)]),
         "2 pts to catch #1.", "one point behind needs two to pass, since an equal score still loses on notes")
    c.eq(StatsCopy.chaseLine(me: me, board: []), "Capture leads to join the board.", "an empty board")
    c.eq(StatsCopy.chaseLine(me: nil, board: aheadOnNotes), "Capture leads to join the board.", "no signed-in user")
    c.eq(StatsCopy.chaseLine(me: me, board: [standing(2, me, score: 4, notes: 0)]), "Keep capturing to climb the board.",
         "a board with no rank above mine (a partial page) still has a line")
    let zero = try! JSONDecoder().decode(LeaderboardWeights.self,  // swiftlint:disable:this force_try
                                         from: Data(#"{"scorable":0,"notes":0,"hot":0,"custom":0}"#.utf8))
    c.eq(StatsCopy.pointsRule(zero), "Points are turned off for this event.", "every weight zero")
    let blank = LeadOut(id: UUID(), clientUuid: me, eventId: UUID(), capturedBy: UUID(), email: nil, firstName: nil,
                        lastName: nil, company: nil, jobTitle: nil, country: nil, notes: nil, hotFlag: false,
                        scorable: false, sourceType: "photo", extractionState: "needs_review", needsReview: true,
                        consentBasis: "legitimate_interest", consentMethod: "event_default", dedupState: "primary",
                        capturedAt: "2026-05-04T09:00:00Z", createdAt: "2026-05-04T09:00:00Z")
    for job in [nil, "queued", "running"] as [String?] {
        let st = ExtractionStatusOut(leadId: UUID(), extractionState: "needs_review", needsReview: true, jobState: job)
        c.eq(CaptureOutcome.classify(lead: blank, status: st, localClientUUID: me), .saved,
             "a job that has not finished (\(job ?? "no job")) decides nothing, even with an empty lead")
    }
    c.eq(LeadsOverTimeBucket.spansDays([]), false, "an empty chart spans no days")
    c.eq(LeadsOverTimeBucket.dayLabel("not a date"), "not a date", "an unparseable hour falls back to its text")

    print("SyncErrorText edges")
    // `SyncService` stores "-1: <message>" for a send with no HTTP status (no response, a bad upload
    // URL). Once the retry budget is spent the row shows it in red, through `forRep`.
    for raw in ["-1: no HTTP response", "-1: no HTTP response from object store", "-1: bad upload URL"] {
        let text = SyncErrorText.forRep(raw)
        c.ok(!text.hasPrefix("-1"), "no raw status code reaches the rep for \(raw) (got \(text))")
    }
    for raw in ["edit not synced (abc): x", "edit not synced (", "99: x", "600: x", "", ":", "no colon here"] {
        c.eq(SyncErrorText.forRep(raw), raw, "an unrecognised \(raw.isEmpty ? "empty string" : raw) is kept as is")
    }
    for status in [400, 401, 403, 404, 409, 413, 422, 429, 500, 503, 599] {
        let text = SyncErrorText.forRep("\(status): zq-server-detail")
        c.ok(!text.contains("\(status)") && !text.contains("zq-server-detail"), "\(status) reads as plain words: \(text)")
        let edit = SyncErrorText.forRep("edit not synced (\(status)): zq-server-detail")
        c.ok(edit.hasPrefix("Your last edit wasn't saved"), "an edit \(status) says it was the edit")
    }
}
demoPolishEdgeChecks()

// MARK: - Server email lookup (LeadOut.enrichment): tolerant decoding and what the lead screen shows
print("LeadOut.enrichment")
do {
    let dec = JSONDecoder(); dec.keyDecodingStrategy = .convertFromSnakeCase
    func lead(_ enrichment: String?) -> String {
        let base = #"{"id":"00000000-0000-0000-0000-000000000001","client_uuid":"00000000-0000-0000-0000-000000000002","# +
            #""event_id":"00000000-0000-0000-0000-000000000003","captured_by":"00000000-0000-0000-0000-000000000004","# +
            #""email":null,"first_name":"Ada","last_name":"Lovelace","company":"Analytical Engines","job_title":null,"# +
            #""country":null,"notes":null,"hot_flag":false,"scorable":true,"source_type":"manual","extraction_state":null,"# +
            #""needs_review":false,"consent_basis":"legitimate_interest","consent_method":"event_default","# +
            #""dedup_state":"primary","captured_at":"2026-10-18T10:00:00Z","created_at":"2026-10-18T10:00:00Z""#
        return base + (enrichment.map { #","enrichment":"# + $0 } ?? "") + "}"
    }
    func decode(_ enrichment: String?) throws -> LeadOut { try dec.decode(LeadOut.self, from: Data(lead(enrichment).utf8)) }

    c.ok(try decode(nil).enrichment == nil, "an older server without the field decodes; no lookup shown")
    c.ok(try decode("null").enrichment == nil, "enrichment null decodes as no lookup")
    let full = try decode(#"{"state":"done","decision":"agreed","email":"ada@analytical.example","confidence":0.93,"# +
        #""providers":["sumble","claude"],"reason":"providers_agree","written":true,"simulated":true,"# +
        #""finished_at":"2026-10-18T10:01:00Z"}"#).enrichment
    c.eq(full, LeadEnrichment(state: "done", decision: "agreed", email: "ada@analytical.example", confidence: 0.93,
                              providers: ["sumble", "claude"], reason: "providers_agree", written: true,
                              simulated: true, finishedAt: "2026-10-18T10:01:00Z"),
         "the documented shape decodes field for field")
    c.ok(full?.isInFlight == false, "done is not in flight")
    for state in ["queued", "running"] {
        c.ok(try decode(#"{"state":"\#(state)"}"#).enrichment?.isInFlight == true, "\(state) is in flight")
    }
    // Tolerance: no shape a server sends here may fail the lead (and with it the whole list).
    let stateless = [#""done""#, "42", "[]", #"{}"#, #"{"state":7,"confidence":"high","providers":"sumble","written":"yes"}"#]
    for body in stateless {
        var decoded: LeadOut?
        do { decoded = try decode(body) } catch { decoded = nil }
        c.ok(decoded != nil, "an odd enrichment value does not fail the lead: \(body.prefix(30))")
        c.ok(decoded?.enrichment != nil && decoded?.enrichment.flatMap(EnrichmentPresentation.init) == nil,
             "an odd value with no readable state is hidden: \(body.prefix(30))")
    }
    let partial = try decode(#"{"state":"done","providers":["claude",3,null],"email":5,"future":{"x":1}}"#).enrichment
    c.ok(partial?.state == .done && partial?.email == nil && partial?.written == false,
         "a known state with odd fields keeps what it can read")
    c.eq(try decode(#"{"state":"done","providers":["claude",3,null],"email":5}"#).enrichment?.providers, ["claude"],
         "non-string providers are dropped, the rest kept")
    let unknown = try decode(#"{"state":"paused_for_billing","email":"x@y.example","written":false}"#).enrichment
    c.eq(unknown?.stateRaw, "paused_for_billing", "an unknown state keeps its raw value")
    c.ok(unknown?.state == nil && unknown.flatMap(EnrichmentPresentation.init) == nil, "an unknown state is hidden")
    c.ok(unknown?.isInFlight == false, "an unknown state is not watched")
    // The local store keeps it with the plain encoder; it must round-trip.
    if let full {
        c.eq(try JSONDecoder().decode(LeadEnrichment.self, from: JSONEncoder().encode(full)), full,
             "the stored copy round-trips through the plain cache coder")
    }

    func show(_ e: LeadEnrichment) -> EnrichmentPresentation? { EnrichmentPresentation(e) }
    let looking = show(LeadEnrichment(state: "queued"))
    c.eq(looking?.kind, .lookingUp, "queued shows as looking up")
    c.eq(looking?.title, "Looking up…", "looking-up copy")
    c.eq(show(LeadEnrichment(state: "running"))?.kind, .lookingUp, "running shows as looking up")
    let found = show(LeadEnrichment(state: "done", decision: "agreed", email: "ada@analytical.example",
                                    confidence: 0.934, providers: ["sumble", "claude"], written: true))
    c.eq(found?.kind, .found, "a written email shows as found")
    c.eq(found?.title, "Found by Sumble and Claude · 93%", "found copy names the providers and the confidence")
    c.eq(found?.accessibilityTitle, "Found by Sumble and Claude, 93 percent confidence", "VoiceOver gets words, not symbols")
    c.eq(found?.email, "ada@analytical.example", "found shows the email")
    c.ok(found?.canUseEmail == false, "a written email needs no Use this email")
    let review = show(LeadEnrichment(state: "done", decision: "single", email: "ada@analytical.example",
                                     confidence: 0.86, providers: ["claude"], reason: "unconfirmed_domain", written: false,
                                     simulated: true))
    c.eq(review?.kind, .candidate, "an unwritten candidate is for review")
    c.eq(review?.title, "Possible match · 86%", "review copy")
    c.eq(review?.detail, "Found by Claude. The email domain does not match the company. Check it before you use it.",
         "review detail names the source and the reason")
    c.ok(review?.canUseEmail == true, "a candidate can be used")
    c.ok(review?.simulated == true, "simulated is passed through for the label")
    c.eq(show(LeadEnrichment(state: "done", decision: "conflict", email: "a@b.example", reason: "brand_new_code"))?.detail,
         "The sources found different emails. Check it before you use it.", "an unknown reason falls back on the decision")
    let inUse = show(LeadEnrichment(state: "no_change", decision: "agreed", email: "a@b.example", confidence: 0.95,
                                    providers: ["sumble", "claude"], reason: "email_in_use"))
    c.eq(inUse?.kind, .candidate, "a collision still shows the candidate")
    c.ok(inUse?.canUseEmail == false, "an email another lead holds is not offered")
    // Reasons the server gives for a candidate it did not write, and whether the rep may use it.
    let reasons: [(String, String, Bool)] = [
        ("email_present", "The lead already has an email, so this one was not added.", false),
        ("rep_edited", "The email was cleared on purpose, so this one was not added. Check it before you use it.", true),
        ("not_primary", "This lead is a duplicate, so the email was not added.", false),
    ]
    for (reason, sentence, usable) in reasons {
        let shown = show(LeadEnrichment(state: "no_change", decision: "agreed", email: "a@b.example", confidence: 0.95,
                                        providers: ["sumble", "claude"], reason: reason))
        c.eq(shown?.kind, .candidate, "\(reason): the candidate still shows")
        c.eq(shown?.detail, "Found by Sumble and Claude. " + sentence, "\(reason): its sentence")
        c.eq(shown?.canUseEmail, usable, "\(reason): Use this email is \(usable ? "offered" : "hidden")")
    }
    c.eq(looking?.detail, "Finding a work email. The result shows here when it is ready.", "looking-up detail copy")
    let personal = show(LeadEnrichment(state: "done", decision: "agreed", email: nil, confidence: 0.93,
                                       providers: ["sumble", "claude"], reason: "consumer_mail"))
    c.eq(personal?.kind, .noEmail, "consumer mail (email null) shows no email")
    c.ok(personal?.email == nil && personal?.canUseEmail == false, "consumer mail offers nothing to use")
    c.eq(personal?.detail, "Only a personal email turned up, so it was not added.", "consumer mail copy")
    c.eq(show(LeadEnrichment(state: "not_found", decision: "none"))?.title, "No work email found", "not found copy")
    c.eq(show(LeadEnrichment(state: "failed", reason: "provider_error"))?.title, "Lookup didn’t finish", "failed copy")
    c.ok(show(LeadEnrichment(state: "skipped", reason: "insufficient_input")) == nil, "a skipped lookup is hidden")
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example", confidence: 1.7, written: true))?.title,
         "Email found · 100%", "no providers and an out-of-range confidence still read sensibly")
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example", providers: ["sumble", "Sumble", "zoominfo"],
                             written: true))?.title,
         "Found by Sumble and Zoominfo", "repeats drop, unknown providers are capitalized, no confidence no percent")
    c.eq(show(LeadEnrichment(state: "done", email: "", written: true))?.kind, .noEmail, "an empty email is no email")
} catch { c.ok(false, "LeadOut.enrichment threw: \(error)") }

// MARK: - FakeAPI email lookup (the UI test seam for the lead screen's lookup section)
print("FakeAPI enrichment")
do {
    let off = FakeAPI(teammate: .present)
    let offEvent = try await off.createEvent(EventCreate(name: "Off", timezone: "UTC", startsAt: "2026-09-07"))
    let offLeads = try await off.listLeads(eventId: offEvent.id).leads
    c.ok(offLeads.allSatisfy { $0.enrichment == nil }, "default: no lookup anywhere")
    c.eq(offLeads.first?.email, "grace@example.com", "default: the teammate keeps her email")

    let fake = FakeAPI(teammate: .present, enrichment: .written, enrichmentDelay: .milliseconds(400))
    let event = try await fake.createEvent(EventCreate(name: "Lookup", timezone: "UTC", startsAt: "2026-09-07"))
    let grace = try await fake.listLeads(eventId: event.id).leads[0]
    c.ok(grace.email == nil, "lookup on: the teammate starts without an email")
    c.eq(grace.enrichment?.stateRaw, "running", "before the delay: the lookup reads as running")
    let mine = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
        capturedAt: "2026-09-07T10:00:00Z", firstName: "Jo", lastName: "Lee", company: "North Wind"))
    c.eq(mine.enrichment?.stateRaw, "queued", "an ingest without an email answers queued")
    let typed = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
        capturedAt: "2026-09-07T10:00:00Z", email: "jo@x.example", firstName: "Jo", lastName: "Lee", company: "X"))
    c.ok(typed.enrichment == nil, "an ingest with an email is not looked up")
    var notes = LeadPatch()
    notes.notes = .set("met at the booth")
    c.eq(try await fake.patchLead(mine.id, notes).enrichment?.stateRaw, "running", "a PATCH answer still shows the lookup")
    try await Task.sleep(for: .milliseconds(600))
    let landed = try await fake.lead(grace.id)
    c.eq(landed.email, "grace.hopper@usnavy.example", "after the delay: the agreed email is written")
    c.ok(landed.enrichment?.written == true && landed.enrichment?.state == .done, "after the delay: done and written")
    c.ok((landed.updatedAt ?? "") > (grace.updatedAt ?? ""), "the write moves updated_at forward")
    c.eq(try await fake.patchLead(mine.id, notes).enrichment?.written, true, "the result survives a later PATCH")
    c.eq(try await fake.lead(mine.id).notes, "met at the booth", "and the PATCH is kept")

    let review = FakeAPI(teammate: .present, enrichment: .review)
    let reviewEvent = try await review.createEvent(EventCreate(name: "Review", timezone: "UTC", startsAt: "2026-09-07"))
    let candidate = try await review.listLeads(eventId: reviewEvent.id).leads[0]
    c.ok(candidate.email == nil, "review: no email is written")
    c.eq(candidate.enrichment?.email, "grace.hopper@usnavy.example", "review: the candidate is offered")
    c.eq(candidate.enrichment?.decision, "single", "review: one source")
} catch { c.ok(false, "FakeAPI enrichment threw: \(error)") }

// MARK: - Email lookup edges: every state, every reason, odd values
print("EnrichmentPresentation edges")
do {
    func show(_ e: LeadEnrichment) -> EnrichmentPresentation? { EnrichmentPresentation(e) }
    // Only queued and running are watched; every other known state ends the watcher.
    for state in LeadEnrichment.State.allCases {
        let e = LeadEnrichment(state: state.rawValue)
        c.eq(e.state, state, "\(state.rawValue) parses back to its case")
        c.eq(e.isInFlight, state == .queued || state == .running, "\(state.rawValue): in flight only when queued/running")
        c.eq(show(e) == nil, state == .skipped, "\(state.rawValue): only skipped is hidden")
    }
    // A state from the server is matched exactly: no case folding or trimming.
    for raw in ["DONE", " running", "Queued"] {
        c.ok(LeadEnrichment(state: raw).state == nil && !LeadEnrichment(state: raw).isInFlight,
             "'\(raw)' is not a known state and is not watched")
    }
    // A failed or not-found lookup never offers an email, even if the server sent one.
    for state in ["failed", "not_found"] {
        let p = show(LeadEnrichment(state: state, email: "a@b.example", confidence: 0.9, written: true))
        c.ok(p?.email == nil && p?.canUseEmail == false, "\(state) hides a stray email")
    }
    // Every documented reason reads as a sentence, never a raw code.
    let reasons = ["low_confidence", "single_provider", "sumble_only", "unconfirmed_domain", "providers_disagree",
                   "consumer_mail", "email_in_use", "insufficient_input", "provider_forbidden", "provider_error",
                   "not_found"]
    for reason in reasons {
        let p = show(LeadEnrichment(state: "done", decision: "single", email: "a@b.example", reason: reason))
        c.ok(p?.detail?.hasSuffix(".") == true && p?.detail?.contains("_") == false,
             "reason \(reason) shows a plain sentence: \(p?.detail ?? "nil")")
    }
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example"))?.detail, "Check it before you use it.",
         "a candidate with no reason, decision or providers still tells the rep to check it")
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example"))?.title, "Possible match",
         "a candidate with no confidence has no percent")
    let writtenNoEmail = show(LeadEnrichment(state: "done", email: nil, written: true))
    c.eq(writtenNoEmail?.kind, .noEmail, "written with no email is not shown as found")
    c.ok(writtenNoEmail?.canUseEmail == false, "nothing to use when no email came back")
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example", confidence: -0.2, written: true))?.title,
         "Email found · 0%", "a negative confidence clamps to 0%")
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example", confidence: .nan, written: true))?.title,
         "Email found", "a NaN confidence built in code shows no percent")
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example", confidence: 0.995, written: true))?.title,
         "Email found · 100%", "rounding to a whole percent")
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example", providers: ["  ", "", " claude "], written: true))?.title,
         "Found by Claude", "blank providers drop; padded names are trimmed")
    c.eq(show(LeadEnrichment(state: "done", email: "a@b.example", providers: ["a", "b", "c"], written: true))?.title,
         "Found by A, B and C", "three providers read as a list")
    c.eq(show(LeadEnrichment(state: "done", email: "josé@exämple.example", written: true))?.email, "josé@exämple.example",
         "a unicode email passes through unchanged")

    let dec = JSONDecoder(); dec.keyDecodingStrategy = .convertFromSnakeCase
    func decode(_ json: String) -> LeadEnrichment? { try? dec.decode(LeadEnrichment.self, from: Data(json.utf8)) }
    c.eq(decode(#"{"state":"done","confidence":1,"written":true,"email":"a@b.example"}"#)?.confidence, 1.0,
         "an integer confidence decodes")
    c.ok(decode(#"{"state":"done","confidence":1e400}"#)?.confidence == nil, "an out-of-range number is dropped, not fatal")
    c.ok(decode(#"{"state":"running","written":1,"simulated":"true"}"#).map { !$0.written && !$0.simulated } == true,
         "non-boolean flags read as false")
    c.eq(decode(#"{"state":"done","finished_at":"2026-10-18T10:01:00Z"}"#)?.finishedAt, "2026-10-18T10:01:00Z",
         "finished_at maps through the snake-case decoder")
}

print("FakeAPI enrichment edges")
do {
    let fake = FakeAPI(enrichment: .written, enrichmentDelay: .milliseconds(300))
    let event = try await fake.createEvent(EventCreate(name: "Edges", timezone: "UTC", startsAt: "2026-09-07"))
    let photo = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
        capturedAt: "2026-09-07T10:00:00Z", sourceType: "photo", firstName: "Jo", lastName: "Lee", company: "X",
        imageObjectKey: "uploads/x.jpg"))
    c.ok(photo.enrichment == nil, "a photo ingest is not looked up (extraction may find the email)")
    let blank = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
        capturedAt: "2026-09-07T10:00:00Z", email: "", firstName: "Bo", lastName: "Ray", company: "Y"))
    c.eq(blank.enrichment?.stateRaw, "queued", "a blank email counts as no email")

    // Idempotent replay: the same ingest again answers with the lead's current state.
    let key = UUID()
    let create = LeadCreate(clientUuid: key, capturedAt: "2026-09-07T10:00:00Z", firstName: "Al", lastName: "Kay", company: "Z")
    let first = try await fake.ingestLead(eventId: event.id, lead: create)
    let replay = try await fake.ingestLead(eventId: event.id, lead: create)
    let now = try await fake.lead(first.id)
    c.eq(replay.id, first.id, "replay returns the same lead")
    c.eq(replay.enrichment?.isInFlight, now.enrichment?.isInFlight,
         "a replayed ingest reports the lookup GET /leads/{id} reports at the same moment")

    // The rep's email lands first: the lookup must not overwrite it.
    var mine = LeadPatch()
    mine.email = .set("al@rep-typed.example")
    _ = try await fake.patchLead(first.id, mine)
    try await Task.sleep(for: .milliseconds(450))
    let landed = try await fake.lead(first.id)
    c.eq(landed.email, "al@rep-typed.example", "a rep's email wins over the lookup")
    c.ok(landed.enrichment?.written == false && landed.enrichment?.email == "al.kay@z.example",
         "the lookup lands as an unwritten candidate instead")

    // Deleting a lead mid-lookup drops its pending result.
    let doomed = try await fake.ingestLead(eventId: event.id, lead: LeadCreate(
        capturedAt: "2026-09-07T10:00:00Z", firstName: "Cy", lastName: "Doe", company: "W"))
    try await fake.deleteLead(doomed.id)
    var gone = false
    do { _ = try await fake.lead(doomed.id) } catch let e as APIError { gone = e.status == 404 }
    c.ok(gone, "a deleted lead reads as 404, not a running lookup")
} catch { c.ok(false, "FakeAPI enrichment edges threw: \(error)") }

// MARK: - withTimeLimit (the capture screen's photo-library loads)

/// Set by an operation that saw its cancellation. Each check awaits its own operation first.
final class CancelFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var value = false
    var isSet: Bool { lock.withLock { value } }
    func set() { lock.withLock { value = true } }
}

struct LoadFailed: Error, Equatable {}

func timeLimitChecks() async {
    print("withTimeLimit")
    let fast = try? await withTimeLimit(.seconds(5)) { 42 }
    c.eq(fast, 42, "a result inside the limit comes back")

    do {
        _ = try await withTimeLimit(.seconds(5)) { () async throws -> Int in throw LoadFailed() }
        c.ok(false, "an operation's own error is rethrown")
    } catch { c.ok(error is LoadFailed, "an operation's own error is rethrown, not \(error)") }

    // The fault on the capture screen: a load that never returns and ignores cancellation.
    let started = ContinuousClock.now
    do {
        _ = try await withTimeLimit(.milliseconds(300)) { () async -> Int in
            await withUnsafeContinuation { (_: UnsafeContinuation<Int, Never>) in }
        }
        c.ok(false, "a load that never returns times out")
    } catch let error as TimedOut {
        c.eq(error.limit, .milliseconds(300), "the timeout names its limit")
    } catch { c.ok(false, "a load that never returns throws TimedOut, not \(error)") }
    let waited = ContinuousClock.now - started
    c.ok(waited >= .milliseconds(300) && waited < .seconds(3),
         "the timeout comes at the limit, not before and not much later (\(waited))")

    // An operation that honors cancellation is told to stop when its limit passes.
    let cancelled = CancelFlag()
    _ = try? await withTimeLimit(.milliseconds(100)) { () async throws -> Int in
        do { try await Task.sleep(for: .seconds(30)) } catch { cancelled.set(); throw error }
        return 0
    }
    try? await Task.sleep(for: .milliseconds(200))
    c.ok(cancelled.isSet, "the timed-out operation is cancelled")

    // A caller that is cancelled stops waiting at once, even for a load that never returns.
    let caller = Task {
        try await withTimeLimit(.seconds(30)) { () async -> Int in
            await withUnsafeContinuation { (_: UnsafeContinuation<Int, Never>) in }
        }
    }
    try? await Task.sleep(for: .milliseconds(100))
    caller.cancel()
    let cancelStart = ContinuousClock.now
    let outcome = await caller.result
    c.ok(ContinuousClock.now - cancelStart < .seconds(3), "a cancelled caller stops waiting at once")
    if case .failure(let error) = outcome {
        c.ok(error is CancellationError, "a cancelled caller gets CancellationError, not \(error)")
    } else { c.ok(false, "a cancelled caller gets CancellationError, not a result") }
}

await timeLimitChecks()

// MARK: - UI tests read hittability and take screenshots only through their helper files

/// ios/UITests, found from this file like `contractsDirectory`. SCANME_UITESTS_DIR overrides it.
func uiTestsDirectory() -> URL {
    if let dir = ProcessInfo.processInfo.environment["SCANME_UITESTS_DIR"], !dir.isEmpty {
        return URL(fileURLWithPath: dir, isDirectory: true)
    }
    var root = URL(fileURLWithPath: #filePath)
    for _ in 0..<4 { root.deleteLastPathComponent() }  // main.swift, ScanmeKitChecks, Sources, ScanmeKit
    return root.appendingPathComponent("UITests", isDirectory: true)
}

/// A call that UI tests may make only in `helper`.
struct UITestSourceRule {
    let pattern: String
    let helper: String
    let advice: String
}

let uiTestSourceRules = [
    // While a sheet covers an element, reading `isHittable` can fail the test with "Failed to
    // determine hittability" instead of returning false. Matches property reads and predicate strings.
    UITestSourceRule(pattern: "isHittable(?![A-Za-z0-9_])", helper: "XCUIElement+Tapping.swift",
                     advice: "reads isHittable directly; use isHittableNow, waitUntilHittable, or tapWhenHittable"),
    // On a slow hosted runner a screenshot request can time out and fail the test; the helper skips
    // screenshots on CI.
    UITestSourceRule(pattern: "\\.screenshot\\(\\)", helper: "XCTestCase+Screenshots.swift",
                     advice: "takes a screenshot directly; use attachScreenshot(of:named:)"),
]

/// The 1-based lines of `source` whose code matches `pattern`. Text after `//` is a comment and
/// is skipped.
func uiTestSourceLines(matching pattern: String, in source: String) -> [Int] {
    let regex = try! NSRegularExpression(pattern: pattern)
    var lines: [Int] = []
    for (index, line) in source.components(separatedBy: "\n").enumerated() {
        let code = line.range(of: "//").map { String(line[..<$0.lowerBound]) } ?? line
        if regex.firstMatch(in: code, range: NSRange(code.startIndex..., in: code)) != nil {
            lines.append(index + 1)
        }
    }
    return lines
}

func uiTestSourceChecks() {
    print("UI tests: helper-only calls")
    // The guard itself: these must be found, so a broken pattern cannot pass every file.
    let sample = """
        let a = button.isHittableNow
        // A comment that names isHittable and app.screenshot() is fine.
        while !button.isHittable { app.swipeUp() }
        XCTAssertFalse(sheet.isHittable, "covered")
        let p = NSPredicate(format: "exists == true AND isHittable == true")
        button.tapWhenHittable(); _ = button.waitUntilHittable()
        let shot = XCTAttachment(screenshot: app.screenshot())
        attachScreenshot(of: XCUIScreen.main, named: "home")
        """
    c.eq(uiTestSourceLines(matching: uiTestSourceRules[0].pattern, in: sample), [3, 4, 5],
         "the hittability guard finds direct reads and skips comments and helpers")
    c.eq(uiTestSourceLines(matching: uiTestSourceRules[1].pattern, in: sample), [7],
         "the screenshot guard finds direct screenshots and skips comments and the helper")

    let dir = uiTestsDirectory()
    let names = ((try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? [])
        .filter { $0.hasSuffix(".swift") }.sorted()
    c.ok(names.count > 2, "UI tests: no test files in \(dir.path)")
    for rule in uiTestSourceRules {
        c.ok(names.contains(rule.helper), "UI tests: \(rule.helper) is in \(dir.path)")
    }
    for name in names {
        let source = (try? String(contentsOf: dir.appendingPathComponent(name), encoding: .utf8)) ?? ""
        c.ok(!source.isEmpty, "UI tests: cannot read \(name)")
        for rule in uiTestSourceRules where name != rule.helper {
            let lines = uiTestSourceLines(matching: rule.pattern, in: source)
            c.ok(lines.isEmpty, "UI tests: \(name) \(rule.advice) (line(s) \(lines))")
        }
    }
    print("  checked \(names.count) files in \(dir.path)")
}

uiTestSourceChecks()

c.summary()
