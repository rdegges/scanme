import ScanmeKit
import SwiftData
import SwiftUI
import UIKit

/// Review + correct a captured/extracted lead (M1 §15). Edits are held in a local draft and only
/// applied to the on-device `LeadRecord` on Save (Back discards), so a half-typed correction never
/// leaks into the store. Save clears `needsReview` and queues a PATCH that the SyncService drains
/// (re-ingest would 422 on the idempotency key), so edits survive offline + retry.
struct LeadDetailView: View {
    let lead: LeadRecord

    @Environment(SyncService.self) private var sync
    @Environment(\.modelContext) private var context
    @Environment(\.dismiss) private var dismiss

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
    @State private var emailInvalid = false

    init(lead: LeadRecord) {
        self.lead = lead
        _firstName = State(initialValue: lead.firstName ?? "")
        _lastName = State(initialValue: lead.lastName ?? "")
        _company = State(initialValue: lead.company ?? "")
        _jobTitle = State(initialValue: lead.jobTitle ?? "")
        _email = State(initialValue: lead.email ?? "")
        _phone = State(initialValue: lead.phoneRaw ?? "")
        _country = State(initialValue: lead.country ?? "")
        _notes = State(initialValue: lead.notes ?? "")
        _hotFlag = State(initialValue: lead.hotFlag)
    }

    var body: some View {
        Form {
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
                TextField("First name", text: $firstName).textContentType(.givenName)
                    .accessibilityIdentifier("lead.firstName")
                TextField("Last name", text: $lastName).textContentType(.familyName)
                    .accessibilityIdentifier("lead.lastName")
                TextField("Company", text: $company).textContentType(.organizationName)
                    .accessibilityIdentifier("lead.company")
                TextField("Job title", text: $jobTitle).textContentType(.jobTitle)
                    .accessibilityIdentifier("lead.jobTitle")
            }

            Section("Contact") {
                TextField("Email", text: $email)
                    .keyboardType(.emailAddress)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .accessibilityIdentifier("lead.email")
                if emailInvalid {
                    Text("Enter a valid email, or clear it.")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(Theme.Palette.error)
                }
                TextField("Phone", text: $phone).keyboardType(.phonePad)
                    .accessibilityIdentifier("lead.phone")
                CountryField(label: "Country", value: $country).accessibilityIdentifier("lead.country")
            }

            Section("Notes") {
                TextField("Notes", text: $notes, axis: .vertical).lineLimit(3...6)
                    .accessibilityIdentifier("lead.notes")
            }

            Section {
                Toggle(isOn: $hotFlag) {
                    Label("Hot lead", systemImage: hotFlag ? "flame.fill" : "flame")
                }
                .tint(Theme.Palette.hot)
            }
        }
        .navigationTitle(displayName)
        .navigationBarTitleDisplayMode(.inline)
        .task {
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
        }
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button("Save", action: save).accessibilityIdentifier("lead.save")
            }
        }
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

    /// Catch obvious bad emails client-side so we don't queue a PATCH the server will 422 forever.
    private func looksLikeEmail(_ s: String) -> Bool {
        let parts = s.split(separator: "@", omittingEmptySubsequences: false)
        guard parts.count == 2, !parts[0].isEmpty else { return false }
        let domain = parts[1]
        return domain.contains(".") && !domain.hasSuffix(".") && !domain.hasPrefix(".")
    }

    private func save() {
        let trimmedEmail = email.trimmingCharacters(in: .whitespaces)
        if !trimmedEmail.isEmpty, !looksLikeEmail(trimmedEmail) {
            emailInvalid = true
            return
        }
        func clean(_ s: String) -> String? {
            let t = s.trimmingCharacters(in: .whitespaces)
            return t.isEmpty ? nil : t
        }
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
        // Queue the PATCH; it is a no-op until the lead has a server id (the pending ingest carries
        // these values), and sends only the dirty fields once it does.
        lead.pendingEditSync = true
        try? context.save()
        dismiss()
        Task { await sync.syncEdit(lead) }
    }
}
