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
        .tint(Theme.Palette.accent)  // brand-teal accent app-wide (links, share, disclosure, chevrons)
        .animation(.default, value: env.session.isSignedIn)
        .task {
            guard !didBootstrap else { return }
            didBootstrap = true
            // A refresh-token expiry mid-shift (a 401 the token refresh can't fix) routes back to
            // sign-in instead of silently marking every subsequent lead Failed (red-team I2). The
            // captured leads stay on-device and drain after re-auth.
            sync.onAuthExpired = { env.signOut() }
            await env.bootstrap()
            await sync.syncPending()
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                Task { await sync.syncPending() }
            }
        }
    }
}
