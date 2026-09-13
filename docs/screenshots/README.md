# Product screenshots

Captured from the actual iPhone 17 Pro simulator UI on 2026-09-07. Contacts are fictional.
The camera preview is the simulator's bundled sample, not a photograph from a physical camera.

The UI uses iOS 26 Liquid Glass for floating controls and system grouped surfaces for content.
Glass changes with the background, appearance, and accessibility preferences; a still image
does not show its interactive motion. The white-preview accessibility tests are stress tests,
not representative camera footage or marketing screenshots.

Reproduce with `ScreenshotTourUITests` and export attachments as described in
[Testing](../testing.md). The named attachments are `05-event-detail-with-leads`,
`04-capture-with-recent`, and `08-lead`; copy their PNG files here as `event.png`,
`capture.png`, and `lead.png`. `01b-new-event` and `08b-captured-photo` provide
`event-setup.png` and `photo.png`. The same test also captures the dark appearance for review.

See the [date-only event form](event-setup.png), [lead and original-photo entry point](lead.png),
and [full-screen photo review](photo.png). These are unedited simulator captures, not mockups.

For consistent presentation, the simulator status bar can be set to 9:41 with
`xcrun simctl status_bar <UDID> override --time '9:41'`. Clear that temporary override afterward
with `xcrun simctl status_bar <UDID> clear`; it does not change the app's event timestamps.

Only the selected fictional-data screenshots belong in Git. Do not commit an entire Xcode
result bundle, especially one from an authenticated hosted test.
