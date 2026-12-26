# scanme

scanme is an open-source iPhone app and a self-hosted API for capturing event leads.

At a booth, you photograph a badge or business card. scanme reads the contact details, saves
the lead, and shares it with your team. After the event, an admin exports the leads for follow-up.

scanme is free, open-source software under the [MIT license](LICENSE). You host the backend
yourself, and you pay for your own hosting and AI use.

## What it does

- **Captures leads.** Take a badge photo, import a photo or a vCard QR image, or type the details.
  The app saves each capture on the phone first, so it works offline.
- **Reads badges.** The backend sends the photo to Claude (Anthropic) and fills in the lead.
  A lead with missing or unsure details goes to **Needs review**.
- **Shares one lead list.** Every active teammate sees and edits the team's leads. Admins add
  per-event questions.
- **Shows progress.** Event totals, personal stats, and an optional leaderboard.
- **Exports leads.** Admins download a Marketo-shaped CSV or a full JSON file. An optional
  Marketo connection can push leads for you. It is off by default.
- **Looks up missing emails (optional).** This is off by default. See [Limits](#limits).
- **Has a web portal.** Owners and admins use `/admin` to manage events, questions, teammates,
  leads, exports, photo storage, and Marketo.
- **Signs people in** with OpenID Connect single sign-on (SSO) or an email code.

<p>
  <img src="docs/screenshots/event.png" width="240" alt="Event home with capture actions and team totals">
  <img src="docs/screenshots/capture.png" width="240" alt="Continuous badge capture with a recent lead confirmation">
  <img src="docs/screenshots/lead.png" width="240" alt="Editable lead contact details and notes">
</p>

The screenshots come from the iOS Simulator. The contacts are fictional.

## Try it locally

You need Docker, Xcode 26 or later, and [XcodeGen](https://github.com/yonaskolb/XcodeGen)
(`brew install xcodegen`).

```sh
git clone https://github.com/rdegges/scanme.git
cd scanme/server
cp .env.example .env     # optional: set ANTHROPIC_API_KEY for real badge reading
make dev                 # starts the API, workers, Postgres, Redis, and RustFS (local S3)
make seed                # creates a demo owner and a demo event
make ios                 # generates the Xcode project and opens it
```

In Xcode, run the app on an iPhone Simulator. Tap **Developer sign-in (no code)** and enter
`demo@scanme.app`. To test a scan, drag a fictional badge from `server/eval/images/` onto the
Simulator window. Then import it with the photo button in the capture screen.

Without an Anthropic key, photo leads go to manual review. Manual entry still works.

The [quickstart](docs/QUICKSTART.md) has the full steps.

## Limits

- **Offline use.** Capture works offline after you sign in and open the event once while online.
  Uploads, AI reading, team updates, and exports need a connection. Sync runs while the app is
  open. iOS can pause it when the app is in the background.
- **Badge data.** scanme reads printed text and vCard or MECARD QR codes. It cannot look up an
  attendee from an opaque badge ID.
- **One organization.** A deployment serves one organization. Every active teammate can see all
  of its events and leads.
- **Email lookup.** When an operator turns it on, the worker looks up a missing work email from
  the attendee's name and company. It writes the address only when two providers (Sumble and
  Claude) return the same one. Other candidates go to a person for review. A hosted
  deployment refuses this feature for now.
- **Marketo.** Marketo is the only CRM connection. The Marketo client has been tested only
  against mock responses. It has not run against a real Marketo instance.

## Project status

scanme is an unreleased release candidate. It is not in the App Store. Before you use it with
real attendees, complete the [go-live checklist](docs/operations.md#release-gate), set up your
identity provider and privacy notice, and test on a physical iPhone.

## Upgrading

**PostgreSQL 19.** The backend now runs PostgreSQL 19. A deployment that ran PostgreSQL 18 must
move its data once, with `deploy/scripts/upgrade-postgres.sh`. Do this before you start the new
version. See [Upgrading PostgreSQL 18 → 19](docs/self-hosting.md#upgrading-postgresql-18--19).

## Documentation

| Document | Audience | Content |
| --- | --- | --- |
| [Quickstart](docs/QUICKSTART.md) | Developers | Run the stack and the app locally, and scan a badge. |
| [Field guide](docs/field-guide.md) | Marketers | Prepare for an event, capture, review, and export. |
| [Self-hosting](docs/self-hosting.md) | Operators | Configuration, single sign-on, and production deployment with Docker Compose. |
| [Operations](docs/operations.md) | Operators | Go-live checklist, backups, Marketo worker, and incident steps. |
| [iOS release](docs/ios-release.md) | Operators | Build and ship your own app to TestFlight. |
| [Architecture](docs/architecture.md) | Contributors | How the app, API, and storage fit together. |
| [API](docs/api.md) | Contributors | Endpoint reference. |
| [Testing](docs/testing.md) | Contributors | All test commands. |
| [Contributing](CONTRIBUTING.md) | Contributors | How to send a change. |
| [Security and privacy](SECURITY.md) | Everyone | Where attendee data goes, and how to report a vulnerability. |

The [design overview](docs/BUILD_PLAN.md) explains the main design decisions. The
[management portal specification](docs/MANAGEMENT_PORTAL_SPEC.md) and the
[lead pipeline specification](docs/LEAD_PIPELINE_SPEC.md) are detailed design records. [Portal sign-in](docs/portal-auth.md), the [export format](docs/M4_EXPORT.md),
and the [stats rules](docs/M2_STATS.md) describe single features.

## License

[MIT](LICENSE) © 2026 Randall Degges
