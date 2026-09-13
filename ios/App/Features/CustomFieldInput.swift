import ScanmeKit
import SwiftUI

/// One event custom field rendered as the right control for its type. Values are stored as strings
/// (the backend's custom-value column is JSONB and accepts a string); booleans as "true"/"false",
/// multi-select as a comma-joined list.
struct CustomFieldInput: View {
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
            // An unanswered question differs from an explicit No, especially when required.
            Picker(labelText, selection: $value) {
                Text("Choose…").tag("")
                Text("Yes").tag("true")
                Text("No").tag("false")
            }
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
