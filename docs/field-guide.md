# At the booth

## Before the doors open

1. Install your team's build and sign in while online. Your administrator supplies the server URL if the app asks for one.
2. Open the event once. This downloads its details and questions for offline use.
3. Capture a sample badge and check the extracted name, company, and email. Verify it appears on a teammate's phone.
4. Charge the phone and confirm the team's consent/notice instructions. Never imply that a badge scan is permission for every kind of follow-up.

Owners and admins create events and questions, manage the team, and export. Members capture and
edit leads. Everyone in this deployment can see the team's leads.

## Set up an event

Give it a name and start date. The default is **Single-day event**—no end date is needed.
Turn on **Multi-day event** to add an inclusive end date (Monday through Tuesday is two days).
There are no event times to enter. The time zone controls daily reporting, not the chosen dates.

Location, description, and campaign name are optional. Use the description for booth/team context
and the campaign name for the identifier your downstream lead-upload workflow will use. These
appear in Event details; saving a campaign name does not create a campaign or upload leads.

## Meet someone

Open the event and choose **Scan a badge**. Frame the printed details clearly, avoid glare, and
take the photo. A saved confirmation means the capture is on this phone—not necessarily uploaded
or extracted yet. Keep scanning; the recent-capture strip updates as results arrive.

Tap a recent capture to check it, record the conversation, or mark it hot. The photo-library
button imports an existing image. **Enter manually** is always available for a damaged badge,
camera problem, or someone without a badge.
With extra-large text, **Review last capture** opens the latest scan; earlier scans remain in
**View leads**.

In a lead, **Save** keeps your changes and returns to the previous screen. **Cancel** asks before
discarding an edited draft; choose **Keep editing** if you tapped it by mistake. In the scanner's
review sheet, **Done** closes an unchanged lead. Use the keyboard's **Next** key to move through
contact fields and **Done** to hide the keyboard, including when answering event questions.

**Email** opens your device's email app using the lead's saved address; it does not send a
message automatically. **Call** opens the phone action. If the device cannot open either,
scanme explains the problem and offers to copy the address or number instead. **Copy email**
also works directly; copied contact details stay on this device and expire after two minutes.
Save an edited address or number before using these shortcuts.

**View captured photo** opens the original capture full-screen. Pinch or use the zoom buttons
to check a name or email. It remains available after extraction and review. Photos captured on
this phone also work offline; viewing a teammate's photo requires a connection. Older photos
deleted by a previous server version cannot be recovered. Deleting a lead removes access to its
photo and queues its removal from storage.

If another capture already has the same email, a photo capture keeps its own original as a duplicate
record for review; it does not add another primary lead to the export or leaderboard.

Required event questions must be answered before completing review. Missing or uncertain contact
details stay in **Needs review**. AI can misread text: check important details with the attendee.
An organizer's opaque QR code may contain only an ID; the printed badge is the useful fallback.

## If the Wi-Fi disappears

Keep capturing. Do not sign out, switch servers, or uninstall the app: that can remove unsynced
work. If event questions have never been downloaded, manual capture waits for them; photo capture
can still preserve the badge for later review.

When connectivity returns, keep scanme open until the queue drains. The app retries temporary
failures. A red failed indicator provides a retry path. If a save fails because the phone is full,
the form stays open or the badge offers **Try again**—free some space before retrying.

If sign-in expires, sign back into the same account to resume syncing. If you see an account
deactivation notice, contact your administrator; the device's team data is removed for offboarding.

## Wrap up

1. Open scanme online and check for pending or failed captures.
2. Review flagged leads and add useful follow-up notes. Pull to refresh the team's lead list.
3. An owner/admin prepares **Export**. CSV includes primary leads with email addresses; JSON also preserves incomplete primary leads. Duplicates are excluded from both exports.
4. Share only to approved company destinations. Closing the export screen removes the app's temporary file, not copies you shared elsewhere.

Sign-out removes this device's copy and warns about unsynced work. Leads already synced remain
available to the team. Ask an administrator if a lead itself needs to be deleted.
