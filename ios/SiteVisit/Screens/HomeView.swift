import SwiftUI

struct HomeView: View {
    @Environment(OnSiteSession.self) private var session

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                header
                    .padding(.bottom, 16)

                // Appears while an appointment is running.
                Button { session.isOpen = true } label: {
                    OnSiteCard(started: session.started, openCount: session.openCount)
                }
                .buttonStyle(.plain)
                .padding(.bottom, session.lastHandoff == nil ? 22 : 10)

                if let handoff = session.lastHandoff {
                    Link(destination: handoff.url) {
                        HStack(spacing: 8) {
                            Image(systemName: "checkmark.circle.fill").foregroundStyle(Palette.green)
                            Text("\(handoff.project) is with the office · \(handoff.photos) photo\(handoff.photos == 1 ? "" : "s")")
                                .font(.geist(14, .medium))
                                .foregroundStyle(Palette.ink)
                                .lineLimit(1)
                            Spacer(minLength: 0)
                            Text("Open").font(.geist(14, .semibold)).foregroundStyle(Palette.blue)
                        }
                        .padding(.horizontal, 14)
                        .frame(minHeight: 44)
                        .card(radius: 14, shadow: false)
                    }
                    .padding(.bottom, 22)
                }

                SectionHeader(title: "Agenda", trailing: .all)
                    .padding(.bottom, 12)
                VStack(spacing: 8) {
                    AgendaCard(time: "10:00 – 10:30", title: "Travel to customer").mock()
                    NavigationLink(value: Route.project) {
                        AgendaCard(time: "10:30 – 14:00", title: "Site visit: heat pump + wallbox",
                                   subtitle: "CODE University · Berlin", now: true)
                    }
                    .buttonStyle(.plain)
                    AgendaCard(time: "14:00 – 17:00", title: "Paperwork & daily report").mock()
                }
                .padding(.bottom, 22)

                // Copied from the existing app and not working here: faded.
                Group {
                SectionHeader(title: "Tasks", trailing: .all)
                    .padding(.bottom, 12)
                TaskCard(title: "Upload installation photos", due: "Due today", project: "Smith residence")
                    .padding(.bottom, 22)

                SectionHeader(title: "Time tracking", trailing: .all)
                    .padding(.bottom, 12)
                VStack(spacing: 0) {
                    TimeRow(color: Palette.navy, title: "Office", range: "14:15 – 15:30", duration: "1h 15m")
                    Divider().overlay(Palette.line)
                    TimeRow(color: Palette.green, title: "Installation", range: "13:30 – 14:30", duration: "1h 0m")
                    Divider().overlay(Palette.line)
                    TimeRow(color: Palette.blue, title: "Travel time", range: "12:18 – 15:18", duration: "3h 0m")
                }
                .card()
                }
                .mock()
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 12)
            .padding(.bottom, Metrics.tabBarClearance + 60)
        }
        .background(Palette.bg)
    }

    private var header: some View {
        HStack(alignment: .center) {
            VStack(alignment: .leading, spacing: 0) {
                Text("Good morning,")
                    .font(.geist(21))
                    .foregroundStyle(Palette.muted)
                Text("Max")
                    .font(.geist(40, .bold))
                    .foregroundStyle(Palette.ink)
            }
            Spacer()
            InitialsAvatar(initials: "MD", size: 60, soft: true)
        }
    }
}

struct AgendaCard: View {
    let time: String
    let title: String
    var subtitle: String? = nil
    var now: Bool = false

    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            RoundedRectangle(cornerRadius: 2)
                .fill(Palette.blue)
                .frame(width: 3.5)
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) {
                    if now { NowBadge() }
                    Text(time)
                        .font(.geist(15))
                        .foregroundStyle(Palette.muted)
                }
                Text(title)
                    .font(.geist(18, .semibold))
                    .foregroundStyle(Palette.ink)
                if let subtitle {
                    Text(subtitle)
                        .font(.geist(14))
                        .foregroundStyle(Palette.muted)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
        .fixedSize(horizontal: false, vertical: true)
        .card(radius: 18)
    }
}

struct TaskCard: View {
    let title: String
    let due: String
    let project: String
    var checked: Bool = false

    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            CheckBox(checked: checked, size: 24)
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 5) {
                Text(title)
                    .font(.geist(17, .semibold))
                    .foregroundStyle(Palette.ink)
                    .strikethrough(checked, color: Palette.muted)
                (Text(due).foregroundStyle(Palette.blue).font(.geist(14, .medium))
                    + Text(" · \(project)").foregroundStyle(Palette.muted).font(.geist(14)))
            }
            Spacer(minLength: 0)
        }
        .padding(16)
        .card(radius: 18)
    }
}

struct TimeRow: View {
    let color: Color
    let title: String
    let range: String
    let duration: String

    var body: some View {
        HStack(spacing: 14) {
            Circle().fill(color).frame(width: 9, height: 9)
            VStack(alignment: .leading, spacing: 3) {
                Text(title).font(.geist(17, .medium)).foregroundStyle(Palette.ink)
                Text(range).font(.geist(14)).foregroundStyle(Palette.muted)
            }
            Spacer()
            Text(duration).font(.geist(16, .semibold)).foregroundStyle(Palette.ink)
        }
        .padding(.horizontal, 18)
        .padding(.vertical, 13)
    }
}

#Preview { RootView() }
