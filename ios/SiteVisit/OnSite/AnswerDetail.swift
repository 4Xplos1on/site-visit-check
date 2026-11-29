import SwiftUI
import PhotosUI

/// One answer of the checklist, opened: where it came from (the photo with its box, or the words
/// with their time) and the way to correct it. The rep's own word beats the engine's reading.
struct AnswerDetailSheet: View {
    let rowID: String

    @Environment(OnSiteSession.self) private var session
    @Environment(\.dismiss) private var dismiss
    @State private var text = ""
    @State private var picked: Set<String> = []
    @State private var loaded = false
    @State private var pickedPhoto: PhotosPickerItem?

    private var row: AnswerRow? { session.sections.flatMap(\.rows).first { $0.id == rowID } }

    var body: some View {
        ScrollView {
            if let row {
                VStack(alignment: .leading, spacing: 18) {
                    header(row)
                    evidence(row)
                    correction(row)
                }
                .padding(.horizontal, Metrics.screenPadding)
                .padding(.top, 30)
                .padding(.bottom, 24)
            } else {
                Text("This answer is no longer on the checklist.")
                    .font(.geist(15))
                    .foregroundStyle(Palette.muted)
                    .padding(Metrics.screenPadding)
            }
        }
        .background(Palette.bg)
        .onAppear {
            guard !loaded, let row else { return }
            loaded = true
            picked = Set(row.chosen)
            text = row.kind == .text ? (row.chosen.first ?? "") : ""
        }
    }

    // MARK: What it says now

