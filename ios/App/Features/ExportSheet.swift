import ScanmeKit
import SwiftData
import SwiftUI

/// The end-of-event handoff for admins: fetch the export, hand it to the share sheet, and remove
/// the file the moment the sheet is gone. The CSV is the Marketo template and skips leads without
/// an email; the footer says how many that is before the admin exports.
struct ExportSheet: View {
    let event: EventOut

    @Environment(AppEnvironment.self) private var env
    @Environment(\.dismiss) private var dismiss
    @Query private var leads: [LeadRecord]
    @State private var format: ExportFormat = .csv
    @State private var model = ExportModel()
    @State private var prepareTask: Task<Void, Never>?

    init(event: EventOut) {
        self.event = event
        let id = event.id
        _leads = Query(filter: #Predicate<LeadRecord> { $0.eventID == id })
    }

    private var withEmail: Int {
        leads.filter { !($0.email ?? "").trimmingCharacters(in: .whitespaces).isEmpty }.count
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Picker("Format", selection: $format) {
                        ForEach(ExportFormat.allCases) { Text($0.title).tag($0) }
                    }
                    .pickerStyle(.inline)
                    .labelsHidden()
                    .disabled(model.isBusy)  // the file being prepared is for the format shown
                    .accessibilityIdentifier("export.format")
                } footer: {
                    Text(footer)
                        .accessibilityIdentifier("export.footer")
                }
                Section {
                    if let url = model.fileURL {
                        ShareLink(item: url, preview: SharePreview(url.lastPathComponent)) {
                            Label("Share \(url.lastPathComponent)", systemImage: "square.and.arrow.up")
                        }
                        .accessibilityIdentifier("export.share")
                    } else {
                        Button {
                            prepareTask = Task { await model.prepare(event: event, format: format, api: env.api) }
                        } label: {
                            Label("Prepare export", systemImage: "arrow.down.doc")
                        }
                        .disabled(model.isBusy)
                        .accessibilityIdentifier("export.prepare")
                    }
                } footer: {
                    Text("The file is removed from this phone when you close this screen. Anything you shared it to keeps its own copy.")
                }
                if let message = model.errorMessage {
                    Section {
                        Text(message)
                            .font(Theme.Typography.secondary)
                            .foregroundStyle(Theme.Palette.error)
                            .accessibilityIdentifier("export.error")
                    }
                }
            }
            .navigationTitle("Export leads")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .overlay { if model.isBusy { ProgressView().controlSize(.large) } }
            .onChange(of: format) { _, _ in model.reset() }  // a different format is a different file
            .onDisappear {
                prepareTask?.cancel()  // a slow prepare must not write a file after the screen is gone
                ExportFiles.removeAll()
            }
        }
    }

    private var footer: String {
        switch format {
        case .csv:
            "Only leads with an email address: \(withEmail) of \(leads.count) on this phone."
        case .json:
            format.detail
        }
    }
}

@MainActor
@Observable
final class ExportModel {
    var fileURL: URL?
    var isBusy = false
    var errorMessage: String?

    func prepare(event: EventOut, format: ExportFormat, api: any ScanmeAPI) async {
        isBusy = true
        errorMessage = nil
        defer { isBusy = false }
        do {
            let data = try await api.exportLeads(eventId: event.id, format: format)
            guard !Task.isCancelled else { return }  // the screen closed while downloading
            ExportFiles.removeAll()
            fileURL = try ExportFiles.write(data, named: Export.filename(eventName: event.name, format: format))
        } catch let e as APIError {
            errorMessage = e.status == 403 ? "Only admins can export leads." : e.message
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func reset() {
        fileURL = nil
        ExportFiles.removeAll()
    }
}
