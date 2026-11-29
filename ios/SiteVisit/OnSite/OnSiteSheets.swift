import PhotosUI
import SwiftUI

// Shared sheet header: one title, one quiet line under it.
private struct SheetHeader<Trailing: View>: View {
    let title: String
    let subtitle: String
    @ViewBuilder var trailing: () -> Trailing

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .center, spacing: 10) {
                Text(title).font(.geist(28, .bold)).foregroundStyle(Palette.ink)
                Spacer(minLength: 8)
                trailing()
            }
            Text(subtitle).font(.geist(14)).foregroundStyle(Palette.muted)
        }
        .padding(.bottom, 18)
    }
}

// MARK: - Checklist: filled in by the engine from the photos and the conversation

struct OnSiteChecklistSheet: View {
    @Environment(OnSiteSession.self) private var session
    @State private var tab = UserDefaults.standard.integer(forKey: "checklistTab")
    /// The answer that is open: where it came from, and the way to correct it.
    @State private var opened: AnswerRow?
    /// The "still needed" line that is open: the whole text, the photo, and what to do.
    @State private var openedNeed: Flag?
    @Environment(\.dismiss) private var dismissChecklist
    /// The project page opens on the list itself; on-site mode opens where it was left.
    var answersFirst = false
    /// "Edit" is on: lines can be taken off the list, own lines renamed and deleted.
    @State private var editing = UserDefaults.standard.bool(forKey: "checklistEdit")   // launch aid: `-checklistEdit YES`
    @FocusState private var focusedLine: UUID?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                SheetHeader(title: "Checklist", subtitle: "\(session.project) · fills itself from photos and what is said") {
                    if session.openCount > 0 {
                        Chip(text: "\(session.openCount) to fix", fg: .white, bg: Palette.red, size: 13)
                    } else if !session.notCaptured.isEmpty {
                        Chip(text: "\(session.notCaptured.count) not photographed yet", fg: Palette.muted, bg: Palette.fill, size: 13)
                    } else if session.totalCount > 0, session.filledCount == session.totalCount {
                        Chip(text: "All answered", fg: Palette.green, bg: Palette.greenSoft, size: 13)
                    } else if session.totalCount > 0 {
                        Chip(text: "\(session.totalCount - session.filledCount) still open", fg: Palette.muted, bg: Palette.fill, size: 13)
                    }
                }

                Picker("Show", selection: $tab) {
                    Text("All (\(session.filledCount)/\(session.totalCount))").tag(1)
                    Text("Missing (\(session.needs.count))").tag(0)
                    Text("Suggested (\(session.suggestions.count))").tag(2)
                }
                .pickerStyle(.segmented)
                .padding(.bottom, 18)