    private func header(_ row: AnswerRow) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(row.title)
                .font(.geist(22, .bold))
                .foregroundStyle(Palette.ink)
                .fixedSize(horizontal: false, vertical: true)
            if let value = row.value {
                Text(value)
                    .font(.geist(16))
                    .foregroundStyle(Palette.ink)
                    .fixedSize(horizontal: false, vertical: true)
            } else if row.status == .missing {
                Text(row.kind == .photo ? "Not photographed yet." : "No answer yet.")
                    .font(.geist(15))
                    .foregroundStyle(Palette.muted)
            }
            saveState(row)
        }
    }

    @ViewBuilder
    private func saveState(_ row: AnswerRow) -> some View {
        switch row.edit {
        case .sending?:
            Label("Edited by you · saving", systemImage: "pencil")
                .font(.geist(13, .medium))
                .foregroundStyle(Palette.blue)
        case .failed?:
            Button {
                session.correct(row.id, to: row.chosen, asList: row.kind == .choices)
            } label: {
                Label("Not saved. Tap to send it again.", systemImage: "exclamationmark.triangle")
                    .font(.geist(13, .medium))
                    .foregroundStyle(Palette.redDark)
            }
            .buttonStyle(.plain)
        case nil:
            if row.editedByRep {
                Label("Edited by you", systemImage: "pencil")
                    .font(.geist(13, .medium))
                    .foregroundStyle(Palette.blue)
            }
        }
    }

    // MARK: Where it came from

    @ViewBuilder
    private func evidence(_ row: AnswerRow) -> some View {
        if let shot = session.shot(row.shotID), shot.image != nil {
            VStack(alignment: .leading, spacing: 8) {
                Text("FROM THIS PHOTO · \(shot.time)").captionStyle()
                BoxedPhoto(image: shot.image, boxes: shot.boxes)
                    .frame(maxWidth: .infinity)
                    .frame(height: 260)
                Text(shot.headline)
                    .font(.geist(15, .semibold))
                    .foregroundStyle(Palette.ink)
                    .fixedSize(horizontal: false, vertical: true)
                if !shot.reason.isEmpty {
                    Text(shot.reason)
                        .font(.geist(14))
                        .foregroundStyle(Palette.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        } else if let quote = row.quote {
            VStack(alignment: .leading, spacing: 8) {
                Text((row.source ?? "Said").uppercased()).captionStyle()
                Text("\u{201C}\(quote)\u{201D}")
                    .font(.geist(16))
                    .lineSpacing(3)
                    .foregroundStyle(Palette.ink)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(14)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .card(radius: 16, shadow: false)
            }
        } else if row.source == "Photo" {
            Text("From a photo of this visit that is no longer on this phone.")
                .font(.geist(14))
                .foregroundStyle(Palette.muted)
        }
    }

    // MARK: Correct it

    @ViewBuilder
    private func correction(_ row: AnswerRow) -> some View {
        switch row.kind {
        case .choice where !row.options.isEmpty:
            VStack(alignment: .leading, spacing: 8) {
                Text("YOUR ANSWER").captionStyle()
                VStack(spacing: 0) {
                    ForEach(Array(row.options.enumerated()), id: \.offset) { index, option in
                        Button {
                            session.correct(row.id, to: [option], asList: false)
                        } label: {
                            optionRow(option) { RadioDot(selected: row.chosen == [option], size: 20) }
                        }
                        .buttonStyle(.plain)
                        if index < row.options.count - 1 { Divider().overlay(Palette.line) }
                    }
                }
                .card(radius: 16, shadow: false)
            }
        case .choices where !row.options.isEmpty:
            VStack(alignment: .leading, spacing: 8) {
                Text("YOUR ANSWER · ALL THAT APPLY").captionStyle()
                VStack(spacing: 0) {
                    ForEach(Array(row.options.enumerated()), id: \.offset) { index, option in
                        Button {
                            if picked.contains(option) { picked.remove(option) } else { picked.insert(option) }
                        } label: {
                            optionRow(option) { CheckBox(checked: picked.contains(option), size: 20) }
                        }
                        .buttonStyle(.plain)
                        if index < row.options.count - 1 { Divider().overlay(Palette.line) }
                    }
                }
                .card(radius: 16, shadow: false)
                saveButton(enabled: picked != Set(row.chosen)) {
                    // Sent in the checklist's own order.
                    session.correct(row.id, to: row.options.filter { picked.contains($0) }, asList: true)
                }
            }
        case .text:
            VStack(alignment: .leading, spacing: 8) {
                Text("YOUR ANSWER").captionStyle()
                TextField("Type the answer", text: $text, axis: .vertical)
                    .font(.geist(16))
                    .lineLimit(2...6)
                    .padding(14)
                    .card(radius: 16, shadow: false)
                    .accessibilityLabel("Your answer")
                saveButton(enabled: !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && [text] != row.chosen) {
                    session.correct(row.id, to: [text.trimmingCharacters(in: .whitespacesAndNewlines)], asList: false)
                }
            }
        case .photo:
            // A photo line is answered with a photo: from the camera in on-site mode, or from the library here.
            VStack(alignment: .leading, spacing: 8) {
                Text(row.status == .missing ? "ADD THE PHOTO" : "REPLACE THE PHOTO").captionStyle()
                PhotosPicker(selection: $pickedPhoto, matching: .images) {
                    Label("Choose from your library", systemImage: "photo.on.rectangle")
                        .font(.geist(16, .semibold))
                        .foregroundStyle(.white)
                        .frame(maxWidth: .infinity)
                        .frame(height: 48)
                        .background(Palette.blue, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                }
                .buttonStyle(.plain)
                Text("It is checked like a photo from the camera, and the checklist files it where it belongs.")
                    .font(.geist(13))
                    .foregroundStyle(Palette.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .onChange(of: pickedPhoto) { _, item in
                guard let item else { return }
                Task {
                    if let data = try? await item.loadTransferable(type: Data.self), let image = UIImage(data: data) {
                        await MainActor.run {
                            session.addPhoto(image)
                            dismiss()
                        }
                    }
                    await MainActor.run { pickedPhoto = nil }
                }
            }
        default:
            EmptyView()
        }
    }

    private func optionRow<Mark: View>(_ option: String, @ViewBuilder mark: () -> Mark) -> some View {
        HStack(spacing: 12) {
            mark()
            Text(option)
                .font(.geist(15))
                .foregroundStyle(Palette.ink)
                .multilineTextAlignment(.leading)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
        .frame(minHeight: 48)
        .contentShape(Rectangle())
    }

    private func saveButton(enabled: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text("Save")
                .font(.geist(16, .semibold))
                .foregroundStyle(.white)
                .frame(maxWidth: .infinity)
                .frame(height: 48)
                .background(enabled ? Palette.blue : Palette.faint, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        }
        .buttonStyle(.plain)
        .disabled(!enabled)
    }
}
