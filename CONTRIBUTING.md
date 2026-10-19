# Contributing

Start with the [quickstart](docs/QUICKSTART.md) and [architecture](docs/architecture.md).
The canonical upstream is `rdegges/scanme`.

For a bug, include the app version, iOS version, expected behavior, and a minimal reproduction.
Use fictional contacts and sanitized logs. Never upload attendee photos, access tokens, `.env`
files, or company configuration to an issue or pull request. Report security issues privately
as described in [SECURITY.md](SECURITY.md).

## A good pull request

- Keep one focused change and explain the user-visible outcome.
- Add a regression test. Backend tests run against a disposable test database; iOS checks should work without live identity credentials.
- Preserve offline capture, idempotent retries, explicit-null edits, and account isolation.
- Test light/dark appearance and large text for UI changes. Keep visible and VoiceOver error messages useful.
- Update the API/deployment documentation when a contract or setting changes.
- Run the relevant checks in [Testing](docs/testing.md), and report any you could not run.

Do not commit generated Xcode projects, real badge images, company certificates, signing assets,
or local deployment state. Database changes need a new Alembic migration; do not rewrite a
migration that another deployment may already have applied.

The project deliberately focuses on capture, review, and export. Discuss broad features before
building them. Marketo is the one CRM integration; other CRM connectors, enrichment beyond the
optional work-email lookup, and multi-organization tenancy are not current scope.