                if session.totalCount == 0 && tab == 0 {
                    Text(session.engineNote ?? "Waiting for the engine…")
                        .font(.geist(15))
                        .foregroundStyle(Palette.muted)
                } else if tab == 0 {
                    needs
                } else if tab == 2 {
                    suggested
                } else {
                    answers
                }
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 30)
            .padding(.bottom, 30)
        }
        .background(Palette.bg)
        .scrollDismissesKeyboard(.interactively)
        .onAppear { if answersFirst { tab = 1 } }
        .onDisappear { session.dropEmptyOwnLines() }
        .sheet(item: $openedNeed) { flag in
            NeedDetail(flag: flag) { dismissChecklist() }
                .environment(session)
                .presentationDetents([.medium, .large])
                .presentationDragIndicator(.visible)
                .presentationCornerRadius(24)
        }
        .sheet(item: $opened) { row in
            AnswerDetailSheet(rowID: row.id)
                .environment(session)
                .preferredColorScheme(.light)
                .presentationDetents([.medium, .large])
                .presentationDragIndicator(.visible)
                .presentationCornerRadius(24)
        }
    }

    private func needList(_ flags: [Flag], office: Bool = false) -> some View {
        VStack(spacing: 0) {
            ForEach(Array(flags.enumerated()), id: \.offset) { index, flag in
                NeedRow(flag: flag, shot: session.shot(for: flag), opens: true, office: office)
                    .contentShape(Rectangle())
                    .onTapGesture { openedNeed = flag }
                if index < flags.count - 1 { Divider().overlay(Palette.line) }
            }
        }
        .card(radius: 18)
    }

    @ViewBuilder
    private var needs: some View {
        VStack(alignment: .leading, spacing: 0) {
            if session.needs.isEmpty {
                Text(session.filledCount == session.totalCount
                     ? "Everything is answered."
                     : "Nothing to fix right now. \(session.totalCount - session.filledCount) answers are still open: they fill in from the photos you take and what is said. You can also open one under Answers and set it yourself.")
                    .font(.geist(15))
                    .lineSpacing(3)
                    .foregroundStyle(Palette.muted)
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                // First what belongs to the room the last photo was taken in, then the rest.
                if let here = session.hereName, !session.needsHere.isEmpty {
                    Text("STILL NEEDED HERE · \(here.uppercased())").captionStyle().padding(.bottom, 10)
                    needList(session.needsHere).padding(.bottom, session.needsElsewhere.isEmpty ? 0 : 22)
                    if !session.needsElsewhere.isEmpty {
                        Text("ELSEWHERE").captionStyle().padding(.bottom, 10)
                    }
                }
                if !session.needsElsewhere.isEmpty {
                    needList(session.needsElsewhere)
                }
            }
            // Only tasks here. What the office gets, the cues from the notes and where notes and site differ
            // are in Info (the button beside the checklist button).
        }
    }

    // MARK: Suggested: what this visit makes worth checking, beyond the checklist. Nothing joins the list by itself.

    @ViewBuilder
    private var suggested: some View {
        Text("From how this visit is going: what was said, the photos, the customer info. Nothing is added to your checklist unless you take it, and the app never removes a line.")
            .font(.geist(13))
            .foregroundStyle(Palette.muted)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.bottom, 16)
        if session.suggestions.isEmpty {
            Text("Nothing to suggest yet. Suggestions come as you talk and take photos.")
                .font(.geist(15))
                .foregroundStyle(Palette.muted)
        }
        VStack(spacing: 10) {
            ForEach(session.suggestions.reversed()) { suggestion in
                VStack(alignment: .leading, spacing: 8) {
                    Text(suggestion.title)
                        .font(.geist(16, .semibold))
                        .foregroundStyle(Palette.ink)
                        .fixedSize(horizontal: false, vertical: true)
                    if !suggestion.why.isEmpty {
                        Text(suggestion.why)
                            .font(.geist(14))
                            .foregroundStyle(Palette.ink2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Label(suggestion.sourceLabel, systemImage: suggestion.from == "said" ? "quote.bubble" : suggestion.from == "photo" ? "photo" : "person.text.rectangle")
                        .font(.geist(12, .medium))
                        .foregroundStyle(Palette.muted)
                    HStack(spacing: 8) {
                        Spacer(minLength: 0)
                        Button { session.dismiss(suggestion) } label: {
                            Text("Not needed")
                                .font(.geist(14, .medium))
                                .foregroundStyle(Palette.ink2)
                                .padding(.horizontal, 12)
                                .frame(height: 36)
                                .background(Palette.fill, in: Capsule())
                        }
                        Button { session.take(suggestion) } label: {
                            Label("Add to checklist", systemImage: "plus")
                                .font(.geist(14, .semibold))
                                .foregroundStyle(.white)
                                .fixedSize()
                                .padding(.horizontal, 12)
                                .frame(height: 36)
                                .background(Palette.blue, in: Capsule())
                        }
                    }
                    .buttonStyle(.plain)
                }
                .padding(14)
                .frame(maxWidth: .infinity, alignment: .leading)
                .card(radius: 16)
            }
        }
        .onAppear { session.refreshSuggestions() }
    }

    // MARK: Answers: the whole list. Tap a line to answer it; "Edit" to take lines off; "Add a line" for your own.

    private func ownLine(_ rowID: String) -> UUID? { UUID(uuidString: String(rowID.dropFirst(4))) }

    private func ownTitle(_ id: UUID) -> Binding<String> {
        Binding(
            get: { session.ownLines.first { $0.id == id }?.title ?? "" },
            set: { new in
                if let i = session.ownLines.firstIndex(where: { $0.id == id }) { session.ownLines[i].title = new }
            }
        )
    }

    private func removeButton(_ label: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: "minus.circle.fill")
                .font(.system(size: 20))
                .foregroundStyle(Palette.red)
                .frame(width: 44, height: 44)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(label)
        .transition(.scale.combined(with: .opacity))
    }

    @ViewBuilder
    private var answers: some View {
        HStack(spacing: 10) {
            Button {
                let id = session.addOwnLine()
                focusedLine = id
            } label: {
                Label("Add a line", systemImage: "plus")
                    .font(.geist(15, .medium))
                    .foregroundStyle(.white)
                    .padding(.horizontal, 14)
                    .frame(height: 40)
                    .background(Palette.blue, in: Capsule())
            }
            .buttonStyle(.plain)
            Spacer()
            Button {
                focusedLine = nil
                withAnimation(.snappy) { editing.toggle() }
                if !editing { session.dropEmptyOwnLines() }
            } label: {
                Text(editing ? "Done" : "Edit")
                    .font(.geist(15, .medium))
                    .foregroundStyle(editing ? .white : Palette.ink)
                    .padding(.horizontal, 16)
                    .frame(height: 40)
                    .background(editing ? Palette.ink : Palette.fill, in: Capsule())
            }
            .buttonStyle(.plain)
        }
        .padding(.bottom, 8)
        Text(editing ? "Take a line off with the red minus. It can be put back at the bottom." : "Tap a line to answer it or change its answer.")
            .font(.geist(13))
            .foregroundStyle(Palette.muted)
            .padding(.bottom, 18)

        if session.sections.isEmpty {
            Text(session.engineNote ?? "Waiting for the engine…")
                .font(.geist(15))
                .foregroundStyle(Palette.muted)
                .padding(.bottom, 22)
        }

        ForEach(session.sections) { section in
            HStack {
                Text(section.title).captionStyle()
                Spacer()
                Text("\(section.done)/\(section.rows.count)").font(.geist(12, .medium)).foregroundStyle(Palette.faint)
            }
            .padding(.bottom, 10)
            VStack(spacing: 0) {
                ForEach(Array(section.rows.enumerated()), id: \.element.id) { index, row in
                    HStack(spacing: 0) {
                        if section.id == "own", let id = ownLine(row.id) {
                            // The rep's own line: ticked by hand, its words typed right here.
                            Button {
                                if let i = session.ownLines.firstIndex(where: { $0.id == id }) {
                                    withAnimation(.snappy(duration: 0.15)) { session.ownLines[i].done.toggle() }
                                }
                            } label: {
                                CheckBox(checked: row.status == .filled, tone: .green, size: 22)
                                    .frame(width: 50, height: 46)
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel(row.status == .filled ? "Done: \(row.title)" : "Not done: \(row.title)")
                            VStack(alignment: .leading, spacing: 3) {
                                TextField("What has to be done", text: ownTitle(id), axis: .vertical)
                                    .font(.geist(15, .medium))
                                    .foregroundStyle(Palette.ink)
                                    .focused($focusedLine, equals: id)
                                if let source = row.source {
                                    // Ticked by a photo of this visit.
                                    Label(source, systemImage: "photo")
                                        .font(.geist(13, .medium))
                                        .foregroundStyle(Palette.blue)
                                }
                            }
                            .padding(.vertical, 11)
                            .padding(.trailing, 10)
                            if let shot = session.shot(row.shotID), shot.image != nil, !editing {
                                ShotImage(image: shot.image)
                                    .frame(width: 44, height: 44)
                                    .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                                    .padding(.trailing, 12)
                            }
                            if editing {
                                removeButton("Delete \(row.title)") {
                                    withAnimation(.snappy) { session.ownLines.removeAll { $0.id == id } }
                                }
                            }
                        } else {
                            Button { opened = row } label: {
                                HStack(spacing: 0) {
                                    AnswerRowView(row: row, shot: session.shot(row.shotID))
                                    if !editing {
                                        Image(systemName: "chevron.right")
                                            .font(.system(size: 12, weight: .semibold))
                                            .foregroundStyle(Palette.faint)
                                            .padding(.trailing, 14)
                                    }
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .accessibilityHint("Opens this line to answer it or change its answer")
                            if editing {
                                removeButton("Take \(row.title) off the list") {
                                    withAnimation(.snappy) { _ = session.removedLines.insert(row.id) }
                                }
                            }
                        }
                    }
                    if index < section.rows.count - 1 { Divider().overlay(Palette.line) }
                }
            }
            .card(radius: 18)
            .padding(.bottom, 22)
        }

        if !session.removedRows.isEmpty {
            Text("TAKEN OFF THIS LIST").captionStyle().padding(.bottom, 10)
            VStack(spacing: 0) {
                ForEach(Array(session.removedRows.enumerated()), id: \.element.id) { index, row in
                    HStack(spacing: 12) {
                        Text(row.title)
                            .font(.geist(15))
                            .foregroundStyle(Palette.muted)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 8)
                        Button("Put back") {
                            withAnimation(.snappy) { _ = session.removedLines.remove(row.id) }
                        }
                        .font(.geist(14, .medium))
                        .foregroundStyle(Palette.blue)
                        .frame(minHeight: 44)
                    }
                    .padding(.horizontal, 14)
                    if index < session.removedRows.count - 1 { Divider().overlay(Palette.line) }
                }
            }
            .card(radius: 18)
            .padding(.bottom, 22)
        }
    }
}

/// One thing the engine still wants, in its own words.
struct NeedRow: View {
    @Environment(OnSiteSession.self) private var session
    let flag: Flag
    var shot: Shot? = nil
    /// True where a tap opens the detail (shows a chevron).
    var opens = false
    /// A note for the office: never tagged as something to redo on site.
    var office = false

    private var title: String {
        // "Meter cabinet photo: it's closed…" reads better than "Photo: …" when we know which photo it is.
        if let issue = flag.photoIssue, let shot, shot.title != "Photo" { return "\(shot.title) photo: \(issue.wrong)" }
        return session.task(for: flag).title
    }

    private var status: CheckStatus {
        if office { return .person }
        switch flag.type {
        case "conflict": return .toConfirm
        case "photo_quality": return .retake
        case "missing": return .missing
        default: return .person
        }
    }

    private var kind: String {
        if office { return "For the office" }
        switch flag.type {
        case "conflict": return "Conflict"
        case "photo_quality": return "Retake"
        case "missing": return "Missing"
        case "overlooked": return "Overlooked"
        default: return "Check"
        }
    }

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: status.icon)
                .font(.system(size: 11, weight: .bold))
                .foregroundStyle(flag.severity == "high" && !office ? Palette.redDark : status.fg)
                .frame(width: 22, height: 22)
                .background(flag.severity == "high" && !office ? Palette.redSoft : status.bg, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 4) {
                Text(title)
                    .font(.geist(15, .medium))
                    .foregroundStyle(Palette.ink)
                    .lineLimit(opens ? 3 : nil)
                    .fixedSize(horizontal: false, vertical: true)
                if let action = session.task(for: flag).why, !action.isEmpty {
                    Text(action)
                        .font(.geist(13))
                        .foregroundStyle(Palette.muted)
                        .lineLimit(opens ? 3 : nil)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let quote = Screen.quoteWithoutHeaterAge(flag.evidence?.first(where: { $0.quote != nil })?.quote) {
                    Text("\u{201C}\(quote)\u{201D}")
                        .font(.geist(13))
                        .foregroundStyle(Palette.blue)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 6)
            VStack(alignment: .trailing, spacing: 8) {
                HStack(spacing: 6) {
                    Chip(text: kind, fg: status.fg, bg: status.bg).fixedSize()
                    if opens {
                        Image(systemName: "chevron.right")
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(Palette.faint)
                    }
                }
                if let shot, shot.image != nil {
                    ShotImage(image: shot.image)
                        .frame(width: 44, height: 44)
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 13)
    }
}

/// One "still needed" line, opened: everything it says, the photo it is about, and what to do now.
struct NeedDetail: View {
    let flag: Flag
    /// Closes the checklist underneath, so the camera is in front for the next photo.
    let backToCamera: () -> Void

    @Environment(OnSiteSession.self) private var session
    @Environment(\.dismiss) private var dismiss

    private var shot: Shot? { session.shot(for: flag) }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Text(heading)
                    .font(.geist(22, .bold))
                    .foregroundStyle(Palette.ink)
                    .fixedSize(horizontal: false, vertical: true)

                if let shot, shot.image != nil {
                    ShotImage(image: shot.image)
                        .frame(maxWidth: .infinity)
                        .frame(height: 190)
                        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                }

                if let bundle = flag.bundle {
                    Text(flag.canWait ? "These can wait until the installation. Take them now if you are standing next to them." : "Still to photograph:")
                        .font(.geist(15))
                        .foregroundStyle(Palette.ink2)
                    VStack(alignment: .leading, spacing: 10) {
                        ForEach(bundle, id: \.self) { item in
                            HStack(alignment: .top, spacing: 10) {
                                Image(systemName: "camera").font(.system(size: 12, weight: .medium)).foregroundStyle(Palette.muted).padding(.top, 3)
                                Text(item).font(.geist(15)).foregroundStyle(Palette.ink).fixedSize(horizontal: false, vertical: true)
                            }
                        }
                    }
                    .padding(14)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .card(radius: 14, shadow: false)
                } else if let todo = flag.detail, !todo.isEmpty {
                    Text(todo)
                        .font(.geist(16))
                        .lineSpacing(3)
                        .foregroundStyle(Palette.ink2)
                        .fixedSize(horizontal: false, vertical: true)
                }

                if let quote = Screen.quoteWithoutHeaterAge(flag.evidence?.first(where: { $0.quote != nil })?.quote) {
                    Text("\u{201C}\(quote)\u{201D}")
                        .font(.geist(15))
                        .foregroundStyle(Palette.blue)
                        .fixedSize(horizontal: false, vertical: true)
                }

                actions.padding(.top, 4)
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 30)
            .padding(.bottom, 24)
        }
        .background(Palette.bg)
    }

    private var heading: String {
        if let issue = flag.photoIssue {
            guard let name = shot?.title, name != "Photo" else { return "Photo: \(issue.wrong)" }
            return "\(name) photo: \(issue.wrong)"
        }
        return flag.headline
    }

    @ViewBuilder
    private var actions: some View {
        if let shot, flag.photoIssue != nil {
            HStack(spacing: 10) {
                if shot.coverClosed, !shot.sealed {
                    button("It's sealed or locked", filled: false) {
                        session.keep(shot.id)
                        dismiss()
                    }
                }
                button("Take it again", filled: true) {
                    session.armRetake(shot.id)
                    dismiss()
                    backToCamera()
                }
            }
        } else if flag.type == "missing" {
            button("Back to the camera", filled: true) {
                dismiss()
                backToCamera()
            }
        }
    }

    private func button(_ title: String, filled: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title)
                .font(.geist(15, filled ? .semibold : .medium))
                .foregroundStyle(filled ? .white : Palette.ink)
                .frame(maxWidth: .infinity)
                .frame(height: 48)
                .background(filled ? Palette.blue : Palette.fill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(.plain)
    }
}

