import SwiftUI

/// "Job site documentation": files, tasks, checklist and notes of one project.
struct DocumentationView: View {
    @State private var tasks: [(String, Bool)] = [
        ("Install mounting rails", true),
        ("Connect inverter", false),
        ("Test battery storage", false),
    ]
    private let options = ["Roof in good condition", "Minor repairs needed", "Major repairs needed"]
    @State private var selectedOption = 0
    @State private var showNote = UserDefaults.standard.string(forKey: "sheet") == "note"
    @State private var showPhoto = UserDefaults.standard.string(forKey: "sheet") == "photo"

    var body: some View {
        DetailScreen(title: "CODE University") {
            VStack(alignment: .leading, spacing: 0) {
                Text("Documentation")
                    .font(.geist(28, .bold))
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 18)

                // Files
                SectionHeader(title: "Files", trailing: .more, size: 18)
                    .padding(.bottom, 10)
                VStack(alignment: .leading, spacing: 12) {
                    fileRow(.rail, "Mounting rail close-up.jpg")
                    fileRow(.roof, "Roof overview south.jpg")
                    HStack(spacing: 12) {
                        Image(systemName: "plus")
                            .font(.system(size: 15, weight: .medium))
                            .frame(width: 36, height: 36)
                            .background(Palette.blueSoft, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                        Text("Add photo").font(.geist(17, .semibold))
                        Spacer()
                    }
                    .foregroundStyle(Palette.blue)
                    .padding(8)
                    .dashedBorder(radius: 14)
                }
                .padding(.bottom, 24)

                // Tasks
                SectionHeader(title: "Tasks", trailing: .more, size: 18)
                    .padding(.bottom, 12)
                VStack(alignment: .leading, spacing: 14) {
                    ForEach(tasks.indices, id: \.self) { i in
                        HStack(spacing: 14) {
                            CheckBox(checked: tasks[i].1)
                            Text(tasks[i].0)
                                .font(.geist(16))
                                .foregroundStyle(tasks[i].1 ? Palette.faint : Palette.ink)
                                .strikethrough(tasks[i].1, color: Palette.faint)
                            Spacer(minLength: 0)
                        }
                        .contentShape(Rectangle())
                        .onTapGesture { tasks[i].1.toggle() }
                    }
                }
                .padding(.bottom, 24)

                // Checklist
                SectionHeader(title: "Checklist", required: true, trailing: .more, size: 18)
                    .padding(.bottom, 12)
                VStack(alignment: .leading, spacing: 14) {
                    ForEach(options.indices, id: \.self) { i in
                        HStack(spacing: 14) {
                            RadioDot(selected: i == selectedOption)
                            Text(options[i]).font(.geist(16)).foregroundStyle(Palette.ink)
                            Spacer(minLength: 0)
                        }
                        .contentShape(Rectangle())
                        .onTapGesture { selectedOption = i }
                    }
                }
                .padding(.bottom, 24)

                // Notes
                Button { showNote = true } label: {
                    SectionHeader(title: "Notes", trailing: .more, size: 18)
                }
                .buttonStyle(.plain)
                .padding(.bottom, 12)
                VStack(spacing: 10) {
                    NoteBubble(text: "South roof done, 24 modules mounted. Inverter goes in tomorrow.",
                               stamp: "19/03/2026, 15:10", initials: "SO", color: Palette.blue)
                        .frame(maxWidth: .infinity, alignment: .trailing)
                    NoteBubble(text: "Scaffolding up, two cracked tiles replaced.",
                               stamp: "18/03/2026, 13:18", initials: "MT", color: Palette.green)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }
        .sheet(isPresented: $showNote) {
            NoteSheet()
                .presentationDetents([.large])
                .presentationDragIndicator(.visible)
                .presentationCornerRadius(24)
        }
        .fullScreenCover(isPresented: $showPhoto) {
            PhotoMarkupView()
        }
    }

    private func fileRow(_ kind: PhotoPlaceholder.Kind, _ name: String) -> some View {
        Button { showPhoto = true } label: {
            HStack(spacing: 16) {
                PhotoThumb(kind: kind, size: 46, radius: 11)
                Text(name).font(.geist(16)).foregroundStyle(Palette.ink)
                Spacer(minLength: 0)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

struct NoteBubble: View {
    let text: String
    let stamp: String
    let initials: String
    let color: Color

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(text)
                .font(.geist(15))
                .foregroundStyle(Palette.ink)
                .fixedSize(horizontal: false, vertical: true)
            HStack(alignment: .bottom) {
                Text(stamp).font(.geist(13)).foregroundStyle(Palette.muted)
                Spacer(minLength: 16)
                InitialsAvatar(initials: initials, color: color, size: 26)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .frame(maxWidth: 280, alignment: .leading)
        .background(Palette.fill, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
    }
}

// MARK: - "Add note" sheet with a voice memo

struct NoteSheet: View {
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Add note")
                .font(.geist(24, .semibold))
                .foregroundStyle(Palette.ink)
                .padding(.top, 30)
                .padding(.bottom, 16)

            VStack(alignment: .leading, spacing: 14) {
                HStack(spacing: 22) {
                    Image(systemName: "bold")
                    Image(systemName: "italic")
                    Image(systemName: "paintbrush.pointed")
                    Image(systemName: "list.bullet")
                    Image(systemName: "link")
                }
                .font(.system(size: 15, weight: .medium))
                .foregroundStyle(Color(hex: 0xC4C4CA))
                Text("Write your note…")
                    .font(.geist(16))
                    .foregroundStyle(Palette.faint)
                Spacer(minLength: 0)
            }
            .padding(14)
            .frame(maxWidth: .infinity, alignment: .leading)
            .frame(height: 118)
            .card(radius: 12, shadow: false)
            .padding(.bottom, 14)

            RecordingCard(label: "Recording…", time: "0:21")
                .padding(.bottom, 12)

            VoiceMemoCard()

            Spacer(minLength: 16)

            Divider().overlay(Palette.line).padding(.bottom, 14)
            HStack(spacing: 12) {
                Button { dismiss() } label: {
                    Text("Cancel")
                        .font(.geist(16, .medium))
                        .foregroundStyle(Palette.ink)
                        .frame(maxWidth: .infinity)
                        .frame(height: 48)
                        .card(radius: 12)
                }
                .buttonStyle(.plain)
                Text("Add note")
                    .font(.geist(16, .medium))
                    .foregroundStyle(Palette.faint)
                    .frame(maxWidth: .infinity)
                    .frame(height: 48)
                    .background(Palette.fill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            }
        }
        .padding(.horizontal, Metrics.screenPadding)
        .padding(.bottom, 12)
        .background(Palette.bg)
    }
}

struct VoiceMemoCard: View {
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                InitialsAvatar(initials: "SO", color: Palette.teal, size: 30)
                Text("Sam Okafor").font(.geist(17, .medium)).foregroundStyle(Palette.ink)
                Spacer()
                Text("19/03/2026, 15:44").font(.geist(13)).foregroundStyle(Palette.faint)
            }
            HStack(spacing: 12) {
                Image(systemName: "play.fill")
                    .font(.system(size: 11))
                    .foregroundStyle(.white)
                    .frame(width: 30, height: 30)
                    .background(Palette.muted, in: Circle())
                Capsule().fill(Palette.fillStrong).frame(height: 4)
                Text("1:34").font(.geist(14)).foregroundStyle(Palette.muted)
            }
            Text("The customer is also interested in adding a battery later. And we mentioned the 10% discount if he signs before Friday.")
                .font(.geist(15).italic())
                .foregroundStyle(Palette.ink)
                .fixedSize(horizontal: false, vertical: true)
            Text("Transcribed with AI").font(.geist(12)).foregroundStyle(Palette.muted)
        }
        .padding(16)
        .card()
    }
}

// MARK: - Photo viewer with markup tools

struct PhotoMarkupView: View {
    @Environment(\.dismiss) private var dismiss
    private let colors: [Color] = [Color(hex: 0xFF1A1A), Color(hex: 0x1F1FFF), Color(hex: 0xFFB800)]

    var body: some View {
        ZStack {
            PhotoPlaceholder(kind: .house).ignoresSafeArea()

            GeometryReader { geo in
                let w = geo.size.width, h = geo.size.height
                // Hand-drawn mark
                Path { p in
                    p.move(to: CGPoint(x: w * 0.36, y: h * 0.47))
                    p.addQuadCurve(to: CGPoint(x: w * 0.62, y: h * 0.50), control: CGPoint(x: w * 0.5, y: h * 0.44))
                    p.addLine(to: CGPoint(x: w * 0.64, y: h * 0.62))
                    p.addLine(to: CGPoint(x: w * 0.45, y: h * 0.69))
                    p.addLine(to: CGPoint(x: w * 0.35, y: h * 0.64))
                    p.addLine(to: CGPoint(x: w * 0.36, y: h * 0.47))
                    p.move(to: CGPoint(x: w * 0.48, y: h * 0.56))
                    p.addLine(to: CGPoint(x: w * 0.58, y: h * 0.53))
                    p.move(to: CGPoint(x: w * 0.47, y: h * 0.60))
                    p.addLine(to: CGPoint(x: w * 0.59, y: h * 0.56))
                    p.move(to: CGPoint(x: w * 0.47, y: h * 0.64))
                    p.addLine(to: CGPoint(x: w * 0.60, y: h * 0.60))
                }
                .stroke(Color(hex: 0x1F1FFF), style: StrokeStyle(lineWidth: 4, lineCap: .round, lineJoin: .round))

                Text("To confirm")
                    .font(.geist(13, .medium))
                    .foregroundStyle(.white)
                    .padding(.horizontal, 13)
                    .padding(.vertical, 7)
                    .background(Palette.slateBlue, in: Capsule())
                    .position(x: w * 0.22, y: h * 0.585)
            }

            VStack(spacing: 14) {
                HStack(spacing: 10) {
                    roundButton("xmark") { dismiss() }
                    Spacer()
                    roundButton("arrow.uturn.backward") {}
                    roundButton("arrow.uturn.forward") {}.opacity(0.6)
                    roundButton("checkmark") { dismiss() }
                }

                HStack(spacing: 12) {
                    Image(systemName: "pencil")
                        .font(.system(size: 18, weight: .bold))
                        .foregroundStyle(.white)
                        .frame(width: 46, height: 46)
                        .background(Color.black, in: Circle())
                    HStack(spacing: 14) {
                        ForEach(colors.indices, id: \.self) { i in
                            Circle()
                                .fill(colors[i])
                                .frame(width: 26, height: 26)
                                .overlay(Circle().strokeBorder(.white, lineWidth: i == 1 ? 2 : 0))
                        }
                        Rectangle().fill(.white.opacity(0.3)).frame(width: 1, height: 22)
                        Circle().fill(.black).frame(width: 26, height: 26)
                        Capsule().fill(Color(hex: 0x8C8CFF)).frame(width: 18, height: 2)
                        Capsule().fill(Color(hex: 0x1F1FFF)).frame(width: 18, height: 4)
                            .padding(7)
                            .background(.white.opacity(0.25), in: Circle())
                        Capsule().fill(Color(hex: 0x1F1FFF)).frame(width: 16, height: 7)
                    }
                    .padding(.horizontal, 14)
                    .frame(height: 46)
                    .background(.black.opacity(0.45), in: Capsule())
                    .fixedSize()
                    Spacer(minLength: 0)
                }

                Spacer()

                HStack(spacing: 12) {
                    roundButton("arrow.left") { dismiss() }
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 6) {
                            tag("Bookmark", fg: Palette.ink, bg: Color(hex: 0xF5C542))
                            tag("Comments", fg: .white, bg: Palette.slateBlue)
                            tag("Warning", fg: .white, bg: Color(hex: 0xE5484D))
                            tag("Not approved", fg: .white, bg: .black)
                        }
                        .padding(6)
                    }
                    .background(.black.opacity(0.45), in: Capsule())
                    .clipShape(Capsule())
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 8)
        }
    }

    private func roundButton(_ icon: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon)
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(.white)
                .frame(width: 42, height: 42)
                .background(.black.opacity(0.5), in: Circle())
        }
        .buttonStyle(.plain)
    }

    private func tag(_ text: String, fg: Color, bg: Color) -> some View {
        Text(text)
            .font(.geist(12, .medium))
            .foregroundStyle(fg)
            .lineLimit(1)
            .fixedSize()
            .padding(.horizontal, 11)
            .padding(.vertical, 7)
            .background(bg, in: Capsule())
    }
}

#Preview { NavigationStack { DocumentationView() } }
