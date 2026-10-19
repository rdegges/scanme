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
- Original photos remain attached to leads, including successful extractions, for human review. An owner or admin can remove an archived event's server originals through the portal's previewed, confirmed Remove photos action; leads, answers, and exports stay (see docs/operations.md, "Removing an archived event's photos").
  Active teammates retrieve them through an authenticated, no-store endpoint; there are no public
  photo read URLs. Deleting a lead immediately removes API access and queues storage deletion.
  Final deletion waits for its signed upload URL to expire (plus five minutes), preventing a late
  PUT from recreating the object. A worker retries storage failures; shared objects survive until
  their last lead is deleted. Unattached uploads are cleaned up after at least 24 hours.
- The capturing phone keeps its originals for offline review until local lead deletion or sign-out.
  Photos fetched from the server are held in memory, not cached to disk.
- Do not apply a blanket short-lived bucket expiration rule to attached photos. Prefer an unversioned
  capture bucket; if versioning/backups are enabled, define cleanup for noncurrent versions and backups
  separately. Deleting the live object does not erase historical copies.
- With Marketo configured and an event's push turned on, the worker sends that event's
  eligible leads to your Marketo instance: name, email, title, company, phones, country, state,
  and, when their field names are configured, Conference Notes and List Upload Opt-In. It also
  sets their program status. Held leads (no
  consent, declined, under review, and the other hold reasons) are not sent. Check reads only
  the program and its status. scanme never deletes or unsubscribes anyone in Marketo, so a late
  decline holds the lead and cannot recall what Marketo already received. The live client has
  not yet been run against a real instance.
  `MARKETO_PROVIDER=stub` sends nothing and says so on every Marketo page.
- scanme keeps a Marketo binding per pushed email (`marketo_person`: the Marketo id and the
  email last sent) and one sync row per lead with outcomes, codes, and fixed error messages,
  never Marketo's response text. Deleting a lead deletes its sync row, and deleting the last
  lead of an email deletes that binding. Bindings of a connection that stopped being current
  are purged 30 days after it was retired. The portal's payload preview is rendered on demand
  and never stored; the Company page shows whether Marketo is configured, never its
  credentials.
- With enrichment configured (`ENRICHMENT_PROVIDER`) and an event's auto-enrich switch on, the
  worker looks up each new lead captured without an email. It sends the first name, last name,
  and company to Sumble (people search) and to Anthropic (Claude with web search). The job
  title, city, state, country, and LinkedIn URL, when the lead has them, go to Anthropic only.
  Phone numbers, notes, and answers never leave. A lead with a consent hold is not sent. Each
  lookup keeps at most three candidate addresses on its job row, never the sources the providers
  cited, and deleting a lead deletes its lookups. Only an address both providers returned is written to the lead; the other
  candidates stay out of exports, the Marketo payload, logs, and the activity history.
  `ENRICHMENT_PROVIDER=stub` sends nothing, and a hosted deployment refuses any value but
  `disabled`. Review both providers' terms before you look up real attendees.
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