/// One quiet Scope 2 pre-visit cue from context.md or floorplan priors (never auto-fills or blocks handoff).
struct ContextCueRow: View {
    let cue: InspectionCue

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: cue.action == "measure_on_site" ? "ruler" : "doc.text.magnifyingglass")
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(Palette.slateBlue)
                .frame(width: 22, height: 22)
                .background(Palette.blueSoft, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 4) {
                Text(cue.text ?? "Check on site")
                    .font(.geist(14, .medium))
                    .foregroundStyle(Palette.ink)
                    .fixedSize(horizontal: false, vertical: true)
                Text(cue.sourceLabel + " · verify on site")
                    .font(.geist(12))
                    .foregroundStyle(Palette.muted)
            }
            Spacer(minLength: 6)
            Chip(text: "Cue", fg: Palette.slateBlue, bg: Palette.blueSoft).fixedSize()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }
}

/// Non-blocking audit note when site evidence disagrees with a pre-visit prior (site evidence always governs).
struct ContextDriftRow: View {
    let drift: AuditDiscrepancy

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: "arrow.left.arrow.right")
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(Palette.amberInk)
                .frame(width: 22, height: 22)
                .background(Palette.amberSoft, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 4) {
                Text(drift.note ?? "Pre-visit note differs from site measurement; site measurement governs.")
                    .font(.geist(14))
                    .foregroundStyle(Palette.ink2)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 6)
            Chip(text: "Drift", fg: Palette.amberInk, bg: Palette.amberSoft).fixedSize()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }
}

