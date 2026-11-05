# Security and privacy

Report vulnerabilities privately to **r@rdegges.com**. Include the affected commit, the impact,
and the smallest steps to reproduce it, using fictional data. Do not post credentials or attendee
data in GitHub issues. Before the first stable release, only the latest code on `main` is
maintained.

## Deployment boundary

One deployment is one organization. Every active teammate can read and edit that organization's
leads. Roles restrict administration, exports, and deletion; this is not a multi-tenant service
or an event-by-event access-control system.

Use HTTPS, a private image bucket, a strong JWT secret, and a list of allowed email domains. Use
company SSO in production when you can. Never expose the local developer sign-in or the console
email provider to the internet. The API refuses to start with those settings in staging and
production, and on Render.

Sign-in uses PKCE for OIDC, short-lived access tokens, and opaque refresh tokens that you can
revoke. A refresh token has a fixed expiry, and scanme does not rotate it on each use. If you
remove someone at the identity provider, their scanme session continues. Also deactivate them in
**Settings → Team**. A phone that is offline cannot be wiped remotely. The removal takes effect
when the app next contacts the server and the server rejects it.

## Where attendee data goes

- Contact fields, notes, and answers are stored on the device and in your Postgres database.
- Photos upload directly to your private S3-compatible bucket using short-lived signed URLs.
- With Claude enabled, the worker sends badge images to Anthropic. Review the provider's terms,
  data processing arrangements, and retention settings before capturing real attendees.
- Original photos stay attached to their leads for human review, also after a successful
  extraction. Active teammates read them through an authenticated `no-store` endpoint. There are no
  public photo URLs.
- An owner or admin can remove the server photos of an archived event in the portal. The
  **Remove photos** action shows a preview and asks for confirmation. Leads, answers, and exports
  stay. See [Removing an archived event's photos](docs/operations.md#removing-an-archived-events-photos).
- Deleting a lead removes API access to its photo at once and queues the storage deletion. The
  final deletion waits until the signed upload URL expires, plus five minutes. This stops a late
  upload from creating the object again. A worker retries storage failures. A photo shared by
  several leads stays until its last lead is deleted. The worker deletes unattached uploads after
  at least 24 hours.
- The capturing phone keeps its originals for offline review until the lead is deleted on the
  phone or the user signs out. Photos fetched from the server stay in memory and are not cached on
  disk.
- Do not set a blanket short expiration rule on attached photos. Prefer a bucket without
  versioning. If you use versioning or backups, set separate cleanup for old versions and backups.
  Deleting the live object does not erase older copies.
- With Marketo configured and the push turned on for an event, the worker sends that event's
  eligible leads to your Marketo instance. It sends name, email, title, company, phones, country,
  and state. It also sends Conference Notes and List Upload Opt-In when you configure those field
  names. It sets the program status of each lead.
  - The worker does not send held leads (no consent, declined, under review, and other hold
    reasons). **Check** reads only the program and its status.
  - scanme never deletes or unsubscribes anyone in Marketo. If an attendee declines later, scanme
    holds the lead but cannot recall what Marketo already received.
  - Nobody has run the live client against a real instance.
  - `MARKETO_PROVIDER=stub` sends nothing. Every Marketo page says so.
- For each pushed email, scanme keeps a binding (`marketo_person`: the Marketo ID and the last
  email sent). It also keeps one sync row per lead with outcomes, codes, and fixed error messages.
  It never stores Marketo's response text.
  - Deleting a lead deletes its sync row. Deleting the last lead of an email deletes that binding.
  - Bindings of an old Marketo connection are purged 30 days after the connection was retired.
  - The portal shows the payload preview on demand and never stores it. The Company page shows
    whether Marketo is configured. It never shows the credentials.
- With enrichment configured (`ENRICHMENT_PROVIDER`) and auto-enrich turned on for an event, the
  worker looks up each new lead that has no email.
  - It sends the first name, last name, and company to Sumble (people search) and to Anthropic
    (Claude with web search). It sends the job title, city, state, country, and LinkedIn URL to
    Anthropic only, when the lead has them. Phone numbers, notes, and answers never leave. A lead
    with a consent hold is not sent.
  - A lookup keeps at most three candidate addresses on its job row. It does not keep the sources
    that the providers cited. Deleting a lead deletes its lookups.
  - Only an address that both providers returned is written to the lead. Other candidates stay out
    of exports, the Marketo payload, logs, and the activity history.
  - `ENRICHMENT_PROVIDER=stub` sends nothing. A hosted deployment refuses any value except
    `disabled`. Read the terms of both providers before you look up real attendees.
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
