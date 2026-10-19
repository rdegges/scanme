import ScanmeKit
import SwiftUI
import UIKit

// Reusable, brand-consistent building blocks. Screens compose these instead
// of restyling ad hoc, so the app reads as one system in both light and dark.

// MARK: - Buttons

/// Let the system own button geometry, disabled treatment, and interaction. Only floating
/// actions use glass; actions within the content layer use the native bordered style.
struct PrimaryButtonStyle: PrimitiveButtonStyle {
    var floating = false
    @Environment(\.isEnabled) private var isEnabled

    @ViewBuilder
    func makeBody(configuration: Configuration) -> some View {
        if floating, #available(iOS 26.0, *) {
            button(configuration).buttonStyle(.glassProminent)
        } else {
            button(configuration).buttonStyle(.borderedProminent)
        }
    }

    private func button(_ configuration: Configuration) -> some View {
        Button(role: configuration.role, action: configuration.trigger) {
            configuration.label
                .multilineTextAlignment(.center)
                .frame(maxWidth: .infinity, minHeight: 28)
        }
            .font(Theme.Typography.heading)
            .controlSize(.large)
            .buttonBorderShape(.capsule)
            .tint(Theme.Palette.accentFill)
            .foregroundStyle(isEnabled ? Theme.Palette.onAccent : Color.secondary)
    }
}

/// A quiet native secondary action. Reserve the brand-colored fill for the primary action.
struct SecondaryButtonStyle: PrimitiveButtonStyle {
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        Button(role: configuration.role, action: configuration.trigger) {
            configuration.label
                .multilineTextAlignment(.center)
                .frame(maxWidth: .infinity, minHeight: 28)
        }
            .buttonStyle(.bordered)
            .controlSize(.large)
            .buttonBorderShape(.capsule)
            .font(Theme.Typography.secondary.weight(.semibold))
            .tint(.gray)
            .foregroundStyle(isEnabled ? Color.primary : Color.secondary)
    }
}

// MARK: - Card

/// A stable grouped content surface. Depth belongs to the system's floating controls, not
/// decorative shadows on every card.
struct Card<Content: View>: View {
    var padding: CGFloat = Theme.Spacing.md
    @ViewBuilder var content: Content

    var body: some View {
        content
            .padding(padding)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                Theme.Palette.surfaceElevated,
                in: RoundedRectangle(cornerRadius: Theme.Radius.lg, style: .continuous)
            )
    }
}

// MARK: - Chip

/// A compact pill for tags, filters, and inline status. `filled` inverts to a solid tint for the
/// selected/active state.
struct Chip: View {
    let text: String
    var systemImage: String?
    var tint: Color = Theme.Palette.accent
    var filled = false

    init(_ text: String, systemImage: String? = nil, tint: Color = Theme.Palette.accent, filled: Bool = false) {
        self.text = text
        self.systemImage = systemImage
        self.tint = tint
        self.filled = filled
    }

    var body: some View {
        HStack(spacing: Theme.Spacing.xs) {
            if let systemImage { Image(systemName: systemImage).imageScale(.small) }
            Text(text)
        }
        .font(Theme.Typography.caption.weight(.semibold))
        .padding(.horizontal, Theme.Spacing.sm + 2)
        .padding(.vertical, Theme.Spacing.xs + 1)
        .foregroundStyle(filled ? Theme.Palette.onAccent : tint)
        .background(filled ? AnyShapeStyle(tint) : AnyShapeStyle(tint.opacity(0.14)), in: Capsule())
    }
}

// MARK: - StatTile

/// A single metric: a large rounded numeral over a caption, on a soft brand-tinted surface. The
/// currency of the stats + leaderboard screens.
struct StatTile: View {
    let value: String
    let label: String
    var systemImage: String?
    var tint: Color = Theme.Palette.accent
    /// Optional accessibility identifier (UITests key personal-stat tiles by these, e.g. "stats.myLeads").
    var id: String?
    var understated = false

    var body: some View {
        VStack(spacing: Theme.Spacing.xs) {
            if let systemImage {
                Image(systemName: systemImage)
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(tint)
            }
            Text(value)
                .font(Theme.Typography.metric)
                .foregroundStyle(understated ? Color.primary : tint)
                .contentTransition(.numericText())
            Text(label)
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, Theme.Spacing.md)
        .background(understated ? Color.clear : tint.opacity(0.10), in: RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(label): \(value)")
        .accessibilityIdentifier(id ?? "")
    }
}

// MARK: - Forms

/// Keep a field's purpose visible after typing or badge extraction replaces its placeholder.
/// The text field retains its own VoiceOver label; the small visual label is not read twice.
extension View {
    func formFieldLabel(_ title: String) -> some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
            Text(title)
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
                .accessibilityHidden(true)
            self
                .accessibilityLabel(title)
        }
        .padding(.vertical, Theme.Spacing.xs)
    }

    /// Center a short empty state, but let it scroll instead of truncating at large text sizes.
    func scrollableState() -> some View {
        GeometryReader { geometry in
            ScrollView {
                self.frame(minHeight: geometry.size.height)
            }
        }
    }
}

enum LeadEntryField: Hashable {
    case firstName, lastName, company, jobTitle, email, phone, notes
}

enum FormKeyboard {
    /// Event-question inputs own their focus independently of the contact fields. Resigning
    /// the current responder makes the same Done button work for both sets of inputs.
    static func dismiss() {
        UIApplication.shared.sendAction(#selector(UIResponder.resignFirstResponder), to: nil, from: nil, for: nil)
    }
}

// MARK: - Section header

/// A lightweight titled section separator for custom (non-List) layouts.
struct SectionHeader: View {
    let title: String
    var systemImage: String?