struct AnswerRowView: View {
    let row: AnswerRow
    let shot: Shot?

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            marker.padding(.top, 1)
            VStack(alignment: .leading, spacing: 4) {
                Text(row.title)
                    .font(.geist(15, row.status == .missing ? .regular : .semibold))
                    .foregroundStyle(row.status == .missing ? Palette.muted : Palette.ink)
                    .fixedSize(horizontal: false, vertical: true)
                if row.uncertain {
                    ProofCard(row: row, shot: shot)
                        .padding(.top, 4)
                } else if let value = row.value {
                    Text(value)
                        .font(.geist(15))
                        .foregroundStyle(Palette.ink)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if row.uncertain {
                    EmptyView()
                } else if let quote = row.quote {
                    Text("\u{201C}\(quote)\u{201D}")
                        .font(.geist(13))
                        .foregroundStyle(Palette.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if row.edit == .failed {
                    HStack(spacing: 4) {
                        Image(systemName: "exclamationmark.triangle").font(.system(size: 11, weight: .medium))
                        Text("Not saved. Open it to send again.").font(.geist(13, .medium))
                    }
                    .foregroundStyle(Palette.redDark)
                } else if let source = row.source, !row.uncertain {
                    HStack(spacing: 4) {
                        Image(systemName: row.editedByRep ? "pencil" : (source == "Photo" ? "photo" : "quote.bubble"))
                            .font(.system(size: 11, weight: .medium))
                        Text(row.edit == .sending ? "\(source) · saving" : source).font(.geist(13, .medium))
                    }
                    .foregroundStyle(Palette.blue)
                }
            }
            Spacer(minLength: 6)
            if row.uncertain {
                EmptyView()
            } else if let shot, shot.image != nil {
                ShotImage(image: shot.image)
                    .frame(width: 44, height: 44)
                    .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            } else if row.status == .toConfirm || row.status == .person {
                Chip(text: row.status.label, fg: row.status.fg, bg: row.status.bg).fixedSize()
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 11)
    }

    @ViewBuilder
    private var marker: some View {
        switch row.status {
        // Only an answer the engine is unsure of gets the question mark; a checked photo keeps its tick.
        case .filled where row.uncertain:
            Image(systemName: "questionmark")
                .font(.system(size: 10, weight: .bold))
                .foregroundStyle(Palette.amberInk)
                .frame(width: 20, height: 20)
                .background(Palette.amberSoft, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
        case .checked, .filled:
            CheckBox(checked: true, tone: .black, size: 20)
        case .missing:
            CheckBox(checked: false, size: 20)
        default:
            Image(systemName: row.status.icon)
                .font(.system(size: 10, weight: .bold))
                .foregroundStyle(row.status.fg)
                .frame(width: 20, height: 20)
                .background(row.status.bg, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
        }
    }
}

/// Under a question the engine is not sure about: its most likely answer, how sure it is, and what it rests on.
struct ProofCard: View {
    let row: AnswerRow
    let shot: Shot?

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            // Words only: the engine's confidence is not calibrated yet, so no number and no bar is shown
            // (the team's lock C6, hub M-0491). `row.confidence` stays in the model for when it is.
            HStack(alignment: .firstTextBaseline) {
                Text("MOST LIKELY").font(.geist(11, .semibold)).tracking(0.7).foregroundStyle(Palette.amberInk)
                Spacer()
                Text("For the planner to confirm").font(.geist(12, .medium)).foregroundStyle(Palette.amberInk)
            }
            Text(row.value ?? "")
                .font(.geist(16, .semibold))
                .foregroundStyle(Palette.ink)
                .fixedSize(horizontal: false, vertical: true)

            // The proof: the words it heard, or the photo it looked at.
            HStack(alignment: .top, spacing: 10) {
                if let shot, shot.image != nil {
                    ShotImage(image: shot.image)
                        .frame(width: 44, height: 44)
                        .clipShape(RoundedRectangle(cornerRadius: 9, style: .continuous))
                } else {
                    Image(systemName: row.quote == nil ? "doc.text.magnifyingglass" : "quote.opening")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(Palette.amberInk)
                        .frame(width: 26, height: 26)
                        .background(.white, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                }
                VStack(alignment: .leading, spacing: 3) {
                    if let quote = row.quote {
                        Text("\u{201C}\(quote)\u{201D}")
                            .font(.geist(14))
                            .foregroundStyle(Palette.ink2)
                            .fixedSize(horizontal: false, vertical: true)
                    } else if shot?.image != nil {
                        Text("Read from this photo.").font(.geist(14)).foregroundStyle(Palette.ink2)
                    } else {
                        Text("No quote or photo behind it yet.").font(.geist(14)).foregroundStyle(Palette.ink2)
                    }
                    if let source = row.source {
                        Text(source).font(.geist(12, .medium)).foregroundStyle(Palette.blue)
                    }
                }
                Spacer(minLength: 0)
            }

            Text("Not counted as answered until someone confirms it.")
                .font(.geist(12))
                .foregroundStyle(Palette.amberInk)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Palette.amberSoft, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).strokeBorder(Palette.amber.opacity(0.5), lineWidth: 1))
    }
}

// MARK: - Photos of this visit

struct PhotoVaultView: View {
    @Environment(OnSiteSession.self) private var session
    @Environment(\.dismiss) private var dismiss
    @State private var selected: Shot?
    @State private var picked: [PhotosPickerItem] = []

    private let columns = [GridItem(.flexible(), spacing: 12), GridItem(.flexible(), spacing: 12)]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                SheetHeader(title: "Photos", subtitle: summary) { EmptyView() }

                LazyVGrid(columns: columns, alignment: .leading, spacing: 18) {
                    PhotosPicker(selection: $picked, maxSelectionCount: 10, matching: .images) {
                        VStack(alignment: .leading, spacing: 6) {
                            UploadTile(label: "Upload", height: 150)
                            Text("From your library").font(.geist(14, .medium)).foregroundStyle(Palette.ink)
                            Text("Checked like the rest").font(.geist(12)).foregroundStyle(Palette.muted).lineLimit(1)
                        }
                    }
                    .buttonStyle(.plain)

                    ForEach(session.shots.reversed()) { shot in
                        Button { selected = shot } label: { VaultTile(shot: shot) }
                            .buttonStyle(.plain)
                    }
                }
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 30)
            .padding(.bottom, 30)
        }
        .background(Palette.bg)
        .onChange(of: picked) { _, items in
            guard !items.isEmpty else { return }
            picked = []
            Task {
                for item in items {
                    if let data = try? await item.loadTransferable(type: Data.self), let image = UIImage(data: data) {
                        session.addPhoto(image)
                    }
                }
            }
        }
        .fullScreenCover(item: $selected) { shot in
            PhotoCheckDetail(shotID: shot.id) { dismiss() }
                .environment(session)
        }
    }

    private var summary: String {
        let n = session.shots.count
        if n == 0 { return "Nothing yet. Photos you take or upload in this visit land here." }
        let a = session.attentionCount
        return "\(n) photo\(n == 1 ? "" : "s") in this visit" + (a > 0 ? " · \(a) need\(a == 1 ? "s" : "") another look" : "")
    }
}

