import ScanmeKit
import SwiftUI

/// Admin edit of one event: the basics and archiving, with Cancel/Save semantics. Custom fields
/// commit as they change, so they live on their own screen (`CustomFieldsView`). Saving sends only
/// what changed; the server keeps everything else.
struct EditEventSheet: View {
    let event: EventOut
    /// Called with the server's copy after a save or an archive; the caller refreshes from it.
    let onChange: (EventOut) -> Void

    @Environment(AppEnvironment.self) private var env
    @Environment(\.dismiss) private var dismiss
    @State private var model = EditEventModel()

    @State private var name: String
    @State private var location: String
    @State private var timezone: String
    @State private var startsAt: Date
    @State private var endsAt: Date
    @State private var confirmingArchive = false

    init(event: EventOut, onChange: @escaping (EventOut) -> Void) {
        self.event = event
        self.onChange = onChange
        _name = State(initialValue: event.name)
        _location = State(initialValue: event.location ?? "")
        _timezone = State(initialValue: event.timezone)
        let start = Self.parse(event.startsAt) ?? .now
        _startsAt = State(initialValue: start)
        // The server always stores an end (create defaults it to the start), so there is no "no end".
        _endsAt = State(initialValue: event.endsAt.flatMap(Self.parse) ?? start)
    }

    private var isArchived: Bool { event.status == "archived" }

    var body: some View {
        NavigationStack {
            Form {
                Section("Event") {
                    TextField("Name", text: $name)
                        .textInputAutocapitalization(.words)
                        .accessibilityIdentifier("editEvent.name")
                    TextField("Location", text: $location)
                        .textInputAutocapitalization(.words)
                        .accessibilityIdentifier("editEvent.location")
                    TimeZonePicker(selection: $timezone)
                }
                Section("Dates") {
                    DatePicker("Starts", selection: $startsAt, displayedComponents: [.date, .hourAndMinute])
                    DatePicker("Ends", selection: $endsAt, in: startsAt..., displayedComponents: [.date, .hourAndMinute])
                }
                // Wall time in the event's zone, not the phone's: 9:00 in New York is 9:00.
                .environment(\.timeZone, TimeZone(identifier: timezone) ?? .current)
                .onChange(of: startsAt) { _, start in
                    if endsAt < start { endsAt = start }
                }
                Section {
                    NavigationLink {
                        CustomFieldsView(eventID: event.id)
                    } label: {
                        Label("Custom fields", systemImage: "list.bullet.rectangle")
                    }
                    .accessibilityIdentifier("editEvent.fields")
                } footer: {
                    Text("Questions the team answers for every lead at this event.")
                }
                Section {
                    Button(isArchived ? "Unarchive event" : "Archive event", role: isArchived ? nil : .destructive) {
                        if isArchived { archive(false) } else { confirmingArchive = true }
                    }
                    .accessibilityIdentifier("editEvent.archive")
                }
                if let message = model.errorMessage {
                    Section {
                        Text(message)
                            .font(Theme.Typography.secondary)
                            .foregroundStyle(Theme.Palette.error)
                            .accessibilityIdentifier("editEvent.error")
                    }
                }
            }
            .navigationTitle("Edit Event")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save") { save() }
                        .disabled(!canSave)
                        .accessibilityIdentifier("editEvent.save")
                }
            }
            .confirmationDialog("Archive this event?", isPresented: $confirmingArchive, titleVisibility: .visible) {
                Button("Archive", role: .destructive) { archive(true) }
                    .accessibilityIdentifier("editEvent.archive.confirm")
            } message: {
                Text("It moves to Past for the whole team, with any edits above. Leads are not deleted.")
            }
            .overlay {
                if model.isBusy { ProgressView().controlSize(.large) }
            }
            .disabled(model.isBusy)
        }
    }

    // MARK: - Save / archive

    private var canSave: Bool {
        !name.trimmingCharacters(in: .whitespaces).isEmpty && !model.isBusy
    }

    /// Exactly the fields that differ from the event as it was opened.
    private func changes() -> EventPatch {
        let trimmedName = name.trimmingCharacters(in: .whitespaces)
        let trimmedLocation = location.trimmingCharacters(in: .whitespaces)
        var patch = EventPatch()
        if trimmedName != event.name { patch.name = trimmedName }
        if timezone != event.timezone { patch.timezone = timezone }
        if trimmedLocation != (event.location ?? "") {
            patch.location = .set(trimmedLocation.isEmpty ? nil : trimmedLocation)
        }
        let startChanged = Self.parse(event.startsAt).map { abs($0.timeIntervalSince(startsAt)) > 1 } ?? true
        let endChanged = event.endsAt.flatMap(Self.parse).map { abs($0.timeIntervalSince(endsAt)) > 1 } ?? true
        if startChanged || endChanged {
            // Both, always: the server rejects a start that lands after the stored end.
            let iso = ISO8601DateFormatter()
            patch.startsAt = iso.string(from: startsAt)
            patch.endsAt = iso.string(from: endsAt)
        }
        return patch
    }

    private func save() {
        let patch = changes()
        guard !patch.isEmpty else { dismiss(); return }  // nothing to send; Save still closes the sheet
        Task {
            if let updated = await model.save(patch, eventID: event.id, api: env.api) {
                onChange(updated)
                dismiss()
            }
        }
    }

    /// Archiving carries the edits above with it, so nothing typed is lost.
    private func archive(_ archived: Bool) {
        var patch = changes()
        patch.status = archived ? "archived" : "active"
        Task {
            if let updated = await model.save(patch, eventID: event.id, api: env.api) {
                onChange(updated)
                dismiss()
            }
        }
    }

    private static func parse(_ iso: String) -> Date? {
        let withFractional = ISO8601DateFormatter()
        withFractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return withFractional.date(from: iso) ?? ISO8601DateFormatter().date(from: iso)
    }
}

@MainActor
@Observable
final class EditEventModel {
    var isBusy = false
    var errorMessage: String?

    /// Nil when the request failed (message set).
    func save(_ patch: EventPatch, eventID: UUID, api: any ScanmeAPI) async -> EventOut? {
        isBusy = true
        errorMessage = nil
        defer { isBusy = false }
        do {
            return try await api.patchEvent(eventID, patch)
        } catch let e as APIError {
            errorMessage = e.status == 403 ? "Only admins can change events." : e.message
        } catch {
            errorMessage = error.localizedDescription
        }
        return nil
    }
}
