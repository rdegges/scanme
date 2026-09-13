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

    @State private var draft: EventFormDraft
    @State private var confirmingArchive = false

    init(event: EventOut, onChange: @escaping (EventOut) -> Void) {
        self.event = event
        self.onChange = onChange
        _draft = State(initialValue: EventFormDraft(event))
    }

    private var isArchived: Bool { event.status == "archived" }

    var body: some View {
        NavigationStack {
            Form {
                EventFormFields(draft: $draft, prefix: "editEvent")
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
                    .disabled(!canSave)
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
            .scrollDismissesKeyboard(.interactively)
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
                ToolbarItemGroup(placement: .keyboard) {
                    Spacer()
                    Button("Done") { FormKeyboard.dismiss() }
                        .accessibilityIdentifier("editEvent.keyboardDone")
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
        draft.valid && !model.isBusy
    }

    /// Exactly the fields that differ from the event as it was opened.
    private func changes() -> EventPatch {
        draft.changes(from: event)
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