struct VaultTile: View {
    let shot: Shot

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ShotImage(image: shot.image)
                .frame(maxWidth: .infinity)
                .frame(height: 150)
                .overlay(alignment: .bottomLeading) {
                    HStack(spacing: 5) {
                        Image(systemName: shot.status.icon).font(.system(size: 10, weight: .bold))
                        Text(shot.status.label).font(.geist(12, .semibold))
                    }
                    .foregroundStyle(shot.status.fg)
                    .padding(.horizontal, 9)
                    .frame(height: 24)
                    .background(.white, in: Capsule())
                    .padding(8)
                }
                .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).strokeBorder(Palette.line, lineWidth: 1))
            Text(shot.title).font(.geist(14, .medium)).foregroundStyle(Palette.ink).lineLimit(1)
            Text(shot.time).font(.geist(12)).foregroundStyle(Palette.muted)
        }
    }
}

/// One photo, full screen: what the engine found, where on the photo, and what to do.
struct PhotoCheckDetail: View {
    let shotID: UUID
    /// Called after "Retake", so the screen underneath can close too and leave the camera in front.
    var onRetake: () -> Void = {}

    @Environment(OnSiteSession.self) private var session
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            if let shot = session.shot(shotID) {
                VStack(spacing: 12) {
                    HStack {
                        Button { dismiss() } label: {
                            CloseGlyph()
                                .frame(width: 52, height: 52)
                                .glass(in: Circle())
                        }
                        .buttonStyle(.plain)
                        Spacer()
                        Text(shot.title + " · " + shot.time)
                            .font(.geist(14, .medium))
                            .foregroundStyle(.white)
                        Spacer()
                        Color.clear.frame(width: 52, height: 52)
                    }
                    BoxedPhoto(image: shot.image, boxes: shot.boxes)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                    card(shot)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 8)
            }
        }
    }

    private func card(_ shot: Shot) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 6) {
                Chip(text: shot.status.label, fg: shot.status.fg, bg: shot.status.bg, size: 13)
                Spacer(minLength: 0)
                if let sec = shot.latency, sec > 0 {
                    Text(String(format: "%.1fs", sec))
                        .font(.geist(12, .medium))
                        .foregroundStyle(Palette.faint)
                        .monospacedDigit()
                }
            }
            let qaWarnings = shot.clientQA?.warnings ?? []
            if shot.nameplateLabel != nil || !shot.hazards.isEmpty || !qaWarnings.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        if let nameplate = shot.nameplateLabel {
                            Chip(text: nameplate, fg: Palette.navy, bg: Palette.blueSoft, size: 13)
                        }
                        ForEach(shot.hazards.prefix(2), id: \.self) { hazard in
                            Chip(text: hazard.replacingOccurrences(of: "_", with: " "), fg: Palette.amberInk, bg: Palette.amberSoft, size: 13)
                        }
                        ForEach(qaWarnings.prefix(2), id: \.self) { w in
                            Chip(text: ClientQAResult.label(for: w), fg: Palette.amberInk, bg: Palette.amberSoft, size: 12)
                        }
                    }
                }
            }
            if shot.status == .checking {
                // The verdict is on its way: its shape, not a spinner.
                VerdictSkeleton(widths: [210, 250, 170]).padding(.vertical, 4)
            } else {
                Text(shot.headline)
                    .font(.geist(18, .semibold))
                    .foregroundStyle(Palette.ink)
                    .fixedSize(horizontal: false, vertical: true)
                if !shot.reason.isEmpty {
                    Text(shot.reason)
                        .font(.geist(15))
                        .lineSpacing(3)
                        .foregroundStyle(Palette.ink2)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            if shot.status.needsAttention {
                HStack(spacing: 10) {
                    // "Keep anyway" told the engine nothing and is gone; a closed cabinet keeps its own way out.
                    if shot.coverClosed {
                        button("It's sealed or locked", filled: false) {
                            session.keep(shot.id)
                            dismiss()
                        }
                    }
                    button(shot.coverClosed ? "Retake, opened" : "Retake", filled: true) {
                        session.armRetake(shot.id)
                        dismiss()
                        onRetake()
                    }
                }
                .padding(.top, 4)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(16)
        .background(.white, in: RoundedRectangle(cornerRadius: 22, style: .continuous))
        .environment(\.colorScheme, .light)
    }

    private func button(_ title: String, filled: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title)
                .font(.geist(15, filled ? .semibold : .medium))
                .foregroundStyle(filled ? .white : Palette.ink)
                .frame(maxWidth: .infinity)
                .frame(height: 46)
                .background(filled ? Palette.blue : Palette.fill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(.plain)
    }
}

/// The whole photo, with the areas the engine pointed at drawn where it put them.
struct BoxedPhoto: View {
    let image: UIImage?
    let boxes: [PhotoBox]

    var body: some View {
        GeometryReader { geo in
            if let image {
                let scale = min(geo.size.width / image.size.width, geo.size.height / image.size.height)
                let w = image.size.width * scale, h = image.size.height * scale
                ZStack(alignment: .topLeading) {
                    Image(uiImage: image).resizable().frame(width: w, height: h)
                    ForEach(Array(boxes.enumerated()), id: \.offset) { _, box in
                        if let b = box.box, b.count == 4 {
                            let color = box.severity == "high" ? Color(hex: 0xE5484D) : (box.severity == "info" ? Palette.slateBlue : Palette.amber)
                            let rect = CGRect(x: b[1] / 1000 * w, y: b[0] / 1000 * h,
                                              width: (b[3] - b[1]) / 1000 * w, height: (b[2] - b[0]) / 1000 * h)
                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                .strokeBorder(color, style: StrokeStyle(lineWidth: 2, dash: [7, 5]))
                                .background(color.opacity(0.12), in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                                .frame(width: max(rect.width, 8), height: max(rect.height, 8))
                                .offset(x: rect.minX, y: rect.minY)
                            if let label = box.label, !label.isEmpty {
                                Text(label)
                                    .font(.geist(12, .medium))
                                    .foregroundStyle(.white)
                                    .lineLimit(1)
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 4)
                                    .background(color, in: Capsule())
                                    .offset(x: min(rect.minX, w - 140), y: max(rect.minY - 26, 2))
                            }
                        }
                    }
                }
                .frame(width: w, height: h)
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .position(x: geo.size.width / 2, y: geo.size.height / 2)
            } else {
                ShotImage(image: nil, dark: true)
                    .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            }
        }
    }
}

// MARK: - Full transcript

struct LiveTranscriptView: View {
    @Environment(OnSiteSession.self) private var session

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                SheetHeader(title: "Transcript", subtitle: session.rolesKnown ? "\(session.project) · tap a name if it was the other person" : "\(session.project) · one voice so far; tap a line's name if it was the customer") {
                    if session.listeningToVisit {
                        Button { session.stopListening() } label: {
                            Chip(text: "Stop listening", fg: Palette.redDark, bg: Palette.redSoft, size: 13)
                        }
                        .buttonStyle(.plain)
                    }
                }

                if let note = session.speechNote {
                    Text(note)
                        .font(.geist(14, .medium))
                        .foregroundStyle(Palette.amberInk)
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Palette.amberSoft, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                        .padding(.bottom, 16)
                }
                if session.spoken.isEmpty && !session.listeningBusy {
                    Text(session.listeningToVisit ? "Listening. Say something." : "Nothing written down yet.")
                        .font(.geist(15))
                        .foregroundStyle(Palette.muted)
                }
                VStack(alignment: .leading, spacing: 16) {
                    ForEach(session.spoken) { line in
                        VStack(alignment: .leading, spacing: 5) {
                            // Who said it: the installer, the customer (by the project's name), or unclear.
                            HStack(spacing: 6) {
                                Text("[\(line.time)]").font(.geist(14)).foregroundStyle(Palette.blue)
                                Circle()
                                    .fill(!session.rolesKnown ? Palette.faint : (line.speaker == "Installer" ? Palette.blue : Palette.teal))
                                    .frame(width: 7, height: 7)
                                Text(session.speakerName(line))
                                    .font(.geist(14, .semibold))
                                    .foregroundStyle(session.rolesKnown ? Palette.ink : Palette.muted)
                                // Tap to say it was the other person.
                                Image(systemName: "arrow.left.arrow.right")
                                    .font(.system(size: 10, weight: .semibold))
                                    .foregroundStyle(Palette.faint)
                            }
                            .contentShape(Rectangle())
                            .onTapGesture { session.flipSpeaker(of: line.id) }
                            Text(line.text)
                                .font(.geist(16))
                                .lineSpacing(4)
                                .foregroundStyle(Palette.ink)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    if session.listeningToVisit {
                        VoiceBars(levels: session.micLevels, color: Palette.muted, height: 20)
                    }
                }
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 30)
            .padding(.bottom, 30)
        }
        .background(Palette.bg)
    }
}