    var body: some View {
        HStack(spacing: Theme.Spacing.xs) {
            // Decorative — the title text carries the meaning. Hidden from VoiceOver so the raw SF
            // Symbol name ("person.fill") isn't announced as a non-human-readable label (a11y audit).
            if let systemImage {
                Image(systemName: systemImage)
                    .foregroundStyle(Theme.Palette.accent)
                    .accessibilityHidden(true)
            }
            Text(title)
                .font(Theme.Typography.heading)
            Spacer()
        }
        .padding(.top, Theme.Spacing.sm)
    }
}

// MARK: - Empty state

/// A designed empty state that points at the money action. Icon floats in a soft brand halo.
struct ScanmeEmptyState<Actions: View>: View {
    let icon: String
    let title: String
    let message: String
    @ViewBuilder var actions: Actions
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    var body: some View {
        VStack(spacing: Theme.Spacing.md) {
            if !dynamicTypeSize.isAccessibilitySize {
                ZStack {
                    Circle().fill(Theme.Palette.accentSoft).frame(width: 96, height: 96)
                    Image(systemName: icon)
                        .font(.system(size: 40, weight: .semibold))
                        .foregroundStyle(Theme.Palette.accent)
                }
                .accessibilityHidden(true)
            }
            VStack(spacing: Theme.Spacing.xs) {
                Text(title).font(Theme.Typography.title)
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
                // Not `.secondary`: on a card surface that gray only nearly reaches 4.5:1, and the
                // accessibility audit fails it depending on where the text lands.
                Text(message)
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(.primary.opacity(0.75))
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
            }
            actions
                .padding(.top, Theme.Spacing.xs)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: 360)
        .padding(Theme.Spacing.xl)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// A load that failed with nothing to show behind it: say what happened and offer to try again.
struct ScanmeErrorState: View {
    let message: String
    let retry: () -> Void

    var body: some View {
        ScanmeEmptyState(icon: "wifi.exclamationmark", title: "Couldn't load", message: message) {
            Button("Try again", action: retry)
                .buttonStyle(SecondaryButtonStyle())
                .frame(maxWidth: 280)
                .accessibilityIdentifier("state.retry")
        }
        .accessibilityIdentifier("state.error")
    }
}

/// A refresh failed while the screen still shows what it had: say so above those rows, with when
/// they were last current and a Retry. One shape for every screen that reads the team's data.
/// `id` prefixes the identifiers: `<id>.refreshFailed` for the notice, `<id>.refreshRetry` for Retry.
struct RefreshFailedNotice: View {
    let message: String
    let lastRefreshed: Date?
    let isLoading: Bool
    let id: String
    let retry: () -> Void
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    var body: some View {
        // At accessibility sizes the message needs the full width, so Retry goes below it.
        Group {
            if dynamicTypeSize.isAccessibilitySize {
                VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
                    HStack(alignment: .firstTextBaseline, spacing: Theme.Spacing.sm) { icon; text }
                    retryButton
                }
            } else {
                HStack(alignment: .firstTextBaseline, spacing: Theme.Spacing.sm) { icon; text; retryButton }
            }
        }
        .font(Theme.Typography.caption)
        .padding(.horizontal, Theme.Spacing.md)
        .padding(.vertical, Theme.Spacing.xs)
        .background(Theme.Palette.warning.opacity(0.12))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("\(id).refreshFailed")
    }

    private var icon: some View {
        Image(systemName: "exclamationmark.icloud")
            .foregroundStyle(Theme.Palette.warning)
            .accessibilityHidden(true)
    }

    private var text: some View {
        let since = lastRefreshed.map { " Last updated \($0.formatted(date: .omitted, time: .shortened))." } ?? ""
        return Text(message + since)
            .foregroundStyle(.secondary)
            .frame(maxWidth: .infinity, alignment: .leading)
            .fixedSize(horizontal: false, vertical: true)
    }

    private var retryButton: some View {
        Button("Retry", action: retry)
            .buttonStyle(.bordered)
            .controlSize(.small)
            .tint(Theme.Palette.accent)
            .disabled(isLoading)
            .accessibilityIdentifier("\(id).refreshRetry")
    }
}

/// A load in progress with nothing to show yet. One shape for every screen.
struct ScanmeLoadingState: View {
    let label: String

    var body: some View {
        VStack(spacing: Theme.Spacing.sm) {
            ProgressView()
            Text(label).font(Theme.Typography.secondary).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("state.loading")
    }
}

/// Compact pill reflecting one lead's sync state. Color + label are role-mapped from `SyncDisplay`,
/// so a failure the engine will still retry reads as Queued and only a lead that needs the rep
/// reads as Failed.
struct SyncStatusChip: View {
    let status: SyncDisplay

    var body: some View {
        Text(label)
            .font(Theme.Typography.caption.weight(.semibold))
            .padding(.horizontal, Theme.Spacing.sm)
            .padding(.vertical, Theme.Spacing.xs)
            .foregroundStyle(tint)
            .background(tint.opacity(0.15), in: Capsule())
            .accessibilityLabel("Sync status: \(label)")
    }

    private var label: String {
        switch status {
        case .queued: "Queued"
        case .syncing: "Syncing"
        case .synced: "Synced"
        case .failed: "Failed"
        }
    }

    private var tint: Color {
        switch status {
        case .queued: .gray
        case .syncing: .blue
        case .synced: Theme.Palette.success
        case .failed: Theme.Palette.error
        }
    }
}
