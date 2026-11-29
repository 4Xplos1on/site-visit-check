import SwiftUI

struct ProjectsView: View {
    @Environment(OnSiteSession.self) private var session

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                Text("Projects")
                    .font(.geist(32, .bold))
                    .foregroundStyle(Palette.ink)
                    .padding(.bottom, 14)

                // The company's own note sits above the projects: it applies to all of them.
                NavigationLink(value: Route.companyContext) {
                    CompanyContextCard(text: session.companyContext)
                }
                .buttonStyle(.plain)
                .padding(.bottom, 14)

                HStack(spacing: 10) {
                    Image(systemName: "magnifyingglass").font(.system(size: 15))
                    Text("Search projects").font(.geist(16))
                    Spacer()
                }
                .foregroundStyle(Palette.faint)
                .padding(.horizontal, 14)
                .frame(height: 46)
                .background(Palette.fill, in: RoundedRectangle(cornerRadius: 13, style: .continuous))
                .mock()
                .padding(.bottom, 18)

                VStack(spacing: 10) {
                    NavigationLink(value: Route.project) {
                        ProjectCard(initials: "CU", color: Palette.blue, name: "CODE University", place: "Berlin",
                                    system: "Heat pump + wallbox · first appointment", stage: "Offer", stageColor: Palette.blue, today: true)
                    }
                    .buttonStyle(.plain)
                    // The other projects are copies with nothing behind them: faded.
                    Group {
                    ProjectCard(initials: "JS", color: Palette.teal, name: "Smith residence", place: "Moseley B13",
                                system: "PV · 6.08 kWp", stage: "Installation", stageColor: Palette.blue)
                    ProjectCard(initials: "RR", color: Palette.purple, name: "Ravi Rahman", place: "Edgbaston B15",
                                system: "Heat pump · 12 kW", stage: "Planning", stageColor: Palette.amberInk)
                    ProjectCard(initials: "NQ", color: Palette.green, name: "Nadia Qureshi", place: "Selly Oak B29",
                                system: "PV + wallbox · 10.4 kWp", stage: "Offer", stageColor: Palette.muted)
                    ProjectCard(initials: "SM", color: Palette.amberInk, name: "Sami Morales", place: "Kings Heath B14",
                                system: "PV + storage · 8.2 kWp + 10 kWh", stage: "Invoicing", stageColor: Palette.green)
                    }
                    .mock()
                }
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 12)
            .padding(.bottom, Metrics.tabBarClearance + 60)
        }
        .background(Palette.bg)
    }
}

struct ProjectCard: View {
    let initials: String
    let color: Color
    let name: String
    let place: String
    let system: String
    let stage: String
    let stageColor: Color
    var today: Bool = false

    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            InitialsAvatar(initials: initials, color: color, size: 40)
            VStack(alignment: .leading, spacing: 5) {
                HStack(spacing: 8) {
                    Text(name).font(.geist(17, .semibold)).foregroundStyle(Palette.ink)
                    if today { Chip(text: "Today", fg: Palette.navy, bg: Palette.blueSoft, size: 11) }
                }
                Text(place).font(.geist(14)).foregroundStyle(Palette.muted)
                Text(system).font(.geist(14)).foregroundStyle(Palette.ink2)
                Chip(text: stage, fg: stageColor, bg: stageColor.opacity(0.12))
                    .padding(.top, 3)
            }
            Spacer(minLength: 0)
            Image(systemName: "chevron.right")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(Palette.faint)
                .padding(.top, 13)
        }
        .padding(16)
        .card(radius: 18)
    }
}

/// One project: where the on-site screens hang off.
struct ProjectView: View {
    @Environment(OnSiteSession.self) private var session
    /// How much of the visit's checklist is still open: the same count on-site mode shows.
    private var checklistBadge: String? {
        session.totalCount > 0 ? "\(session.filledCount)/\(session.totalCount)" : nil
    }
    private let stages = ["Leads", "Offer", "Planning", "Installation", "Invoicing"]
    private let current = "Offer"

