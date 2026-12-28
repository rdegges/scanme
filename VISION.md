# Vision

Capturing leads at an event booth should be simple: photograph a badge, add a
note, and get back to the conversation. Commercial lead-capture apps often
bundle that with metered enrichment, CRM connectors, and digital business
cards. I built `scanme` to do the capture part well, as open-source software
that you host yourself. You control the cost, the data, and the integrations,
and there are no seat or per-lead fees.

`scanme` has two parts. The first is a native iPhone app for the person at the
booth, who often has one hand free and a weak connection. It saves every
capture on the phone first and syncs it later, so a dead network does not lose
a lead.

The second is a backend that runs with Docker Compose. It reads the badge photo
with Claude, shares one lead list with the whole team, and gives admins a web
portal to prepare events, review leads, and export them. When a badge read is
incomplete or unsure, a person checks it.

I have a few opinionated stances. Read the printed badge, because most badge QR
codes hold only an opaque attendee ID. Keep the raw values and leave CRM
cleanup to the CRM import tooling. Reward good leads on the leaderboard, not
raw scan counts. Treat every lead as someone else's personal data: photos stay
private, exports are for admins only, and signing out removes the team's data
from the phone.

`scanme` isn't a CRM, a multi-tenant service, or a general enrichment tool. One
deployment serves one organization. The Marketo push and the work-email lookup
are optional and off by default. It just captures leads, helps the team clean
them up, and hands them off.