/// Everything looked up in this visit, kept together by subject: a search starts a thread, and later
/// searches or details about the same thing join it instead of being scattered through the conversation.
struct SearchThreadsView: View {
    @Environment(OnSiteSession.self) private var session

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                SheetHeader(title: "Searches", subtitle: "\(session.project) · one thread per subject, newest first") { EmptyView() }
                if session.searchThreads.isEmpty {
                    Text("Nothing has been looked up yet. When someone asks a factual question or says something worth checking, it shows here.")
                        .font(.geist(15))
                        .foregroundStyle(Palette.muted)
                }
                ForEach(session.searchThreads.reversed()) { thread in
                    let entries = session.entries(of: thread)
                    VStack(alignment: .leading, spacing: 12) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(thread.title)
                                .font(.geist(18, .semibold))
                                .foregroundStyle(Palette.ink)
                                .fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: 8)
                            Text("\(entries.count)").font(.geist(13, .medium)).foregroundStyle(Palette.muted)
                        }
                        ForEach(Array(entries.enumerated()), id: \.element.id) { index, entry in
                            VStack(alignment: .leading, spacing: 6) {
                                if !entry.said.isEmpty, entry.kind != "info" {
                                    Text((entry.time.isEmpty ? "" : "[\(entry.time)] ") + "\u{201C}\(entry.said)\u{201D}")
                                        .font(.geist(13))
                                        .foregroundStyle(Palette.muted)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                                LookupCard(lookup: entry)
                            }
                            if index < entries.count - 1 {
                                Rectangle().fill(Palette.line).frame(width: 2, height: 10).padding(.leading, 14)
                            }
                        }
                    }
                    .padding(14)
                    .card(radius: 18)
                    .padding(.bottom, 14)
                }
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 30)
            .padding(.bottom, 30)
        }
        .background(Palette.bg)
    }
}

/// One entry of a search thread: an answer from the web with its sources, or a new detail that was said.
struct LookupCard: View {
    let lookup: Lookup

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 6) {
                Image(systemName: lookup.kind == "info" ? "plus.bubble" : lookup.fromNotes ? "doc.text" : "magnifyingglass").font(.system(size: 11, weight: .bold))
                Text(lookup.title).font(.geist(13, .semibold))
                if lookup.kind == "info", !lookup.time.isEmpty {
                    Text("· said at \(lookup.time)").font(.geist(12)).foregroundStyle(Palette.muted)
                }
            }
            .foregroundStyle(lookup.tone)
            Text(lookup.answer)
                .font(.geist(15))
                .lineSpacing(3)
                .foregroundStyle(Palette.ink)
                .fixedSize(horizontal: false, vertical: true)
            if !lookup.sources.isEmpty {
                VStack(alignment: .leading, spacing: 3) {
                    ForEach(lookup.sources.prefix(3)) { source in
                        if let address = source.url, let url = URL(string: address) {
                            Link(destination: url) {
                                Text(url.host?.replacingOccurrences(of: "www.", with: "") ?? address)
                                    .font(.geist(13, .medium))
                                    .foregroundStyle(Palette.blue)
                                    .lineLimit(1)
                            }
                        } else if let name = source.title, !name.isEmpty {
                            // A note of your own (company.md, context.md), not a web page.
                            Label(name == "company.md" ? "Company info" : name == "context.md" ? "Customer info" : name, systemImage: "doc.text")
                                .font(.geist(13, .medium))
                                .foregroundStyle(Palette.ink2)
                        }
                    }
                }
            }
            if lookup.kind != "info", !lookup.fromNotes {
                Text("From a web search. Check the source before you rely on it.")
                    .font(.geist(12))
                    .foregroundStyle(Palette.muted)
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Palette.fill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }
}

// MARK: - Info: everything this visit told the rep, on a timeline, and what is good to know from the notes

struct NotificationCentreView: View {
    @Environment(OnSiteSession.self) private var session
    /// A notification was tapped: show what it is about.
    let onOpen: (Banner) -> Void

    enum Filter: String, CaseIterable, Identifiable {
        case all = "All", urgent = "To fix", photos = "Photos", searches = "Searches", notes = "Notes", checklist = "Checklist"
        case agent = "Agent"
        case background = "Good to know"
        var id: String { rawValue }

        func takes(_ notice: Notice) -> Bool {
            switch self {
            case .all: return true
            case .urgent: return notice.urgent
            case .photos: return notice.kind == .photo
            case .searches: return notice.kind == .search
            case .notes: return notice.kind == .notes
            case .checklist: return notice.kind == .checklist
            case .agent: return notice.kind == .agent
            case .background: return false
            }
        }
    }

    @State private var filter: Filter = .all

