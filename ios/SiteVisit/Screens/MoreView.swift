import SwiftUI

struct MoreView: View {
    @AppStorage("engineURL") private var engineURL = ""
    @State private var editingEngine = false
    @State private var draft = ""

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                Text("More")
                    .font(.geist(32, .bold))
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 16)

                HStack(spacing: 14) {
                    InitialsAvatar(initials: "MD", size: 52, soft: true)
                    VStack(alignment: .leading, spacing: 3) {
                        Text("Max Draper").font(.geist(18, .semibold)).foregroundStyle(Palette.ink)
                        Text("Installer · Birmingham team").font(.geist(14)).foregroundStyle(Palette.muted)
                    }
                    Spacer()
                }
                .padding(16)
                .card(radius: 18)
                .mock()
                .padding(.bottom, 14)

                HStack(spacing: 10) {
                    Image(systemName: "checkmark.icloud")
                        .font(.system(size: 15, weight: .semibold))
                    Text("All 6 items synced").font(.geist(15, .medium))
                    Spacer()
                }
                .foregroundStyle(Palette.green)
                .padding(.horizontal, 16)
                .frame(height: 48)
                .background(Palette.greenSoft, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                .mock()
                .padding(.bottom, 22)

                Group {
                Text("WORK").captionStyle().padding(.bottom, 10)
                group([
                    ("clock", "Time tracking", "5h 15m today"),
                    ("mic", "Voice memos", nil),
                    ("arkit", "View components in AR", nil),
                    ("square.dashed", "Room scan", nil),
                ])
                .padding(.bottom, 22)

                Text("APP").captionStyle().padding(.bottom, 10)
                group([
                    ("bell", "Push notifications", "On"),
                    ("wifi.slash", "Offline data", "128 MB"),
                    ("globe", "Language", "English"),
                    ("questionmark.circle", "Help", nil),
                ])
                .padding(.bottom, 22)
                }
                .mock()

                Text("ENGINE").captionStyle().padding(.bottom, 10)
                Button {
                    draft = engineURL.isEmpty ? Backend.defaultURL : engineURL
                    editingEngine = true
                } label: {
                    HStack(spacing: 14) {
                        Image(systemName: "server.rack")
                            .font(.system(size: 14, weight: .medium))
                            .foregroundStyle(Palette.ink)
                            .frame(width: 34, height: 34)
                            .background(Palette.fill, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                        VStack(alignment: .leading, spacing: 2) {
                            Text("Address").font(.geist(16, .medium)).foregroundStyle(Palette.ink)
                            Text(Backend.baseURL.host ?? Backend.defaultURL)
                                .font(.geist(13))
                                .foregroundStyle(Palette.muted)
                                .lineLimit(1)
                        }
                        Spacer()
                        Image(systemName: "chevron.right")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(Palette.faint)
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 11)
                    .card(radius: 18)
                }
                .buttonStyle(.plain)
                .padding(.bottom, 22)
                .alert("Engine address", isPresented: $editingEngine) {
                    TextField("https://…", text: $draft)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    Button("Save") { engineURL = draft.trimmingCharacters(in: .whitespaces) }
                    Button("Use the default") { engineURL = "" }
                    Button("Cancel", role: .cancel) {}
                } message: {
                    Text("Where photos and audio are sent to be checked.")
                }

                Text("Sign out")
                    .font(.geist(16, .medium))
                    .foregroundStyle(Palette.redDark)
                    .frame(maxWidth: .infinity)
                    .frame(height: 50)
                    .card(radius: 14)
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 12)
            .padding(.bottom, Metrics.tabBarClearance)
        }
        .background(Palette.bg)
    }

    private func group(_ rows: [(String, String, String?)]) -> some View {
        VStack(spacing: 0) {
            ForEach(rows.indices, id: \.self) { i in
                HStack(spacing: 14) {
                    Image(systemName: rows[i].0)
                        .font(.system(size: 15, weight: .medium))
                        .foregroundStyle(Palette.ink)
                        .frame(width: 34, height: 34)
                        .background(Palette.fill, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                    Text(rows[i].1).font(.geist(16, .medium)).foregroundStyle(Palette.ink)
                    Spacer()
                    if let value = rows[i].2 {
                        Text(value).font(.geist(14)).foregroundStyle(Palette.muted)
                    }
                    Image(systemName: "chevron.right")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(Palette.faint)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 11)
                if i < rows.count - 1 {
                    Divider().overlay(Palette.line).padding(.leading, 62)
                }
            }
        }
        .card(radius: 18)
    }
}

#Preview { MoreView() }
