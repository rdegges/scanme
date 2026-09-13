import Foundation

public struct APIError: Error, Equatable, Sendable {
    public let status: Int
    public let message: String
    public var isCaptureImageExpired: Bool { status == 422 && message == "capture_image_expired" }

    public init(status: Int, message: String) {
        self.status = status
        self.message = message
    }
}

public enum HTTPMethod: String, Sendable {
    case get = "GET"
    case post = "POST"
    case patch = "PATCH"
    case delete = "DELETE"
}

/// Client for the scanme `/v1` API (BUILD_PLAN §19). Foundation/URLSession only, so it
/// builds and unit-tests on macOS and links unchanged into the iOS app.
public final class APIClient: Sendable {
    private let baseURLProvider: @Sendable () -> URL
    private let session: URLSession
    private let tokens: TokenStoring
    private let unauthorized = UnauthorizedHandler()

    public func setUnauthorizedHandler(_ handler: (@Sendable (APIError) -> Void)?) {
        unauthorized.set(handler)
    }

    /// The server every request goes to, read at request time so a URL the user saves in
    /// Settings applies to the next call without a relaunch.
    public var baseURL: URL { baseURLProvider() }

    public convenience init(baseURL: URL, tokens: TokenStoring, session: URLSession = .shared) {
        self.init(baseURL: { baseURL }, tokens: tokens, session: session)
    }

    public init(
        baseURL: @escaping @Sendable () -> URL, tokens: TokenStoring, session: URLSession = .shared
    ) {
        self.baseURLProvider = baseURL
        self.tokens = tokens
        self.session = session
    }

    private static func encoder() -> JSONEncoder {
        let e = JSONEncoder()
        e.keyEncodingStrategy = .convertToSnakeCase
        return e
    }

    private static func decoder() -> JSONDecoder {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }

    private func makeRequest(
        _ method: HTTPMethod,
        _ path: String,
        body: Data? = nil,
        authorized: Bool,
        idempotencyKey: String? = nil,
        bearerOverride: String? = nil
    ) -> URLRequest {
        var req = URLRequest(url: url(for: path))
        req.httpMethod = method.rawValue
        if let body {
            req.httpBody = body
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        if let idempotencyKey {
            req.setValue(idempotencyKey, forHTTPHeaderField: "Idempotency-Key")
        }
        if let bearerOverride {
            req.setValue("Bearer \(bearerOverride)", forHTTPHeaderField: "Authorization")
        } else if authorized, let token = tokens.accessToken {
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        return req
    }

    /// A path may carry a query ("v1/events/…/export?format=csv"). `appendingPathComponent` would
    /// escape the "?" into the path, so the query is split off and set as a query.
    private func url(for path: String) -> URL {
        let parts = path.split(separator: "?", maxSplits: 1, omittingEmptySubsequences: false)
        var url = baseURL.appendingPathComponent(String(parts[0]))
        if parts.count == 2, var components = URLComponents(url: url, resolvingAgainstBaseURL: false) {
            components.percentEncodedQuery = String(parts[1])
            url = components.url ?? url
        }
        return url
    }

    private func perform<T: Decodable>(_ req: URLRequest, as: T.Type) async throws -> T {
        let (data, response) = try await session.data(for: req)
        guard let http = response as? HTTPURLResponse else {
            throw APIError(status: -1, message: "no HTTP response")
        }
        guard (200..<300).contains(http.statusCode) else {
            let detail = (try? Self.decoder().decode([String: String].self, from: data))?["detail"]
            throw APIError(status: http.statusCode, message: detail ?? "request failed")
        }
        if T.self == EmptyResponse.self {
            return EmptyResponse() as! T  // swiftlint:disable:this force_cast
        }
        if T.self == Data.self {
            return data as! T  // swiftlint:disable:this force_cast — raw body (exports)
        }
        return try Self.decoder().decode(T.self, from: data)
    }

    /// Run an authorized request; on a 401 (access token expired) refresh once and retry, so the
    /// app doesn't silently de-auth when the short-lived access token lapses mid-session. The
    /// request is rebuilt on retry so it picks up the refreshed token. Auth endpoints pass
    /// `authorized: false`, so `refresh()` itself never recurses here.
    private func performAuthed<T: Decodable>(
        as type: T.Type, authorized: Bool, _ build: () -> URLRequest
    ) async throws -> T {
        let origin = baseURL
        let originalRefresh = tokens.refreshToken
        do {
            let result = try await perform(build(), as: type)
            guard !authorized || (baseURL == origin && tokens.refreshToken == originalRefresh) else {
                throw CancellationError()
            }
            return result
        } catch let original as APIError where original.status == 401 && authorized {
            guard baseURL == origin, tokens.refreshToken == originalRefresh else { throw CancellationError() }
            guard tokens.refreshToken != nil else { throw unauthorized.fire(original) }
            do {
                _ = try await refresh()
            } catch let refreshError as APIError where refreshError.isAccountDisabled {
                guard baseURL == origin, tokens.refreshToken == originalRefresh else { throw CancellationError() }
                // The refresh knows more than the original 401 did: the account is gone.
                throw unauthorized.fire(refreshError)
            } catch let refreshError as APIError where refreshError.status == 401 {
                guard baseURL == origin, tokens.refreshToken == originalRefresh else { throw CancellationError() }
                throw unauthorized.fire(original)
            } catch {
                // Losing the network while renewing an expired access token is not a revoked
                // session. Preserve credentials and let the offline queue retry later.
                throw error
            }
            guard baseURL == origin else { throw CancellationError() }
            let refreshedSession = tokens.refreshToken
            do {
                let result = try await perform(build(), as: type)  // retry once with the refreshed token
                guard baseURL == origin, tokens.refreshToken == refreshedSession else { throw CancellationError() }
                return result
            } catch let retryError as APIError where retryError.status == 401 {
                guard baseURL == origin, tokens.refreshToken == refreshedSession else { throw CancellationError() }
                throw unauthorized.fire(retryError)
            }
        }
    }

    private func send<Body: Encodable, T: Decodable>(
        _ method: HTTPMethod,
        _ path: String,
        body: Body,
        as: T.Type,
        authorized: Bool = true,
        idempotencyKey: String? = nil,
        bearerOverride: String? = nil
    ) async throws -> T {
        let data = try Self.encoder().encode(body)
        return try await performAuthed(as: T.self, authorized: authorized && bearerOverride == nil) {
            self.makeRequest(
                method, path, body: data, authorized: authorized,
                idempotencyKey: idempotencyKey, bearerOverride: bearerOverride
            )
        }
    }

    private func get<T: Decodable>(_ path: String, as: T.Type) async throws -> T {
        try await performAuthed(as: T.self, authorized: true) {
            self.makeRequest(.get, path, authorized: true)
        }
    }

    // MARK: - Auth
    public func authConfig() async throws -> AuthConfigResponse {
        try await perform(makeRequest(.get, "v1/auth/config", authorized: false), as: AuthConfigResponse.self)
    }

    public func devSignIn(email: String) async throws -> TokenResponse {
        let origin = baseURL
        let tokens = try await send(.post, "v1/auth/dev", body: ["email": email], as: TokenResponse.self, authorized: false)
        guard baseURL == origin else { throw CancellationError() }
        store(tokens)
        return tokens
    }

    public func oidcSignIn(code: String, codeVerifier: String) async throws -> TokenResponse {
        let origin = baseURL
        let body = ["code": code, "code_verifier": codeVerifier]
        let tokens = try await send(.post, "v1/auth/oidc", body: body, as: TokenResponse.self, authorized: false)
        guard baseURL == origin else { throw CancellationError() }
        store(tokens)
        return tokens
    }

    public func emailStart(email: String) async throws -> EmailStartResponse {
        try await send(.post, "v1/auth/email/start", body: ["email": email], as: EmailStartResponse.self, authorized: false)
    }

    public func emailVerify(authRequestId: UUID, code: String) async throws -> TokenResponse {
        let origin = baseURL
        let body = ["auth_request_id": authRequestId.uuidString, "code": code]
        let tokens = try await send(.post, "v1/auth/email/verify", body: body, as: TokenResponse.self, authorized: false)
        guard baseURL == origin else { throw CancellationError() }
        store(tokens)
        return tokens
    }

    public func refresh() async throws -> TokenResponse {
        guard let rt = tokens.refreshToken else { throw APIError(status: 401, message: "no refresh token") }
        let origin = baseURL
        let tokens = try await send(.post, "v1/auth/refresh", body: ["refresh_token": rt], as: TokenResponse.self, authorized: false)
        guard baseURL == origin, self.tokens.refreshToken == rt else { throw CancellationError() }
        store(tokens)
        return tokens
    }

    public func me() async throws -> MeResponse { try await get("v1/me", as: MeResponse.self) }

    public func company() async throws -> CompanyOut { try await get("v1/company", as: CompanyOut.self) }

    // MARK: - Events
    public func listEvents() async throws -> [EventOut] { try await get("v1/events", as: [EventOut].self) }

    public func createEvent(_ event: EventCreate) async throws -> EventOut {
        try await send(.post, "v1/events", body: event, as: EventOut.self)
    }

    public func event(_ id: UUID) async throws -> EventDetail {
        try await get("v1/events/\(id.uuidString)", as: EventDetail.self)
    }

    public func addCustomField(eventId: UUID, field: CustomFieldCreate) async throws -> CustomFieldOut {
        try await send(.post, "v1/events/\(eventId.uuidString)/custom-fields", body: field, as: CustomFieldOut.self)
    }

    public func patchEvent(_ id: UUID, _ patch: EventPatch) async throws -> EventOut {
        try await send(.patch, "v1/events/\(id.uuidString)", body: patch, as: EventOut.self)
    }

    public func deleteCustomField(eventId: UUID, fieldId: UUID) async throws {
        _ = try await performAuthed(as: EmptyResponse.self, authorized: true) {
            self.makeRequest(.delete, "v1/events/\(eventId.uuidString)/custom-fields/\(fieldId.uuidString)", authorized: true)
        }
    }

    // MARK: - Team
    public func listUsers() async throws -> [UserOut] {
        try await get("v1/users", as: [UserOut].self)
    }

    public func patchUser(_ id: UUID, _ patch: UserPatch) async throws -> UserOut {
        try await send(.patch, "v1/users/\(id.uuidString)", body: patch, as: UserOut.self)
    }

    public func exportLeads(eventId: UUID, format: ExportFormat) async throws -> Data {
        try await performAuthed(as: Data.self, authorized: true) {
            self.makeRequest(.get, Export.path(eventId: eventId, format: format), authorized: true)
        }
    }

    // MARK: - Leads
    public func ingestLead(eventId: UUID, lead: LeadCreate) async throws -> LeadOut {
        try await send(
            .post, "v1/events/\(eventId.uuidString)/leads", body: lead, as: LeadOut.self,
            idempotencyKey: lead.clientUuid.uuidString
        )
    }

    public func listLeads(eventId: UUID) async throws -> LeadListResponse {
        try await get("v1/events/\(eventId.uuidString)/leads", as: LeadListResponse.self)
    }

    public func lead(_ id: UUID) async throws -> LeadOut {
        try await get("v1/leads/\(id.uuidString)", as: LeadOut.self)
    }

    public func leadImage(_ id: UUID) async throws -> Data {
        try await performAuthed(as: Data.self, authorized: true) {
            var request = self.makeRequest(.get, "v1/leads/\(id.uuidString)/image", authorized: true)
            request.cachePolicy = .reloadIgnoringLocalCacheData
            return request
        }
    }

    public func patchLead(_ id: UUID, _ patch: LeadPatch) async throws -> LeadOut {
        try await send(.patch, "v1/leads/\(id.uuidString)", body: patch, as: LeadOut.self)
    }

    public func deleteLead(_ id: UUID) async throws {
        _ = try await performAuthed(as: EmptyResponse.self, authorized: true) {
            self.makeRequest(.delete, "v1/leads/\(id.uuidString)", authorized: true)
        }
    }

    public func extractionStatus(leadId: UUID) async throws -> ExtractionStatusOut {
        try await get("v1/leads/\(leadId.uuidString)/extraction", as: ExtractionStatusOut.self)
    }

    // MARK: - Stats & leaderboard
    public func eventStats(eventId: UUID) async throws -> EventStatsOut {
        try await get("v1/events/\(eventId.uuidString)/stats", as: EventStatsOut.self)
    }

    public func myStats(eventId: UUID) async throws -> PersonalStatsOut {
        try await get("v1/events/\(eventId.uuidString)/stats/me", as: PersonalStatsOut.self)
    }

    public func leaderboard(eventId: UUID) async throws -> LeaderboardResponse {
        try await get("v1/events/\(eventId.uuidString)/leaderboard", as: LeaderboardResponse.self)
    }

    // MARK: - Image upload (presigned PUT)
    public func presignUpload(contentType: String, ext: String) async throws -> UploadResponse {
        struct Body: Encodable { let contentType: String; let ext: String }
        return try await send(
            .post, "v1/uploads", body: Body(contentType: contentType, ext: ext), as: UploadResponse.self
        )
    }

    /// PUT the captured image file directly to the presigned object-store URL. File-backed so
    /// the bytes never sit in memory; Content-Type must match what the presign was signed for.
    public func uploadImage(to url: URL, fileURL: URL, contentType: String) async throws {
        var req = URLRequest(url: url)
        req.httpMethod = "PUT"
        req.setValue(contentType, forHTTPHeaderField: "Content-Type")
        let (_, response) = try await session.upload(for: req, fromFile: fileURL)
        guard let http = response as? HTTPURLResponse else {
            throw APIError(status: -1, message: "no HTTP response from object store")
        }
        guard (200..<300).contains(http.statusCode) else {
            throw APIError(status: http.statusCode, message: "image upload failed")
        }
    }

    private func store(_ t: TokenResponse) {
        tokens.accessToken = t.accessToken
        tokens.refreshToken = t.refreshToken
    }
}

// MARK: - small request/response shapes
public struct EmailStartResponse: Codable, Sendable, Equatable { public let authRequestId: UUID }
public struct LeadListResponse: Codable, Sendable, Equatable { public let leads: [LeadOut]; public let count: Int }
public struct EmptyResponse: Codable, Sendable, Equatable { public init() {} }

public struct UploadResponse: Codable, Sendable, Equatable {
    public let uploadUrl: String
    public let objectKey: String
    public let expiresIn: Int
    public init(uploadUrl: String, objectKey: String, expiresIn: Int) {
        self.uploadUrl = uploadUrl; self.objectKey = objectKey; self.expiresIn = expiresIn
    }
}

/// Status of a lead's async vision extraction (poll after a photo capture until terminal).
public struct ExtractionStatusOut: Codable, Sendable, Equatable {
    public let leadId: UUID
    public let jobId: UUID?
    public let extractionState: String?
    public let needsReview: Bool
    public let overallConfidence: Double?
    public let jobState: String?
    public let modelUsed: String?
    public let attempts: Int
    public let error: String?
    public init(
        leadId: UUID, jobId: UUID? = nil, extractionState: String? = nil, needsReview: Bool = false,
        overallConfidence: Double? = nil, jobState: String? = nil, modelUsed: String? = nil,
        attempts: Int = 0, error: String? = nil
    ) {
        self.leadId = leadId; self.jobId = jobId; self.extractionState = extractionState
        self.needsReview = needsReview; self.overallConfidence = overallConfidence
        self.jobState = jobState; self.modelUsed = modelUsed; self.attempts = attempts; self.error = error
    }
}

public struct EventCreate: Codable, Sendable, Equatable {
    public var name: String
    public var timezone: String
    public var startsAt: String
    public var endsAt: String?
    public var location: String?
    public var description: String?
    public var campaignName: String?
    public init(name: String, timezone: String, startsAt: String, endsAt: String? = nil, location: String? = nil,
                description: String? = nil, campaignName: String? = nil) {
        self.name = name; self.timezone = timezone; self.startsAt = startsAt; self.endsAt = endsAt; self.location = location
        self.description = description; self.campaignName = campaignName
    }
}

public struct CustomFieldCreate: Codable, Sendable, Equatable {
    public var key: String
    public var label: String
    public var fieldType: String
    public var options: [String]?
    public var required: Bool
    public var scope: String
    public var sortOrder: Int
    public init(key: String, label: String, fieldType: String, options: [String]? = nil, required: Bool = false, scope: String = "lead", sortOrder: Int = 0) {
        self.key = key; self.label = label; self.fieldType = fieldType; self.options = options
        self.required = required; self.scope = scope; self.sortOrder = sortOrder
    }
}

public extension APIError {
    /// The one 401 body the server guarantees: the account was disabled, not just the token expired.
    static let accountDisabledDetail = "account_disabled"
    var isAccountDisabled: Bool { status == 401 && message == Self.accountDisabledDetail }
}

/// The one place a dead session is reported from, whatever request found it. Guarded by a lock
/// because requests complete on arbitrary threads.
final class UnauthorizedHandler: @unchecked Sendable {
    private let lock = NSLock()
    private var handler: (@Sendable (APIError) -> Void)?

    func set(_ handler: (@Sendable (APIError) -> Void)?) {
        lock.withLock { self.handler = handler }
    }

    /// Reports `error` and returns it, so call sites read `throw unauthorized.fire(error)`.
    func fire(_ error: APIError) -> APIError {
        let handler = lock.withLock { self.handler }
        handler?(error)
        return error
    }
}