    private static let clock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm"
        return formatter
    }()

    /// What is good to know without anything having happened: the cues from the notes, where notes and site
    /// differ, and what goes to the office.
    private var backgroundCount: Int { session.inspectionCues.count + session.auditDiscrepancies.count + session.plannerNotes.count }

    private func count(_ filter: Filter) -> Int {
        filter == .background ? backgroundCount : session.notices.filter(filter.takes).count + (filter == .all ? backgroundCount : 0)
    }

    @ViewBuilder
    private var background: some View {
        if !session.inspectionCues.isEmpty {
            Text("FROM YOUR NOTES · MEASURE AND VERIFY HERE").captionStyle().padding(.bottom, 10)
            VStack(spacing: 0) {
                ForEach(Array(session.inspectionCues.enumerated()), id: \.offset) { index, cue in
                    ContextCueRow(cue: cue)
                    if index < session.inspectionCues.count - 1 { Divider().overlay(Palette.line) }
                }
            }
            .card(radius: 18)
            .padding(.bottom, 22)
        }
        if !session.auditDiscrepancies.isEmpty {
            Text("NOTES AND SITE DIFFER · THE SITE COUNTS").captionStyle().padding(.bottom, 10)
            VStack(spacing: 0) {
                ForEach(Array(session.auditDiscrepancies.enumerated()), id: \.offset) { index, drift in
                    ContextDriftRow(drift: drift)
                    if index < session.auditDiscrepancies.count - 1 { Divider().overlay(Palette.line) }
                }
            }
            .card(radius: 18)
            .padding(.bottom, 22)
        }
        if !session.plannerNotes.isEmpty {
            Text("FOR THE OFFICE · NOTHING TO DO HERE").captionStyle().padding(.bottom, 10)
            VStack(spacing: 0) {
                ForEach(Array(session.plannerNotes.enumerated()), id: \.offset) { index, flag in
                    NeedRow(flag: flag, shot: session.shot(for: flag), office: true)
                    if index < session.plannerNotes.count - 1 { Divider().overlay(Palette.line) }
                }
            }
            .card(radius: 18)
            .padding(.bottom, 22)
        }
    }

    /// "05:41", or "05:41 – 05:43" for a block that ran over more than one minute.
    private func span(_ group: NoticeGroup) -> String {
        let from = Self.clock.string(from: group.from), to = Self.clock.string(from: group.to)
        return from == to ? to : "\(from) – \(to)"
    }

    var body: some View {
        let shown = session.notices.filter(filter.takes)
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                SheetHeader(title: "Info", subtitle: "\(session.project) · what happened in this visit, and what is good to know") { EmptyView() }

                if session.notices.isEmpty && backgroundCount == 0 {
                    Text("Nothing yet. What the photos and the conversation turn up during the visit is kept here with its time.")
                        .font(.geist(15))
                        .foregroundStyle(Palette.muted)
                } else {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 8) {
                            ForEach(Filter.allCases.filter { $0 == .all || count($0) > 0 }) { option in
                                Button { withAnimation(.snappy) { filter = option } } label: {
                                    HStack(spacing: 6) {
                                        Text(option.rawValue).font(.geist(14, .medium))
                                        Text("\(count(option))").font(.geist(13)).opacity(0.7)
                                    }
                                    .foregroundStyle(filter == option ? .white : Palette.ink2)
                                    .padding(.horizontal, 13)
                                    .frame(height: 34)
                                    .background(filter == option ? (option == .urgent ? Palette.redDark : Palette.ink) : Palette.fill, in: Capsule())
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                    .padding(.bottom, 20)

                    ForEach(session.noticeGroups(shown)) { group in
                        HStack(alignment: .firstTextBaseline, spacing: 8) {
                            Text(span(group)).font(.geist(15, .semibold)).foregroundStyle(Palette.ink)
                            if group.notices.count > 1 {
                                Text("\(group.notices.count) together").font(.geist(13)).foregroundStyle(Palette.muted)
                            }
                        }
                        .padding(.bottom, 10)

                        VStack(spacing: 0) {
                            ForEach(Array(group.notices.enumerated()), id: \.element.id) { index, notice in
                                Button { onOpen(notice.banner) } label: {
                                    NoticeRow(notice: notice, shot: session.shot(notice.banner.shotID),
                                              time: Self.clock.string(from: notice.time), last: index == group.notices.count - 1)
                                }
                                .buttonStyle(.plain)
                            }
                        }
                        .padding(.bottom, 22)
                    }

                    if filter == .all || filter == .background { background }
                }
            }
            .padding(.horizontal, Metrics.screenPadding)
            .padding(.top, 30)
            .padding(.bottom, 30)
        }
        .background(Palette.bg)
        .onAppear { session.noticesSeen() }
        .onChange(of: session.notices.count) { _, _ in session.noticesSeen() }
    }
}

/// One notification on the timeline: a dot on the rail, what happened, when, and the photo it is about.
private struct NoticeRow: View {
    let notice: Notice
    let shot: Shot?
    let time: String
    let last: Bool

    private var tone: Color { notice.banner.status?.fg ?? notice.banner.tone }
    private var soft: Color { notice.banner.status?.bg ?? Palette.blueSoft }
    private var icon: String { notice.banner.status?.icon ?? notice.banner.icon }

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            // The rail: this notification's mark, and the line down to the next one in the same block.
            VStack(spacing: 0) {
                Image(systemName: icon)
                    .font(.system(size: 12, weight: .bold))
                    .foregroundStyle(tone)
                    .frame(width: 30, height: 30)
                    .background(soft, in: Circle())
                if !last {
                    Rectangle().fill(Palette.line).frame(width: 2).frame(maxHeight: .infinity)
                }
            }
            VStack(alignment: .leading, spacing: 3) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(notice.banner.title)
                        .font(.geist(15, .semibold))
                        .foregroundStyle(notice.urgent ? tone : Palette.ink)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 6)
                    Text(time).font(.geist(13)).foregroundStyle(Palette.faint).monospacedDigit()
                }
                if let text = notice.detail ?? (notice.banner.message.isEmpty ? nil : notice.banner.message) {
                    Text(text)
                        .font(.geist(14))
                        .lineSpacing(2)
                        .foregroundStyle(Palette.ink2)
                        .multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .padding(.top, 5)
            .padding(.bottom, last ? 0 : 16)
            if let shot, shot.image != nil {
                ShotImage(image: shot.image)
                    .frame(width: 44, height: 44)
                    .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                    .padding(.top, 3)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .contentShape(Rectangle())
    }
}

// MARK: - The chat with the agent ("hey agent"), kept per project

struct AgentChatView: View {
    @Environment(OnSiteSession.self) private var session

    private static let clock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "d MMM · HH:mm"
        return formatter
    }()

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    SheetHeader(title: "Agent", subtitle: "\(session.project) · with the agent on, say \u{201C}hey agent\u{201D}; \u{201C}bye agent\u{201D} ends it") { EmptyView() }
                    if session.agentChat.isEmpty {
                        Text("Nothing asked yet. Turn the agent on, say \u{201C}hey agent\u{201D} and ask: what you need to know about this customer, what is still open, a product fact. It knows the notes, the checklist and what was said, and it can search the web.")
                            .font(.geist(15))
                            .lineSpacing(3)
                            .foregroundStyle(Palette.muted)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    ForEach(session.agentChat) { turn in
                        let mine = turn.role == "user"
                        VStack(alignment: mine ? .trailing : .leading, spacing: 4) {
                            Text(mine ? turn.text : (turn.full ?? turn.text))
                                .font(.geist(15))
                                .lineSpacing(3)
                                .foregroundStyle(mine ? .white : Palette.ink)
                                .multilineTextAlignment(.leading)
                                .fixedSize(horizontal: false, vertical: true)
                                .padding(.horizontal, 14)
                                .padding(.vertical, 10)
                                .background(mine ? Palette.blue : Palette.fill, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                            HStack(spacing: 6) {
                                if let query = turn.searched, !query.isEmpty {
                                    Label("searched the web", systemImage: "magnifyingglass").font(.geist(12))
                                }
                                Text(Self.clock.string(from: turn.time)).font(.geist(12)).monospacedDigit()
                            }
                            .foregroundStyle(Palette.faint)
                        }
                        .frame(maxWidth: .infinity, alignment: mine ? .trailing : .leading)
                        .padding(mine ? .leading : .trailing, 44)
                        .padding(.bottom, 14)
                        .id(turn.id)
                    }
                }
                .padding(.horizontal, Metrics.screenPadding)
                .padding(.top, 30)
                .padding(.bottom, 30)
            }
            .background(Palette.bg)
            .onAppear { if let last = session.agentChat.last { proxy.scrollTo(last.id, anchor: .bottom) } }
            .onChange(of: session.agentChat.count) { _, _ in
                if let last = session.agentChat.last { withAnimation { proxy.scrollTo(last.id, anchor: .bottom) } }
            }
        }
    }
}

