import SwiftUI

/// Semantic design tokens (BUILD_PLAN §17). OSS adopters rebrand by editing this one file.
/// Colors are role-named; define light/dark variants in the asset catalog for production.
enum Theme {
    enum Spacing {
        static let xs: CGFloat = 4
        static let sm: CGFloat = 8
        static let md: CGFloat = 16
        static let lg: CGFloat = 24
        static let xl: CGFloat = 32
        static let xxl: CGFloat = 48
    }

    enum Radius {
        static let sm: CGFloat = 8
        static let md: CGFloat = 12
        static let lg: CGFloat = 16
    }

    enum Palette {
        static let accent = Color(red: 0.21, green: 0.90, blue: 0.80)   // brand action (adopter-overridable)
        static let hot = Color(red: 1.0, green: 0.42, blue: 0.27)        // hot-lead flag — distinct from accent
        static let success = Color.green
        static let warning = Color.orange
        static let error = Color.red
    }

    /// Typography via Dynamic Type text styles (never hardcode point sizes).
    enum Typography {
        static let display = Font.largeTitle.weight(.bold)
        static let title = Font.title2.weight(.semibold)
        static let heading = Font.headline
        static let body = Font.body
        static let secondary = Font.subheadline
        static let caption = Font.footnote
    }
}

/// Liquid Glass on iOS 26, with a `.regularMaterial` fallback on the iOS 18–25 floor
/// (BUILD_PLAN §17). Reserve for floating chrome (capture controls, bars) — never content.
extension View {
    @ViewBuilder
    func glassChrome(_ shape: some Shape = Capsule()) -> some View {
        if #available(iOS 26.0, *) {
            self.glassEffect(.regular, in: shape)
        } else {
            self.background(.regularMaterial, in: shape)
        }
    }
}

/// Primary call-to-action that adopts Liquid Glass prominence on iOS 26.
struct PrimaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(Theme.Typography.heading)
            .frame(maxWidth: .infinity, minHeight: 50)
            .foregroundStyle(.white)
            .background(Theme.Palette.accent, in: RoundedRectangle(cornerRadius: Theme.Radius.md))
            .opacity(configuration.isPressed ? 0.85 : 1)
    }
}