    var body: some View {
        DetailScreen(title: "Project") {
            VStack(alignment: .leading, spacing: 0) {
                Text("CODE University")
                    .font(.geist(28, .bold))
                    .foregroundStyle(Palette.ink)
                Text("Berlin · Heat pump + wallbox · first appointment")
                    .font(.geist(15))
                    .foregroundStyle(Palette.muted)
                    .padding(.top, 4)
                    .padding(.bottom, 14)

                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(stages, id: \.self) { stage in
                            let on = stage == current
                            Chip(text: stage, fg: on ? .white : Palette.muted, bg: on ? Palette.blue : Palette.fill, size: 13)
                        }
                    }
                }
                .mock()
                .padding(.bottom, 22)

                Text("TODAY").captionStyle().padding(.bottom, 10)
                AgendaCard(time: "10:30 – 14:00", title: "Site visit: heat pump + wallbox",
                           subtitle: "First appointment · Sam Okafor", now: true)
                    .mock()
                    .padding(.bottom, 10)
                Button { session.isOpen = true } label: {
                    OnSiteCard(started: session.started, openCount: session.openCount)
                }
                .buttonStyle(.plain)
                .padding(.bottom, 22)

                Text("CUSTOMER").captionStyle().padding(.bottom, 10)
                NavigationLink(value: Route.context) {
                    ContextCard(text: session.clientContext, cueCount: session.contextCueCount)
                }
                .buttonStyle(.plain)
                .padding(.bottom, 22)

                Text("ON SITE").captionStyle().padding(.bottom, 10)
                VStack(spacing: 10) {
                    IconRow(icon: "camera", title: "Documentation", badge: "2").mock()
                    NavigationLink(value: Route.checklist) {
                        IconRow(icon: "checklist", title: "Site visit checklist", badge: checklistBadge)
                    }
                    IconRow(icon: "waveform", title: "Meeting Assistant", badge: "24:47").mock()
                    IconRow(icon: "book.closed", title: "Workbook").mock()
                }
                .buttonStyle(.plain)
            }
        }
        .onAppear { session.prepare() }
    }
}

/// The company-wide note: one for every visit, next to each client's own.
struct CompanyContextCard: View {
    let text: String

    private var preview: String {
        let lines = text.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
        let body = lines.filter { !$0.isEmpty && !$0.hasPrefix("#") }.map { $0.hasPrefix("- ") ? String($0.dropFirst(2)) : $0 }
        return body.isEmpty ? "Nothing written yet. What you sell, your rules, what the office always needs: it goes with every visit." : body.prefix(3).joined(separator: " · ")
    }

    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            Image(systemName: "building.2")
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(Palette.ink)
                .frame(width: 40, height: 40)
                .background(Palette.fill, in: RoundedRectangle(cornerRadius: 11, style: .continuous))
            VStack(alignment: .leading, spacing: 4) {
                Text("Company info").font(.geist(17, .semibold)).foregroundStyle(Palette.ink)
                Text(preview)
                    .font(.geist(14))
                    .foregroundStyle(Palette.muted)
                    .lineLimit(3)
                    .multilineTextAlignment(.leading)
            }
            Spacer(minLength: 0)
            Image(systemName: "chevron.right")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(Palette.muted)
                .padding(.top, 13)
        }
        .padding(12)
        .card(radius: 18)
    }
}

/// The fields of an info page. Underneath it is still one text with headings (the engine reads that), but
/// nobody sees the headings: each one is a labelled field, each line of a field one fact.
enum InfoNote {
    struct Field: Identifiable, Equatable {
        var id: String { title }
        var title: String
        var text: String
    }

    /// Splits the stored text into fields: the given ones first, in their order, then any others it holds.
    static func fields(_ note: String, standard: [String]) -> [Field] {
        var found: [(String, [String])] = []
        var current: Int? = nil
        for raw in note.split(separator: "\n", omittingEmptySubsequences: false) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.hasPrefix("## ") {
                found.append((String(line.dropFirst(3)).trimmingCharacters(in: .whitespaces), []))
                current = found.count - 1
            } else if line.hasPrefix("# ") || line.isEmpty {
                continue
            } else {
                let fact = line.hasPrefix("- ") || line.hasPrefix("* ") ? String(line.dropFirst(2)) : line
                if let current { found[current].1.append(fact) } else {
                    found.append(("About", [fact]))
                    current = found.count - 1
                }
            }
        }
        var out: [Field] = standard.map { title in
            Field(title: title, text: found.filter { $0.0.caseInsensitiveCompare(title) == .orderedSame }.flatMap(\.1).joined(separator: "\n"))
        }
        for (title, lines) in found where !standard.contains(where: { $0.caseInsensitiveCompare(title) == .orderedSame }) {
            if let i = out.firstIndex(where: { $0.title == title }) { out[i].text += "\n" + lines.joined(separator: "\n") }
            else { out.append(Field(title: title, text: lines.joined(separator: "\n"))) }
        }
        return out
    }

    /// The text the engine gets: a heading per field, one dash per line.
    static func text(top: String, fields: [Field]) -> String {
        var out = "# \(top)\n"
        for field in fields {
            let lines = field.text.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
            out += "\n## \(field.title)\n" + lines.map { "- " + $0 }.joined(separator: "\n") + (lines.isEmpty ? "" : "\n")
        }
        return out
    }
}

