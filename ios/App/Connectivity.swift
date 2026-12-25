import Foundation
import Network
import Observation
import SwiftUI

/// App-wide network reachability (BUILD_PLAN §6.3/§6.12). The app auto-switches to offline mode
/// with no user action; the UI observes `isOnline`. Starts optimistic (online) and flips on the first
/// `NWPathMonitor` update so the offline banner never flashes on a normal launch.
@MainActor
@Observable
final class Connectivity {
    private(set) var isOnline: Bool
    @ObservationIgnored private var monitor: NWPathMonitor?

    /// `forceOffline` pins offline for UI tests; `startMonitoring` is off under tests so the
    /// online state is deterministic (independent of the CI host's actual network).
    init(forceOffline: Bool = false, startMonitoring: Bool = true) {
        if forceOffline {
            isOnline = false
            return
        }
        isOnline = true
        guard startMonitoring else { return }
        let monitor = NWPathMonitor()
        self.monitor = monitor
        monitor.pathUpdateHandler = { [weak self] path in
            let online = path.status == .satisfied
            Task { @MainActor in self?.isOnline = online }
        }
        monitor.start(queue: DispatchQueue(label: "co.scanme.connectivity"))
    }
}

/// Persistent, non-blocking offline affordance (BUILD_PLAN §6.3/§6.12). Renders only when
/// offline, and surfaces the queued-capture count so the rep knows captures aren't lost — the honest
/// offline-first message ("we're saving locally; nothing's gone").
struct OfflineBanner: View {
    @Environment(Connectivity.self) private var connectivity
    @Environment(SyncService.self) private var sync

    var body: some View {
        if !connectivity.isOnline {
            HStack(spacing: Theme.Spacing.sm) {
                Image(systemName: "wifi.slash")
                Text(message)
                Spacer()
            }
            .font(Theme.Typography.secondary.weight(.medium))
            .foregroundStyle(.white)
            .padding(.horizontal, Theme.Spacing.md)
            .padding(.vertical, Theme.Spacing.sm)
            .frame(maxWidth: .infinity)
            .background(Theme.Palette.warning)
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("offline.banner")
            .accessibilityLabel(message)
        }
    }

    private var message: String {
        sync.pendingCount > 0
            ? "Offline — \(sync.pendingCount) queued"
            : "Offline — showing last synced data"
    }
}
