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
            YesNoInput(label: labelText, value: $value)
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

/// A yes/no question as two buttons, not a "Choose…" menu: one tap answers it. Unanswered stays
/// distinct from an explicit No (it matters when the question is required); tapping the chosen
/// answer again clears it. The buttons stack under the label at large text sizes.
private struct YesNoInput: View {
    let label: String
    @Binding var value: String
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    var body: some View {
        let layout = dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: Theme.Spacing.sm))
            : AnyLayout(HStackLayout(spacing: Theme.Spacing.sm))
        layout {
            Text(label)
                .fixedSize(horizontal: false, vertical: true)
            if !dynamicTypeSize.isAccessibilitySize { Spacer(minLength: Theme.Spacing.sm) }
            HStack(spacing: Theme.Spacing.sm) {
                choice("Yes", "true")
                choice("No", "false")
            }
        }
        .padding(.vertical, Theme.Spacing.xxs)
        // Its own container, so the field identifier the caller sets does not replace the buttons'.
        .accessibilityElement(children: .contain)
    }

    @ViewBuilder
    private func choice(_ title: String, _ raw: String) -> some View {
        let selected = value == raw
        let button = Button(title) { value = selected ? "" : raw }
            .controlSize(.regular)
            .buttonBorderShape(.capsule)
            .accessibilityLabel("\(label): \(title)")
            .accessibilityAddTraits(selected ? .isSelected : [])
            .accessibilityHint(selected ? "Tap again to clear the answer" : "")
            .accessibilityIdentifier("custom.answer.\(title.lowercased())")
        if selected {
            button.buttonStyle(.borderedProminent).tint(Theme.Palette.accentFill)
                .foregroundStyle(Theme.Palette.onAccent)
        } else {
            button.buttonStyle(.bordered).tint(.gray).foregroundStyle(Color.primary)
        }
    }
}
