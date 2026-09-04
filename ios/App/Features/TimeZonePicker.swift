import SwiftUI

/// A time zone chosen from a searchable list, instead of typing "America/Los_Angeles" by hand at a
/// booth. The device zone sits first because it is the answer nine times in ten.
struct TimeZonePicker: View {
    @Binding var selection: String

    var body: some View {
        NavigationLink {
            TimeZoneList(selection: $selection)
        } label: {
            LabeledContent("Time zone", value: TimeZoneList.display(selection))
        }
        .accessibilityIdentifier("timezone.picker")
    }
}

private struct TimeZoneList: View {
    @Binding var selection: String
    @Environment(\.dismiss) private var dismiss
    @State private var query = ""

    private var identifiers: [String] {
        // The device zone first, then UTC (not in the known list, but a common server choice),
        // then everything else; whatever is selected is always present, even an unknown name.
        let current = TimeZone.current.identifier
        var ordered = [current, "UTC"] + TimeZone.knownTimeZoneIdentifiers.filter { $0 != current && $0 != "UTC" }
        if !ordered.contains(selection) { ordered.insert(selection, at: 0) }
        let q = query.trimmingCharacters(in: .whitespaces)
        guard !q.isEmpty else { return ordered }
        return ordered.filter { Self.display($0).localizedCaseInsensitiveContains(q) || $0.localizedCaseInsensitiveContains(q) }
    }

    var body: some View {
        List(identifiers, id: \.self) { id in
            Button {
                selection = id
                dismiss()
            } label: {
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(Self.display(id))
                        Text(Self.offset(id))
                            .font(Theme.Typography.caption)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    if id == selection {
                        Image(systemName: "checkmark")
                            .foregroundStyle(Theme.Palette.accent)
                            .accessibilityLabel("Selected")
                    }
                }
            }
            .accessibilityIdentifier("timezone.\(id)")
        }
        .searchable(text: $query, prompt: "City or region")
        .navigationTitle("Time zone")
        .navigationBarTitleDisplayMode(.inline)
    }

    static func display(_ id: String) -> String {
        id.replacingOccurrences(of: "_", with: " ")
    }

    static func offset(_ id: String) -> String {
        guard let zone = TimeZone(identifier: id) else { return "" }
        let seconds = zone.secondsFromGMT()
        let sign = seconds < 0 ? "-" : "+"
        let hours = abs(seconds) / 3600, minutes = (abs(seconds) % 3600) / 60
        let abbreviation = zone.abbreviation().map { " \($0)" } ?? ""
        return String(format: "GMT%@%d:%02d%@", sign, hours, minutes, abbreviation)
    }
}
