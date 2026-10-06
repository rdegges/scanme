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
│   ├── Auth/                     Keychain token store, OIDC/PKCE and email-code sign-in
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

Requires **Xcode 26 or later** with an iOS 26 Simulator. XcodeGen builds the project:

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

`App/PrivacyInfo.xcprivacy` is the privacy manifest: no tracking, `UserDefaults` for app preferences
and device ownership, and the contact/content data the app collects. Badge images reach configured
object storage and the backend's AI provider when enabled; see [SECURITY.md](../SECURITY.md).

For a UI-only demo, keep `UITEST=1` enabled in **Product → Scheme → Edit Scheme → Run →
Arguments → Environment Variables**, then run with **⌘R**. This uses fictional data and a
sample badge without a backend or SSO. Demo data resets on launch; use a dedicated simulator,
not a device holding real captures. Remove that variable to test a real server. Regenerating
the project with XcodeGen can replace scheme customizations, so check it again afterward.

Events use calendar dates, with a single-day default and an optional multi-day end date.
Description and campaign name are optional. `EventDay` deliberately carries calendar components
in UTC for the date picker; do not treat these values as instants or calculate duration by dividing
elapsed seconds by 86,400. The event timezone is for reporting, not shifting its dates.

Original badge photos remain in protected local storage after synchronization and can be reviewed
from a lead, including offline. Team originals load through the authenticated API and stay in
memory, with pinch zoom and accessible zoom buttons. Deploy the matching API/worker and migrations
before using this client against a real server; follow the [upgrade notes](../docs/self-hosting.md).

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
  -destination 'platform=iOS Simulator,name=iPhone 17 Pro' \
  -parallel-testing-enabled NO CODE_SIGNING_ALLOWED=NO
```

On Xcode 27, the iPhone 17 Pro simulators exist only on iOS 26.x runtimes, and more than one can
share the name. Address the simulator by its UDID: `-destination 'id=<UDID>'`.

CI runs both on every pull request that touches `ios/`.

The app also has native SwiftData recovery unit tests and an opt-in real-backend OIDC acceptance
test. See [Testing](../docs/testing.md) for hosted tests, result handling, and Release archives.

## Visual design

`App/DesignSystem/Theme.swift` owns the light/dark color, spacing, and typography tokens;
`Components.swift` owns shared buttons, cards, status indicators, and persistent form labels.
Keep new screens on these components so the app stays consistent when another team rebrands it.

The app uses system grouped backgrounds and native button styles. Content actions use
`.borderedProminent` / `.bordered`; the floating Save action uses `.glassProminent` and camera
controls use `.glass` on iOS 26+. Older systems use native bordered controls. Do not put glass
on contact cards, statistics, or other content surfaces, or add imitation glass borders/shadows
to system toolbar buttons. Camera status content has a separate contrast-safe backing that
becomes opaque with Reduce Transparency. See Apple's [materials guidance](https://developer.apple.com/design/human-interface-guidelines/materials).

`LeadContactActions` measures native button labels and padding before choosing one or two
equal-width columns. Do not replace it with a fixed-minimum adaptive grid: wider Pro Max
screens can then create an unused third column and wrap "Copy email". Accessibility text
uses one column, and copy confirmation reserves the original label's space. Failed external
link launches show a copy fallback; simulator email/phone actions cannot open missing apps.

After changing colors or layout, run `ThemeContrastTests`, `ScreenshotTourUITests`, and
`LargeTextUITests`, plus `NativeAppearanceUITests` on a disposable English-language simulator.
The latter temporarily changes real OS accessibility preferences and restores them afterward.
Inspect both appearances and a compact iPhone as well as the largest text
size. Empty states must scroll, input labels must remain visible, and disabled actions must
look disabled. A simulator pass does not replace a physical-device VoiceOver and camera check.

## Releasing

TestFlight and App Store builds go through fastlane. See [docs/ios-release.md](../docs/ios-release.md)
for the one-time setup (Apple team, App Store Connect API key, `Config/Local.xcconfig`) and the
lanes: `screenshots` and `beta`. Tests stay with CI and the commands above.
