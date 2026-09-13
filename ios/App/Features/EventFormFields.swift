import ScanmeKit
import SwiftUI

/// Shared date-only draft. Picker dates carry calendar components in UTC, not event times.
struct EventFormDraft {
    var name = ""
    var location = ""
    var description = ""
    var campaignName = ""
    var timezone = TimeZone.current.identifier
    var start = EventDay.today()
    var end = EventDay.next(EventDay.today())
    var multiDay = false

    init() {}
    init(_ event: EventOut) {
        name = event.name
        location = event.location ?? ""
        description = event.description ?? ""
        campaignName = event.campaignName ?? ""
        timezone = event.timezone
        start = EventDay.parse(event.startsAt, timezone: event.timezone) ?? EventDay.today()
        end = event.endsAt.flatMap { EventDay.parse($0, timezone: event.timezone) } ?? EventDay.next(start)
        multiDay = event.endsAt != nil && end > start
    }

    private func clean(_ value: String) -> String? {
        let result = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return result.isEmpty ? nil : result
    }
    var valid: Bool {
        clean(name) != nil && name.count <= 200 && location.count <= 200
            && description.count <= 4000 && campaignName.count <= 200 && (!multiDay || end > start)
    }
    var create: EventCreate {
        EventCreate(name: clean(name) ?? "", timezone: timezone, startsAt: EventDay.string(start),
                    endsAt: multiDay ? EventDay.string(end) : nil, location: clean(location),
                    description: clean(description), campaignName: clean(campaignName))
    }
    func changes(from event: EventOut) -> EventPatch {
        let value = create
        var patch = EventPatch()
        if value.name != event.name { patch.name = value.name }
        if value.timezone != event.timezone { patch.timezone = value.timezone }
        if value.location != event.location { patch.location = .set(value.location) }
        if value.description != event.description { patch.description = .set(value.description) }
        if value.campaignName != event.campaignName { patch.campaignName = .set(value.campaignName) }
        let original = EventFormDraft(event).create
        if value.startsAt != original.startsAt || value.endsAt != original.endsAt {
            // Send the range atomically when moving it, without comparing to a stale stored end.
            patch.startsAt = value.startsAt
            patch.endsAt = .set(value.endsAt)
        }
        return patch
    }
}

struct EventFormFields: View {
    @Binding var draft: EventFormDraft
    let prefix: String

    var body: some View {
        Section("Event") {
            field("Name", text: $draft.name, id: "name")
            field("Location", text: $draft.location, id: "location", optional: true)
        }
        Section {
            DatePicker("Start date", selection: $draft.start, displayedComponents: .date)
                .accessibilityIdentifier("\(prefix).start")
            Toggle("Multi-day event", isOn: $draft.multiDay)
                .accessibilityIdentifier("\(prefix).multiDay")
            if draft.multiDay {
                DatePicker("End date", selection: $draft.end, in: EventDay.next(draft.start)..., displayedComponents: .date)
                    .accessibilityIdentifier("\(prefix).end")
            }
        } header: {
            Text("Dates")
        } footer: {
            Text(EventDay.duration(start: draft.start, end: draft.multiDay ? draft.end : nil))
                .accessibilityIdentifier("\(prefix).duration")
        }
        .environment(\.calendar, EventDay.calendar)
        .environment(\.timeZone, EventDay.calendar.timeZone)
        .onChange(of: draft.start) { _, start in
            if draft.end <= start { draft.end = EventDay.next(start) }
        }
        .onChange(of: draft.multiDay) { _, enabled in
            if enabled && draft.end <= draft.start { draft.end = EventDay.next(draft.start) }
        }
        Section {
            TimeZonePicker(selection: $draft.timezone)
        } footer: {
            Text("Used for daily lead totals and reporting. Event dates stay the same.")
        }
        Section("Description · Optional") {
            TextField("What should the team know about this event?", text: $draft.description, axis: .vertical)
                .lineLimit(3...6)
                .accessibilityLabel("Description, optional")
                .accessibilityIdentifier("\(prefix).description")
        }
        Section {
            field("Campaign name", text: $draft.campaignName, id: "campaignName", optional: true)
        } footer: {
            Text("Saved with this event for lead uploads later. This does not upload leads or create a CRM campaign.")
        }
    }

    private func field(_ label: String, text: Binding<String>, id: String, optional: Bool = false) -> some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
            Text(optional ? "\(label) · Optional" : label)
                .font(Theme.Typography.caption).foregroundStyle(.secondary)
            TextField(label, text: text)
                .textInputAutocapitalization(.words)
                .accessibilityLabel(optional ? "\(label), optional" : label)
                .accessibilityIdentifier("\(prefix).\(id)")
        }
    }
}
