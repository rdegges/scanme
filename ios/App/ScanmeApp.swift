import ScanmeKit
import SwiftData
import SwiftUI

@main
struct ScanmeApp: App {
    @State private var env: AppEnvironment
    @State private var sync: SyncService
    @State private var connectivity: Connectivity
    private let container: ModelContainer

    init() {
        ExportFiles.removeAll()  // an export left by a kill mid-share must not outlive the app
        let env = AppEnvironment()
        let container: ModelContainer
        do {
            // UI-test runs use an ephemeral store so each launch starts with an empty
            // capture queue and nothing leaks between runs or onto the developer's disk.
            let config = ModelConfiguration(isStoredInMemoryOnly: env.isUITest)
            container = try ModelContainer(for: LeadRecord.self, configurations: config)
        } catch {
            fatalError("Failed to create SwiftData container: \(error)")
        }
        self.container = container
        _env = State(initialValue: env)
        _sync = State(initialValue: SyncService(api: env.api, context: container.mainContext))
        // UITEST_OFFLINE pins the offline state for the banner test; the live NWPathMonitor is
        // only started outside UI tests so CI stays deterministic.
        let forceOffline = ProcessInfo.processInfo.environment["UITEST_OFFLINE"] == "1"
        _connectivity = State(
            initialValue: Connectivity(forceOffline: forceOffline, startMonitoring: !env.isUITest)
        )
    }

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(env)
                .environment(sync)
                .environment(connectivity)
                .modelContainer(container)
        }
    }
}

/// Top-level routing (single-tenant): sign in → events home. One company per deployment,
/// so there's no org to create or join.
struct RootView: View {
    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(\.scenePhase) private var scenePhase
    @State private var didBootstrap = false

    var body: some View {
        Group {
            if env.session.isSignedIn {
                EventsView()
            } else {
                SignInView()
            }
        }
        .safeAreaInset(edge: .bottom) { OfflineBanner() }
        .preferredColorScheme(env.forcedColorScheme)
        .tint(Theme.Palette.accent)  // brand-teal accent app-wide (links, share, disclosure, chevrons)
        .animation(.default, value: env.session.isSignedIn)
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
