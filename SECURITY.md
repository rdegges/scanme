# Security and privacy

Report vulnerabilities privately to **r@rdegges.com**. Include the affected commit, impact,
and a minimal reproduction with fictional data. Do not post credentials or attendee data in
GitHub issues. Only the latest main-branch code is maintained before the first stable release.

## Deployment boundary

One deployment is one organization. Every active teammate can read and edit that organization's
leads. Roles restrict administration, exports, and deletion; this is not a multi-tenant service
or an event-by-event access-control system.

Use HTTPS, a private image bucket, a strong JWT secret, and an explicit email-domain allowlist.
Use company SSO for production when available. Never expose the local development sign-in or
console-email provider to the internet. Staging/production boot checks—and all Render API
deployments—reject those unsafe settings.

Authentication uses PKCE for OIDC, short-lived access tokens, and opaque, fixed-expiry revocable
refresh tokens. Refresh tokens are not rotated per use. Removing someone at the identity provider
does not immediately revoke an existing scanme session: deactivate them in **Settings → Team** too.
Offline phones cannot receive an
immediate remote wipe; removal takes effect when the app receives the server's rejection.

## Where attendee data goes

- Contact fields, notes, and answers are stored on the device and in your Postgres database.
- Photos upload directly to your private S3-compatible bucket using short-lived signed URLs.
- With Claude enabled, the worker sends badge images to Anthropic. Review the provider's terms,
  data processing arrangements, and retention settings before capturing real attendees.
- Server-side processed photos are deleted by default. Transient failures retain the image for retries;
  missing-provider jobs retain it until extraction becomes available. Configure a bucket lifecycle
  rule as a hard retention backstop, including noncurrent versions if bucket versioning is enabled.
- The capturing phone removes clean, completed photos. Review/failed captures keep a local photo
  for manual transcription; failed-extraction photos can remain until lead deletion or sign-out.
- Exports go wherever the marketer shares them. Removing the app's temporary export cannot remove
  copies from mail, cloud drives, backups, or downstream systems.

The iOS app has no advertising or analytics SDK. Credentials use the device Keychain. Team data
in Application Support is excluded from personal device backups and uses iOS file protection.
Sign-out removes live local records, images, caches, and tokens; this is logical deletion, not
a promise of forensic secure erasure of flash storage or SQLite free pages. Use managed-device
policies where stronger device-control requirements apply.

Authenticated API responses and exports use `Cache-Control: no-store`; application API sessions
do not use a disk URL cache. Do not add reverse-proxy body logging or record signed upload URLs.
Keep database snapshots, logs, and diagnostic test artifacts restricted.

## Operator responsibilities

Set an attendee-data retention policy, provide your organization's privacy notice, and establish
an approved follow-up/consent process. A scan and an export flag are not substitutes for that
process. Configure backups, test restore, restrict infrastructure access, and review dependencies
regularly. See the [go-live checklist](docs/operations.md).

No automated test suite is a security certification. Test with synthetic contacts, and review
the actual deployed configuration before collecting real personal data.
