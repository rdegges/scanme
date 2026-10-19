import ScanmeKit
import SwiftData
import SwiftUI

@main
struct ScanmeApp: App {
    @State private var env: AppEnvironment
    @State private var sync: SyncService?
    @State private var connectivity: Connectivity
    private let container: ModelContainer?

    init() {
        ExportFiles.removeAll()  // an export left by a kill mid-share must not outlive the app
        let env = AppEnvironment()
        let container: ModelContainer?
        do {
            #if DEBUG
            if env.isUITest && ProcessInfo.processInfo.environment["UITEST_STORAGE_UNAVAILABLE"] == "1" {
                throw CocoaError(.fileWriteOutOfSpace)
            }
            #endif
            try LocalFiles.prepare()
            // UI-test runs use an ephemeral store so each launch starts with an empty
            // capture queue and nothing leaks between runs or onto the developer's disk.
            let config = ModelConfiguration(isStoredInMemoryOnly: env.isUITest)
            container = try ModelContainer(for: LeadRecord.self, configurations: config)
        } catch {
            // Never discard/recreate a broken store: it may contain the only copy of a lead.
            // A recoverable, readable screen is preferable to a launch-time crash loop.
            container = nil
        }
        self.container = container
        _env = State(initialValue: env)
        _sync = State(initialValue: container.map { SyncService(api: env.api, context: $0.mainContext) })
        // UITEST_OFFLINE pins the offline state for the banner test; the live NWPathMonitor is
        // only started outside UI tests so CI stays deterministic.
        let forceOffline = ProcessInfo.processInfo.environment["UITEST_OFFLINE"] == "1"
        _connectivity = State(
            initialValue: Connectivity(forceOffline: forceOffline, startMonitoring: !env.isUITest)
        )
    }

    var body: some Scene {
        WindowGroup {
            if let container, let sync {
                RootView()
                    .environment(env)
                    .environment(sync)
                    .environment(connectivity)
                    .modelContainer(container)
            } else {
                ContentUnavailableView {
                    Label("Local storage unavailable", systemImage: "externaldrive.badge.exclamationmark")
                } description: {
                    Text("scanme could not open this device’s saved leads. If storage is full, free some space and reopen the app. Otherwise, contact your administrator.\n\nDo not uninstall scanme while you have unsynced leads. The app will not erase them to recover automatically.")
                }
                .accessibilityIdentifier("storage.unavailable")
            }
        }
    }
}

/// Top-level routing (single-tenant): sign in → events home. One company per deployment,
/// so there's no org to create or join.
struct RootView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(Connectivity.self) private var connectivity
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var didBootstrap = false
    @AppStorage(HowItWorksTour.seenKey) private var tourSeen = false
    @State private var showingTour = false

    var body: some View {
        Group {
            if env.session.isSignedIn {
                EventsView()
            } else {
                SignInView()
            }
        }
        .safeAreaInset(edge: .bottom) { OfflineBanner() }
        // The first-run tour, once the rep reaches the events home.
        // Swiping it away counts as skipping it.
        .sheet(isPresented: $showingTour, onDismiss: { tourSeen = true }) {
            HowItWorksView()
        }
        .onChange(of: env.session.isSignedIn, initial: true) { _, signedIn in
            if signedIn, HowItWorksTour.shouldShow(isUITest: env.isUITest, seen: tourSeen) { showingTour = true }
        }
        .preferredColorScheme(env.forcedColorScheme)
        .tint(Theme.Palette.accent)  // brand-teal accent app-wide (links, share, disclosure, chevrons)
        .animation(reduceMotion ? nil : .default, value: env.session.isSignedIn)
        .task {
            guard !didBootstrap else { return }
            didBootstrap = true
            // A refresh-token expiry mid-shift (a 401 the token refresh can't fix) routes back to
            // sign-in instead of silently marking every subsequent lead Failed (red-team I2). The
            // captured leads stay on-device and drain after re-auth. A deactivated account is the
            // exception: the rep was removed, so the device's copy of the team's data goes too.
            env.onAccountDisabled = { sync.wipeLocalData() }
            // A session restored from stored tokens owns whatever the device holds; a sign-in
            // from the sign-in screen is a fresh claim (see `claimDevice`).
            let restoring = env.tokenStore.accessToken != nil
            await env.bootstrap()
            if let id = env.session.me?.id { claimDevice(for: id, freshSignIn: !restoring) }
            await sync.syncPending()
        }
        .onChange(of: env.session.me?.id) { _, id in
            if let id { claimDevice(for: id, freshSignIn: true) }
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                Task {
                    // A role changed by an admin elsewhere (transfer, demotion) shows up on return.
                    if env.session.isSignedIn { try? await env.loadMe() }
                    await sync.syncPending()
                }
            }
        }
        // Retry while the app stays open at the booth, including after Wi-Fi returns or a
        // server outage. SwiftUI cancels this loop on background, sign-out, or disconnection.
        .task(id: "\(env.session.isSignedIn)-\(connectivity.isOnline)-\(scenePhase == .active)") {
            guard env.session.isSignedIn, connectivity.isOnline, scenePhase == .active, !env.isUITest else { return }
            while !Task.isCancelled {
                await sync.syncPending()
                do { try await Task.sleep(for: .seconds(15)) } catch { return }
            }
        }
    }

    /// The data on this device belongs to one account. A different account signing in (a shared
    /// or handed-over phone) starts from an empty device. Data with no recorded owner was left by a
    /// sign-out from a release before this one tracked owners: a fresh sign-in must not adopt it,
    /// while a session restored from stored tokens is its owner.
    private func claimDevice(for id: UUID, freshSignIn: Bool) {
        let mustWipe: Bool = switch LocalDataOwner.id {
        case id?: false
        case .some: true
        case nil: freshSignIn && sync.localCounts().leads > 0
        }
        if mustWipe, !sync.wipeLocalData() {
            env.signOut(notice: AppEnvironment.wipeFailedNotice)
            return
        }
        LocalDataOwner.id = id
        sync.unseal()
    }
}
