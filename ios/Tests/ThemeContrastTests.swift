import SwiftUI
import UIKit
import XCTest
@testable import Scanme

/// Test our actual dynamic color tokens, including translucent pill/button backgrounds.
@MainActor
final class ThemeContrastTests: XCTestCase {
    func testSemanticTextOnLightAndDarkSurfaces() {
        for appearance in [UIUserInterfaceStyle.light, .dark] {
            let surface = rgba(Theme.Palette.surface, appearance)
            for (name, color) in [
                ("accent", Theme.Palette.accent), ("hot", Theme.Palette.hot),
                ("success", Theme.Palette.success), ("warning", Theme.Palette.warning),
                ("error", Theme.Palette.error)
            ] {
                let foreground = rgba(color, appearance)
                XCTAssertGreaterThanOrEqual(contrast(foreground, surface), 4.5, "\(name), \(appearance)")
                let pill = composite(foreground, alpha: 0.14, onto: surface)
                XCTAssertGreaterThanOrEqual(contrast(foreground, pill), 4.5, "\(name) pill, \(appearance)")
            }
        }
    }

    func testPrimaryAndSecondaryButtonContrast() {
        for appearance in [UIUserInterfaceStyle.light, .dark] {
            XCTAssertGreaterThanOrEqual(
                contrast(rgba(Theme.Palette.onAccent, appearance), rgba(Theme.Palette.accentFill, appearance)), 4.5
            )
            let soft = rgba(Theme.Palette.accentSoft, appearance)
            let background = composite(soft, alpha: soft.3, onto: rgba(Theme.Palette.surface, appearance))
            XCTAssertGreaterThanOrEqual(contrast(rgba(Theme.Palette.accent, appearance), background), 4.5)
        }
    }

    func testCameraStatusTextUsesBrightColorsInEitherAppearance() {
        for appearance in [UIUserInterfaceStyle.light, .dark] {
            for color in [Theme.Palette.cameraAccent, Theme.Palette.cameraHot,
                          Theme.Palette.cameraWarning, Theme.Palette.cameraSuccess] {
                XCTAssertGreaterThanOrEqual(contrast(rgba(color, appearance), rgba(Theme.Palette.surface, .dark)), 4.5)
                // An 85% black camera scrim over a completely white frame is the brightest case.
                XCTAssertGreaterThanOrEqual(contrast(rgba(color, appearance), rgba(Color(white: 0.15), appearance)), 4.5)
            }
        }
    }

    private typealias RGBA = (CGFloat, CGFloat, CGFloat, CGFloat)

    private func rgba(_ color: Color, _ appearance: UIUserInterfaceStyle) -> RGBA {
        let resolved = UIColor(color).resolvedColor(with: UITraitCollection(userInterfaceStyle: appearance))
        var r: CGFloat = 0, g: CGFloat = 0, b: CGFloat = 0, a: CGFloat = 0
        XCTAssertTrue(resolved.getRed(&r, green: &g, blue: &b, alpha: &a))
        return (r, g, b, a)
    }

    private func composite(_ color: RGBA, alpha: CGFloat, onto base: RGBA) -> RGBA {
        (color.0 * alpha + base.0 * (1 - alpha), color.1 * alpha + base.1 * (1 - alpha),
         color.2 * alpha + base.2 * (1 - alpha), 1)
    }

    private func contrast(_ first: RGBA, _ second: RGBA) -> Double {
        func luminance(_ color: RGBA) -> Double {
            func linear(_ c: CGFloat) -> Double {
                let value = Double(c)
                return value <= 0.04045 ? value / 12.92 : pow((value + 0.055) / 1.055, 2.4)
            }
            return 0.2126 * linear(color.0) + 0.7152 * linear(color.1) + 0.0722 * linear(color.2)
        }
        let a = luminance(first), b = luminance(second)
        return (max(a, b) + 0.05) / (min(a, b) + 0.05)
    }
}
