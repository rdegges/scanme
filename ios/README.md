# scanme — iOS app

The iOS client: a SwiftUI app on top of `ScanmeKit`, a Swift package (Apple system frameworks only: Foundation, CryptoKit; no third-party dependencies) that holds
the API client, the offline sync-queue state machine, normalization, and the token-store protocol.

## Layout

```
ios/
├── project.yml          # XcodeGen project definition (generates Scanme.xcodeproj, git-ignored)
├── ScanmeKit/           # Swift package: platform-agnostic core + ScanmeKitChecks (its test runner)
├── App/                 # SwiftUI app target (consumes ScanmeKit)
│   ├── ScanmeApp.swift          @main, root routing (sign in → events)
│   ├── AppEnvironment.swift      object graph: APIClient, Session, Keychain, backend URL
│   ├── Auth/                     Keychain token store, email OTP sign-in screen
│   ├── Capture/                  CaptureSource protocol + camera and sample-image sources
│   ├── DesignSystem/             Theme (light/dark tokens), Components, Haptics
│   ├── Persistence/              SwiftData LeadRecord (offline source of truth)
│   ├── Sync/                     SyncService (drains the queue with idempotent retries; pulls the
│   │                             team's leads and reconciles them into the local store)
│   └── Features/                 Events, EventDetail, BadgeCapture, Capture (manual), LeadList,
│                                 LeadDetail, EventStats, Settings
└── UITests/             # XCUITests: capture flow, accessibility audit, screenshot tour
```

## Build

Requires **Xcode 26** with an iOS 26 Simulator. XcodeGen builds the project:

```sh
brew install xcodegen          # one-time
cd ios
xcodegen generate              # writes Scanme.xcodeproj
open Scanme.xcodeproj          # run on an iOS 18+ Simulator or device
```

The deployment target is **iOS 18**, built against the iOS 26 SDK. No paid signing team is
needed for Simulator builds.

Bundle id, version, team, and the baked-in server URL live in `Config/*.xcconfig`. Debug builds talk
to `http://localhost:8000` (the Simulator reaches the host); Release builds bake no server, so the
first run asks for one. Copy `Config/Local.xcconfig.example` to `Config/Local.xcconfig` (git-ignored)
to set your own team, bundle id, and server URL. The gear on the sign-in screen changes the server on
any build. See [docs/QUICKSTART.md](../docs/QUICKSTART.md) for the full local loop.

`App/PrivacyInfo.xcprivacy` is the App Store privacy manifest: no tracking, `UserDefaults` for the
server URL only, and the attendee contact fields the app collects for the company's own server.

## Tests

`ScanmeKit` builds and tests with the plain Swift toolchain, so it runs anywhere:

```sh
cd ios/ScanmeKit
swift run ScanmeKitChecks      # -> "N passed, 0 failed"
```

The UI tests run in the Simulator with a fake API (no backend needed):

```sh
cd ios && xcodegen generate
xcodebuild test -project Scanme.xcodeproj -scheme Scanme \
  -destination 'platform=iOS Simulator,name=iPhone 17 Pro' CODE_SIGNING_ALLOWED=NO
```

CI runs both on every pull request that touches `ios/`.

## Releasing

TestFlight and App Store builds go through fastlane. See [docs/ios-release.md](../docs/ios-release.md)
for the one-time setup (Apple team, App Store Connect API key, `Config/Local.xcconfig`) and the
lanes: `screenshots` and `beta`. Tests stay with CI and the commands above.
