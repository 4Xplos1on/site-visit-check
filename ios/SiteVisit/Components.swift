import SwiftUI

// MARK: - Section header ("Agenda        All →")

struct SectionHeader: View {
    enum Trailing { case none, all, more }

    let title: String
    var required: Bool = false
    var trailing: Trailing = .none
    var size: CGFloat = 20

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 0) {
            Text(title)
                .font(.geist(size, .semibold))
                .foregroundStyle(Palette.ink)
            if required {
                Text("*")
                    .font(.geist(size, .semibold))
                    .foregroundStyle(Palette.red)
            }
            Spacer()
            switch trailing {
            case .none:
                EmptyView()
            case .all:
                HStack(spacing: 4) {
                    Text("All").font(.geist(14))
                    Image(systemName: "arrow.right").font(.system(size: 13, weight: .regular))
                }
                .foregroundStyle(Palette.muted)
            case .more:
                Image(systemName: "ellipsis")
                    .font(.system(size: 16, weight: .semibold))
                    .foregroundStyle(Palette.ink)
            }
        }
    }
}

// MARK: - Chips

struct Chip: View {
    let text: String
    var fg: Color = Palette.muted
    var bg: Color = Palette.fill
    var icon: String? = nil
    var border: Color? = nil
    var size: CGFloat = 12

    var body: some View {
        HStack(spacing: 4) {
            if let icon {
                Image(systemName: icon).font(.system(size: size - 2, weight: .semibold))
            }
            Text(text).font(.geist(size, .medium))
        }
        .foregroundStyle(fg)
        .padding(.horizontal, 9)
        .padding(.vertical, 4)
        .background(bg, in: Capsule())
        .overlay(Capsule().strokeBorder(border ?? .clear, lineWidth: 1))
    }
}

/// "NOW" marker on the running appointment.
struct NowBadge: View {
    var onColor = false
    var body: some View {
        Text("NOW")
            .font(.geist(11, .bold))
            .tracking(0.6)
            .foregroundStyle(Palette.navy)
            .padding(.horizontal, 7)
            .padding(.vertical, 3)
            .background(onColor ? Color.white : Palette.blueSoft, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
    }
}

// MARK: - Checkbox and radio

struct CheckBox: View {
    enum Tone { case blue, black, green }
    let checked: Bool
    var tone: Tone = .blue
    var size: CGFloat = 22

    private var color: Color {
        switch tone {
        case .blue: return Palette.blue
        case .black: return Palette.ink
        case .green: return Palette.green
        }
    }

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: size * 0.27, style: .continuous)
                .fill(checked ? color : Color.white)
            RoundedRectangle(cornerRadius: size * 0.27, style: .continuous)
                .strokeBorder(checked ? color : Color(hex: 0xD4D4D8), lineWidth: 1.5)
            if checked {
                Image(systemName: "checkmark")
                    .font(.system(size: size * 0.5, weight: .bold))
                    .foregroundStyle(.white)
            }
        }
        .frame(width: size, height: size)
    }
}

struct RadioDot: View {
    let selected: Bool
    var size: CGFloat = 22

    var body: some View {
        ZStack {
            Circle().fill(Color.white)
            Circle().strokeBorder(selected ? Palette.blue : Color(hex: 0xD4D4D8), lineWidth: 1.5)
            if selected {
                Circle().fill(Palette.blue).frame(width: size * 0.5, height: size * 0.5)
            }
        }
        .frame(width: size, height: size)
    }
}

// MARK: - Avatar

struct InitialsAvatar: View {
    let initials: String
    var color: Color = Palette.blue
    var size: CGFloat = 28
    var soft: Bool = false

    var body: some View {
        Text(initials)
            .font(.geist(size * 0.38, .semibold))
            .foregroundStyle(soft ? Palette.amberInk : .white)
            .frame(width: size, height: size)
            .background(soft ? Color(hex: 0xFCEEC8) : color, in: Circle())
    }
}

// MARK: - Waveform

struct Waveform: View {
    var color: Color = Palette.indigo
    var bars: Int = 48
    var barWidth: CGFloat = 2.5
    var spacing: CGFloat = 2.5
    var seed: Double = 1

    private func height(_ i: Int) -> CGFloat {
        let x = Double(i)
        let v = abs(sin(x * 0.9 + seed) * 0.55 + sin(x * 0.37 + seed * 2.1) * 0.45)
        return CGFloat(0.22 + 0.78 * v)
    }

    var body: some View {
        GeometryReader { geo in
            let count = max(1, min(bars, Int(geo.size.width / (barWidth + spacing))))
            HStack(alignment: .center, spacing: spacing) {
                ForEach(0..<count, id: \.self) { i in
                    Capsule()
                        .fill(color.opacity(0.55 + 0.45 * Double(height(i))))
                        .frame(width: barWidth, height: max(3, geo.size.height * height(i)))
                }
            }
            .frame(width: geo.size.width, height: geo.size.height, alignment: .center)
        }
    }
}

// MARK: - Recording card ("● Recording…  2:39")

