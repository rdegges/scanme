# scanme — iOS app

The iOS client (M0 Foundations slice of [docs/BUILD_PLAN.md](../docs/BUILD_PLAN.md)).

## Layout

```
ios/
├── project.yml          # XcodeGen project definition (generates Scanme.xcodeproj)
├── ScanmeKit/           # Swift package: platform-agnostic core (VERIFIED — see below)
│   └── Sources/ScanmeKit/   API client, offline sync-queue state machine, normalization, token store
└── App/                 # SwiftUI app target (consumes ScanmeKit)
    ├── ScanmeApp.swift          @main, root routing (sign in → org → events)
    ├── AppEnvironment.swift      object graph: APIClient, Session, Keychain, backend URL
    ├── Auth/                     Keychain token store, Sign in with Apple + email OTP
    ├── DesignSystem/             semantic design tokens + Liquid Glass helpers (§17)
    ├── Persistence/              SwiftData LeadRecord (offline source of truth)
    ├── Sync/                     SyncService (drains the queue with idempotent retries)
    └── Features/                 OrgSetup, Events, EventDetail, Capture, LeadList screens
```

## Build

Requires **full Xcode** (the iOS SDK + a Simulator). XcodeGen builds the project:

```sh
brew install xcodegen          # one-time
cd ios
xcodegen generate              # writes Scanme.xcodeproj (gitignored)
open Scanme.xcodeproj          # build/run on an iOS 18+ Simulator or device
```

Deployment target is **iOS 18** (built against the iOS 26 SDK → Liquid Glass on 26, material
fallbacks on 18–25). Sign in with Apple needs a real signing team + the App ID capability.

Point the app at a backend by editing `BackendConfig.default` (defaults to
`http://localhost:8000` — run the `server/` Docker stack), or wire the first-run server-URL
prompt for self-host builds (BUILD_PLAN §6.3).

## Verifying the core

`ScanmeKit` is Foundation-only, so it builds and tests with the plain Swift toolchain (no
Xcode needed) — and so does CI:

```sh
cd ios/ScanmeKit
swift build
swift run ScanmeKitChecks      # → "35 passed, 0 failed"
```

(Tests are a self-contained executable rather than XCTest, since XCTest/swift-testing require
Xcode; this also lets CI verify the core on any machine.)

## Status

- ✅ `ScanmeKit` core: built + verified (35 checks).
- 🚧 App target: scaffolded against the verified core and generates a valid Xcode project, but
  has **not** been compiled/run here (this environment has Command Line Tools only, not Xcode).
  Expect a short compile-fix pass on first open in Xcode, then on-device QA via the iOS QA flow.
