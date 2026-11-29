import SwiftUI

// Design tokens read from Reonic's product page CSS and App Store screenshots
// (see kb/sources/raw/reonic-app-store/README.md). Look only: no logo, no wordmark.

extension Color {
    init(hex: UInt32, alpha: Double = 1) {
        self.init(
            .sRGB,
            red: Double((hex >> 16) & 0xFF) / 255,
            green: Double((hex >> 8) & 0xFF) / 255,
            blue: Double(hex & 0xFF) / 255,
            opacity: alpha
        )
    }
}

enum Palette {
    // Text
    static let ink = Color(hex: 0x1B1D20)
    static let ink2 = Color(hex: 0x3F3F46)
    static let muted = Color(hex: 0x71717B)
    static let faint = Color(hex: 0xA1A1AA)

    // Surfaces
    static let bg = Color.white
    static let fill = Color(hex: 0xF4F4F5)
    static let fillStrong = Color(hex: 0xE4E4E7)
    static let line = Color(hex: 0xE4E4E7)

    // Accent
    static let blue = Color(hex: 0x1C71EF)
    static let blueSoft = Color(hex: 0xE6EFFD)
    static let navy = Color(hex: 0x071B71)
    static let indigo = Color(hex: 0x3B4FD8)
    static let indigoSoft = Color(hex: 0xE1E5FB)
    static let slateBlue = Color(hex: 0x4A5685)

    // Status
    static let green = Color(hex: 0x1EA34A)
    static let greenSoft = Color(hex: 0xE6F6EA)
    static let red = Color(hex: 0xE93F25)
    static let redDark = Color(hex: 0xC22417)
    static let redSoft = Color(hex: 0xFDEAE7)
    static let amber = Color(hex: 0xFFC043)
    static let amberInk = Color(hex: 0xA97F15)
    static let amberSoft = Color(hex: 0xFFF6E3)
    static let teal = Color(hex: 0x0F9B8E)
    static let purple = Color(hex: 0x8B5CF6)
}

extension Font {
    /// Geist, the typeface of Reonic's product pages (SIL Open Font License).
    static func geist(_ size: CGFloat, _ weight: Font.Weight = .regular) -> Font {
        let name: String
        switch weight {
        case .bold, .heavy, .black: name = "Geist-Bold"
        case .semibold: name = "Geist-SemiBold"
        case .medium: name = "Geist-Medium"
        default: name = "Geist-Regular"
        }
        return .custom(name, size: size)
    }
}

enum Metrics {
    static let screenPadding: CGFloat = 20
    static let cardRadius: CGFloat = 16
    static let tabBarClearance: CGFloat = 30
}

struct CardStyle: ViewModifier {
    var radius: CGFloat = Metrics.cardRadius
    var fill: Color = Palette.bg
    var shadow: Bool = true

    func body(content: Content) -> some View {
        content
            .background(fill)
            .clipShape(RoundedRectangle(cornerRadius: radius, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: radius, style: .continuous)
                    .strokeBorder(Palette.line, lineWidth: 1)
            )
            .shadow(color: .black.opacity(shadow ? 0.04 : 0), radius: 6, y: 2)
    }
}

extension View {
    func card(radius: CGFloat = Metrics.cardRadius, fill: Color = Palette.bg, shadow: Bool = true) -> some View {
        modifier(CardStyle(radius: radius, fill: fill, shadow: shadow))
    }

    /// Small uppercase caption used above groups ("PLANS", "WORKBOOK").
    func captionStyle() -> some View {
        self.font(.geist(12, .medium))
            .tracking(0.8)
            .foregroundStyle(Palette.faint)
    }
}
