import SwiftUI

/// Country selector backed by the system's localized ISO region list (~250 entries) — a searchable
/// pushed list gives clean, consistent data without hardcoding a country table or forcing free-form
/// typing. An existing non-canonical value (e.g. an OCR'd "USA") is shown as-is and preserved until
/// the rep picks a replacement, so extraction data is never silently dropped.
///
/// Must be used inside a NavigationStack (both call sites — the manual entry form and the review
/// sheet — already provide one).
struct CountryField: View {
    let label: String
    @Binding var value: String

    var body: some View {
        NavigationLink {
            CountryPickerList(selection: $value)
        } label: {
            LabeledContent(label, value: value.isEmpty ? "—" : value)
        }
    }
}

private struct CountryPickerList: View {
    @Binding var selection: String
    @Environment(\.dismiss) private var dismiss
    @State private var query = ""

    var body: some View {
        List {
            if !selection.isEmpty {
                Button(role: .destructive) { pick("") } label: {
                    Label("Clear selection", systemImage: "xmark.circle")
                }
            }
            ForEach(filtered, id: \.self) { name in
                Button { pick(name) } label: {
                    HStack {
                        Text(name).foregroundStyle(.primary)
                        Spacer()
                        if name == selection {
                            Image(systemName: "checkmark").foregroundStyle(Theme.Palette.accent)
                        }
                    }
                }
            }
        }
        .listStyle(.plain)
        .searchable(text: $query, prompt: "Search countries")
        .navigationTitle("Country")
        .navigationBarTitleDisplayMode(.inline)
    }

    private func pick(_ name: String) {
        selection = name
        dismiss()
    }

    private var filtered: [String] {
        guard !query.isEmpty else { return CountryCatalog.names }
        return CountryCatalog.names.filter { $0.localizedCaseInsensitiveContains(query) }
    }
}

/// Country names from the system's ISO region table, computed once. Leaf regions only
/// (`subRegions` empty) so continents/subcontinents are excluded. Names come from a fixed en_US
/// locale, NOT `Locale.current`: the stored value is CRM data, and per-device localization would
/// fragment the same country into "Germany"/"Deutschland"/"Allemagne" across exports. English
/// canonical names also match what the server-side extraction prompt normalizes toward.
enum CountryCatalog {
    static let names: [String] = {
        let english = Locale(identifier: "en_US")
        return Locale.Region.isoRegions
            .filter { $0.subRegions.isEmpty }
            .compactMap { english.localizedString(forRegionCode: $0.identifier) }
            .sorted()
    }()
}
