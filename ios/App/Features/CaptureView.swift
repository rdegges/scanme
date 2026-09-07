import ScanmeKit
import SwiftData
import SwiftUI

/// Manual lead-entry form (BUILD_PLAN §10). Scanner-first and fully offline: Save inserts a
/// `LeadRecord`, persists, and dismisses *immediately* — no network on the save path. The
/// SyncService drains the record afterward (idempotent via `clientUUID`). A clean on-device
/// design pass happens later.
struct CaptureView: View {
    let eventID: UUID

    @Environment(AppEnvironment.self) private var env
    @Environment(\.modelContext) private var context
    @Environment(SyncService.self) private var sync
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    @State private var model = CaptureModel()
    @State private var questions = EventQuestionsModel()
    @State private var saveError: String?
    @FocusState private var firstNameFocused: Bool

    // Pushed onto the event's navigation stack, so it must not wrap itself in another
    // `NavigationStack` — a nested stack breaks the parent's push (it pops to the root).
    var body: some View {
        Form {
            Section("Lead") {
                TextField("First name", text: $model.firstName)
                    .textContentType(.givenName)
                    .focused($firstNameFocused)
                    .accessibilityIdentifier("capture.firstName")
                TextField("Last name", text: $model.lastName)
                    .textContentType(.familyName)
                    .accessibilityIdentifier("capture.lastName")
                TextField("Company", text: $model.company)
                    .textContentType(.organizationName)
                    .accessibilityIdentifier("capture.company")
                TextField("Job title", text: $model.jobTitle)
                    .textContentType(.jobTitle)
            }

            Section("Contact") {
                TextField("Email", text: $model.email)
                    .textContentType(.emailAddress)
                    .keyboardType(.emailAddress)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .accessibilityIdentifier("capture.email")
                TextField("Phone", text: $model.phone)
                    .textContentType(.telephoneNumber)
                    .keyboardType(.phonePad)
                CountryField(label: "Country", value: $model.country)
                    .accessibilityIdentifier("capture.country")
            }

            customFieldsSection

            Section("Notes") {
                TextField("Notes", text: $model.notes, axis: .vertical)
                    .lineLimit(3...6)
            }

            Section {
                hotLeadToggle
                Toggle("Attendee opted in", isOn: $model.optedIn)
                    .tint(Theme.Palette.accent)
            } footer: {
                Text("Consent recorded with the lead. The form saves offline and syncs automatically.")
                    .font(Theme.Typography.caption)
            }
        }
        .navigationTitle("New lead")
        .navigationBarTitleDisplayMode(.inline)
        .navigationBarBackButtonHidden()  // Cancel is the single exit from this draft form.
        .toolbar {
            ToolbarItem(placement: .cancellationAction) {
                Button("Cancel") { dismiss() }
            }
        }
        .safeAreaInset(edge: .bottom) {
            saveBar
        }
        .onAppear { firstNameFocused = true }
        .task { await loadCustomFields() }
        .alert("Lead not saved", isPresented: Binding(get: { saveError != nil }, set: { if !$0 { saveError = nil } })) {
            Button("OK") { saveError = nil }
        } message: {
            Text(saveError ?? "")
        }
    }

    /// The event's configured qualifier fields (Product interest, Timeline, …). Renders nothing when
    /// the event has none, so the form is unchanged for events that don't use custom fields.
    @ViewBuilder
    private var customFieldsSection: some View {
        if let message = questions.message {
            Section("Event questions") {
                Text(message).font(Theme.Typography.secondary)
                    .accessibilityIdentifier("capture.questionsStatus")
                if !questions.isReady {
                    Button("Try again") { Task { await loadCustomFields() } }
                        .disabled(questions.isLoading)
                }
            }
        } else if !questions.isReady {
            Section { ProgressView("Loading event questions…") }
        }
        if !model.customFields.isEmpty {
            Section("Details") {
                ForEach(model.customFields) { field in
                    CustomFieldInput(
                        field: field,
                        value: Binding(
                            get: { model.customValues[field.id] ?? "" },
                            set: { model.customValues[field.id] = $0 }
                        )
                    )
                }
            }
        }
    }

    private func loadCustomFields() async {
        await questions.load(eventID: eventID, api: env.api)
        model.customFields = questions.fields
    }

    // One-tap hot-lead flame. Distinct hot tint, never the brand accent.
    private var hotLeadToggle: some View {
        Button {
            model.hot.toggle()
        } label: {
            HStack(spacing: Theme.Spacing.md) {
                Image(systemName: model.hot ? "flame.fill" : "flame")
                    .font(.title3)
                    .foregroundStyle(Theme.Palette.hot)
                Text("Hot lead")
                    .font(Theme.Typography.body)
                    .foregroundStyle(.primary)
                Spacer()
                if model.hot {
                    Image(systemName: "checkmark")
                        .foregroundStyle(Theme.Palette.hot)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("capture.hot")
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Hot lead")
        .accessibilityValue(model.hot ? "On" : "Off")
        .accessibilityAddTraits(.isButton)
    }

    private var saveBar: some View {
        VStack(spacing: Theme.Spacing.xs) {
            Button("Save lead", action: save)
                .buttonStyle(PrimaryButtonStyle())
                .disabled(!model.canSave || !questions.isReady)
                .accessibilityIdentifier("capture.save")
            // At accessibility sizes a multi-line sticky hint can cover most of the form
            // above the keyboard. Keep the essential validation and omit the optional tip.
            if !model.missingRequired.isEmpty {
                Text("Required answers missing.")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
            } else if !dynamicTypeSize.isAccessibilitySize {
                Text("Saves offline — capture the next lead right away.")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .padding(Theme.Spacing.md)
        .background(.bar)
    }

    /// Offline-first: insert + persist + dismiss synchronously, then sync in the background.
    private func save() {
        guard questions.isReady, model.canSave, !sync.sealed else { return }
        let record = model.makeRecord(eventID: eventID)
        record.capturedBy = env.session.me?.id  // mine, before the server confirms it
        context.insert(record)
        do {
            try CapturePersistence.save(context)
        } catch {
            context.delete(record)
            saveError = CapturePersistence.failureMessage
            return
        }
        dismiss()
        Task { await sync.sync(record) }
    }
}
