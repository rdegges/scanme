# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project intends to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

scanme has no releases yet. Everything below is on `main`.

## [Unreleased]

### Added

- iPhone app for iOS 18 and later that captures leads from a badge photo, an imported photo, a contact QR code in an imported image, or manual entry.
- Offline-first capture: leads are saved on the phone, then synced with retries that do not create duplicates.
- Badge and business-card reading on the server with Claude. Incomplete or low-confidence leads go to **Needs review**.
- Shared team lead list with search, filters, editing, notes, hot-lead flags, and per-event questions.
- Event and personal stats, and an optional quality-weighted leaderboard.
- Marketo-ordered CSV and full JSON exports for owners and admins, from the app and the portal.
- Sign-in with OpenID Connect single sign-on or an email code, and a no-code developer sign-in for local use.
- Team management with owner, admin, and member roles, ownership transfer, and deactivation.
- Management portal at `/admin` for events, questions, leads, exports, company settings, teammates, photo storage, Marketo, and an activity log.
- Attendee consent records in the API, with versioned notices and holds for leads without valid consent. The app does not show an attendee consent screen yet.
- Event dashboard API with a summary CSV.
- Optional Marketo push, off by default, with a per-event check, a payload preview, retries, and health alerts. It has been tested only against mock responses.
- Optional work-email lookup with Sumble and Claude, off by default. Hosted deployments refuse it.
- Local demo kit with fictional leads, simulated teammates, and badges.
- Docker Compose deployment for one Linux VM, with automatic HTTPS and optional bundled photo storage.
- fastlane lanes and a runbook for shipping your own build to TestFlight.

### Changed

- **Breaking:** the backend now runs PostgreSQL 19. Move a PostgreSQL 18 deployment once with `deploy/scripts/upgrade-postgres.sh` before you start the new version. See [Upgrading PostgreSQL 18 → 19](docs/self-hosting.md#upgrading-postgresql-18--19).
- Docker Compose replaces the Render blueprint as the production deployment.
- One deployment now serves one organization. The first backend was multi-tenant.
- Event dates are calendar days instead of timestamps.
- Original badge photos stay with their leads instead of being deleted after reading.
- RustFS replaces MinIO in the local development stack.

### Removed

- Sign in with Apple.
- Event join codes.

### Fixed

- The app refreshes an expired access token and retries, instead of signing the rep out mid-session.
- The API commits a change before it reports success, so a failed save is never shown as synced.
- A badge-reading job that is cut off on its last attempt is marked failed instead of staying stuck.
- A failed sign-in email returns a `503`, and a server error no longer breaks the next request through the proxy.

### Security

- The API refuses to start in staging and production with development sign-in or email settings.
- Photo uploads are tied to the user who requested them, which blocks reading or deleting another lead's photo.
- Removing a teammate's access invalidates their existing tokens, even if access is restored later.
- CSV exports neutralize spreadsheet formulas in captured text.

[Unreleased]: https://github.com/rdegges/scanme/commits/main
