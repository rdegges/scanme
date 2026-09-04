// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ScanmeKit",
    platforms: [.iOS(.v18), .macOS(.v14)],
    products: [
        .library(name: "ScanmeKit", targets: ["ScanmeKit"]),
    ],
    targets: [
        // Core with Apple system frameworks only (Foundation, URLSession, CryptoKit) and no
        // third-party dependencies, so it compiles & unit-tests on macOS with the Swift toolchain
        // and links unchanged into the iOS app target.
        .target(
            name: "ScanmeKit",
            swiftSettings: [.swiftLanguageMode(.v6)]
        ),
        // Tests run as a plain executable: XCTest / swift-testing are Xcode-only (absent
        // under Command Line Tools), and a self-contained runner also lets CI verify the
        // core on any machine without Xcode. Run with: `swift run ScanmeKitChecks`.
        .executableTarget(
            name: "ScanmeKitChecks",
            dependencies: ["ScanmeKit"],
            swiftSettings: [.swiftLanguageMode(.v6)]
        ),
    ]
)
