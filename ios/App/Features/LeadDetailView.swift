import ScanmeKit
import SwiftData
import SwiftUI
import UIKit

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
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    // Draft copies — committed to the record only on Save.
    @State private var draft: LeadTextDraft
    @State private var photoForReview: CapturePhotoSelection?
    @State private var hotFlag: Bool
    @State private var customValues: [UUID: String]
    // The record's hot flag and answers as last seen here. A value that differs from these is
    // one the rep changed; only those are saved, so a teammate's change that lands while the
    // screen is open is shown, not reverted.
    @State private var hotBaseline: Bool
    @State private var answerBaseline: [UUID: String]
    @State private var emailInvalid = false
    @State private var customFields: [CustomFieldOut] = []
    @State private var fieldsUnavailable = false
    @State private var questionsReady = false
    @State private var saveError: String?
    @State private var confirmingDelete = false
    @State private var deleteError: String?
    @State private var didLoad = false
    @State private var confirmingDiscard = false
    @FocusState private var focusedField: LeadEntryField?

    init(lead: LeadRecord, presentedAsSheet: Bool = false) {
        self.lead = lead
        self.presentedAsSheet = presentedAsSheet
        _draft = State(initialValue: LeadTextDraft(record: Self.text(of: lead)))
        _hotFlag = State(initialValue: lead.hotFlag)
        _hotBaseline = State(initialValue: lead.hotFlag)
        _customValues = State(initialValue: Self.answers(of: lead))
        _answerBaseline = State(initialValue: Self.answers(of: lead))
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

            if lead.imageLocalPath != nil || lead.imageObjectKey != nil || lead.hasCaptureImage || lead.sourceType == "photo" {
                LeadCapturePhoto(lead: lead) { photoForReview = CapturePhotoSelection(image: $0) }
            }

            Section("Lead") {
                TextField("First name", text: $draft[.firstName], prompt: Text("Add first name")).textContentType(.givenName)
                    .focused($focusedField, equals: .firstName)
                    .submitLabel(.next).onSubmit { focusedField = .lastName }
                    .accessibilityIdentifier("lead.firstName")
                    .formFieldLabel("First name")
                TextField("Last name", text: $draft[.lastName], prompt: Text("Add last name")).textContentType(.familyName)
                    .focused($focusedField, equals: .lastName)
                    .submitLabel(.next).onSubmit { focusedField = .company }
                    .accessibilityIdentifier("lead.lastName")
                    .formFieldLabel("Last name")
                TextField("Company", text: $draft[.company], prompt: Text("Add company")).textContentType(.organizationName)
                    .focused($focusedField, equals: .company)
                    .submitLabel(.next).onSubmit { focusedField = .jobTitle }
                    .accessibilityIdentifier("lead.company")
                    .formFieldLabel("Company")
                TextField("Job title", text: $draft[.jobTitle], prompt: Text("Add job title")).textContentType(.jobTitle)
                    .focused($focusedField, equals: .jobTitle)
                    .submitLabel(.next).onSubmit { focusedField = .email }
                    .accessibilityIdentifier("lead.jobTitle")
                    .formFieldLabel("Job title")
            }

            Section("Contact") {
                TextField("Email", text: $draft[.email], prompt: Text("Add email address"))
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
                TextField("Phone", text: $draft[.phoneRaw], prompt: Text("Add phone number")).keyboardType(.phonePad)
                    .textContentType(.telephoneNumber)
                    .focused($focusedField, equals: .phone)
                    .accessibilityIdentifier("lead.phone")
                    .formFieldLabel("Phone")
                CountryField(label: "Country", value: $draft[.country]).accessibilityIdentifier("lead.country")
            }

            if let lookup = lead.enrichment.flatMap(EnrichmentPresentation.init) {
                Section("Email lookup") { enrichmentRow(lookup) }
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
                TextField("What did you talk about? What's the next step?", text: $draft[.notes], axis: .vertical).lineLimit(3...6)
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
        .fullScreenCover(item: $photoForReview) { CapturePhotoViewer(image: $0.image) }
        .task {
            // SwiftData refreshes can rebuild the NavigationLink destination. Keep this
            // presentation's load idempotent and store value results, not a newly constructed
            // observable question model in the destination's identity.
            guard !didLoad else { return }
            didLoad = true
            // Pull the latest server state (e.g. Claude-extracted fields) so the review screen shows
            // extracted data even if the background poll hasn't merged it yet. The onChange below
            // takes it into the form.
            await sync.refreshFromServer(lead)
            // The event's questions, so the rep can answer or correct them here too.
            let questions = EventQuestionsModel()
            await questions.load(eventID: lead.eventID, api: env.api)
            customFields = questions.fields
            questionsReady = questions.isReady
            fieldsUnavailable = !questions.isReady
        }
        // Extraction can land after the screen opens (refresh or the background poll): fill the
        // fields the rep has not edited here. Rep edits win.
        .onChange(of: Self.text(of: lead), initial: true) { _, record in
            draft.absorb(record: record)
        }
        .onChange(of: lead.hotFlag) { _, latest in
            Self.absorb(hotFlag: latest, into: &hotFlag, baseline: &hotBaseline)
        }
        .onChange(of: lead.customValuesJSON) { _, _ in
            Self.absorb(answers: Self.answers(of: lead), into: &customValues, baseline: &answerBaseline)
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
                LeadContactActions(email: lead.email, phone: lead.phoneRaw, linkedIn: lead.linkedinUrl,
                                   confirmHold: env.copyConfirmHold)
                contactLayout {
                    SyncStatusChip(status: lead.syncDisplay)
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

    // MARK: - Email lookup

    /// The server's email lookup, updated by the sync watcher while the screen is open. "Use this
    /// email" only fills the form; Save sends it like a typed edit.
    @ViewBuilder
    private func enrichmentRow(_ lookup: EnrichmentPresentation) -> some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.sm) {
            // At accessibility sizes the label goes under the title instead of squeezing it.
            let header = dynamicTypeSize.isAccessibilitySize
                ? AnyLayout(VStackLayout(alignment: .leading, spacing: Theme.Spacing.sm))
                : AnyLayout(HStackLayout(alignment: .firstTextBaseline, spacing: Theme.Spacing.sm))
            header {
                HStack(alignment: .firstTextBaseline, spacing: Theme.Spacing.sm) {
                    // A symbol, not a ProgressView: a list row can drop a spinner when it redraws.
                    Image(systemName: enrichmentSymbol(lookup.kind))
                        .foregroundStyle(enrichmentTint(lookup.kind))
                        .symbolEffect(.pulse, isActive: lookup.kind == .lookingUp && !reduceMotion)
                        .accessibilityHidden(true)
                    Text(lookup.title)
                        .font(Theme.Typography.heading)
                        .accessibilityLabel(lookup.accessibilityTitle)
                        .accessibilityIdentifier("lead.enrichment.title")
                }
                if !dynamicTypeSize.isAccessibilitySize { Spacer(minLength: 0) }
                if lookup.simulated {
                    Chip("Simulated", tint: Theme.Palette.accent)
                        .accessibilityLabel("Simulated result")
                        .accessibilityIdentifier("lead.enrichment.simulated")
                }
            }
            if let email = lookup.email {
                Text(email)
                    .font(Theme.Typography.body)
                    .textSelection(.enabled)
                    .accessibilityLabel("Email \(email)")
                    .accessibilityIdentifier("lead.enrichment.email")
            }
            if let detail = lookup.detail {
                Text(detail)
                    .font(Theme.Typography.secondary)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("lead.enrichment.detail")
            }
        }
        .padding(.vertical, Theme.Spacing.xs)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("lead.enrichment")
        // Its own row, so a tap on the text above never fills the form.
        if lookup.canUseEmail, let email = lookup.email, !sameEmail(email, draft[.email]) {
            Button("Use this email") {
                draft[.email] = email
                emailInvalid = false
            }
            .accessibilityHint("Puts this email in the Email field. Save to keep it.")
            .accessibilityIdentifier("lead.enrichment.use")
        }
    }

    private func enrichmentSymbol(_ kind: EnrichmentPresentation.Kind) -> String {
        switch kind {
        case .lookingUp: "magnifyingglass"
        case .found: "checkmark.seal.fill"
        case .candidate: "questionmark.circle.fill"
        case .noEmail: "envelope.badge"
        case .failed: "exclamationmark.circle.fill"
        }
    }

    private func enrichmentTint(_ kind: EnrichmentPresentation.Kind) -> Color {
        switch kind {
        case .lookingUp: Theme.Palette.accent
        case .found: Theme.Palette.success
        case .candidate: Theme.Palette.warning
        case .noEmail: .secondary
        case .failed: Theme.Palette.error
        }
    }

    private func sameEmail(_ a: String, _ b: String) -> Bool {
        a.trimmingCharacters(in: .whitespaces).lowercased() == b.trimmingCharacters(in: .whitespaces).lowercased()
    }

    private var contactLayout: AnyLayout {
        dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: Theme.Spacing.sm))
            : AnyLayout(HStackLayout(alignment: .top, spacing: Theme.Spacing.md))
    }

    private var initials: String {
        let parts = [draft[.firstName], draft[.lastName]].map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        let letters = parts.compactMap { $0.first }.prefix(2)
        if !letters.isEmpty { return String(letters).uppercased() }
        return draft[.email].first.map { String($0).uppercased() } ?? "?"
    }

    private var roleLine: String {
        [draft[.jobTitle], draft[.company]].map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }.joined(separator: " · ")
    }

    private var displayName: String {
        let name = [draft[.firstName], draft[.lastName]].filter { !$0.isEmpty }.joined(separator: " ")
        if !name.isEmpty { return name }
        return draft[.email].isEmpty ? "Lead" : draft[.email]
    }

    private var canDelete: Bool {
        LeadPermissions.canDelete(
            role: env.session.role, capturedBy: lead.capturedBy, me: env.session.me?.id,
            synced: lead.serverLeadID != nil
        )
    }

    private func binding(for field: CustomFieldOut) -> Binding<String> {
        Binding(get: { customValues[field.id] ?? "" }, set: { customValues[field.id] = $0 })
    }

    private var hasChanges: Bool {
        func clean(_ value: String?) -> String {
            (value ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let edited = Self.textFields.map { clean(draft[$0.field]) }
        let saved = Self.textFields.map { clean(lead[keyPath: $0.keyPath]) }
        return edited != saved || hotFlag != hotBaseline || !editedAnswers.isEmpty
    }

    /// The answers the rep changed here, by field id ("" for one the rep cleared).
    private var editedAnswers: [UUID: String] {
        var out: [UUID: String] = [:]
        for id in Set(customValues.keys).union(answerBaseline.keys)
        where (customValues[id] ?? "") != (answerBaseline[id] ?? "") {
            out[id] = customValues[id] ?? ""
        }
        return out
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
        let trimmedEmail = draft[.email].trimmingCharacters(in: .whitespaces)
        if !trimmedEmail.isEmpty, !looksLikeEmail(trimmedEmail) {
            emailInvalid = true
            focusedField = .email
            return
        }
        let edits = draft.edits, hot = hotFlag != hotBaseline ? hotFlag : nil, answers = editedAnswers
        do {
            try CapturePersistence.update(lead, in: context) {
                Self.commit(text: edits, hotFlag: hot, answers: answers, fields: customFields, to: lead)
            }
        } catch {
            saveError = CapturePersistence.failureMessage
            return
        }
        Haptics.capture()
        dismiss()
        // With no change and no stalled edit, nothing is queued and nothing is sent.
        if lead.pendingEditSync { Task { await sync.syncEdit(lead) } }
    }

    /// The record's hot flag changed while the screen is open (a refresh, a pull): take it unless
    /// the rep has toggled the flag here, and move the baseline so Save compares with it.
    static func absorb(hotFlag latest: Bool, into value: inout Bool, baseline: inout Bool) {
        if value == baseline { value = latest }
        baseline = latest
    }

    /// The record's answers changed while the screen is open: each answer the rep has not edited
    /// here takes the latest value (a teammate's answer shows); an edited one keeps the rep's text.
    /// The baseline moves either way, so only the rep's own edits count as changes on Save.
    static func absorb(answers latest: [UUID: String], into values: inout [UUID: String], baseline: inout [UUID: String]) {
        for id in Set(latest.keys).union(baseline.keys) where (values[id] ?? "") == (baseline[id] ?? "") {
            values[id] = latest[id]
        }
        baseline = latest
    }

    /// Write what the rep changed on this screen to the record, marking exactly those fields dirty
    /// so the PATCH carries only them: a teammate's concurrent edits, a late extraction, and any
    /// server-written value in other fields survive. `hotFlag` is nil and `answers` empty when the
    /// rep left them alone. Save also completes review. With no change, nothing is marked and no
    /// PATCH is queued. (`markDirty` queues it; it waits for a server id when the ingest is pending.)
    /// A stalled edit (a PATCH the server rejected keeps its fields dirty but stops retrying) is
    /// queued again by any Save, with no new field marked: that is how the rep retries it.
    static func commit(
        text edits: [LeadField: String?], hotFlag: Bool?, answers edited: [UUID: String],
        fields: [CustomFieldOut], to lead: LeadRecord
    ) {
        if !lead.dirtyFields.isEmpty, !lead.pendingEditSync {
            lead.pendingEditSync = true
            lead.lastError = nil
        }
        func set<T: Equatable>(_ field: LeadField, _ keyPath: ReferenceWritableKeyPath<LeadRecord, T>, _ value: T) {
            guard lead[keyPath: keyPath] != value else { return }
            lead[keyPath: keyPath] = value
            lead.markDirty(field)
        }
        for (field, keyPath) in textFields {
            if let value = edits[field] { set(field, keyPath, value) }
        }
        if let hotFlag { set(.hotFlag, \.hotFlag, hotFlag) }
        set(.needsReview, \.needsReview, false)
        // Event questions: the server replaces the answer set as a whole, so the set sent is the
        // record's current answers (the team's latest, as refreshed) with only the rep's edits
        // applied. An answer the rep did not touch keeps its stored value and type.
        let changedFields = fields.filter { edited[$0.id] != nil }
        guard !changedFields.isEmpty else { return }
        var answers = lead.customValues.filter { edited[$0.fieldId] == nil }
        for field in changedFields {
            let raw = edited[field.id]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            if !raw.isEmpty { answers.append(LeadCustomValueIn(fieldId: field.id, key: field.key, value: raw)) }
        }
        let before = Dictionary(lead.customValues.map { ($0.fieldId, $0) }, uniquingKeysWith: { a, _ in a })
        let after = Dictionary(answers.map { ($0.fieldId, $0) }, uniquingKeysWith: { a, _ in a })
        if after.mapValues({ $0.value?.displayString ?? "" }) != before.mapValues({ $0.value?.displayString ?? "" }) {
            lead.customValues = answers
            lead.markDirty(.customValues)
        }
    }

    /// The record's text fields the form edits, in form order.
    private static let textFields: [(field: LeadField, keyPath: ReferenceWritableKeyPath<LeadRecord, String?>)] = [
        (.firstName, \.firstName), (.lastName, \.lastName), (.company, \.company), (.jobTitle, \.jobTitle),
        (.email, \.email), (.phoneRaw, \.phoneRaw), (.country, \.country), (.notes, \.notes),
    ]

    private static func text(of lead: LeadRecord) -> [LeadField: String?] {
        Dictionary(uniqueKeysWithValues: textFields.map { ($0.field, lead[keyPath: $0.keyPath]) })
    }

    private static func answers(of lead: LeadRecord) -> [UUID: String] {
        Dictionary(lead.customValues.map { ($0.fieldId, $0.value?.displayString ?? "") }, uniquingKeysWith: { a, _ in a })
    }

    private func deleteLead() async {
        if let message = await sync.deleteLead(lead) {
            deleteError = message
        } else {
            dismiss()
        }
    }
}