/// An info page as a form: labelled fields to type in, like any app. One line, one fact.
struct InfoForm: View {
    @Binding var fields: [InfoNote.Field]
    var hints: [String: String] = [:]
    var focused: FocusState<String?>.Binding

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            ForEach($fields) { $field in
                VStack(alignment: .leading, spacing: 6) {
                    Text(field.title).font(.geist(15, .semibold)).foregroundStyle(Palette.ink)
                    TextField(hints[field.title] ?? "Add what you know", text: $field.text, axis: .vertical)
                        .font(.geist(15))
                        .lineSpacing(4)
                        .lineLimit(1...14)
                        .foregroundStyle(Palette.ink)
                        .focused(focused, equals: field.title)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Palette.fill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                }
            }
        }
    }
}

/// What the company is and how it works: the same for every visit. Typed here, never changed by a visit.
struct CompanyContextView: View {
    @Environment(OnSiteSession.self) private var session
    @State private var fields: [InfoNote.Field] = []
    @FocusState private var focused: String?

    static let standard = ["What we sell", "What we do not do", "Prices and discounts", "Our rules for every visit", "What the office always needs"]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Text("About your company, for every visit. The app checks what is said on site against it. One line, one fact.")
                    .font(.geist(14))
                    .foregroundStyle(Palette.muted)
                    .fixedSize(horizontal: false, vertical: true)
                InfoForm(fields: $fields, focused: $focused)
                Text("Saved on this phone. A visit never changes it.")
                    .font(.geist(12))
                    .foregroundStyle(Palette.faint)
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 6)
            .padding(.bottom, 24)
        }
        .scrollDismissesKeyboard(.interactively)
        .background(Palette.bg)
        .navigationTitle("Company info")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(.visible, for: .navigationBar)
        .toolbar(.hidden, for: .tabBar)
        .toolbar {
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") { focused = nil }
            }
        }
        .onAppear { fields = InfoNote.fields(session.companyContext, standard: Self.standard) }
        .onChange(of: fields) { _, new in session.companyContext = InfoNote.text(top: "Company", fields: new) }
    }
}

/// The project's client notes, as the card on the project page.
struct ContextCard: View {
    let text: String
    var cueCount: Int = 0

    private var preview: String {
        let lines = text.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
        let body = lines.filter { !$0.isEmpty && !$0.hasPrefix("#") }.map { $0.hasPrefix("- ") ? String($0.dropFirst(2)) : $0 }
        return body.isEmpty ? "Nothing written yet. Add what you know about the client: it travels with every photo and question to the engine." : body.prefix(3).joined(separator: " · ")
    }

    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            Image(systemName: "doc.text")
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(Palette.ink)
                .frame(width: 40, height: 40)
                .background(Palette.fill, in: RoundedRectangle(cornerRadius: 11, style: .continuous))
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 8) {
                    Text("Customer info").font(.geist(17, .semibold)).foregroundStyle(Palette.ink)
                    if cueCount > 0 {
                        Chip(text: "\(cueCount) cue\(cueCount == 1 ? "" : "s")", fg: Palette.slateBlue, bg: Palette.blueSoft, size: 11)
                    }
                }
                Text(preview)
                    .font(.geist(14))
                    .foregroundStyle(Palette.muted)
                    .lineLimit(3)
                    .multilineTextAlignment(.leading)
            }
            Spacer(minLength: 0)
            Image(systemName: "chevron.right")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(Palette.muted)
                .padding(.top, 13)
        }
        .padding(12)
        .card(radius: 18)
    }
}

/// What is known about this customer before and during the visit. Typed here, added to from messages and
/// emails, and corrected by the visit itself when a fact is newly established on site.
struct ClientContextView: View {
    @Environment(OnSiteSession.self) private var session
    @State private var fields: [InfoNote.Field] = []
    @State private var loadedFrom = ""
    @FocusState private var focused: String?

    static let standard = ["Contact", "Household", "House", "History with us", "What they want", "Watch out for"]