// MARK: - Before you leave: the engine's final check

struct LeaveCheckSheet: View {
    @Environment(OnSiteSession.self) private var session
    @Environment(\.dismiss) private var dismiss
    let onLeave: () -> Void
    /// Set by "End visit": the sheet then shows where the office reads the visit.
    @State private var ended = false

    /// One group of the leave list under its caption; nothing when the group is empty.
    @ViewBuilder
    private func leaveGroup(_ title: String, _ flags: [Flag]) -> some View {
        if !flags.isEmpty {
            Text(title).captionStyle().padding(.bottom, 8)
            VStack(spacing: 0) {
                ForEach(Array(flags.enumerated()), id: \.offset) { index, flag in
                    NeedRow(flag: flag)
                    if index < flags.count - 1 { Divider().overlay(Palette.line) }
                }
            }
            .card(radius: 18)
            .padding(.bottom, 18)
        }
    }

    /// One plain sentence: what to fix while still here, and what was never photographed.
    private var summary: String {
        let fix = session.openCount, untaken = session.notCaptured.count
        if fix == 0 && untaken == 0 { return "Everything on the checklist is covered." }
        let fixPart = fix == 0 ? "Nothing to fix." : "\(fix) thing\(fix == 1 ? "" : "s") to fix while you are still here."
        let untakenPart = untaken == 0 ? "" : " \(untaken) not captured yet; the office will see \(untaken == 1 ? "it" : "them") as open."
        return fixPart + untakenPart
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Before you leave")
                .font(.geist(26, .bold))
                .foregroundStyle(Palette.ink)
                .padding(.top, 32)
                .padding(.bottom, 4)
            Group {
                if session.departureRunning {
                    Text("Checking everything once more…")
                } else if let note = session.engineNote {
                    Text(note)
                } else {
                    Text(summary)
                }
            }
            .font(.geist(15))
            .foregroundStyle(Palette.muted)
            .padding(.bottom, 16)

            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    leaveGroup("NEEDED FOR THE OFFER", session.neededForOffer)
                    leaveGroup("CAN WAIT FOR THE INSTALLATION", session.canWaitForInstall)
                    leaveGroup("FLAGGED FOR THE PLANNER", session.plannerNotes)

                    if !session.inspectionCues.isEmpty {
                        Text("FROM CONTEXT.MD · NON-BLOCKING").captionStyle().padding(.bottom, 8)
                        VStack(spacing: 0) {
                            ForEach(Array(session.inspectionCues.enumerated()), id: \.offset) { index, cue in
                                ContextCueRow(cue: cue)
                                if index < session.inspectionCues.count - 1 { Divider().overlay(Palette.line) }
                            }
                        }
                        .card(radius: 18)
                        .padding(.bottom, session.auditDiscrepancies.isEmpty ? 4 : 18)
                    }

                    if !session.auditDiscrepancies.isEmpty {
                        Text("CONTEXT DRIFT · SITE GOVERNS").captionStyle().padding(.bottom, 8)
                        VStack(spacing: 0) {
                            ForEach(Array(session.auditDiscrepancies.enumerated()), id: \.offset) { index, drift in
                                ContextDriftRow(drift: drift)
                                if index < session.auditDiscrepancies.count - 1 { Divider().overlay(Palette.line) }
                            }
                        }
                        .card(radius: 18)
                        .padding(.bottom, 4)
                    }
                }
            }

            if ended, let url = session.handoffURL {
                HandoffPanel(url: url, done: onLeave)
            } else {
            VStack(spacing: 10) {
                Button { dismiss() } label: {
                    Text(session.openCount == 0 ? "Stay" : "Stay and finish")
                        .font(.geist(16, .semibold))
                        .foregroundStyle(.white)
                        .frame(maxWidth: .infinity)
                        .frame(height: 50)
                        .background(Palette.blue, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                }
                Button {
                    // With something to hand over, show the office's link first; else just leave.
                    if session.handoffURL != nil { withAnimation(.snappy) { ended = true } } else { onLeave() }
                } label: {
                    Text(session.checkingCount > 0 ? "Checking the last photo…" : (session.openCount == 0 ? "End visit" : "End visit anyway"))
                        .font(.geist(16, .medium))
                        .foregroundStyle(session.checkingCount > 0 ? Palette.muted : Palette.ink)
                        .frame(maxWidth: .infinity)
                        .frame(height: 50)
                        .card(radius: 14, shadow: false)
                }
                // A photo still on its way would be lost with the visit.
                .disabled(session.checkingCount > 0)
            }
            .buttonStyle(.plain)
            .padding(.top, 12)
            }
        }
        .padding(.horizontal, Metrics.screenPadding)
        .padding(.bottom, 12)
        .background(Palette.bg)
        .task { await session.departureCheck() }
    }
}

/// After "End visit": the visit is with the office. Its page shows every answer with its photo or quote.
struct HandoffPanel: View {
    let url: URL
    let done: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Handed to the office")
                .font(.geist(18, .semibold))
                .foregroundStyle(Palette.ink)
            Text("The office can open this visit now: every answer with the photo or the words it came from.")
                .font(.geist(14))
                .foregroundStyle(Palette.muted)
                .fixedSize(horizontal: false, vertical: true)
            ShareLink(item: url) {
                Label("Send the link", systemImage: "square.and.arrow.up")
                    .font(.geist(16, .semibold))
                    .foregroundStyle(.white)
                    .frame(maxWidth: .infinity)
                    .frame(height: 50)
                    .background(Palette.blue, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
            }
            Link(destination: url) {
                Text("Open the office page")
                    .font(.geist(16, .medium))
                    .foregroundStyle(Palette.ink)
                    .frame(maxWidth: .infinity)
                    .frame(height: 50)
                    .card(radius: 14, shadow: false)
            }
            Button(action: done) {
                Text("Done")
                    .font(.geist(16, .medium))
                    .foregroundStyle(Palette.blue)
                    .frame(maxWidth: .infinity)
                    .frame(height: 44)
            }
        }
        .buttonStyle(.plain)
        .padding(.top, 12)
    }
}
