import ScanmeKit
import SwiftData
import SwiftUI
import UIKit
import UniformTypeIdentifiers

/// One lead as a contact card: who they are, how to reach them right now, who captured them, and
/// the editable details underneath. Edits are held in a local draft and applied to the on-device
/// `LeadRecord` on Save (leaving a changed draft asks first). Save clears `needsReview` and queues a PATCH of exactly
/// the changed fields, so edits survive offline and never clobber a teammate's.
struct LeadDetailView: View {
    let lead: LeadRecord
    let presentedAsSheet: Bool

    @Environment(AppEnvironment.self) private var env
    @Environment(SyncService.self) private var sync
    @Environment(\.modelContext) private var context
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    // Draft copies — committed to the record only on Save.
    @State private var firstName: String
    @State private var lastName: String
    @State private var company: String
    @State private var jobTitle: String
    @State private var email: String
    @State private var phone: String
    @State private var country: String
    @State private var notes: String
    @State private var hotFlag: Bool
    @State private var customValues: [UUID: String]
    @State private var emailInvalid = false
    @State private var customFields: [CustomFieldOut] = []
    @State private var fieldsUnavailable = false
    @State private var questionsReady = false
    @State private var saveError: String?
    @State private var confirmingDelete = false
    @State private var deleteError: String?
    @State private var copied = false
    @State private var didLoad = false
    @State private var confirmingDiscard = false
    @FocusState private var focusedField: LeadEntryField?

    init(lead: LeadRecord, presentedAsSheet: Bool = false) {
        self.lead = lead
        self.presentedAsSheet = presentedAsSheet
        _firstName = State(initialValue: lead.firstName ?? "")
        _lastName = State(initialValue: lead.lastName ?? "")
        _company = State(initialValue: lead.company ?? "")
        _jobTitle = State(initialValue: lead.jobTitle ?? "")
        _email = State(initialValue: lead.email ?? "")
        _phone = State(initialValue: lead.phoneRaw ?? "")
        _country = State(initialValue: lead.country ?? "")
        _notes = State(initialValue: lead.notes ?? "")
        _hotFlag = State(initialValue: lead.hotFlag)
        _customValues = State(initialValue: Dictionary(
            uniqueKeysWithValues: lead.customValues.map { ($0.fieldId, $0.value?.displayString ?? "") }
        ))
    }

