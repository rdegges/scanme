import SwiftUI

// Reusable, brand-consistent building blocks. Screens compose these instead
// of restyling ad hoc, so the app reads as one system in both light and dark.

// MARK: - Buttons

/// Primary call to action. Contrast-safe: `onAccent` text on `accentFill` passes WCAG in light AND
/// dark (fixes the old white-on-light-teal failure). Presses feel physical (scale + dim).
struct PrimaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(Theme.Typography.heading)
            .frame(maxWidth: .infinity, minHeight: 52)
            .foregroundStyle(Theme.Palette.onAccent)
            .background(
                Theme.Palette.accentFill,
                in: RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous)
            )
            .contentShape(RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous))
            .scaleEffect(configuration.isPressed ? 0.97 : 1)
            .opacity(configuration.isPressed ? 0.92 : 1)
            .animation(Theme.Motion.quick, value: configuration.isPressed)
    }
}

/// Secondary action: brand-tinted, no heavy fill. For "Enter manually", "Cancel"-adjacent affordances.
struct SecondaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(Theme.Typography.heading)
            .frame(maxWidth: .infinity, minHeight: 52)
            .foregroundStyle(Theme.Palette.accent)
            .background(
                Theme.Palette.accentSoft,
                in: RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous)
            )
            .contentShape(RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous))
            .scaleEffect(configuration.isPressed ? 0.97 : 1)
            .animation(Theme.Motion.quick, value: configuration.isPressed)
    }
}

// MARK: - Card

/// A content surface: elevated fill, continuous corners, soft shadow. The default container for
/// grouped content outside of `List`.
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
            .cardShadow()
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

    var body: some View {
        VStack(spacing: Theme.Spacing.xs) {
            if let systemImage {
                Image(systemName: systemImage)
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(tint)
            }
            Text(value)
                .font(Theme.Typography.metric)
                .foregroundStyle(tint)
                .contentTransition(.numericText())
            Text(label)
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, Theme.Spacing.md)
        .background(tint.opacity(0.10), in: RoundedRectangle(cornerRadius: Theme.Radius.md, style: .continuous))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(label): \(value)")
        .accessibilityIdentifier(id ?? "")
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

    var body: some View {
        VStack(spacing: Theme.Spacing.md) {
            ZStack {
                Circle().fill(Theme.Palette.accentSoft).frame(width: 96, height: 96)
                Image(systemName: icon)
                    .font(.system(size: 40, weight: .semibold))
                    .foregroundStyle(Theme.Palette.accent)
            }
            .accessibilityHidden(true)  // decorative; the title and message carry the meaning
            VStack(spacing: Theme.Spacing.xs) {
                Text(title).font(Theme.Typography.title)
                Text(message)
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
            }
            actions
                .padding(.top, Theme.Spacing.xs)
        }
        .frame(maxWidth: 360)
        .padding(Theme.Spacing.xl)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}
