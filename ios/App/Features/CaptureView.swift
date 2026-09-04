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

    @State private var model = CaptureModel()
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
    }

    /// The event's configured qualifier fields (Product interest, Timeline, …). Renders nothing when
    /// the event has none, so the form is unchanged for events that don't use custom fields.
    @ViewBuilder
    private var customFieldsSection: some View {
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
        guard model.customFields.isEmpty,
              let detail = try? await env.api.event(eventID) else { return }
        model.customFields = detail.customFields
            .filter { $0.scope == "lead" }
            .sorted { $0.sortOrder < $1.sortOrder }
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
                .disabled(!model.canSave)
                .accessibilityIdentifier("capture.save")
            Text("Saves offline — capture the next lead right away.")
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
        }
        .padding(Theme.Spacing.md)
        .background(.bar)
    }

    /// Offline-first: insert + persist + dismiss synchronously, then sync in the background.
    private func save() {
        let record = model.makeRecord(eventID: eventID)
        record.capturedBy = env.session.me?.id  // mine, before the server confirms it
        context.insert(record)
        try? context.save()
        dismiss()
        Task { await sync.sync(record) }
    }
}

/// One event custom field rendered as the right control for its type. Values are stored as strings
/// (the backend's custom-value column is JSONB and accepts a string); booleans as "true"/"false",
/// multi-select as a comma-joined list.
private struct CustomFieldInput: View {
    let field: CustomFieldOut
    @Binding var value: String

    var body: some View {
        content
            .accessibilityIdentifier("custom.\(field.key)")
    }

    @ViewBuilder
    private var content: some View {
        switch CustomFieldType(rawValue: field.fieldType) {
        case .boolean:
            Toggle(labelText, isOn: Binding(
                get: { value == "true" },
                set: { value = $0 ? "true" : "false" }
            ))
            .tint(Theme.Palette.accent)
        case .singleSelect:
            Picker(labelText, selection: $value) {
                Text("—").tag("")
                ForEach(field.options ?? [], id: \.self) { Text($0).tag($0) }
            }
        case .multiSelect:
            Menu {
                ForEach(field.options ?? [], id: \.self) { option in
                    Button { toggle(option) } label: {
                        Label(option, systemImage: selected.contains(option) ? "checkmark" : "circle")
                    }
                }
            } label: {
                LabeledContent(labelText, value: value.isEmpty ? "None" : value)
            }
        case .number:
            LabeledContent(labelText) {
                TextField("", text: $value)
                    .keyboardType(.numbersAndPunctuation)
                    .multilineTextAlignment(.trailing)
            }
        case .text, nil:  // text — full width, label above (LabeledContent squishes prose into a trailing sliver)
            VStack(alignment: .leading, spacing: Theme.Spacing.xs) {
                Text(labelText)
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
                TextField("", text: $value, axis: .vertical)
                    .lineLimit(2...5)
                    // The visible label is a sibling Text, so VoiceOver needs it restated here.
                    .accessibilityLabel(labelText)
            }
        }
    }

    private var labelText: String { field.required ? "\(field.label) *" : field.label }

    private var selected: [String] {
        value.split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    }

    private func toggle(_ option: String) {
        var set = selected
        if let idx = set.firstIndex(of: option) { set.remove(at: idx) } else { set.append(option) }
        value = set.joined(separator: ", ")
    }
}