struct RecordingCard: View {
    var label: String = "Recording…"
    var time: String = "2:39"

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                Circle().fill(Palette.redDark).frame(width: 11, height: 11)
                Text(label).font(.geist(16, .semibold)).foregroundStyle(Palette.redDark)
                Spacer()
                Text(time).font(.geist(16, .semibold)).foregroundStyle(Palette.redDark)
            }
            Waveform(color: Color(hex: 0xF08A7B), bars: 64, seed: 3)
                .frame(height: 22)
        }
        .padding(16)
        .card()
    }
}

// MARK: - Dashed upload tile and "Add photo" row

struct DashedBorder: ViewModifier {
    var radius: CGFloat = 12
    func body(content: Content) -> some View {
        content.overlay(
            RoundedRectangle(cornerRadius: radius, style: .continuous)
                .strokeBorder(Color(hex: 0xD4D4D8), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
        )
    }
}

extension View {
    func dashedBorder(radius: CGFloat = 12) -> some View { modifier(DashedBorder(radius: radius)) }
}

struct UploadTile: View {
    var label: String = "Upload"
    var height: CGFloat = 92
    var body: some View {
        VStack(spacing: 8) {
            Image(systemName: "square.and.arrow.up")
                .font(.system(size: 18, weight: .regular))
            Text(label).font(.geist(12))
        }
        .foregroundStyle(Palette.muted)
        .frame(maxWidth: .infinity)
        .frame(height: height)
        .background(Color(hex: 0xFAFAFA), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .dashedBorder()
    }
}

// MARK: - Row with an icon tile, used for "Plans" and project shortcuts

struct IconRow: View {
    let icon: String
    let title: String
    var badge: String? = nil
    var filled: Bool = false

    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: icon)
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(filled ? .white : Palette.ink)
                .frame(width: 40, height: 40)
                .background(filled ? Color.white.opacity(0.16) : Palette.fill,
                            in: RoundedRectangle(cornerRadius: 11, style: .continuous))
            Text(title)
                .font(.geist(17, .semibold))
                .foregroundStyle(filled ? .white : Palette.ink)
            Spacer()
            if let badge {
                Text(badge)
                    .font(.geist(14, .medium))
                    .foregroundStyle(filled ? .white : Palette.ink)
                    .padding(.horizontal, 11)
                    .padding(.vertical, 5)
                    .background(filled ? Color.white.opacity(0.16) : Palette.fill, in: Capsule())
            }
            Image(systemName: "chevron.right")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(filled ? .white : Palette.muted)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 11)
        .card(radius: 18, fill: filled ? Palette.blue : Palette.bg)
    }
}

// MARK: - Pushed screens use the system navigation bar (glass back button and title on iOS 26)

extension View {
    /// A part of the copied app that does nothing here: shown faded and not tappable, so that only the parts that
    /// work (on-site mode, the checklist, customer and company info) invite a tap.
    func mock() -> some View {
        self.opacity(0.35).allowsHitTesting(false).accessibilityHidden(true)
    }
}

struct DetailScreen<Content: View>: View {
    let title: String
    @ViewBuilder var content: () -> Content

    var body: some View {
        ScrollView {
            content()
                .padding(.horizontal, Metrics.screenPadding)
                .padding(.top, 6)
                .padding(.bottom, 40)
        }
        .background(Palette.bg)
        .navigationTitle(title)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(.visible, for: .navigationBar)
        .toolbar(.hidden, for: .tabBar)
    }
}

// MARK: - Placeholder photos (drawn, so no third-party images live in the repo)

struct PhotoPlaceholder: View {
    enum Kind { case roof, rail, cabinet, cabinetCropped, roofClose, plate, inverter, house }
    let kind: Kind

