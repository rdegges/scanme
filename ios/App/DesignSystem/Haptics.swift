import SwiftUI
import UIKit

/// One place for tactile feedback so the whole app speaks the same physical language. A booth rep
/// works one-handed and often isn't looking at the screen between conversations — a crisp "got it"
/// tap is how they trust a capture landed without re-checking. No-ops on the Simulator automatically.
///
/// SwiftUI's `.sensoryFeedback` is preferred inside views (declarative, state-driven); this helper
/// covers imperative call sites (a capture completing inside an async task, a sync succeeding in the
/// service layer) where there's no view state to bind to. All calls hop to the main actor.
@MainActor
enum Haptics {
    /// A firm confirmation — a badge was captured / a lead saved.
    static func capture() { impact(.medium) }
    /// A light tick — a toggle, a selection, a scan re-arm.
    static func tick() { selection() }
    /// Success notification — a sync completed, extraction merged.
    static func success() { notify(.success) }
    /// Warning — needs review, a recoverable failure surfaced.
    static func warning() { notify(.warning) }
    /// Error — a hard failure the rep must act on.
    static func error() { notify(.error) }
    /// Celebration — took #1 on the leaderboard. A quick double-pop.
    static func celebrate() {
        impact(.heavy)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.12) { impact(.rigid) }
    }

    // MARK: - Primitives

    static func impact(_ style: UIImpactFeedbackGenerator.FeedbackStyle) {
        let g = UIImpactFeedbackGenerator(style: style)
        g.prepare()
        g.impactOccurred()
    }

    static func selection() {
        let g = UISelectionFeedbackGenerator()
        g.prepare()
        g.selectionChanged()
    }

    static func notify(_ type: UINotificationFeedbackGenerator.FeedbackType) {
        let g = UINotificationFeedbackGenerator()
        g.prepare()
        g.notificationOccurred(type)
    }
}
