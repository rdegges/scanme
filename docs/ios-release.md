# iOS release runbook

How a company ships its own build of the scanme app to TestFlight and the App Store. Nothing in the
repository names a company; every company-specific value lives in a git-ignored file or in the
environment.

## What you need once

1. **An Apple Developer Program membership.** A company membership is the usual choice. A paid
   individual membership also works for internal testing (see
   [Release through an individual membership](#release-through-an-individual-membership)). Note the
   team id from Xcode > Settings > Accounts.
2. **An App ID.** In App Store Connect, register a bundle id you own (for example
   `com.example.scanme`). It cannot change after the first upload.
3. **An App Store Connect API key** with the App Manager role. Download the `.p8` once; Apple does
   not show it again. Note the key id and the issuer id. Only the Account Holder or a user with the
   Admin role can create a team key, and the Account Holder must request API access first
   ([Apple: App Store Connect API](https://developer.apple.com/help/app-store-connect/get-started/app-store-connect-api)).
4. **A TestFlight internal group** with the marketers who test first.
5. **Ruby and fastlane.** `ios/.tool-versions` (asdf) and `ios/.ruby-version` (rbenv) name the Ruby
   version; install it with your version manager first. From `ios/`:

   ```sh
   bundle install
   bundle exec fastlane lanes
   ```

## Configure the build

Copy `ios/Config/Local.xcconfig.example` to `ios/Config/Local.xcconfig` (git-ignored) and set:

```
DEVELOPMENT_TEAM = <your Apple team id>
PRODUCT_BUNDLE_IDENTIFIER = <the bundle id you registered>
SCANME_DEFAULT_API_URL = https:/$()/scanme.example.com
```

The team id and bundle id apply to Debug and Release. The URL applies to Release only, because
Debug always bakes `http://localhost:8000`. See [self-hosting.md](./self-hosting.md) for the
server.

Export the API key for the release lane. The key content is the `.p8` file, base64 encoded:

```sh
export APP_STORE_CONNECT_API_KEY_ID=ABC123DEFG
export APP_STORE_CONNECT_API_KEY_ISSUER_ID=00000000-0000-0000-0000-000000000000
export APP_STORE_CONNECT_API_KEY_CONTENT="$(base64 < AuthKey_ABC123DEFG.p8)"
```

## Lanes

Run every lane from `ios/`.

| Lane | What it does | When |
| --- | --- | --- |
| `bundle exec fastlane screenshots` | Runs the screenshot tour; the images are attachments in `fastlane/screenshots/*.xcresult`. | For App Store listing images |
| `bundle exec fastlane beta` | Signed Release archive, then upload to TestFlight. The build number is TestFlight's latest plus one. | Each TestFlight build |

Tests are not a lane: CI runs them on every pull request that changes `ios/` or `.github/`
(`.github/workflows/ci.yml` calls `.github/workflows/ios.yml`), and `ios/README.md` has the raw
commands for a local run.

If the team, bundle id, or API key is missing, `beta` stops before building with a message that
starts with `needs Apple team:`.

The current internal release does not use `beta`. It uses the `xcodebuild` commands in
[Release through an individual membership](#release-through-an-individual-membership).

When several Simulators share a name, pin one: `SCANME_SIMULATOR_ID=<UDID> bundle exec fastlane screenshots`.

## First TestFlight build

1. The commit's CI run is green (the `ci-ok` check), and its `ios` jobs ran. When the `ios` jobs
   were skipped, run the iOS CI workflow on that commit's branch from the Actions tab.
2. Hosted CI skips `NativeAppearanceUITests/testReducedTransparencyAndIncreasedContrast` and
   `testReducedMotion` ([#183](https://github.com/rdegges/scanme/issues/183)). Run
   `-only-testing:ScanmeUITests/NativeAppearanceUITests` on a local simulator (see
   [testing.md](testing.md)); all three tests pass.
3. `bundle exec fastlane beta` uploads the build. Processing takes a few minutes.
4. In App Store Connect > TestFlight, answer the export compliance question. The app declares
   `ITSAppUsesNonExemptEncryption = false` (HTTPS only), so no further paperwork.
5. Add the build to the internal group. Testers install TestFlight and accept the invitation.
6. Testers open Settings from the sign-in screen only if the build did not bake a server URL.

## Release through an individual membership

The current internal release uses this path. One person's paid individual membership signs and
uploads the build, and `xcodebuild` replaces the `beta` lane. That person is the Account Holder
of the team, so the person has the Admin role in App Store Connect.

### Internal testing only

Keep the build on internal TestFlight testing while the server accepts only single sign-on.
External testing needs Beta App Review, and the reviewer needs an account to sign in with. A
server that accepts only the company identity provider cannot give a reviewer an account.

To add a marketer as a tester:

1. In App Store Connect > Users and Access, invite the marketer as a user with the Marketing or
   Developer role and access to the app. An individual membership can add up to 50 users. These
   users get App Store Connect access only. They are not members of the Apple Developer Program
   team, so they get no certificates or profiles
   ([Apple: Add and edit users](https://developer.apple.com/help/app-store-connect/manage-your-team/add-and-edit-users)).
2. After the marketer accepts, add the user to the internal group in App Store Connect > TestFlight.

Internal testing takes up to 100 App Store Connect users with the Account Holder, Admin, App
Manager, Developer, or Marketing role. Apple's documentation links Beta App Review to external
testing only. See Apple's pages on
[internal testers](https://developer.apple.com/help/app-store-connect/test-a-beta-version/add-internal-testers),
[external testers](https://developer.apple.com/help/app-store-connect/test-a-beta-version/invite-external-testers),
and [user roles](https://developer.apple.com/help/account/access/roles).

### API keys

The commands below need no API key when the Account Holder's Apple ID is signed in at Xcode >
Settings > Accounts. On a Mac without that Apple ID, add `-authenticationKeyPath`,
`-authenticationKeyID`, and `-authenticationKeyIssuerID` to both commands. Only the Account Holder
or an Admin can create the team key for them
([Apple: App Store Connect API](https://developer.apple.com/help/app-store-connect/get-started/app-store-connect-api)).

### Bundle ids

- Register the release bundle id on the individual team.
- Do not put a bundle id that belongs to another team in `ios/Config/Local.xcconfig`. A build
  signed by a different team, for example the free Personal Team, then tries to register that id.
  A bundle id belongs to one team only, so the wrong team can take it.
- Keep the free Personal Team build on the default `co.scanme.app` from `Base.xcconfig`.
- Give the release values on the command line. Command-line build settings override every
  `.xcconfig` file.

### Archive and upload

Before you start, check that the commit's CI run is green and ran the `ios` jobs (step 1 of
[First TestFlight build](#first-testflight-build)), and find the highest build number already
uploaded for the app in App Store Connect > TestFlight. Set `BUILD` to a higher number. Then run from the repository root:

```sh
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
TEAM_ID=<team id of the individual membership>
BUNDLE_ID=<bundle id registered on that team>
API_URL=https://<production API host>
BUILD=<a number above every build already uploaded>

cd ios
xcodegen generate
xcodebuild archive \
  -project Scanme.xcodeproj -scheme Scanme -configuration Release \
  -destination 'generic/platform=iOS' \
  -archivePath build/Scanme.xcarchive \
  -allowProvisioningUpdates \
  DEVELOPMENT_TEAM="$TEAM_ID" \
  PRODUCT_BUNDLE_IDENTIFIER="$BUNDLE_ID" \
  SCANME_DEFAULT_API_URL="$API_URL" \
  CURRENT_PROJECT_VERSION="$BUILD"
```

Verify the archive before you upload it. The three values must be the bundle id, the production
URL, and the build number:

```sh
PLIST=build/Scanme.xcarchive/Products/Applications/Scanme.app/Info.plist
plutil -extract CFBundleIdentifier raw "$PLIST"
plutil -extract ScanmeDefaultAPIURL raw "$PLIST"
plutil -extract CFBundleVersion raw "$PLIST"
```

Export and upload. `manageAppVersionAndBuildNumber` is off so that the upload keeps the build
number from the archive. `testFlightInternalTestingOnly` keeps the build out of external testing
and the App Store.

```sh
cat > build/ExportOptions.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>method</key><string>app-store-connect</string>
  <key>destination</key><string>upload</string>
  <key>teamID</key><string>$TEAM_ID</string>
  <key>signingStyle</key><string>automatic</string>
  <key>manageAppVersionAndBuildNumber</key><false/>
  <key>testFlightInternalTestingOnly</key><true/>
</dict>
</plist>
EOF
xcodebuild -exportArchive \
  -archivePath build/Scanme.xcarchive \
  -exportOptionsPlist build/ExportOptions.plist \
  -exportPath build/export \
  -allowProvisioningUpdates
```

`xcodebuild -help` lists every export option. After the upload, continue with step 4 of
[First TestFlight build](#first-testflight-build).

## App Store listing

The listing text lives in `ios/fastlane/metadata/en-US/`. App Store names are unique across the
whole store, so change `name.txt` to your own name. Fill in `privacy_url.txt` and
`support_url.txt` with the company's pages before submitting. `release_notes.txt` is per build.

The app works only with your server, so request **unlisted app distribution** in App Store Connect
instead of a public listing: reviewers still review it, but only people with the link can install it.

### Privacy labels

Apple asks the same questions the privacy manifest answers. Map them from
`ios/App/PrivacyInfo.xcprivacy`:

| App Store label | Collected | Linked to the user | Used for tracking | Source |
| --- | --- | --- | --- | --- |
| Contact info: name, email, phone, other | Yes | Yes | No | Attendee fields a marketer types or scans |
| User content: photos, other | Yes | Yes | No | Badge photos; notes |
| Identifiers: user id | Yes | Yes | No | The marketer's account id |
| Other data | Yes | Yes | No | Custom event questions |

The app does not track and uses Apple system frameworks, with no third-party analytics SDKs.
Contact data goes to the configured backend; badge images upload directly to its configured
object store, and the backend sends them to Anthropic when Claude extraction is enabled. Reflect
that processing in the organization's privacy policy and review the provider's data terms.

### Review notes

`ios/fastlane/metadata/review_information/notes.txt` explains to the reviewer that the app is a
client for a server the company runs, and how to sign in. Fill in a demo server URL and account
before submitting. Use a synthetic account in an actual test identity provider or a working
email-code flow. Internet-hosted demos must not enable `AUTH_DEV_BYPASS`; the staging and
production startup checks intentionally reject it.

## Device QA before the first external release

Run on a real iPhone with the TestFlight build, against the company server:

- Sign in with the company identity provider; sign out; confirm the Settings row reads 0 leads.
- Capture one badge photo offline, then reconnect; the lead extracts and syncs.
- Capture one lead by hand with a custom question answered; it appears for a teammate.
- Edit a teammate's lead; the teammate sees the change.
- Sign out with an unsynced lead; the confirmation names it; after re-sign-in the device is empty.
  Confirm with a file browser or Xcode's device window that the app container holds no images.
- Dark mode and the largest accessibility text size on the events home, the lead list, and a lead.
- Export an event as CSV from an admin account; open the file on a laptop.
- Deactivate a test account from Settings > Team; that phone lands on the sign-in screen with
  the deactivation notice.