    var body: some View {
        Form {
            Section {
                contactCard
                    .listRowInsets(EdgeInsets())
                    .listRowBackground(Color.clear)
            }

            if lead.needsReview {
                Label("Review the extracted details", systemImage: "exclamationmark.triangle.fill")
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(Theme.Palette.warning)
                    .listRowBackground(Theme.Palette.warning.opacity(0.12))
            }

            if let image = capturedImage {
                Section("Captured photo") {
                    Image(uiImage: image)
                        .resizable().scaledToFit()
                        .frame(maxWidth: .infinity, maxHeight: 220)
                        .accessibilityLabel("Captured badge photo")
                }
            }

            Section("Lead") {
                TextField("First name", text: $firstName, prompt: Text("Add first name")).textContentType(.givenName)
                    .focused($focusedField, equals: .firstName)
                    .submitLabel(.next).onSubmit { focusedField = .lastName }
                    .accessibilityIdentifier("lead.firstName")
                    .formFieldLabel("First name")
                TextField("Last name", text: $lastName, prompt: Text("Add last name")).textContentType(.familyName)
                    .focused($focusedField, equals: .lastName)
                    .submitLabel(.next).onSubmit { focusedField = .company }
                    .accessibilityIdentifier("lead.lastName")
                    .formFieldLabel("Last name")
                TextField("Company", text: $company, prompt: Text("Add company")).textContentType(.organizationName)
                    .focused($focusedField, equals: .company)
                    .submitLabel(.next).onSubmit { focusedField = .jobTitle }
                    .accessibilityIdentifier("lead.company")
                    .formFieldLabel("Company")
                TextField("Job title", text: $jobTitle, prompt: Text("Add job title")).textContentType(.jobTitle)
                    .focused($focusedField, equals: .jobTitle)
                    .submitLabel(.next).onSubmit { focusedField = .email }
                    .accessibilityIdentifier("lead.jobTitle")
                    .formFieldLabel("Job title")
            }

            Section("Contact") {
                TextField("Email", text: $email, prompt: Text("Add email address"))
                    .textContentType(.emailAddress)
                    .keyboardType(.emailAddress)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .focused($focusedField, equals: .email)
                    .submitLabel(.next).onSubmit { focusedField = .phone }
                    .accessibilityIdentifier("lead.email")
                    .formFieldLabel("Email")
                if emailInvalid {
                    Text("Enter a valid email, or clear it.")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(Theme.Palette.error)
                }
                TextField("Phone", text: $phone, prompt: Text("Add phone number")).keyboardType(.phonePad)
                    .textContentType(.telephoneNumber)
                    .focused($focusedField, equals: .phone)
                    .accessibilityIdentifier("lead.phone")
                    .formFieldLabel("Phone")
                CountryField(label: "Country", value: $country).accessibilityIdentifier("lead.country")
            }

            if !customFields.isEmpty {
                Section("Event questions") {
                    ForEach(customFields) { field in
                        CustomFieldInput(field: field, value: binding(for: field))
                    }
                }
            } else if fieldsUnavailable {
                Section("Event questions") {
                    Text("Not available right now: the event's questions could not be loaded. Saved answers are kept.")
                        .font(Theme.Typography.secondary)
                        .foregroundStyle(.secondary)
                        .accessibilityIdentifier("lead.fieldsUnavailable")
                }
            }

            Section("Notes") {
                TextField("What did you talk about? What's the next step?", text: $notes, axis: .vertical).lineLimit(3...6)
                    .focused($focusedField, equals: .notes)
                    .accessibilityLabel("Notes")
                    .accessibilityIdentifier("lead.notes")
            }

            Section {
                Toggle(isOn: $hotFlag) {
                    Label("Hot lead", systemImage: hotFlag ? "flame.fill" : "flame")
                }
                .tint(Theme.Palette.hot)
            }

            // Not while the ingest is in flight: deleting then would orphan the server's copy.
            if canDelete, lead.status != .syncing {
                Section {
                    Button("Delete lead", role: .destructive) { confirmingDelete = true }
                        .accessibilityIdentifier("lead.delete")
                    if let deleteError {
                        Text(deleteError)
                            .font(Theme.Typography.caption)
                            .foregroundStyle(Theme.Palette.error)
                    }
                }
            }
        }
        .scrollContentBackground(.hidden)
        .background(Theme.Palette.background)
        .scrollDismissesKeyboard(.interactively)
        .navigationTitle(displayName)
        .navigationBarTitleDisplayMode(.inline)
        .navigationBarBackButtonHidden(hasChanges || presentedAsSheet)
        .interactiveDismissDisabled(hasChanges)
        .task {
            // SwiftData refreshes can rebuild the NavigationLink destination. Keep this
            // presentation's load idempotent and store value results, not a newly constructed
            // observable question model in the destination's identity.
            guard !didLoad else { return }
            didLoad = true
            // Pull the latest server state (e.g. Claude-extracted fields) and fill any empty
            // drafts, so the review screen shows extracted data even if the background poll
            // hasn't merged it yet. Only fills blanks — never clobbers what the rep typed.
            await sync.refreshFromServer(lead)
            if firstName.isEmpty { firstName = lead.firstName ?? "" }
            if lastName.isEmpty { lastName = lead.lastName ?? "" }
            if company.isEmpty { company = lead.company ?? "" }
            if jobTitle.isEmpty { jobTitle = lead.jobTitle ?? "" }
            if email.isEmpty { email = lead.email ?? "" }
            if phone.isEmpty { phone = lead.phoneRaw ?? "" }
            if country.isEmpty { country = lead.country ?? "" }
            if notes.isEmpty { notes = lead.notes ?? "" }
            // The event's questions, so the rep can answer or correct them here too.
            let questions = EventQuestionsModel()
            await questions.load(eventID: lead.eventID, api: env.api)
            customFields = questions.fields
            questionsReady = questions.isReady
            fieldsUnavailable = !questions.isReady
        }
        .toolbar {
            if hasChanges || presentedAsSheet {
                ToolbarItem(placement: .cancellationAction) {
                    Button(hasChanges ? "Cancel" : "Done") {
                        if hasChanges { confirmingDiscard = true }
                        else { dismiss() }
                    }
                    .accessibilityIdentifier("lead.close")
                }
            }
            ToolbarItem(placement: .confirmationAction) {
                Button("Save", action: save).accessibilityIdentifier("lead.save")
            }
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") { focusedField = nil; FormKeyboard.dismiss() }
                    .accessibilityIdentifier("lead.keyboardDone")
            }
        }
        .alert("Discard your changes?", isPresented: $confirmingDiscard) {
            Button("Discard changes", role: .destructive) { dismiss() }
                .accessibilityIdentifier("lead.discard")
            Button("Keep editing", role: .cancel) { }
        } message: {
            Text("The saved lead will stay unchanged.")
        }
        .confirmationDialog("Delete this lead?", isPresented: $confirmingDelete, titleVisibility: .visible) {
            Button("Delete", role: .destructive) { Task { await deleteLead() } }
                .accessibilityIdentifier("lead.delete.confirm")
        } message: {
            Text(lead.serverLeadID == nil
                 ? "It is only on this phone and has not reached the team."
                 : "Everyone on the team loses it. This cannot be undone.")
        }
        .alert("Changes not saved", isPresented: Binding(get: { saveError != nil }, set: { if !$0 { saveError = nil } })) {
            Button("OK") { saveError = nil }
        } message: {
            Text(saveError ?? "")
        }
    }

    // MARK: - Contact card

    private var contactCard: some View {
        Card {
            VStack(alignment: .leading, spacing: Theme.Spacing.md) {
                contactLayout {
                    if !dynamicTypeSize.isAccessibilitySize {
                        ZStack {
                            Circle().fill(Theme.Palette.accentSoft).frame(width: 56, height: 56)
                            Text(initials)
                                .font(Theme.Typography.heading)
                                .foregroundStyle(Theme.Palette.accent)
                        }
                        .accessibilityHidden(true)
                    }
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: Theme.Spacing.xs) {
                            Text(displayName).font(Theme.Typography.title)
                                .lineLimit(dynamicTypeSize.isAccessibilitySize ? nil : 2)
                            if hotFlag {
                                Image(systemName: "flame.fill")
                                    .foregroundStyle(Theme.Palette.hot)
                                    .accessibilityLabel("Hot lead")
                            }
                        }
                        if !roleLine.isEmpty {
                            Text(roleLine).font(Theme.Typography.secondary).foregroundStyle(.secondary)
                                .lineLimit(dynamicTypeSize.isAccessibilitySize ? nil : 2)
                        }
                    }
                    Spacer(minLength: 0)
                }
                quickActions
                contactLayout {
                    SyncStatusChip(status: lead.status)
                    if let attribution = LeadListRules.attribution(
                        capturedBy: lead.capturedBy, capturedByName: lead.capturedByName,
                        updatedBy: lead.updatedBy, updatedByName: lead.updatedByName, me: env.session.me?.id
                    ) {
                        Text(attribution)
                            .font(Theme.Typography.caption)
                            .foregroundStyle(.secondary)
                            .accessibilityIdentifier("lead.attribution")
                    }
                }
            }
        }
    }

    /// The things a rep does with a lead between booth conversations: call, write, copy, look up.
    /// They act on the saved record, not on a half-typed draft below.
    private var quickActions: some View {
        LazyVGrid(columns: actionColumns, alignment: .leading, spacing: Theme.Spacing.sm) {
            if let url = telURL(lead.phoneRaw ?? "") {
                quickAction("Call", "phone.fill", id: "lead.action.call") { openURL(url) }
            }
            if let savedEmail = lead.email, let url = mailtoURL(savedEmail) {
                quickAction("Email", "envelope.fill", id: "lead.action.email") { openURL(url) }
                quickAction(copied ? "Copied" : "Copy email", copied ? "checkmark" : "doc.on.doc", id: "lead.action.copy") {
                    // PII on the clipboard expires on its own and stays on this device.
                    UIPasteboard.general.setItems(
                        [[UTType.plainText.identifier: savedEmail.trimmingCharacters(in: .whitespaces)]],
                        options: [.expirationDate: Date().addingTimeInterval(120), .localOnly: true]
                    )
                    copied = true
                    Task { try? await Task.sleep(for: .seconds(1.5)); copied = false }
                }
            }
            if let url = linkedInURL(lead.linkedinUrl) {
                quickAction("LinkedIn", "link", id: "lead.action.linkedin") { openURL(url) }
            }
        }
    }

    private func quickAction(_ title: String, _ symbol: String, id: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Label(title, systemImage: symbol)
                .font(Theme.Typography.caption.weight(.semibold))
                .labelStyle(.titleAndIcon)
                .frame(maxWidth: .infinity, minHeight: 44)  // a full tap target at every text size
        }
        .buttonStyle(.bordered)
        .tint(Theme.Palette.accent)
        .accessibilityIdentifier(id)
    }

    private var contactLayout: AnyLayout {
        dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: Theme.Spacing.sm))
            : AnyLayout(HStackLayout(alignment: .top, spacing: Theme.Spacing.md))
    }

    private var actionColumns: [GridItem] {
        [GridItem(dynamicTypeSize.isAccessibilitySize ? .flexible() : .adaptive(minimum: 110),
                  spacing: Theme.Spacing.sm)]
    }

    /// Only a real LinkedIn profile address gets the LinkedIn label; anything else stays a plain field.
    private func linkedInURL(_ raw: String?) -> URL? {
        guard let raw, let url = URL(string: raw), let scheme = url.scheme?.lowercased(), scheme == "https" || scheme == "http",
              let host = url.host?.lowercased(), host == "linkedin.com" || host.hasSuffix(".linkedin.com") else { return nil }
        return url
    }

    private var initials: String {
        let parts = [firstName, lastName].map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        let letters = parts.compactMap { $0.first }.prefix(2)
        if !letters.isEmpty { return String(letters).uppercased() }
        return email.first.map { String($0).uppercased() } ?? "?"
    }

    private var roleLine: String {
        [jobTitle, company].map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }.joined(separator: " · ")
    }

    private var displayName: String {
        let name = [firstName, lastName].filter { !$0.isEmpty }.joined(separator: " ")
        if !name.isEmpty { return name }
        return email.isEmpty ? "Lead" : email
    }

    private var capturedImage: UIImage? {
        guard let path = lead.imageLocalPath,
              let data = try? Data(contentsOf: URL(fileURLWithPath: path)) else { return nil }
        return UIImage(data: data)
    }

    private var canDelete: Bool {
        LeadPermissions.canDelete(
            role: env.session.role, capturedBy: lead.capturedBy, me: env.session.me?.id,
            synced: lead.serverLeadID != nil
        )
    }

    private func telURL(_ raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespaces)
        let digits = trimmed.filter(\.isNumber)
        guard digits.count >= 6 else { return nil }
        return URL(string: "tel:\(trimmed.hasPrefix("+") ? "+" : "")\(digits)")
    }

    private func mailtoURL(_ raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespaces)
        guard looksLikeEmail(trimmed) else { return nil }
        return URL(string: "mailto:\(trimmed)")
    }

    private func binding(for field: CustomFieldOut) -> Binding<String> {
        Binding(get: { customValues[field.id] ?? "" }, set: { customValues[field.id] = $0 })
    }

    private var hasChanges: Bool {
        func clean(_ value: String?) -> String {
            (value ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let draft = [firstName, lastName, company, jobTitle, email, phone, country, notes].map { clean($0) }
        let saved = [lead.firstName, lead.lastName, lead.company, lead.jobTitle,
                     lead.email, lead.phoneRaw, lead.country, lead.notes].map { clean($0) }
        let savedAnswers = Dictionary(uniqueKeysWithValues: lead.customValues.map {
            ($0.fieldId, $0.value?.displayString ?? "")
        }).filter { !$0.value.isEmpty }
        return draft != saved || hotFlag != lead.hotFlag
            || customValues.filter { !$0.value.isEmpty } != savedAnswers
    }

    /// Catch obvious bad emails client-side so we don't queue a PATCH the server will 422 forever.
    private func looksLikeEmail(_ s: String) -> Bool {
        let parts = s.split(separator: "@", omittingEmptySubsequences: false)
        guard parts.count == 2, !parts[0].isEmpty else { return false }
        let domain = parts[1]
        return domain.contains(".") && !domain.hasSuffix(".") && !domain.hasPrefix(".")
    }

    private func save() {
        guard !sync.sealed else { return }
        if !questionsReady {
            saveError = "Connect once to download this event's questions before completing review. Your changes are still here."
            return
        }
        let missing = customFields.filter {
            $0.required && (customValues[$0.id]?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true)
        }
        if !missing.isEmpty {
            saveError = "Answer the required event questions: " + missing.map(\.label).joined(separator: ", ") + "."
            return
        }
        let trimmedEmail = email.trimmingCharacters(in: .whitespaces)
        if !trimmedEmail.isEmpty, !looksLikeEmail(trimmedEmail) {
            emailInvalid = true
            focusedField = .email
            return
        }
        func clean(_ s: String) -> String? {
            let t = s.trimmingCharacters(in: .whitespaces)
            return t.isEmpty ? nil : t
        }
        do {
            try CapturePersistence.update(lead, in: context) {
                // Only the fields that changed are marked dirty, so the PATCH carries exactly them and a
                // teammate's concurrent edits to other fields survive.
                func set<T: Equatable>(_ field: LeadField, _ keyPath: ReferenceWritableKeyPath<LeadRecord, T>, _ value: T) {
                    guard lead[keyPath: keyPath] != value else { return }
                    lead[keyPath: keyPath] = value
                    lead.markDirty(field)
                }
                set(.firstName, \.firstName, clean(firstName))
                set(.lastName, \.lastName, clean(lastName))
                set(.company, \.company, clean(company))
                set(.jobTitle, \.jobTitle, clean(jobTitle))
                set(.email, \.email, clean(trimmedEmail))
                set(.phoneRaw, \.phoneRaw, clean(phone))
                set(.country, \.country, clean(country))
                set(.notes, \.notes, clean(notes))
                set(.hotFlag, \.hotFlag, hotFlag)
                set(.needsReview, \.needsReview, false)
                // Event questions: an answer the rep did not touch keeps its stored value and type (a
                // teammate's boolean stays a boolean); only edited answers become the form's text.
                let stored = Dictionary(uniqueKeysWithValues: lead.customValues.map { ($0.fieldId, $0) })
                let answers = customFields.compactMap { field -> LeadCustomValueIn? in
                    let raw = customValues[field.id]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                    if let kept = stored[field.id], (kept.value?.displayString ?? "") == raw { return kept }
                    return raw.isEmpty ? nil : LeadCustomValueIn(fieldId: field.id, key: field.key, value: raw)
                }
                let changed = Set(answers.map(\.fieldId)) != Set(stored.keys)
                    || answers.contains { stored[$0.fieldId] != $0 }
                if !customFields.isEmpty, changed {
                    lead.customValues = answers
                    lead.markDirty(.customValues)
                }
                // Queue the PATCH; it is a no-op until the lead has a server id (the pending ingest carries
                // these values), and sends only the dirty fields once it does.
                lead.pendingEditSync = true
            }
        } catch {
            saveError = CapturePersistence.failureMessage
            return
        }
        Haptics.capture()
        dismiss()
        Task { await sync.syncEdit(lead) }
    }

    private func deleteLead() async {
        if let message = await sync.deleteLead(lead) {
            deleteError = message
        } else {
            dismiss()
        }
    }
}
