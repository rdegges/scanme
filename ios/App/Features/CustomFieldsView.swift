import ScanmeKit
import SwiftUI

/// The questions the team answers for every lead at one event. Changes here commit as they are
/// made (there is no draft to cancel), which is why this is a screen and not part of the edit
/// sheet. Removing a field asks first: the form stops asking, existing answers stay.
struct CustomFieldsView: View {
    let eventID: UUID

    @Environment(AppEnvironment.self) private var env
    @State private var model = CustomFieldsModel()
    @State private var removing: CustomFieldOut?

    @State private var label = ""
    @State private var type: CustomFieldType = .text
    @State private var options = ""
    @State private var required = false

    var body: some View {
        Form {
            Section {
                if model.fields.isEmpty, !model.isBusy {
                    Text("No custom fields yet. The form asks for name, company, and contact details only.")
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(.secondary)
                }
                ForEach(model.fields) { field in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(field.label)
                            Text(CustomFieldType(rawValue: field.fieldType)?.title ?? field.fieldType)
                                .font(Theme.Typography.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        if field.required {
                            Text("Required").font(Theme.Typography.caption).foregroundStyle(Theme.Palette.warning)
                        }
                    }
                    .accessibilityElement(children: .combine)
                    .accessibilityIdentifier("fields.row.\(field.key)")
                    .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                        Button(role: .destructive) { removing = field } label: { Label("Remove", systemImage: "trash") }
                    }
                }
            } header: {
                Text("Fields")
            } footer: {
                Text("Swipe a field to remove it. Leads that already answered keep their answers.")
            }
            Section("Add a field") {
                TextField("Label", text: $label)
                    .textInputAutocapitalization(.words)
                    .submitLabel(.done)
                    .onSubmit { FormKeyboard.dismiss() }
                    .accessibilityIdentifier("fields.label")
                Picker("Type", selection: $type) {
                    ForEach(CustomFieldType.allCases) { Text($0.title).tag($0) }
                }
                .accessibilityIdentifier("fields.type")
                if type.hasOptions {
                    TextField("Options, comma separated", text: $options)
                        .submitLabel(.done)
                        .onSubmit { FormKeyboard.dismiss() }
                        .accessibilityIdentifier("fields.options")
                }
                Toggle("Required", isOn: $required)
                    .accessibilityIdentifier("fields.required")
                Button("Add field") { add() }
                    .disabled(!canAdd)
                    .accessibilityIdentifier("fields.add")
            }
            if let message = model.errorMessage {
                Section {
                    Text(message)
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(Theme.Palette.error)
                        .accessibilityIdentifier("fields.error")
                }
            }
        }
        .navigationTitle("Custom fields")
        .navigationBarTitleDisplayMode(.inline)
        .task { await model.load(eventID: eventID, api: env.api) }
        .disabled(model.isBusy)
        .overlay { if model.isBusy { ProgressView().controlSize(.large) } }
        .confirmationDialog(
            removing.map { "Remove “\($0.label)”?" } ?? "",
            isPresented: Binding(get: { removing != nil }, set: { if !$0 { removing = nil } }),
            titleVisibility: .visible
        ) {
            if let field = removing {
                Button("Remove", role: .destructive) {
                    Task { await model.remove(field, eventID: eventID, api: env.api) }
                }
                .accessibilityIdentifier("fields.remove.confirm")
            }
        } message: {
            Text("The form stops asking it. Leads that already answered keep their answers.")
        }
    }

    private var parsedOptions: [String] {
        options.split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    }

    private var canAdd: Bool {
        let trimmed = label.trimmingCharacters(in: .whitespaces)
        guard !trimmed.isEmpty, !CustomFieldKey.slug(trimmed).isEmpty, !model.isBusy else { return false }
        return !type.hasOptions || !parsedOptions.isEmpty
    }

    private func add() {
        let trimmed = label.trimmingCharacters(in: .whitespaces)
        let field = CustomFieldCreate(
            key: CustomFieldKey.slug(trimmed), label: trimmed, fieldType: type.rawValue,
            options: type.hasOptions ? parsedOptions : nil, required: required,
            sortOrder: (model.fields.map(\.sortOrder).max() ?? -1) + 1
        )
        Task {
            if await model.add(field, eventID: eventID, api: env.api) {
                label = ""
                options = ""
                required = false
                type = .text
            }
        }
    }
}

@MainActor
@Observable
final class CustomFieldsModel {
    var fields: [CustomFieldOut] = []
    var isBusy = false
    var errorMessage: String?

    func load(eventID: UUID, api: any ScanmeAPI) async {
        if let detail = await run({ try await api.event(eventID) }) {
            fields = detail.customFields.sorted { $0.sortOrder < $1.sortOrder }
        }
    }

    func add(_ field: CustomFieldCreate, eventID: UUID, api: any ScanmeAPI) async -> Bool {
        guard !fields.contains(where: { $0.key == field.key }) else {
            errorMessage = "A field with the key “\(field.key)” already exists."
            return false
        }
        guard let added = await run({ try await api.addCustomField(eventId: eventID, field: field) }) else { return false }
        fields.append(added)
        return true
    }

    func remove(_ field: CustomFieldOut, eventID: UUID, api: any ScanmeAPI) async {
        if await run({ try await api.deleteCustomField(eventId: eventID, fieldId: field.id) }) != nil {
            fields.removeAll { $0.id == field.id }
        }
    }

    private func run<T>(_ work: () async throws -> T) async -> T? {
        isBusy = true
        errorMessage = nil
        defer { isBusy = false }
        do {
            return try await work()
        } catch let e as APIError {
            errorMessage = e.status == 403 ? "Only admins can change events." : e.message
        } catch {
            errorMessage = error.localizedDescription
        }
        return nil
    }
}
