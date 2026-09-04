import Foundation
import Observation
import ScanmeKit

/// Per-instance backend URL. A company's App Store build bakes one in; an OSS/self-host build
/// lets the user enter their server URL on first run (BUILD_PLAN §6.3). Stored in UserDefaults.
enum BackendConfig {
    private static let key = "scanme.backendURL"
    static let `default` = URL(string: "http://localhost:8000")!

    static var url: URL {
        get { UserDefaults.standard.string(forKey: key).flatMap(URL.init) ?? `default` }
        set { UserDefaults.standard.set(newValue.absoluteString, forKey: key) }
    }
}

/// Session state the UI observes: whether we're signed in and the current user. Single-tenant —
/// there's one company per deployment, so there's no org to create/join; sign-in lands on Events.
@MainActor
@Observable
final class Session {
    var me: MeResponse?

    var isSignedIn: Bool { me != nil }
    var role: String? { me?.role }
    var orgName: String? { me?.orgName }

    func reset() {
        me = nil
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
            session.me = fake.seededMe()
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
        session.me = try await api.me()
    }

    func signOut() {
        tokenStore.clear()
        session.reset()
    }

    /// The camera doesn't exist in the Simulator (or under UI tests), so fall back to the
    /// bundled-sample capture source there; real device builds use the live camera.
    func makeCaptureSource() -> any CaptureSource {
        #if targetEnvironment(simulator)
        return SampleImageCaptureSource()
        #else
        return isUITest ? SampleImageCaptureSource() : CameraCaptureSource()
        #endif
    }
}
