import SwiftUI

@main
struct SiteVisitApp: App {
    var body: some Scene {
        WindowGroup {
            RootView()
                .preferredColorScheme(.light)
                .tint(Palette.blue)
        }
    }
}

enum AppTab: String, CaseIterable, Identifiable {
    case home, calendar, tasks, projects, more

    var id: String { rawValue }

    var title: String {
        switch self {
        case .home: return "Home"
        case .calendar: return "Calendar"
        case .tasks: return "Tasks"
        case .projects: return "Projects"
        case .more: return "More"
        }
    }

    var icon: String {
        switch self {
        case .home: return "house"
        case .calendar: return "calendar"
        case .tasks: return "doc.text"
        case .projects: return "list.bullet"
        case .more: return "ellipsis"
        }
    }
}

/// Every pushed screen.
enum Route: String, Hashable {
    case project
    case documentation
    case checklist
    case meeting
    case workbook
    case context
    case companyContext
}

struct RootView: View {
    @State private var tab: AppTab = .home
    @State private var paths: [AppTab: [Route]] = [:]
    @State private var session = OnSiteSession()

    /// Design review aid: `-tab calendar`, `-screen workbook` open a screen directly at launch.
    init() {
        let args = UserDefaults.standard
        let startTab = AppTab(rawValue: args.string(forKey: "tab") ?? "") ?? .home
        _tab = State(initialValue: startTab)
        if let route = Route(rawValue: args.string(forKey: "screen") ?? "") {
            _paths = State(initialValue: [startTab: route == .project ? [.project] : [.project, route]])
        }
    }

    private func path(_ tab: AppTab) -> Binding<[Route]> {
        Binding(
            get: { paths[tab] ?? [] },
            set: { paths[tab] = $0 }
        )
    }

    private var atRoot: Bool { (paths[tab] ?? []).isEmpty }

    var body: some View {
        // The system tab bar: Liquid Glass on iOS 26, the classic bar before that.
        TabView(selection: $tab) {
            ForEach(AppTab.allCases) { item in
                NavigationStack(path: path(item)) {
                    screen(item)
                        .toolbar(.hidden, for: .navigationBar)
                        .navigationDestination(for: Route.self) { route in
                            switch route {
                            case .project: ProjectView()
                            case .documentation: DocumentationView()
                            case .checklist: ChecklistView()
                            case .meeting: MeetingAssistantView()
                            case .workbook: WorkbookView()
                            case .context: ClientContextView()
                            case .companyContext: CompanyContextView()
                            }
                        }
                }
                .tabItem { Label(item.title, systemImage: item.icon) }
                .tag(item)
            }
        }
        .overlay(alignment: .bottomTrailing) {
            if atRoot, tab != .more {
                CreateMenu()
                    .mock()
                    .padding(.trailing, 20)
                    .padding(.bottom, 78)
                    .transition(.scale(scale: 0.8).combined(with: .opacity))
            }
        }
        .animation(.snappy(duration: 0.25), value: atRoot)
        .environment(session)
        .fullScreenCover(isPresented: $session.isOpen) {
            OnSiteView().environment(session)
        }
    }

    @ViewBuilder
    private func screen(_ tab: AppTab) -> some View {
        switch tab {
        case .home: HomeView()
        case .calendar: CalendarView()
        case .tasks: TasksView()
        case .projects: ProjectsView()
        case .more: MoreView()
        }
    }
}

// MARK: - Glass

extension View {
    /// Liquid Glass on iOS 26 and later; a plain translucent fill before that.
    @ViewBuilder
    func glass<S: Shape>(in shape: S, tint: Color? = nil) -> some View {
        Group {
            if #available(iOS 26.0, *) {
                if let tint {
                    self.glassEffect(.regular.tint(tint), in: shape)
                } else {
                    self.glassEffect(.regular, in: shape)
                }
            } else {
                self.background(tint ?? Color.black.opacity(0.5), in: shape)
            }
        }
        // The whole shape takes the tap, not only the thin lines of the icon inside it.
        .contentShape(shape)
    }
}

// MARK: - Round "+" with the system menu

struct CreateMenu: View {
    var body: some View {
        Menu {
            Button {} label: { Label("New appointment", systemImage: "calendar") }
            Button {} label: { Label("New task", systemImage: "checkmark") }
            Button {} label: { Label("Start time tracking", systemImage: "clock") }
            Button {} label: { Label("New project", systemImage: "rectangle.split.2x1") }
        } label: {
            Image(systemName: "plus")
                .font(.system(size: 22, weight: .medium))
                .foregroundStyle(.white)
                .frame(width: 58, height: 58)
                .glass(in: Circle(), tint: Palette.blue)
        }
        .accessibilityLabel("Create")
    }
}
