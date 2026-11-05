# Contributing

To set up, follow the [Quickstart](docs/QUICKSTART.md). To understand the code, read the
[architecture overview](docs/architecture.md). The upstream repository is `rdegges/scanme`.

## Report a problem

For a bug, include the app version, the iOS version, what you expected, and the smallest steps that
reproduce it. Use fictional contacts and cleaned logs. Never put attendee photos, access tokens,
`.env` files, or company configuration in an issue or pull request.

Report security problems privately. See [SECURITY.md](SECURITY.md).

## Send a pull request

- Keep each pull request to one change, and describe what users will see.
- Add a regression test. Backend tests use a disposable test database. iOS tests must not need
  live identity credentials.
- Keep these behaviors working: offline capture, idempotent retries, explicit-null edits, and
  separation between accounts.
- For UI changes, test light and dark appearance and large text. Keep error messages useful on
  screen and in VoiceOver.
- Update [API](docs/api.md) or [Self-hosting](docs/self-hosting.md) when you change an endpoint
  or a setting.
- Run the checks in [Testing](docs/testing.md) that apply to your change. Say in the pull request
  which checks you could not run.

Do not commit generated Xcode projects, real badge images, company certificates, signing files,
or local deployment state. A database change needs a new Alembic migration. Never edit a migration
that another deployment may have applied.

## Scope

scanme focuses on capture, review, and export. Discuss a large feature before you build it.
Marketo is the only CRM connection. These are outside the current scope:

- other CRM connectors,
- enrichment beyond the optional work-email lookup, and
- more than one organization per deployment.