    private func load() {
        loadedFrom = session.clientContext
        fields = InfoNote.fields(loadedFrom, standard: Self.standard)
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Text("What you know about \(session.project) before you ring the bell. One line, one fact.")
                    .font(.geist(14))
                    .foregroundStyle(Palette.muted)
                    .fixedSize(horizontal: false, vertical: true)

                CustomerSources { load() }

                InfoForm(fields: $fields, hints: ["Contact": "Email address and phone number, one per line"], focused: $focused)

                Text("Saved on this phone. The visit corrects it when a fact is newly established on site.")
                    .font(.geist(12))
                    .foregroundStyle(Palette.faint)

                if !session.inspectionCues.isEmpty || !session.auditDiscrepancies.isEmpty {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("WHAT THE APP TAKES FROM THIS (\(session.contextCueCount))")
                            .captionStyle()
                            .padding(.top, 6)
                        VStack(spacing: 0) {
                            ForEach(Array(session.inspectionCues.enumerated()), id: \.offset) { index, cue in
                                ContextCueRow(cue: cue)
                                if index < session.inspectionCues.count - 1 || !session.auditDiscrepancies.isEmpty {
                                    Divider().overlay(Palette.line)
                                }
                            }
                            ForEach(Array(session.auditDiscrepancies.enumerated()), id: \.offset) { index, drift in
                                ContextDriftRow(drift: drift)
                                if index < session.auditDiscrepancies.count - 1 {
                                    Divider().overlay(Palette.line)
                                }
                            }
                        }
                        .card(radius: 16)
                    }
                }
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 6)
            .padding(.bottom, 24)
        }
        .scrollDismissesKeyboard(.interactively)
        .background(Palette.bg)
        .navigationTitle("Customer info")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(.visible, for: .navigationBar)
        .toolbar(.hidden, for: .tabBar)
        .toolbar {
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") {
                    focused = nil
                    session.syncClientContext()
                }
            }
        }
        .onAppear {
            load()
            session.syncClientContext()
        }
        .onDisappear { session.syncClientContext() }
        .onChange(of: fields) { _, new in
            let text = InfoNote.text(top: "Client", fields: new)
            // Only what was really typed is written back (opening the page must not rewrite the info).
            if InfoNote.fields(loadedFrom, standard: Self.standard) != new {
                session.clientContext = text
                loadedFrom = text
            }
        }
    }
}

/// Where customer info can come from besides typing: the chats and emails from before the visit. The rep pastes
/// a WhatsApp chat or an email thread (or picks an exported chat file); the relay picks out what matters for the
/// visit and it is filed under the right fields, marked with where it came from.
struct CustomerSources: View {
    @Environment(OnSiteSession.self) private var session
    let onChanged: () -> Void

