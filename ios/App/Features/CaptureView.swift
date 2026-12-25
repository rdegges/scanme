import ScanmeKit
import SwiftData
import SwiftUI
import UIKit

/// Manual lead-entry form (BUILD_PLAN §6.1). Scanner-first and fully offline: Save inserts a
/// `LeadRecord`, persists, and dismisses *immediately* — no network on the save path. The
/// SyncService drains the record afterward (idempotent via `clientUUID`).
struct CaptureView: View {
    let eventID: UUID

    @Environment(AppEnvironment.self) private var env
    @Environment(\.modelContext) private var context
    @Environment(SyncService.self) private var sync
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @Environment(\.verticalSizeClass) private var verticalSizeClass

    @State private var model = CaptureModel()
    @State private var questions = EventQuestionsModel()
    @State private var saveError: String?
    @State private var confirmingDiscard = false
    @State private var didFocus = false
    @State private var showEmailError = false
    /// The field Next is moving to. It is scrolled in first, and focused once its row exists.
    @State private var scrollTarget: LeadEntryField?
    @FocusState private var focusedField: LeadEntryField?

    // Pushed onto the event's navigation stack, so it must not wrap itself in another
    // `NavigationStack` — a nested stack breaks the parent's push (it pops to the root).
    var body: some View {
        // Save sits below the form, not over it: an inset bar lets fields scroll beneath it,
        // and with the keyboard up a tap meant for the next field could land on Save.
        VStack(spacing: 0) {
            ScrollViewReader { proxy in
                form
                    // The form ends at Save, so with the keyboard up it shows only a few rows
                    // and builds no others; a row it has not built cannot take focus. Next scrolls
                    // the next row in and focuses it again once built (`move(to:)`): scrolling on
                    // the focus change alone left a focus that missed its row off the form. The
                    // keyboard settling scrolls the focused field back into view.
                    .onChange(of: scrollTarget) { _, field in
                        if let field { proxy.scrollTo(field, anchor: .center) }
                    }
                    .onReceive(NotificationCenter.default.publisher(for: UIResponder.keyboardDidShowNotification)) { _ in
                        if let focusedField { proxy.scrollTo(focusedField) }
                    }
            }
            if !isCompactHeight { saveBar }
        }
    }

    /// iPhone landscape: with the keyboard up, a bottom bar would leave the form almost no
    /// height, so Save moves to the navigation bar there.
    private var isCompactHeight: Bool { verticalSizeClass == .compact }

