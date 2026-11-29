import SwiftUI

struct CalendarView: View {
    private let days: [(String, Int)] = [("Mo", 28), ("Tu", 29), ("We", 30), ("Th", 1), ("Fr", 2), ("Sa", 3), ("Su", 4)]
    @State private var selectedDay = 29

    private let firstHour = 10
    private let lastHour = 18
    private let hourHeight: CGFloat = 64

    var body: some View {
        VStack(spacing: 0) {
            topBar.mock()
            weekStrip.mock()
            Divider().overlay(Palette.line)
            ScrollView {
                timeline
                    .padding(.top, 14)
                    .padding(.bottom, Metrics.tabBarClearance + 60)
            }
        }
        .background(Palette.bg)
    }

    private var topBar: some View {
        HStack(spacing: 18) {
            Image(systemName: "line.3.horizontal")
                .font(.system(size: 20, weight: .medium))
                .foregroundStyle(Palette.ink)
            HStack(spacing: 6) {
                Text("Day").font(.geist(18))
                Image(systemName: "chevron.down").font(.system(size: 12, weight: .semibold))
            }
            .foregroundStyle(Palette.muted)
            Text("Sep 2026")
                .font(.geist(21, .semibold))
                .foregroundStyle(Palette.ink)
                .padding(.leading, 14)
            Spacer()
        }
        .padding(.horizontal, Metrics.screenPadding)
        .frame(height: 52)
    }

    private var weekStrip: some View {
        HStack(spacing: 0) {
            ForEach(days, id: \.1) { day in
                let selected = day.1 == selectedDay
                VStack(spacing: 8) {
                    Text(day.0)
                        .font(.geist(14))
                        .foregroundStyle(Palette.muted)
                    Text("\(day.1)")
                        .font(.geist(18, .medium))
                        .foregroundStyle(selected ? .white : Palette.ink)
                        .frame(width: 42, height: 42)
                        .background(selected ? Palette.blue : Palette.fill, in: Circle())
                }
                .frame(maxWidth: .infinity)
                .contentShape(Rectangle())
                .onTapGesture { selectedDay = day.1 }
            }
        }
        .padding(.horizontal, 12)
        .padding(.top, 4)
        .padding(.bottom, 12)
    }

    private func y(_ hour: Double) -> CGFloat {
        CGFloat(hour - Double(firstHour)) * hourHeight
    }

    private var timeline: some View {
        HStack(alignment: .top, spacing: 0) {
            // Hour labels
            ZStack(alignment: .topTrailing) {
                ForEach(firstHour...lastHour, id: \.self) { hour in
                    Text("\(hour):00")
                        .font(.geist(13))
                        .foregroundStyle(Palette.muted)
                        .offset(y: y(Double(hour)) - 8)
                }
            }
            .frame(width: 58, height: y(Double(lastHour)) + 20, alignment: .topTrailing)
            .padding(.trailing, 10)

            // Grid, events, now line
            ZStack(alignment: .topLeading) {
                ForEach(firstHour...lastHour, id: \.self) { hour in
                    Rectangle()
                        .fill(Palette.line)
                        .frame(height: 1)
                        .offset(y: y(Double(hour)))
                }
                Rectangle()
                    .fill(Palette.line)
                    .frame(width: 1, height: y(Double(lastHour)) + 20)

                NavigationLink(value: Route.project) {
                    EventBlock(time: "10:30 – 14:00", title: "Site visit: heat pump + wallbox",
                               subtitle: "CODE University · Berlin", now: true)
                }
                .buttonStyle(.plain)
                .frame(height: y(14) - y(10.5) - 4)
                .padding(.leading, 8)
                .offset(y: y(10.5) + 2)

                EventBlock(time: "14:00 – 14:30 · Travel to office", title: nil, compact: true, bar: Palette.muted)
                    .mock()
                    .frame(height: y(14.5) - y(14) - 4)
                    .padding(.leading, 8)
                    .offset(y: y(14) + 2)

                EventBlock(time: "14:30 – 17:00", title: "Paperwork & daily report", bar: Palette.navy)
                    .mock()
                    .frame(height: y(17) - y(14.5) - 4)
                    .padding(.leading, 8)
                    .offset(y: y(14.5) + 2)

                // Now line at 11:10
                HStack(spacing: 0) {
                    Circle().fill(Palette.red).frame(width: 9, height: 9)
                    Rectangle().fill(Palette.red).frame(height: 1.5)
                }
                .offset(x: -4, y: y(11.0 + 10.0 / 60.0) - 4.5)
            }
            .frame(height: y(Double(lastHour)) + 20, alignment: .top)
            .padding(.trailing, Metrics.screenPadding)
        }
    }
}

struct EventBlock: View {
    let time: String
    let title: String?
    var subtitle: String? = nil
    var now: Bool = false
    var compact: Bool = false
    var bar: Color = Palette.blue

    var body: some View {
        HStack(alignment: .top, spacing: 0) {
            Rectangle().fill(bar).frame(width: 3.5)
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 8) {
                    if now { NowBadge(onColor: true) }
                    Text(time)
                        .font(.geist(compact ? 14 : 13, compact ? .medium : .regular))
                        .foregroundStyle(compact ? Palette.ink : Palette.muted)
                }
                if let title {
                    Text(title)
                        .font(.geist(16, .semibold))
                        .foregroundStyle(Palette.ink)
                }
                if let subtitle {
                    Text(subtitle)
                        .font(.geist(13))
                        .foregroundStyle(Palette.muted)
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, compact ? 6 : 9)
            Spacer(minLength: 0)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .background(compact ? Color(hex: 0xEEF0FB) : Palette.indigoSoft)
        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
    }
}

#Preview { CalendarView() }