    var body: some View {
        Canvas { ctx, size in
            let w = size.width, h = size.height
            let full = CGRect(origin: .zero, size: size)
            switch kind {
            case .roof:
                ctx.fill(Path(full), with: .linearGradient(
                    Gradient(colors: [Color(hex: 0x8DB9E6), Color(hex: 0xDCE9F6)]),
                    startPoint: .zero, endPoint: CGPoint(x: 0, y: h * 0.6)))
                var roof = Path()
                roof.move(to: CGPoint(x: 0, y: h * 0.42))
                roof.addLine(to: CGPoint(x: w, y: h * 0.26))
                roof.addLine(to: CGPoint(x: w, y: h))
                roof.addLine(to: CGPoint(x: 0, y: h))
                roof.closeSubpath()
                ctx.fill(roof, with: .linearGradient(
                    Gradient(colors: [Color(hex: 0x1D2C4F), Color(hex: 0x33466F)]),
                    startPoint: CGPoint(x: 0, y: h * 0.3), endPoint: CGPoint(x: w, y: h)))
                var grid = Path()
                for i in 1..<5 {
                    let x = w * CGFloat(i) / 5
                    grid.move(to: CGPoint(x: x, y: h * 0.42 - (h * 0.16) * CGFloat(i) / 5))
                    grid.addLine(to: CGPoint(x: x - w * 0.06, y: h))
                }
                for j in 1..<4 {
                    let t = CGFloat(j) / 4
                    grid.move(to: CGPoint(x: 0, y: h * 0.42 + (h * 0.58) * t))
                    grid.addLine(to: CGPoint(x: w, y: h * 0.26 + (h * 0.74) * t))
                }
                ctx.stroke(grid, with: .color(.white.opacity(0.35)), lineWidth: max(0.6, w / 160))
            case .rail:
                ctx.fill(Path(full), with: .linearGradient(
                    Gradient(colors: [Color(hex: 0xB5553A), Color(hex: 0x7E3423)]),
                    startPoint: .zero, endPoint: CGPoint(x: w, y: h)))
                var tiles = Path()
                for j in 1..<5 {
                    let y = h * CGFloat(j) / 5
                    tiles.move(to: CGPoint(x: 0, y: y))
                    tiles.addLine(to: CGPoint(x: w, y: y - h * 0.05))
                }
                ctx.stroke(tiles, with: .color(.black.opacity(0.22)), lineWidth: max(0.8, w / 90))
                let rail = CGRect(x: -w * 0.1, y: h * 0.38, width: w * 1.2, height: h * 0.2)
                ctx.fill(Path(rail), with: .linearGradient(
                    Gradient(colors: [Color(hex: 0xF1F3F5), Color(hex: 0xA9B0B8)]),
                    startPoint: CGPoint(x: 0, y: rail.minY), endPoint: CGPoint(x: 0, y: rail.maxY)))
                ctx.fill(Path(ellipseIn: CGRect(x: w * 0.44, y: h * 0.42, width: w * 0.12, height: w * 0.12)),
                         with: .color(Color(hex: 0x5C646C)))
            case .cabinet, .cabinetCropped, .roofClose, .plate:
                // On-site photos are only ever real ones (see SessionPhoto); nothing is drawn for them.
                ctx.fill(Path(full), with: .color(Palette.fillStrong))
            case .inverter:
                ctx.fill(Path(full), with: .color(Color(hex: 0xE4E2DD)))
                let a = CGRect(x: w * 0.1, y: h * 0.2, width: w * 0.36, height: h * 0.62)
                let b = CGRect(x: w * 0.54, y: h * 0.2, width: w * 0.36, height: h * 0.62)
                ctx.fill(Path(roundedRect: a, cornerRadius: w * 0.03), with: .color(.white))
                ctx.fill(Path(roundedRect: b, cornerRadius: w * 0.03), with: .color(.white))
                ctx.fill(Path(roundedRect: CGRect(x: w * 0.2, y: h * 0.32, width: w * 0.16, height: h * 0.08), cornerRadius: 2),
                         with: .color(Color(hex: 0x2B2E33)))
                ctx.fill(Path(roundedRect: CGRect(x: w * 0.64, y: h * 0.32, width: w * 0.16, height: h * 0.08), cornerRadius: 2),
                         with: .color(Color(hex: 0x2B2E33)))
            case .house:
                ctx.fill(Path(full), with: .linearGradient(
                    Gradient(colors: [Color(hex: 0xF4F3EE), Color(hex: 0xE2E0D8)]),
                    startPoint: .zero, endPoint: CGPoint(x: w, y: h * 0.6)))
                // shaded wall return
                ctx.fill(Path(CGRect(x: w * 0.62, y: 0, width: w * 0.38, height: h * 0.62)), with: .color(Color(hex: 0xD3D2CB)))
                // window
                let frame = CGRect(x: -w * 0.04, y: h * 0.2, width: w * 0.3, height: h * 0.32)
                ctx.fill(Path(frame), with: .color(Color(hex: 0x7A4526)))
                ctx.fill(Path(frame.insetBy(dx: w * 0.035, dy: w * 0.035)), with: .color(Color(hex: 0x4E6772)))
                // terrace
                ctx.fill(Path(CGRect(x: 0, y: h * 0.6, width: w, height: h * 0.1)), with: .color(Color(hex: 0xB9B6AE)))
                // railing
                var rail = Path()
                for i in 0..<7 {
                    let x = w * (0.74 + 0.04 * CGFloat(i))
                    rail.move(to: CGPoint(x: x, y: h * 0.47))
                    rail.addLine(to: CGPoint(x: x, y: h * 0.62))
                }
                ctx.stroke(rail, with: .color(Color(hex: 0x4A4D52)), lineWidth: w * 0.012)
                // grass
                ctx.fill(Path(CGRect(x: 0, y: h * 0.68, width: w, height: h * 0.32)), with: .linearGradient(
                    Gradient(colors: [Color(hex: 0x86B83A), Color(hex: 0x5E9A22)]),
                    startPoint: CGPoint(x: 0, y: h * 0.68), endPoint: CGPoint(x: 0, y: h)))
            }
        }
    }
}

struct PhotoThumb: View {
    let kind: PhotoPlaceholder.Kind
    var size: CGFloat = 44
    var radius: CGFloat = 10

    var body: some View {
        PhotoPlaceholder(kind: kind)
            .frame(width: size, height: size)
            .clipShape(RoundedRectangle(cornerRadius: radius, style: .continuous))
    }
}
