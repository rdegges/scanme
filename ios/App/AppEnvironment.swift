import Foundation
import Observation
import ScanmeKit

/// Which backend this app talks to. Two sources, in order: a URL the user saved in Settings, then
/// the URL baked into the build (`SCANME_DEFAULT_API_URL` in Config/*.xcconfig -> Info.plist).
/// Debug builds bake localhost; an open-source Release build bakes nothing, so the first run asks
/// for a server; a company build bakes its own URL via Local.xcconfig.
enum BackendConfig {
    nonisolated private static let key = "scanme.backendURL"

    /// The URL compiled into this build, or nil when the build carries none. A malformed value
    /// (no scheme, no host) counts as none, so the first run asks instead of failing obscurely.
    nonisolated static let baked: URL? = (Bundle.main.object(forInfoDictionaryKey: "ScanmeDefaultAPIURL") as? String)
        .flatMap(serverURL)

    /// A usable server URL: absolute, http or https, with a host.
    nonisolated static func serverURL(_ raw: String) -> URL? {
        guard let url = URL(string: raw.trimmingCharacters(in: .whitespaces)),
              let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
              url.host != nil else { return nil }
        return url
    }

    /// Plain http is only for a server on this machine or network (ATS blocks it anywhere else).
    nonisolated static func isLocal(_ url: URL) -> Bool {
        guard let host = url.host?.lowercased() else { return false }
        return host == "localhost" || host == "127.0.0.1" || host == "::1" || host.hasSuffix(".local")
    }

    /// What the user saved in Settings, if anything (UserDefaults is thread-safe).
    nonisolated static var saved: URL? {
        get { UserDefaults.standard.string(forKey: key).flatMap(URL.init) }
        set { UserDefaults.standard.set(newValue?.absoluteString, forKey: key) }
    }

    // Read by the API client at request time from any thread.
    nonisolated static var url: URL? {
        #if DEBUG
        // UI tests exercise the open-source first run (no baked server) on a Debug build.
        if ProcessInfo.processInfo.environment["UITEST_NO_SERVER"] == "1" { return nil }
        #endif
        return saved ?? baked
    }

    /// Stands in for the API client's base URL until the user picks a server; every request to
    /// it fails fast and the sign-in screen shows the "choose a server" state instead.
    nonisolated static let placeholder = URL(string: "https://scanme.invalid")!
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

    init() {
        #if DEBUG
        // UI-test mode — DEBUG-only, so the bypass and FakeAPI are stripped from release builds.
        // Installs a pre-seeded signed-in session + in-memory backend so XCUITest drives the
        // post-auth flow deterministically with no server and no OTP.
        let uiEnv = ProcessInfo.processInfo.environment
        if uiEnv["UITEST"] == "1" {
            isUITest = true
            // UITEST_AUTH_METHODS drives the fake's /v1/auth/config ("otp,oidc,dev"; "" = the
            // server is unreachable); UITEST_SIGNED_OUT=1 starts on the sign-in screen instead of
            // the seeded session so the sign-in UI itself can be tested.
            let methods = Set((uiEnv["UITEST_AUTH_METHODS"] ?? "otp").split(separator: ",").map(String.init))
            // UITEST_TEAMMATE: "present" seeds another rep's lead in every event; "vanishes" shows it
            // on the first list and removes it afterwards (the teammate deleted it).
            let teammate: FakeAPI.Teammate = switch uiEnv["UITEST_TEAMMATE"] {
            case "present": .present
            case "vanishes": .vanishes
            default: .none
            }
            let fake = FakeAPI(authMethods: methods, teammate: teammate)
            api = fake
            tokenStore = InMemoryTokenStore()
            if uiEnv["UITEST_SIGNED_OUT"] != "1" {
                session.me = fake.seededMe()
            }
            return
        }
        #endif
        isUITest = false
        let store = KeychainTokenStore()
        tokenStore = store
        // Background-capable session so the sync worker can run while backgrounded.
        let config = URLSessionConfiguration.default
        config.waitsForConnectivity = true
        // The URL is read per request, so "Save server URL" in Settings takes effect at once.
        api = APIClient(
            baseURL: { BackendConfig.url ?? BackendConfig.placeholder },
            tokens: store, session: URLSession(configuration: config)
        )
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
