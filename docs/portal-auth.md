# Management portal authentication

The management portal at `/admin` gives owners and admins browser sign-in, Events (the landing
page: create, overview, settings, duplicate, archive and restore, the Questions editor, lead
review and correction, original-photo download, export), Company, Team, Storage (measured photo
usage and confirmed cleanup of an archived event's photos), and Activity. Members are denied
and keep their iPhone access. `ADMIN_PORTAL_ENABLED=true` is the default; set it to `false` to
return 404 for every `/admin` page, action, and asset.

## Configure a disposable environment

Run `alembic upgrade head` on the existing Postgres database. Migrations `0011` to `0018` add the portal tables. The API and worker use the
same database and `JWT_SECRET`. Add these settings through environment configuration:

| Setting | Value |
|---|---|
| `ADMIN_PORTAL_ENABLED` | `true` to expose `/admin`; `false` returns 404 for pages, actions, and assets |
| `ADMIN_BASE_URL` | Exact public HTTPS origin, with no path or trailing slash; local development/test also allows `http://localhost:8000` or loopback IPs |
| `OIDC_ISSUER` | Existing company identity issuer, shared with native authentication |
| `WEB_OIDC_CLIENT_ID` | Explicit browser client registration; independent of `OIDC_CLIENT_ID` |
| `WEB_OIDC_REDIRECT_URI` | Exactly `<ADMIN_BASE_URL>/admin/auth/oidc/callback` |
| `WEB_OIDC_TOKEN_AUTH_METHOD` | `none`, `client_secret_basic`, or `client_secret_post`, matching the registration |
| `WEB_OIDC_CLIENT_SECRET` | Required for either secret authentication method; empty for `none` |

Register the browser client for authorization code with PKCE and `openid profile email` scopes.
Browser identity endpoints must use HTTPS; local test providers may use loopback HTTP.
Do not change `OIDC_CLIENT_ID` or the native `scanme://oidc/callback` registration to enable the
browser. No real Okta registration is needed to run the synthetic tests.

Email-code sign-in uses the existing `EMAIL_PROVIDER` and domain policy. An OTP-only preview
requires no browser OIDC settings. There is no browser developer-bypass endpoint. The first
authenticated account remains the owner; later automatic accounts are members. Members can
authenticate but receive no management session, and retain their native company-wide access.
A code stays valid for ten minutes and allows five guesses. A second request for the same
address inside the resend window sends nothing new: the browser that asked for the code is
sent back to enter it, and any other browser sees the wait message.

For local email testing, enable the portal in `server/.env`, start the normal development stack,
and visit `http://localhost:8000/admin`. Read local console codes with `make otp`. Do not use
console delivery or developer bypass on a hosted deployment. Invalid portal configuration
prevents API startup; the feature flag can withdraw the preview without dropping its tables.

## Session and request behavior

Browser sessions use random opaque credentials with only their hashes in Postgres. Cookies
are host-only, HttpOnly, SameSite=Lax, and limited to `/admin`; HTTPS cookies are Secure.
Sessions expire after 30 idle minutes or 12 hours total. Opening a page after expiry or
revocation goes to the sign-in page, which says the session ended; a form sent after expiry
gets a 401 page and is not saved. Every request reads current account status and role. Logout revokes the current browser session; account-wide native logout and
deactivation revoke all browser sessions under the same user lock as session issuance.
Reactivation does not restore them, and a native token issued before a deactivation is refused
afterwards (the account's authentication generation moves).

Sign-in transactions expire after 10 minutes and bind state/nonce/PKCE or an email proof to a
separate browser cookie. Postgres stores an authenticated-encrypted transaction payload using
a key derived from `JWT_SECRET`; changing that secret invalidates pending sign-ins. Provider
access/refresh tokens are never persisted. The worker removes expired transactions and expired
or revoked sessions in batches of at most 200 of each every five minutes. An unavailable worker
delays physical removal; expiry and revocation still deny access immediately.

Unsafe forms require an exact configured Origin and a CSRF token bound to the initiating
session or sign-in transaction. Missing/null origins are rejected. Forms are URL-encoded,
limited to 16 KiB and 12 fields, and reject duplicate fields. No multipart dependency is needed.
The browser uses ordinary forms and local assets. SSO starts with a local handoff page whose
link works without JavaScript; a local script follows it automatically. This preserves
`form-action 'self'` across provider and federation navigation.

The lead correction form is the one exception to the 12-field cap: it holds one control per question and a checkbox group per multiple-choice question, so it may carry 512 entries and a 16 KiB body. A save over either limit is refused (422 or 413) and nothing is written; an event's 40 active questions with realistic answers stay well under both. Lead search terms are posted, kept per event in the server session row (`web_session.filters`), and never placed in a URL or an access log.

HTML, failures, and authentication redirects use no-store; local CSS/JavaScript may be cached.
The CSP blocks inline scripts and framing. Same-origin referrer policy preserves Origin on
browser form POSTs, while the OIDC callback suppresses all referrers. The API's Uvicorn access
logger strips portal query strings. Configure any upstream proxy/access-log service to do the
same before hosted enablement; application log filtering cannot redact an upstream proxy.
Do not enable request-body, cookie, or authorization-header logging.

Browser transactions commit before successful responses or cookies are sent, using FastAPI's
[function-scoped dependencies](https://fastapi.tiangolo.com/tutorial/dependencies/dependencies-with-yield/#early-exit-and-scope).
Email verification returns expected failures as values so incorrect-attempt counters and
consumed proofs commit when the response is a 4xx. Native response shapes remain unchanged.

## Verification

Use `make test` and `make test-web` from `server/`. Both recreate the disposable `scanme_test`
database, so run them sequentially. The browser target starts separate local API and synthetic
OIDC servers on free ports, uses fictional accounts and in-memory email, and fails on missing
dependencies or skipped scenarios. Screenshots go to ignored `output/playwright/`.
See [testing](testing.md#browser-portal-tests) for exact commands and the coverage boundary.

These checks do not establish real Okta policy/MFA acceptance, hosted proxy behavior, Safari
compatibility, complete portal acceptance, or Apple distribution readiness.
