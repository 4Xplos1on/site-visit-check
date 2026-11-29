import SwiftUI

/// The installation workbook: chosen variant, plans and the parts list.
struct WorkbookView: View {
    var body: some View {
        DetailScreen(title: "Workbook") {
            VStack(alignment: .leading, spacing: 0) {
                Text("VARIANT TO BE INSTALLED").captionStyle().padding(.bottom, 8)
                Text("Standard 6.08 kWp")
                    .font(.geist(22, .semibold))
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 12)

                HStack(spacing: 0) {
                    stat("sun.max.fill", "6.1", fg: Palette.amberInk, bg: Color(hex: 0xFDF0CC))
                    stat("battery.100percent", "10.0", fg: Color(hex: 0x188A3E), bg: Color(hex: 0xE1F3E6))
                    stat("bolt.fill", "22.0", fg: Palette.blue, bg: Color(hex: 0xE2ECFC))
                    stat("flame.fill", "12.0", fg: Palette.redDark, bg: Color(hex: 0xFCE4E0))
                }
                .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                .padding(.bottom, 22)

                Text("PLANS").captionStyle().padding(.bottom, 10)
                VStack(spacing: 10) {
                    IconRow(icon: "list.bullet.rectangle.portrait.fill", title: "Parts list", badge: "8")
                    IconRow(icon: "cube", title: "3D plan")
                    IconRow(icon: "point.3.connected.trianglepath.dotted", title: "Circuit diagram", filled: true)
                }
                .padding(.bottom, 24)

                Text("WORKBOOK").captionStyle().padding(.bottom, 10)

                groupHeader(icon: "sun.max.fill", fg: Palette.amberInk, bg: Color(hex: 0xFDF0CC),
                            title: "Solar system", value: "6.08 kWp")
                VStack(spacing: 0) {
                    part("16×", "Solar Module", "Standard · 380 Wp")
                    Divider().overlay(Palette.line)
                    part("2×", "blueplanet 3.0 – 20.0", "KACO New Energy · 3 kW")
                    Divider().overlay(Palette.line)
                    part("12×", "Optimiser", "Standard")
                }
                .card(radius: 18)
                .padding(.bottom, 20)

                groupHeader(icon: "battery.100percent", fg: Color(hex: 0x188A3E), bg: Color(hex: 0xE1F3E6),
                            title: "Battery", value: "10.0 kWh")
                VStack(spacing: 0) {
                    part("1×", "Battery storage", "Standard · 10 kWh")
                    Divider().overlay(Palette.line)
                    part("1×", "SH5.0RT 5kW", "Hybrid inverter · 2 MPP trackers")
                }
                .card(radius: 18)
            }
        }
    }

    private func stat(_ icon: String, _ value: String, fg: Color, bg: Color) -> some View {
        HStack(spacing: 7) {
            Image(systemName: icon).font(.system(size: 14, weight: .semibold))
            Text(value).font(.geist(17, .medium))
        }
        .foregroundStyle(fg)
        .frame(maxWidth: .infinity)
        .frame(height: 42)
        .background(bg)
    }

    private func groupHeader(icon: String, fg: Color, bg: Color, title: String, value: String) -> some View {
        HStack(spacing: 12) {
            Image(systemName: icon)
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(fg)
                .frame(width: 36, height: 36)
                .background(bg, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            Text(title).font(.geist(20, .semibold)).foregroundStyle(Palette.ink)
            Spacer()
            Text(value)
                .font(.geist(14, .medium))
                .foregroundStyle(Palette.ink)
                .padding(.horizontal, 12)
                .padding(.vertical, 6)
                .background(Palette.fill, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
        }
        .padding(.bottom, 12)
    }

    private func part(_ count: String, _ name: String, _ detail: String) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 8) {
                Text(count).font(.geist(17, .semibold))
                Text(name).font(.geist(17, .semibold)).lineLimit(1)
            }
            .foregroundStyle(Palette.ink)
            Text(detail).font(.geist(14)).foregroundStyle(Palette.muted)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
    }
}

#Preview { NavigationStack { WorkbookView() } }
