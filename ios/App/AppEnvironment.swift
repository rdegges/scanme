import Foundation
import Observation
import ScanmeKit

/// Per-instance backend URL. Snyk's App Store build bakes one in; an OSS/self-host build
/// lets the user enter their server URL on first run (BUILD_PLAN §6.3). Stored in UserDefaults.
enum BackendConfig {
    private static let key = "scanme.backendURL"
    static let `default` = URL(string: "http://localhost:8000")!

    static var url: URL {
        get { UserDefaults.standard.string(forKey: key).flatMap(URL.init) ?? `default` }
        set { UserDefaults.standard.set(newValue.absoluteString, forKey: key) }
    }
}

/// Session state the UI observes: whether we're signed in, the current user, and the
/// active tenant/role. A signed-in user with no active tenant must create/join an org.
@MainActor
@Observable
final class Session {
    var me: MeResponse?
    var activeTenantId: UUID?
    var activeRole: String?

    var isSignedIn: Bool { me != nil }
    var hasActiveTenant: Bool { activeTenantId != nil }

    func reset() {
        me = nil
        activeTenantId = nil
        activeRole = nil
    }
}

/// Root object graph, created once at launch and injected into the SwiftUI environment.
@MainActor
@Observable
final class AppEnvironment {
    let tokenStore: TokenStoring
    let api: any ScanmeAPI
    let session = Session()
    let isUITest: Bool

    init(baseURL: URL = BackendConfig.url) {
        #if DEBUG
        // UI-test mode — DEBUG-only, so the bypass and FakeAPI are stripped from release builds.
        // Installs a pre-seeded signed-in session + in-memory backend so XCUITest drives the
        // post-auth flow deterministically with no server and no OTP.
        if ProcessInfo.processInfo.environment["UITEST"] == "1" {
            isUITest = true
            let fake = FakeAPI()
            api = fake
            tokenStore = InMemoryTokenStore()
            let me = fake.seededMe()
            session.me = me
            session.activeTenantId = me.activeTenantId
            session.activeRole = "owner"
            return
        }
        #endif
        isUITest = false
        let store = KeychainTokenStore()
        tokenStore = store
        // Background-capable session so the sync worker can run while backgrounded.
        let config = URLSessionConfiguration.default
        config.waitsForConnectivity = true
        api = APIClient(baseURL: baseURL, tokens: store, session: URLSession(configuration: config))
    }

    /// On launch, if we hold tokens, hydrate the session from /v1/me (refreshing on 401).
    func bootstrap() async {
        guard tokenStore.accessToken != nil else { return }
        do {
            try await loadMe()
        } catch {
            // Access token likely expired; try one refresh then reload.
            if (try? await api.refresh()) != nil {
                try? await loadMe()
            } else {
                signOut()
            }
        }
    }

    func loadMe() async throws {
        let me = try await api.me()
        session.me = me
        session.activeTenantId = me.activeTenantId
        session.activeRole = me.memberships.first { $0.teamId == me.activeTenantId }?.role
    }

    func signOut() {
        tokenStore.clear()
        session.reset()
    }
}
