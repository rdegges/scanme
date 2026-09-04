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
│   ├── Sync/                     SyncService (drains the queue with idempotent retries)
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

The app talks to `http://localhost:8000` by default (the Simulator reaches the host). Tap the gear on
the sign-in screen to point a build at another server. See [docs/QUICKSTART.md](../docs/QUICKSTART.md)
for the full local loop.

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
