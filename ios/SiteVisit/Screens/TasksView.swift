import SwiftUI

struct TasksView: View {
    private let filters = ["Open", "Due today", "Done"]
    @State private var filter = "Open"

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                Text("Tasks")
                    .font(.geist(32, .bold))
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 14)

                HStack(spacing: 8) {
                    ForEach(filters, id: \.self) { name in
                        let on = name == filter
                        Text(name)
                            .font(.geist(14, .medium))
                            .foregroundStyle(on ? .white : Palette.ink2)
                            .padding(.horizontal, 14)
                            .padding(.vertical, 8)
                            .background(on ? Palette.ink : Palette.fill, in: Capsule())
                            .onTapGesture { filter = name }
                    }
                }
                .padding(.bottom, 18)

                VStack(spacing: 10) {
                    TaskDetailCard(title: "Upload installation photos", date: "Due today", project: "Smith residence",
                                   initials: "CM", person: "Chris Mustermann", avatar: Palette.muted, priority: "High priority")
                    TaskDetailCard(title: "Connect inverter", date: "25 Mar 2026", project: "CODE University",
                                   initials: "SO", person: "Sam Okafor", avatar: Palette.blue, priority: nil)
                    TaskDetailCard(title: "Test battery storage", date: "25 Mar 2026", project: "CODE University",
                                   initials: "MT", person: "Mika Lee", avatar: Palette.green, priority: nil)
                    TaskDetailCard(title: "Install mounting rails", date: "19 Mar 2026", project: "CODE University",
                                   initials: "SO", person: "Sam Okafor", avatar: Palette.blue, priority: nil, done: true)
                }
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 12)
            .padding(.bottom, Metrics.tabBarClearance + 60)
        }
        .mock()   // the whole Tasks screen is a copy with nothing behind it
        .background(Palette.bg)
    }
}

struct TaskDetailCard: View {
    let title: String
    let date: String
    let project: String
    let initials: String
    let person: String
    let avatar: Color
    let priority: String?
    var done: Bool = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 12) {
                CheckBox(checked: done, size: 24)
                Text(title)
                    .font(.geist(17, .semibold))
                    .foregroundStyle(done ? Palette.muted : Palette.ink)
                    .strikethrough(done, color: Palette.muted)
                Spacer(minLength: 0)
            }
            HStack(spacing: 8) {
                Image(systemName: "calendar")
                    .font(.system(size: 13))
                    .foregroundStyle(Palette.muted)
                (Text(date).foregroundStyle(date == "Due today" ? Palette.blue : Palette.ink2).font(.geist(14, .medium))
                    + Text(" · \(project)").foregroundStyle(Palette.muted).font(.geist(14)))
            }
            HStack(spacing: 8) {
                InitialsAvatar(initials: initials, color: avatar, size: 24)
                Text(person)
                    .font(.geist(14))
                    .foregroundStyle(Palette.ink2)
                Spacer()
                if let priority {
                    Chip(text: priority, fg: Palette.redDark, bg: Palette.redSoft, border: Palette.red.opacity(0.35), size: 13)
                }
            }
        }
        .padding(16)
        .card(radius: 18)
    }
}

#Preview { TasksView() }
