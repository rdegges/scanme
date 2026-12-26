import Foundation
import Observation
import SwiftUI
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

    /// The same server written two ways ("https://x.com" and "https://x.com/") must not count as a
    /// switch, because a switch removes this device's data.
    nonisolated static func normalized(_ url: URL) -> URL {
        guard var parts = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return url }
        parts.scheme = parts.scheme?.lowercased()
        parts.host = parts.host?.lowercased()
        if (parts.scheme == "https" && parts.port == 443) || (parts.scheme == "http" && parts.port == 80) { parts.port = nil }
        while parts.path.hasSuffix("/") { parts.path.removeLast() }
        return parts.url ?? url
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
    /// The admins' company details, refreshed on sign-in, foreground, and opening Settings;
    /// the last copy is kept for offline use. Nil until the first successful fetch.
    var company: CompanyOut?
    /// Why the user is looking at the sign-in screen again (expired, deactivated). Shown there,
    /// cleared by the next successful sign-in.
    var notice: String?

    var isSignedIn: Bool { me != nil }
    var role: String? { me?.role }
    /// The saved company name wins over the name baked into /me for older servers.
    var orgName: String? { company?.displayName ?? me?.orgName }

    func reset() {
        me = nil
        company = nil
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
    /// Dark or light for the screenshot tour; nil follows the system.
    private(set) var forcedColorScheme: ColorScheme?
    /// How long "Copied" stays up after copying an email; nil keeps the release 1.5 s.
    private(set) var copyConfirmHold: Duration?
    /// How long the capture screen waits for one photo to load from the library before it gives up.
    private(set) var libraryLoadLimit: Duration = .seconds(30)
    /// A UI test seam: every photo-library load hangs and ignores cancellation, as a load does
    /// when the system ends the photo picker mid-load.
    private(set) var libraryLoadHangs = false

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
            // on the first list and removes it afterwards (the teammate deleted it);
            // "vanishesAfter:N" shows it on the first N lists of an event and removes it after;
            // "joinsAfter:N" adds a second teammate's capture from list N + 1 on.
            let teammateMode = uiEnv["UITEST_TEAMMATE"] ?? ""
            let teammate: FakeAPI.Teammate = switch teammateMode {
            case "present": .present
            case "vanishes": .vanishes
            case _ where teammateMode.hasPrefix("vanishesAfter:"):
                .vanishesAfter(Int(teammateMode.dropFirst("vanishesAfter:".count)) ?? 1)
            case _ where teammateMode.hasPrefix("joinsAfter:"):
                .joinsAfter(Int(teammateMode.dropFirst("joinsAfter:".count)) ?? 1)
            default: .none
            }
            // Local-data seams: UITEST_AUTH_FAULT=disabled|expired (every call 401s after the first
            // ingest), UITEST_EVENTS_OFFLINE=1, UITEST_INGEST_FAILS=1|unreachable|rejected (503, a
            // transport error, or a 422 on every ingest), UITEST_OTHER_USER=1 (the next
            // sign-in is another account). The events cache is wiped per launch like the store,
            // unless a test keeps it to prove the offline fallback (UITEST_KEEP_EVENTS_CACHE=1).
            let fault: FakeAPI.AuthFault = switch uiEnv["UITEST_AUTH_FAULT"] {
            case "disabled": .disabledAfterFirstLead
            case "expired": .expiredAfterFirstLead
            default: .none
            }
            let ingestFault: FakeAPI.IngestFault = switch uiEnv["UITEST_INGEST_FAILS"] {
            case "1": .unavailable
            case "unreachable": .unreachable
            case "rejected": .rejected
            default: .none
            }
            // UITEST_ROLE=member exercises the non-admin views (no create/edit, member empty state).
            // UITEST_EXTRACTION=needs_review ends photo extraction in the server's review state.
            // UITEST_EXTRACTION_DELAY=<seconds> keeps photo extraction pending that long after ingest.
            // UITEST_EXTRACTION_RELEASE_FILE=<path> keeps photo extraction pending until a file
            // exists at <path>.
            // UITEST_LEADERBOARD_EMPTY=1 serves a leaderboard with no one on any board;
            // UITEST_LEADERBOARD_TIED=1 serves one with two reps tied for first on Best Notes.
            // UITEST_EXTRACTION=non_badge reads every photo as having no contact details;
            // UITEST_DEDUP=1 applies the server's one-lead-per-email rule; UITEST_STATS_MULTIDAY=1
            // serves leads over two event days.
            // UITEST_LIST_FAILS=<skip>:<fail> fails the lead-list and stats reads after <skip> good
            // ones, <fail> times each, then lets them through (a refresh failure, then recovery).
            // UITEST_ENRICHMENT=written|review runs the server's email lookup on leads without an
            // email; UITEST_ENRICHMENT_DELAY=<seconds> keeps it running that long;
            // UITEST_ENRICHMENT_RELEASE_FILE=<path> keeps it running until a file exists at <path>.
            let enrichment: FakeAPI.Enrichment = switch uiEnv["UITEST_ENRICHMENT"] {
            case "written": .written
            case "review": .review
            default: .none
            }
            let fake = FakeAPI(
                authMethods: methods, teammate: teammate, role: uiEnv["UITEST_ROLE"] ?? "owner", authFault: fault,
                eventsOffline: uiEnv["UITEST_EVENTS_OFFLINE"] == "1",
                ingestFault: ingestFault,
                otherUserOnSignIn: uiEnv["UITEST_OTHER_USER"] == "1",
                extractionNeedsReview: uiEnv["UITEST_EXTRACTION"] == "needs_review",
                extractionDelay: .seconds(uiEnv["UITEST_EXTRACTION_DELAY"].flatMap(Double.init) ?? 0),
                extractionReleasePath: uiEnv["UITEST_EXTRACTION_RELEASE_FILE"],
                leaderboardEmpty: uiEnv["UITEST_LEADERBOARD_EMPTY"] == "1",
                leaderboardTied: uiEnv["UITEST_LEADERBOARD_TIED"] == "1",
                extractionNonBadge: uiEnv["UITEST_EXTRACTION"] == "non_badge",
                dedupByEmail: uiEnv["UITEST_DEDUP"] == "1",
                statsMultiDay: uiEnv["UITEST_STATS_MULTIDAY"] == "1",
                readFaults: Self.readFaults(uiEnv["UITEST_LIST_FAILS"]),
                enrichment: enrichment,
                enrichmentDelay: .seconds(uiEnv["UITEST_ENRICHMENT_DELAY"].flatMap(Double.init) ?? 0),
                enrichmentReleasePath: uiEnv["UITEST_ENRICHMENT_RELEASE_FILE"]
            )
            // UITEST_APPEARANCE=dark renders the whole app in dark mode for the screenshot tour.
            forcedColorScheme = uiEnv["UITEST_APPEARANCE"] == "dark" ? .dark : nil
            // UITEST_COPY_CONFIRM_HOLD=<seconds> keeps "Copied" up long enough for a slow runner to see it.
            copyConfirmHold = uiEnv["UITEST_COPY_CONFIRM_HOLD"].flatMap(Double.init).map { .seconds($0) }
            // UITEST_LIBRARY_LOAD=hang makes every photo-library load hang;
            // UITEST_LIBRARY_LOAD_LIMIT=<seconds> sets how long the capture screen waits for one.
            libraryLoadHangs = uiEnv["UITEST_LIBRARY_LOAD"] == "hang"
            if let limit = uiEnv["UITEST_LIBRARY_LOAD_LIMIT"].flatMap(Double.init) { libraryLoadLimit = .seconds(limit) }
            if uiEnv["UITEST_KEEP_EVENTS_CACHE"] != "1" {
                EventsCache.clear()
                EventDetailCache.clear()
            }
            LocalDataOwner.clear()
            api = fake
            tokenStore = InMemoryTokenStore()
            if uiEnv["UITEST_SIGNED_OUT"] != "1" {
                session.me = fake.seededMe()
            }
            installUnauthorizedHandler()
            return
        }
        #endif
        isUITest = false
        let store = KeychainTokenStore()
        tokenStore = store
        // The durable queue owns retries. Fail promptly without connectivity so cold launch
        // restores the cached account instead of waiting indefinitely at sign-in.
        let config = URLSessionConfiguration.default
        config.waitsForConnectivity = false
        config.timeoutIntervalForRequest = 20
        config.timeoutIntervalForResource = 60
        config.urlCache = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        // The URL is read per request, so "Save server URL" in Settings takes effect at once.
        api = APIClient(
            baseURL: { BackendConfig.url ?? BackendConfig.placeholder },
            tokens: store, session: URLSession(configuration: config)
        )
        installUnauthorizedHandler()
    }

    /// Every authorized request goes through the client, so this is the one place a dead session
    /// is noticed, whichever screen or background task hit it.
    private func installUnauthorizedHandler() {
        let api = self.api
        Task { [weak self] in
            await api.setUnauthorizedHandler { error in
                Task { @MainActor in self?.sessionEnded(by: error) }
            }
        }
    }

    func sessionEnded(by error: APIError) {
        guard session.isSignedIn || tokenStore.accessToken != nil else { return }  // already handled
        if error.isAccountDisabled {
            accountDisabled()
        } else {
            signOut(notice: Self.expiredNotice)
        }
    }

    static let expiredNotice = "Your session expired. Sign in again to keep syncing. Nothing on this device was lost."
    static let deactivatedNotice = "Your account was deactivated. The leads on this device were removed."
    static let wipeFailedNotice = "Some leads on this device could not be removed. Sign in and sign out again to retry."
    static let tokensStuckNotice = "Signed out, but the saved sign-in could not be removed from this device. Restart the app and sign out again."

    /// Set by the root view, which owns the store: remove this device's data when the server says
    /// the account is gone. Returns whether everything was removed.
    var onAccountDisabled: (() -> Bool)?

    /// On launch, if we hold tokens, hydrate the session from /v1/me. The client refreshes an expired
    /// access token itself and reports a dead session (expired or disabled) through
    /// `sessionEnded(by:)`. With no signal, the last known account is restored so the booth still
    /// opens on Events and the cached event list.
    func bootstrap() async {
        guard tokenStore.accessToken != nil else { return }
        do {
            try await loadMe()
        } catch let error as APIError where error.status == 401 {
            _ = error  // reported by the client; `sessionEnded(by:)` has the say
        } catch {
            if let cached = MeCache.load() { session.me = cached }
            if let cached = CompanyCache.load() { session.company = cached }
        }
    }

    func loadMe() async throws {
        let me = try await api.me()
        session.me = me
        session.notice = nil
        MeCache.save(me)
        await refreshCompany()
    }

    /// Best effort: company details are display data, so a failed refresh keeps the last copy
    /// (or the cached one) rather than failing whatever the user was doing.
    func refreshCompany() async {
        do {
            let company = try await api.company()
            session.company = company
            CompanyCache.save(company)
        } catch {
            if session.company == nil, let cached = CompanyCache.load() { session.company = cached }
        }
    }

    /// Drop the credentials and the session. The device's data is the caller's call: an expiry
    /// keeps it (the rep signs back in and sync resumes), a real sign-out or deactivation wipes it.
    func signOut(notice: String? = nil) {
        let cleared = tokenStore.clear()
        MeCache.clear()
        CompanyCache.clear()
        session.reset()
        session.notice = cleared ? notice : Self.tokensStuckNotice
    }

    /// The server said the account is disabled: this device's data goes, and the sign-in screen
    /// says why (or that some of it could not be removed).
    func accountDisabled() {
        let wiped = onAccountDisabled?() ?? true
        signOut(notice: wiped ? Self.deactivatedNotice : Self.wipeFailedNotice)
    }

    /// `UITEST_LIST_FAILS` as `<skip>:<fail>`; nil when unset or malformed.
    private static func readFaults(_ value: String?) -> FakeAPI.ReadFaults? {
        guard let parts = value?.split(separator: ":").compactMap({ Int($0) }), parts.count == 2 else { return nil }
        return FakeAPI.ReadFaults(skip: parts[0], fail: parts[1])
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
