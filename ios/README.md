# scanme iOS app

This folder holds the iPhone app. It is a SwiftUI app built on `ScanmeKit`, a Swift package that
uses only Apple frameworks. `ScanmeKit` holds the API client, the sync queue rules, text
normalization, and the token store protocol.

## Layout

```
ios/
├── project.yml          # XcodeGen project definition (generates Scanme.xcodeproj, git-ignored)
├── ScanmeKit/           # Swift package: platform-agnostic core + ScanmeKitChecks (its test runner)
├── App/                 # SwiftUI app target (uses ScanmeKit)
│   ├── ScanmeApp.swift          @main, root routing (sign in → events)
│   ├── AppEnvironment.swift      object graph: APIClient, Session, Keychain, backend URL
│   ├── Auth/                     Keychain token store, OIDC/PKCE and email-code sign-in
│   ├── Capture/                  CaptureSource protocol + camera and sample-image sources
│   ├── DesignSystem/             Theme (light/dark tokens), Components, Haptics
│   ├── Persistence/              SwiftData LeadRecord (offline source of truth)
│   ├── Sync/                     SyncService (drains the queue with idempotent retries; pulls the
│   │                             team's leads and reconciles them into the local store)
│   └── Features/                 Events, EventDetail, BadgeCapture, Capture (manual), LeadList,
│                                 LeadDetail, EventStats, Export, Team, Settings
├── Tests/               # Unit tests (ScanmeTests)
├── UITests/             # XCUITests (ScanmeUITests): capture flow, accessibility, screenshot tour
├── Config/              # xcconfig files: bundle id, version, team, server URL
└── fastlane/            # TestFlight lanes and App Store listing text
```

## Build

You need Xcode 26 or later with an iOS 26 Simulator. XcodeGen creates the Xcode project:

```sh
brew install xcodegen          # one-time
cd ios
xcodegen generate              # writes Scanme.xcodeproj
open Scanme.xcodeproj          # run on an iOS 18+ Simulator or device
```

The minimum iOS version is 18. The app builds against the iOS 26 SDK. Simulator builds need no
paid Apple developer team.

The bundle ID, version, team, and default server URL are in `Config/*.xcconfig`. Debug builds use
`http://localhost:8000`, which the Simulator reaches on your Mac. Release builds have no default
server, so the app asks for one on first run. To set your own team, bundle ID, and server URL, copy
`Config/Local.xcconfig.example` to `Config/Local.xcconfig`. Git ignores that file. The gear on the
sign-in screen changes the server in any build. The [Quickstart](../docs/QUICKSTART.md) has the full
local steps.

`App/PrivacyInfo.xcprivacy` is the privacy manifest: no tracking, `UserDefaults` for app preferences
and device ownership, and the contact/content data the app collects. Badge images reach configured
object storage and the backend's AI provider when enabled; see [SECURITY.md](../SECURITY.md).

For a demo with no backend, add the environment variable `UITEST=1` in **Product → Scheme →
Edit Scheme → Run → Arguments → Environment Variables**. Then run with ⌘R. The app then uses
fictional data and a sample badge, with no backend or SSO. This works in Debug builds only. The
demo data resets on each launch, so use a dedicated Simulator and not a phone that holds real
captures. Remove the variable to use a real server. Generating the project again with XcodeGen
can remove scheme changes, so check the scheme afterward.

Events use calendar dates. The default is one day, and an end date is optional. `EventDay` keeps
the calendar parts in UTC for the date picker. Do not treat these values as points in time, and do
not divide elapsed seconds by 86,400 to count days. The event time zone is for reports. It does not
shift the dates.

The phone keeps original badge photos in protected local storage after sync. You can view them from
a lead, also offline. Teammates' photos load through the authenticated API and stay in memory.
Deploy the matching API, worker, and migrations before you use this client with a real server. See
the upgrade notes in [Self-hosting](../docs/self-hosting.md).

## Tests

`ScanmeKit` builds and tests with the plain Swift toolchain, without Xcode:

```sh
cd ios/ScanmeKit
swift run ScanmeKitChecks      # -> "N passed, 0 failed"
```

The UI tests run in the Simulator with a fake API. They need no backend:

```sh
cd ios && xcodegen generate
xcodebuild test -project Scanme.xcodeproj -scheme Scanme \
  -destination 'platform=iOS Simulator,name=iPhone 17 Pro' \
  -parallel-testing-enabled NO CODE_SIGNING_ALLOWED=NO
```

On Xcode 27, more than one iPhone 17 Pro Simulator can share the name. Select one by its ID:
`-destination 'id=<UDID>'`.

CI runs both checks on every pull request that changes `ios/`. [Testing](../docs/testing.md) covers
the unit tests, the opt-in tests against a real backend, and Release archives.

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

TestFlight and App Store builds use fastlane. [iOS release](../docs/ios-release.md) explains the
one-time setup (Apple team, App Store Connect API key, `Config/Local.xcconfig`) and the two lanes,
`screenshots` and `beta`.