    @State private var source: String?
    @State private var draft = ""
    @State private var working = false
    @State private var note: String?
    @State private var pickFile = false
    @State private var fetching = false
    @State private var connection: String?
    @FocusState private var typing: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("ADD FROM YOUR MESSAGES").captionStyle()
            HStack(spacing: 10) {
                sourceButton("WhatsApp", icon: "message.fill", tint: Palette.green)
                sourceButton("Email", icon: "envelope.fill", tint: Palette.blue)
            }
            if let source {
                VStack(alignment: .leading, spacing: 8) {
                    Text(source == "WhatsApp" ? "Paste the chat with this customer, or pick the exported chat file." : "Paste the emails with this customer.")
                        .font(.geist(13))
                        .foregroundStyle(Palette.muted)
                    TextField("Paste here", text: $draft, axis: .vertical)
                        .font(.geist(14))
                        .lineLimit(3...8)
                        .focused($typing)
                        .padding(12)
                        .background(Palette.fill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                    HStack(spacing: 8) {
                        Button {
                            if let text = UIPasteboard.general.string { draft = text }
                        } label: { smallLabel("Paste", icon: "doc.on.clipboard") }
                        if source == "WhatsApp" {
                            Button { pickFile = true } label: { smallLabel("Chat file", icon: "folder") }
                        }
                        Spacer(minLength: 0)
                        Button {
                            typing = false
                            add(from: source)
                        } label: {
                            HStack(spacing: 6) {
                                if working { ProgressView().controlSize(.mini).tint(.white) }
                                Text(working ? "Reading…" : "Add to customer info").font(.geist(14, .semibold))
                            }
                            .foregroundStyle(.white)
                            .padding(.horizontal, 14)
                            .frame(height: 38)
                            .background(draft.trimmingCharacters(in: .whitespacesAndNewlines).count < 20 || working ? Palette.faint : Palette.blue, in: Capsule())
                        }
                        .disabled(draft.trimmingCharacters(in: .whitespacesAndNewlines).count < 20 || working)
                    }
                    .buttonStyle(.plain)
                }
                .transition(.opacity)
            }
            if let note {
                Text(note)
                    .font(.geist(13, .medium))
                    .foregroundStyle(Palette.ink2)
                    .fixedSize(horizontal: false, vertical: true)
            }

            // The connectors: the company's Gmail and WhatsApp Business number, fetched by the server for the
            // address and number under "Contact". They are built and wait for the company's credentials.
            Divider().overlay(Palette.line).padding(.vertical, 2)
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("Fetch from Gmail and WhatsApp Business").font(.geist(14, .medium)).foregroundStyle(Palette.ink)
                    Text(connection ?? "For the address and number under Contact.")
                        .font(.geist(12))
                        .foregroundStyle(Palette.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 8)
                Button {
                    fetching = true
                    Task { @MainActor in
                        let got = await session.syncCustomerMessages()
                        fetching = false
                        guard let got else { connection = "The server could not be asked just now."; return }
                        if !got.gmail && !got.whatsapp {
                            connection = "Not connected yet: the company's Google and WhatsApp Business accounts have to be linked on the server."
                        } else {
                            let names = [got.gmail ? "Gmail" : nil, got.whatsapp ? "WhatsApp Business" : nil].compactMap { $0 }.joined(separator: " and ")
                            connection = got.added == 0 ? "\(names) connected. Nothing new for this customer." : "\(got.added) thing\(got.added == 1 ? "" : "s") added from \(names)."
                            if got.added > 0 { onChanged() }
                        }
                    }
                } label: {
                    HStack(spacing: 6) {
                        if fetching { ProgressView().controlSize(.mini) }
                        Text(fetching ? "Fetching…" : "Fetch").font(.geist(14, .semibold))
                    }
                    .foregroundStyle(Palette.blue)
                    .padding(.horizontal, 14)
                    .frame(height: 36)
                    .background(Palette.blueSoft, in: Capsule())
                }
                .buttonStyle(.plain)
                .disabled(fetching)
            }
        }
        .padding(14)
        .card(radius: 16)
        .fileImporter(isPresented: $pickFile, allowedContentTypes: [.plainText, .text]) { result in
            guard case .success(let url) = result else { return }
            let scoped = url.startAccessingSecurityScopedResource()
            defer { if scoped { url.stopAccessingSecurityScopedResource() } }
            if let text = try? String(contentsOf: url, encoding: .utf8) { draft = text }
        }
    }

    private func sourceButton(_ name: String, icon: String, tint: Color) -> some View {
        Button {
            withAnimation(.snappy) { source = source == name ? nil : name }
            note = nil
        } label: {
            HStack(spacing: 8) {
                Image(systemName: icon).font(.system(size: 13, weight: .semibold)).foregroundStyle(tint)
                Text(name).font(.geist(15, .medium)).foregroundStyle(Palette.ink)
                Spacer(minLength: 0)
                Image(systemName: source == name ? "chevron.up" : "plus").font(.system(size: 12, weight: .semibold)).foregroundStyle(Palette.muted)
            }
            .padding(.horizontal, 12)
            .frame(height: 44)
            .background(Palette.fill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(.plain)
    }

    private func smallLabel(_ text: String, icon: String) -> some View {
        Label(text, systemImage: icon)
            .font(.geist(13, .medium))
            .foregroundStyle(Palette.ink)
            .padding(.horizontal, 12)
            .frame(height: 38)
            .background(Palette.fill, in: Capsule())
    }

    private func add(from source: String) {
        working = true
        note = nil
        Task { @MainActor in
            let added = await session.importCustomerInfo(draft, source: source)
            working = false
            if let added {
                note = added == 0 ? "Nothing new for the visit in that \(source == "WhatsApp" ? "chat" : "email")." : "\(added) thing\(added == 1 ? "" : "s") added from \(source). They are in the fields below, marked \u{201C}\(source)\u{201D}."
                if added > 0 {
                    draft = ""
                    withAnimation(.snappy) { self.source = nil }
                    onChanged()
                }
            } else {
                note = "That could not be read just now. Try again."
            }
        }
    }
}

#Preview { NavigationStack { ProjectView() }.environment(OnSiteSession()) }