    private var form: some View {
        Form {
            Section("Lead") {
                TextField("First name", text: $model.firstName, prompt: Text("Add first name"))
                    .textContentType(.givenName)
                    .focused($focusedField, equals: .firstName)
                    .submitLabel(.next)
                    .onSubmit { move(to: .lastName) }
                    .accessibilityIdentifier("capture.firstName")
                    .formFieldLabel("First name")
                    .id(LeadEntryField.firstName)
                TextField("Last name", text: $model.lastName, prompt: Text("Add last name"))
                    .textContentType(.familyName)
                    .focused($focusedField, equals: .lastName)
                    .submitLabel(.next)
                    .onSubmit { move(to: .company) }
                    .accessibilityIdentifier("capture.lastName")
                    .formFieldLabel("Last name")
                    .id(LeadEntryField.lastName)
                TextField("Company", text: $model.company, prompt: Text("Add company"))
                    .textContentType(.organizationName)
                    .focused($focusedField, equals: .company)
                    .submitLabel(.next)
                    .onSubmit { move(to: .jobTitle) }
                    .accessibilityIdentifier("capture.company")
                    .formFieldLabel("Company")
                    .id(LeadEntryField.company)
                TextField("Job title", text: $model.jobTitle, prompt: Text("Add job title"))
                    .textContentType(.jobTitle)
                    .focused($focusedField, equals: .jobTitle)
                    .submitLabel(.next)
                    .onSubmit { move(to: .email) }
                    .accessibilityIdentifier("capture.jobTitle")
                    .formFieldLabel("Job title")
                    .id(LeadEntryField.jobTitle)
            }

            Section("Contact") {
                TextField("Email", text: $model.email, prompt: Text("Add email address"))
                    .textContentType(.emailAddress)
                    .keyboardType(.emailAddress)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .focused($focusedField, equals: .email)
                    .submitLabel(.next)
                    .onSubmit { move(to: .phone) }
                    .accessibilityIdentifier("capture.email")
                    .formFieldLabel("Email")
                    .onChange(of: model.email) { _, _ in
                        if showEmailError, !model.emailIsInvalid { showEmailError = false }
                    }
                    .id(LeadEntryField.email)
                if showEmailError, model.emailIsInvalid {
                    // Verbatim, so the example address is plain text and not a mailto link.
                    Label {
                        Text(verbatim: "Check this email. It needs a name, an @, and a domain, like alex@example.com.")
                    } icon: {
                        Image(systemName: "exclamationmark.circle.fill")
                    }
                        .font(Theme.Typography.caption)
                        .foregroundStyle(Theme.Palette.error)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("capture.emailError")
                }
                TextField("Phone", text: $model.phone, prompt: Text("Add phone number"))
                    .textContentType(.telephoneNumber)
                    .keyboardType(.phonePad)
                    .focused($focusedField, equals: .phone)
                    .accessibilityIdentifier("capture.phone")
                    .formFieldLabel("Phone")
                    .id(LeadEntryField.phone)
                CountryField(label: "Country", value: $model.country)
                    .accessibilityIdentifier("capture.country")
            }

            customFieldsSection

            Section("Notes") {
                TextField("What did you talk about? What's the next step?", text: $model.notes, axis: .vertical)
                    .lineLimit(3...6)
                    .focused($focusedField, equals: .notes)
                    .accessibilityLabel("Notes")
                    .accessibilityIdentifier("capture.notes")
                    .id(LeadEntryField.notes)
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
        .scrollContentBackground(.hidden)
        .background(Theme.Palette.background)
        .scrollDismissesKeyboard(.interactively)
        .navigationTitle("New lead")
        .navigationBarTitleDisplayMode(.inline)
        .navigationBarBackButtonHidden()  // Cancel is the single exit from this draft form.
        .toolbar {
            ToolbarItem(placement: .cancellationAction) {
                Button("Cancel") {
                    if model.hasContent || model.hot || model.optedIn { confirmingDiscard = true }
                    else { dismiss() }
                }
            }
            if isCompactHeight {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save", action: save)
                        .disabled(!model.canSave || !questions.isReady)
                        .accessibilityIdentifier("capture.save")
                }
            }
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") { focusedField = nil; FormKeyboard.dismiss() }
                    .accessibilityIdentifier("capture.keyboardDone")
            }
        }
        .onAppear {
            guard !didFocus else { return }
            didFocus = true
            focusedField = .firstName
        }
        .task { await loadCustomFields() }
        .alert("Discard this lead?", isPresented: $confirmingDiscard) {
            Button("Discard lead", role: .destructive) { dismiss() }
                .accessibilityIdentifier("capture.discard")
            Button("Keep editing", role: .cancel) { }
        } message: {
            Text("The details you've entered haven't been saved.")
        }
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
            Section {
                ForEach(model.customFields) { field in
                    CustomFieldInput(
                        field: field,
                        value: Binding(
                            get: { model.customValues[field.id] ?? "" },
                            set: { model.customValues[field.id] = $0 }
                        )
                    )
                }
            } header: {
                Text("Details")
            } footer: {
                // Compact height has no Save bar to carry this, so it says why Save is off here.
                if isCompactHeight && !model.missingRequired.isEmpty {
                    Text("Answer required event questions to save.")
                        .font(Theme.Typography.caption)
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
                .buttonStyle(PrimaryButtonStyle(floating: true))
                .disabled(!model.canSave || !questions.isReady)
                .accessibilityIdentifier("capture.save")
            // At accessibility sizes a multi-line sticky hint can cover most of the form
            // above the keyboard. Keep the essential validation and omit the optional tip.
            if !model.missingRequired.isEmpty {
                Text(dynamicTypeSize.isAccessibilitySize ? "Required answers missing." : "Answer required event questions to save.")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
            } else if !dynamicTypeSize.isAccessibilitySize {
                Text(model.hasContent ? "Saves on this phone first. Syncs automatically." : "Add a name, company, or contact detail to get started.")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .padding(Theme.Spacing.md)
        .background(.bar)
    }

    /// Move focus to `field` at once, which keeps the keyboard up (a return key with no new focus
    /// dismisses it), and scroll its row in. A row that was not built yet cannot take that focus,
    /// so focus is set again once the scroll has built it.
    private func move(to field: LeadEntryField) {
        focusedField = field
        scrollTarget = field
        Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(60))
            if focusedField != field { focusedField = field }
            scrollTarget = nil
        }
    }

    /// Offline-first: insert + persist + dismiss synchronously, then sync in the background.
    private func save() {
        guard questions.isReady, model.canSave, !sync.sealed else { return }
        if model.emailIsInvalid {
            // Stay on the form: the server would reject this lead after it closed.
            showEmailError = true
            move(to: .email)
            UIAccessibility.post(notification: .announcement, argument: "Check the email address.")
            return
        }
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
        Haptics.capture()
        dismiss()
        Task { await sync.sync(record) }
    }
}
