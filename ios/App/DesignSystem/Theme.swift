import SwiftUI
import UIKit

/// scanme design system (BUILD_PLAN §17).
///
/// One file, semantic tokens, real light+dark. OSS adopters rebrand by editing the values here —
/// no asset catalog to regenerate. Colors are defined as dynamic providers so every screen gets
/// correct light/dark for free. Never hardcode a hex or a point size in a view; reach for a token.
enum Theme {
    enum Spacing {
        static let xxs: CGFloat = 2
        static let xs: CGFloat = 4
        static let sm: CGFloat = 8
        static let md: CGFloat = 16
        static let lg: CGFloat = 24
        static let xl: CGFloat = 32
        static let xxl: CGFloat = 48
    }

    enum Radius {
        static let sm: CGFloat = 10
        static let md: CGFloat = 14
        static let lg: CGFloat = 20
        static let xl: CGFloat = 28
        static let pill: CGFloat = 999
    }

    /// Semantic color tokens. `accent` is the vivid brand color for graphics/selection; `accentFill`
    /// is the CTA fill (contrast-safe with `onAccent` text in BOTH light and dark — fixes the old
    /// white-on-light-teal WCAG failure). Surfaces layer background → surface → surfaceElevated.
    enum Palette {
        // Brand — teal. Vivid for graphics; a deeper shade for fills so text stays legible.
        static let accent = dynamic(light: 0x0E9E8E, dark: 0x2BE3CF)          // graphics, selection, tints
        static let accentFill = dynamic(light: 0x0B7D70, dark: 0x2BE3CF)      // primary CTA fill
        static let onAccent = dynamic(light: 0xFFFFFF, dark: 0x04302B)        // text/icon ON accentFill (WCAG-safe)
        static let accentSoft = dynamicA(light: 0x0E9E8E, lightA: 0.12,
                                         dark: 0x2BE3CF, darkA: 0.18)         // subtle brand-tinted background

        // Hot lead — deliberately distinct from the brand accent.
        static let hot = dynamic(light: 0xE8552B, dark: 0xFF6B45)
        static let hotSoft = dynamicA(light: 0xE8552B, lightA: 0.12, dark: 0xFF6B45, darkA: 0.20)

        // Status.
        static let success = dynamic(light: 0x1E8E57, dark: 0x35D08A)
        static let warning = dynamic(light: 0xB8791A, dark: 0xE9A93A)
        static let error = dynamic(light: 0xC7362E, dark: 0xFF6B60)
        static let info = dynamic(light: 0x2563C9, dark: 0x5C9BFF)

        // Surfaces + text. Content colors use the system semantic colors elsewhere (.primary/.secondary);
        // these are for custom cards/backgrounds that need to layer correctly.
        static let background = dynamic(light: 0xF6F7F9, dark: 0x0B0D0F)
        static let surface = dynamic(light: 0xFFFFFF, dark: 0x16191D)
        static let surfaceElevated = dynamic(light: 0xFFFFFF, dark: 0x1E2228)
        static let separator = dynamicA(light: 0x0B0D0F, lightA: 0.08, dark: 0xFFFFFF, darkA: 0.10)

        // Podium (leaderboard medals).
        static let gold = dynamic(light: 0xD9A400, dark: 0xF5C542)
        static let silver = dynamic(light: 0x8C93A0, dark: 0xC2C8D4)
        static let bronze = dynamic(light: 0xB4703A, dark: 0xD08A4E)

        // UIKit resolves dynamic colors on whatever thread SwiftUI renders from. Under the app's
        // MainActor default isolation these closures would be inferred main-actor-only and trap
        // (`dispatch_assert_queue`) the first time a tint resolves off the main thread, so they
        // live in nonisolated helpers.
        nonisolated static func dynamic(light: UInt32, dark: UInt32) -> Color {
            Color(uiColor: UIColor { traits in
                traits.userInterfaceStyle == .dark ? UIColor(rgb: dark) : UIColor(rgb: light)
            })
        }

        nonisolated static func dynamicA(light: UInt32, lightA: CGFloat, dark: UInt32, darkA: CGFloat) -> Color {
            Color(uiColor: UIColor { traits in
                traits.userInterfaceStyle == .dark
                    ? UIColor(rgb: dark, alpha: darkA) : UIColor(rgb: light, alpha: lightA)
            })
        }
    }

    /// Typography via Dynamic Type text styles (never hardcode point sizes — this scales for accessibility).
    enum Typography {
        static let hero = Font.system(.largeTitle, design: .rounded).weight(.bold)
        static let display = Font.largeTitle.weight(.bold)
        static let title = Font.title2.weight(.semibold)
        static let heading = Font.headline
        static let body = Font.body
        static let secondary = Font.subheadline
        static let caption = Font.footnote
        static let metric = Font.system(.title, design: .rounded).weight(.bold).monospacedDigit()
        static let metricLarge = Font.system(size: 44, weight: .bold, design: .rounded).monospacedDigit()
    }

    /// Motion tokens — one vocabulary so transitions feel consistent across the app.
    enum Motion {
        static let quick = Animation.easeOut(duration: 0.18)
        static let standard = Animation.easeInOut(duration: 0.28)
        static let spring = Animation.spring(response: 0.42, dampingFraction: 0.82)
        static let bouncy = Animation.spring(response: 0.5, dampingFraction: 0.6)
        static let pop = Animation.spring(response: 0.32, dampingFraction: 0.6)
    }
}

// MARK: - Color / UIColor helpers

extension UIColor {
    // Called from the nonisolated dynamic-color closures above, so it cannot be main-actor-only.
    nonisolated convenience init(rgb: UInt32, alpha: CGFloat = 1) {
        self.init(
            red: CGFloat((rgb >> 16) & 0xFF) / 255,
            green: CGFloat((rgb >> 8) & 0xFF) / 255,
            blue: CGFloat(rgb & 0xFF) / 255,
            alpha: alpha
        )
    }
}

// MARK: - Elevation

extension View {
    /// Soft, layered card shadow. Subtle in light mode; nearly invisible in dark (where elevation
    /// reads via surface color instead), so cards don't look like they're floating on black.
    func cardShadow() -> some View {
        shadow(color: .black.opacity(0.06), radius: 10, x: 0, y: 4)
    }
}

// MARK: - Liquid Glass

/// Liquid Glass on iOS 26, with a `.regularMaterial` fallback on the iOS 18–25 floor (BUILD_PLAN §17).
/// Reserve for floating chrome (capture controls, bars, banners) — never content.
extension View {
    @ViewBuilder
    func glassChrome(_ shape: some Shape = Capsule()) -> some View {
        if #available(iOS 26.0, *) {
            self.glassEffect(.regular, in: shape)
        } else {
            self.background(.regularMaterial, in: shape)
        }
    }

    /// A more prominent glass surface for primary floating controls.
    @ViewBuilder
    func glassProminent(_ shape: some Shape = Capsule()) -> some View {
        if #available(iOS 26.0, *) {
            self.glassEffect(.regular.tint(Theme.Palette.accent.opacity(0.18)).interactive(), in: shape)
        } else {
            self.background(.ultraThinMaterial, in: shape)
        }
    }
}
