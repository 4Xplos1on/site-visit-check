import SwiftUI
import UIKit

enum OnSiteSheet: String, Identifiable {
    case checklist, vault, transcript, leave, clientContext, companyContext, searches, notifications, agent
    var id: String { rawValue }
}

/// On-site mode. The camera is the screen; everything else stays at the edges:
/// who the visit is for (top left), the one current notification (top), what the next photo is for
/// and the three controls (bottom).
struct OnSiteView: View {
    @Environment(OnSiteSession.self) private var session
    @StateObject private var camera = CameraController()
    @State private var sheet: OnSiteSheet?
    @State private var detail: Shot?
    @State private var flash = false
    @State private var askConsent = false
    @State private var askAgent = false
    @State private var bannerDrag: CGSize = .zero
    @State private var confirmStop = false

    var body: some View {
        ZStack {
            viewfinder
            shade

            VStack(spacing: 10) {
                topBar
                if let banner = session.banner {
                    BannerCard(banner: banner, shot: session.shot(banner.shotID), spoken: session.spokenBanner == banner.id) {
                        open(banner)
                    }
                    // A swipe up or to either side sends the card away at once.
                    .offset(x: bannerDrag.width, y: min(0, bannerDrag.height))
                    .opacity(1 - min(0.6, Double(max(abs(bannerDrag.width), -bannerDrag.height)) / 220))
                    .gesture(
                        DragGesture(minimumDistance: 12)
                            .onChanged { bannerDrag = $0.translation }
                            .onEnded { value in
                                if abs(value.translation.width) > 70 || value.translation.height < -36 {
                                    session.dismissBanner()
                                }
                                withAnimation(.snappy) { bannerDrag = .zero }
                            }
                    )
                    .id(banner.id)
                    .id(banner.id)
                    .transition(.move(edge: .top).combined(with: .opacity))
                }
                if let note = session.engineNote ?? session.speechNote {
                    statusLine(icon: "exclamationmark.triangle", text: note, fg: Palette.ink, bg: Palette.amber)
                }
                if session.recording {
                    RecordingPill(locked: session.recordingLocked)
                }
                if session.agentMode {
                    AgentPill(thinking: session.agentThinking || session.agentHeardEnd, speaking: session.agentSpeaking, stage: session.agentStage,
                              levels: session.micLevels) {
                        session.leaveAgent(spoken: false)
                    }
                }

                Spacer(minLength: 0)

                // "Next photo replaces …" sits above the listening line, on the same left edge.
                if let old = session.shot(session.retakeOf) {
                    RetakeChip(title: old.title) { withAnimation(.snappy) { session.retakeOf = nil } }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .transition(.opacity)
                }
                LiveModeChip(
                    active: session.liveMode || session.recording,
                    // Yellow only while a photo it took is being checked. The quick look at each frame (about
                    // once a second) keeps it green: it used to flash yellow every time, which read as a fault.
                    checking: session.checkingCount > 0,
                    status: session.checkingCount > 0 ? "Running full check…" : session.liveStatus
                ) {
                    session.toggleLiveMode()
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                HStack(alignment: .bottom, spacing: 10) {
                    CaptionLine(text: session.caption, listening: session.listeningToVisit, levels: session.micLevels) {
                        if session.listeningToVisit { sheet = .transcript } else { askConsent = true }
                    }
                    // What was looked up during the visit, one thread per subject.
                    if !session.searchThreads.isEmpty {
                        Button { sheet = .searches } label: {
                            Image(systemName: "magnifyingglass")
                                .font(.system(size: 16, weight: .semibold))
                                .foregroundStyle(.white)
                                .frame(width: 44, height: 44)
                                .glass(in: Circle())
                                .overlay(alignment: .topTrailing) {
                                    Text("\(session.searchThreads.count)")
                                        .font(.geist(11, .bold))
                                        .foregroundStyle(.white)
                                        .frame(minWidth: 18, minHeight: 18)
                                        .background(Palette.blue, in: Capsule())
                                        .offset(x: 4, y: -4)
                                }
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel("Searches")
                        .transition(.scale.combined(with: .opacity))
                    }
                }
                controls
            }
            .padding(.horizontal, 16)
            .padding(.top, 6)
            .padding(.bottom, 8)
            // The camera screen has nothing to type into, so it never makes room for a keyboard. (After typing
            // in a context note opened from here, the keyboard's space stayed reserved and the shutter row
            // sat in the middle of the screen.)
            .ignoresSafeArea(.keyboard, edges: .bottom)

            Color.white
                .ignoresSafeArea()
                .opacity(flash ? 0.8 : 0)
                .allowsHitTesting(false)
        }
        .background(Color.black)
        .preferredColorScheme(.dark)
        .onChange(of: sheet) { _, now in
            // A sheet closed: make sure no keyboard is left behind it.
            if now == nil {
                UIApplication.shared.sendAction(#selector(UIResponder.resignFirstResponder), to: nil, from: nil, for: nil)
            }
        }
        .sheet(item: $sheet) { which in
            Group {
                switch which {
                case .checklist: OnSiteChecklistSheet()
                case .vault: PhotoVaultView()
                case .transcript: LiveTranscriptView()
                case .searches: SearchThreadsView()
                case .notifications: NotificationCentreView { banner in openFromCentre(banner) }
                case .agent: AgentChatView()
                case .clientContext: NavigationStack { ClientContextView() }
                case .companyContext: NavigationStack { CompanyContextView() }
                case .leave:
                    LeaveCheckSheet {
                        // Close the sheet first, then the camera: closing both in one step is ignored by the system.
                        sheet = nil
                        Task { @MainActor in
                            try? await Task.sleep(for: .milliseconds(450))
                            session.stopListening()
                            session.isOpen = false
                            // The visit is over: the office keeps its link, the next visit starts empty.
                            session.endVisit()
                        }
                    }
                }
            }
            .environment(session)
            .preferredColorScheme(.light)
            .presentationDetents(which == .leave ? [.fraction(0.75), .large] : [.large])
            .presentationDragIndicator(.visible)
            .presentationCornerRadius(24)
        }
        .fullScreenCover(item: $detail) { shot in
            PhotoCheckDetail(shotID: shot.id).environment(session)
        }
        .confirmationDialog("Turn the agent on?", isPresented: $askAgent, titleVisibility: .visible) {
            Button("Turn on") { session.toggleVoice() }
            Button("Not now", role: .cancel) {}
        } message: {
            Text("It listens for \u{201C}hey agent\u{201D}, so the microphone is on while it is on. If the homeowner is in the room, ask them first. Asked once per visit.")
        }
        .confirmationDialog("Listen to the conversation?", isPresented: $askConsent, titleVisibility: .visible) {
            Button("They agreed, start listening") { session.startListening() }
            Button("Photos only", role: .cancel) {}
        } message: {
            Text("Ask the homeowner first. The recording is sent to our engine to be written down and checked against the photos.")
        }
        .alert("Stop recording?", isPresented: $confirmStop) {
            Button("Stop recording", role: .destructive) {
                withAnimation(.snappy) {
                    session.recording = false
                    session.recordingLocked = false
                }
            }
            Button("Keep recording", role: .cancel) {}
        } message: {
            Text("It is locked so it can't stop by accident.")
        }
        .onAppear {
            // On-site mode keeps the screen on, like a film: the phone must not dim and lock in the rep's hand.
            UIApplication.shared.isIdleTimerDisabled = true
            let activeSession = session
            let activeCamera = camera
            camera.onLiveLocalHint = { [weak activeSession] hint in
                activeSession?.setLiveLocalHint(hint)
            }
            camera.onCandidateFrame = { [weak activeSession, weak activeCamera] frame, qa in
                guard let activeSession else { return }
                activeSession.evaluateLiveFrame(frame, qa: qa) {
                    activeCamera?.markSceneCaptured()
                    shutter()
                }
            }
            camera.start()
            camera.setLiveScanning(shouldLiveScan)
            session.start()
            if let name = session.launchSheet, let which = OnSiteSheet(rawValue: name) {
                session.launchSheet = nil
                // Design review aid: `-sheetDelay 20` opens the sheet after the test photo and lines have been answered.
                let wait = UserDefaults.standard.double(forKey: "sheetDelay")
                if wait > 0 {
                    Task { @MainActor in
                        try? await Task.sleep(for: .seconds(wait))
                        sheet = which
                    }
                } else {
                    sheet = which
                }
            }
        }
        .onChange(of: shouldLiveScan) { _, active in
            camera.setLiveScanning(active)
        }
        .onDisappear {
            UIApplication.shared.isIdleTimerDisabled = false
            camera.setLiveScanning(false)
            camera.stop()
        }
    }

    /// A notification tapped in the notification centre: the centre gives way to what it is about.
    private func openFromCentre(_ banner: Banner) {
        if banner.opensAgent {
            sheet = .agent
        } else if banner.opensSearches {
            sheet = .searches
        } else if banner.opensTranscript {
            sheet = .transcript
        } else if let shot = session.shot(banner.shotID) {
            // A sheet and a full-screen cover can't change in the same step: close first, then open.
            sheet = nil
            Task { @MainActor in
                try? await Task.sleep(for: .milliseconds(450))
                detail = shot
            }
        } else {
            sheet = .checklist
        }
    }

    private func open(_ banner: Banner) {
        if banner.opensAgent {
            sheet = .agent
        } else if banner.opensSearches {
            session.banner = nil
            sheet = .searches
        } else if banner.opensTranscript {
            session.banner = nil
            sheet = .transcript
        } else if banner.opensChecklist {
            sheet = .checklist
        } else if let shot = session.shot(banner.shotID) {
            detail = shot
        }
    }

    // MARK: Camera

    @ViewBuilder
    private var viewfinder: some View {
        if camera.available {
            CameraPreview(session: camera.session).ignoresSafeArea()
        } else {
            CameraUnavailable().ignoresSafeArea()
        }
    }

    private var shade: some View {
        VStack(spacing: 0) {
            LinearGradient(colors: [.black.opacity(0.45), .clear], startPoint: .top, endPoint: .bottom)
                .frame(height: 150)
            Spacer()
            LinearGradient(colors: [.clear, .black.opacity(0.6)], startPoint: .top, endPoint: .bottom)
                .frame(height: 300)
        }
        .ignoresSafeArea()
        .allowsHitTesting(false)
    }

    // MARK: Top

    private var topBar: some View {
        @Bindable var session = session
        return HStack(spacing: 10) {
            // The system menu, with a tick on the current project.
            Menu {
                Picker("File this visit under", selection: $session.project) {
                    ForEach(session.projects, id: \.name) { project in
                        Text(project.name).tag(project.name)
                    }
                }
                Divider()
                Button { sheet = .clientContext } label: { Label("Customer info", systemImage: "person.text.rectangle") }
                Button { sheet = .companyContext } label: { Label("Company info", systemImage: "building.2") }
            } label: {
                ProjectBubble(name: session.project, initials: session.projectInitials)
            }
            Spacer(minLength: 0)
            // The flash for the photos: off, automatic, on.
            Button { camera.nextFlash() } label: {
                Image(systemName: camera.flash == .on ? "bolt.fill" : camera.flash == .auto ? "bolt.badge.automatic.fill" : "bolt.slash.fill")
                    .font(.system(size: 17, weight: .semibold))
                    .foregroundStyle(camera.flash == .off ? .white : Palette.amber)
                    .frame(width: 48, height: 48)
                    .glass(in: Circle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(camera.flash == .on ? "Flash on" : camera.flash == .auto ? "Flash automatic" : "Flash off")
            // The Agent switch, as it was: on, it says the short lines about photos. While it is on the
            // microphone also listens for "hey agent", which opens the chat (the blue pill).
            Button {
                // The microphone needs the agreement once per visit; after that the switch answers at once.
                if session.voiceOn || session.listening || session.consentStored { session.toggleVoice() } else { askAgent = true }
            } label: {
                VoiceButton(on: session.voiceOn, speaking: session.agentSpeaking)
            }
            .buttonStyle(.plain)
            .accessibilityLabel(session.voiceOn ? "Agent on" : "Agent off")

            Button { sheet = .leave } label: {
                CloseGlyph()
                    .frame(width: 48, height: 48)
                    .glass(in: Circle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Leave on-site mode")
        }
    }

    private func statusLine(icon: String, text: String, fg: Color, bg: Color) -> some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: icon).font(.system(size: 11, weight: .semibold)).padding(.top, 2)
            Text(text).font(.geist(13, .medium)).lineLimit(3).multilineTextAlignment(.leading)
        }
        .foregroundStyle(fg)
        .padding(.horizontal, 12)
        .padding(.vertical, 7)
        .background(bg, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        .transition(.opacity)
    }

    // MARK: Bottom

    private var controls: some View {
        @Bindable var session = session
        return VStack(spacing: 16) {
            HStack {
                Button { sheet = .vault } label: {
                    PhotosButton(last: session.shots.last, checking: session.checkingCount > 0, attention: session.attentionCount)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Photos")
                .padding(.leading, 10)
                .frame(width: 124, alignment: .leading)

                Spacer()

                RecordShutter(recording: $session.recording, locked: $session.recordingLocked,
                              onPhoto: shutter, onAskStop: { confirmStop = true })

                Spacer()

                HStack(spacing: 10) {
                Button { sheet = .notifications } label: {
                    Image(systemName: "info")
                        .font(.system(size: 19, weight: .semibold))
                        .foregroundStyle(.white)
                        .frame(width: 52, height: 52)
                        .glass(in: Circle())
                        // No count here: Info is a record to look things up in. The one red number on the
                        // screen is the checklist's: what has to be fixed before leaving.
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Info, \(session.unseenNotices) new")

                Button { sheet = .checklist } label: {
                    Image(systemName: "checklist")
                        .font(.system(size: 19, weight: .semibold))
                        .foregroundStyle(.white)
                        .frame(width: 52, height: 52)
                        .glass(in: Circle())
                        .overlay(alignment: .topTrailing) {
                            if session.openCount > 0 {
                                CountBadge(count: session.openCount).offset(x: 6, y: -6)
                            } else if !session.notCaptured.isEmpty {
                                CountBadge(count: session.notCaptured.count, tone: Palette.muted).offset(x: 6, y: -6)
                            }
                        }
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Checklist, \(session.openCount) to fix, \(session.notCaptured.count) not photographed yet")
                }
                .padding(.trailing, 10)
                .frame(width: 124, alignment: .trailing)
            }
        }
    }

    private var shouldLiveScan: Bool {
        (session.liveMode || session.recording) && sheet == nil && detail == nil
    }

    private func shutter() {
        guard camera.available else { return }
        flash = true
        withAnimation(.easeOut(duration: 0.3)) { flash = false }
        camera.capture { image in session.addPhoto(image) }
    }
}

// MARK: - Top pieces

/// Which project this visit is filed under, with a dropdown in case it is the wrong one.
struct ProjectBubble: View {
    let name: String
    let initials: String

    var body: some View {
        HStack(spacing: 8) {
            InitialsAvatar(initials: initials, color: Palette.blue, size: 28)
            Text(name)
                .font(.geist(15, .semibold))
                .foregroundStyle(.white)
                .lineLimit(1)
            ChevronDownGlyph()
        }
        .padding(.leading, 8)
        .padding(.trailing, 14)
        .frame(height: 44)
        .glass(in: Capsule())
        .contentShape(Capsule())
    }
}

struct CheckGlyph: View {
    var color: Color = .white
    var body: some View {
        Path { p in
            p.move(to: CGPoint(x: 1, y: 7))
            p.addLine(to: CGPoint(x: 5.5, y: 11.5))
            p.addLine(to: CGPoint(x: 14, y: 2))
        }
        .stroke(color, style: StrokeStyle(lineWidth: 2.2, lineCap: .round, lineJoin: .round))
        .frame(width: 15, height: 13)
    }
}

/// The one notification on screen: what happened, in a line, and a tap for the detail.
struct BannerCard: View {
    let banner: Banner
    let shot: Shot?
    let spoken: Bool
    let onTap: () -> Void

    private var tone: Color { banner.status?.fg ?? banner.tone }
    private var soft: Color { banner.status?.bg ?? Palette.blueSoft }

    /// The photo with the engine's boxes, shown with the verdict when the engine pointed at something
    /// and the photo needs another look (not while checking, not for a photo that passed).
    private var boxed: Shot? {
        guard let shot, shot.image != nil, !shot.boxes.isEmpty,
              let status = banner.status, status != .checking, status != .checked else { return nil }
        return shot
    }

    var body: some View {
        Button(action: onTap) {
            VStack(alignment: .leading, spacing: 10) {
            if let boxed {
                BoxedPhoto(image: boxed.image, boxes: boxed.boxes)
                    .frame(maxWidth: .infinity)
                    .frame(height: 180)
            }
            HStack(spacing: 12) {
                leading
                VStack(alignment: .leading, spacing: 2) {
                    Text(banner.title)
                        .font(.geist(15, .semibold))
                        .foregroundStyle(Palette.ink)
                        .lineLimit(2)
                        .multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                    if banner.status == .checking && banner.message.isEmpty {
                        // The verdict's two lines are not here yet: their shape is.
                        VerdictSkeleton().padding(.top, 3)
                    } else {
                        Text(banner.message)
                            .font(.geist(13))
                            .foregroundStyle(Palette.muted)
                            .lineLimit(3)
                            .multilineTextAlignment(.leading)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    if spoken, banner.status != .checked {
                        Text("Also spoken")
                            .font(.geist(12, .medium))
                            .foregroundStyle(Palette.blue)
                    }
                }
                // The text takes all the width there is. (With a spacer beside it, the row gave the text
                // only half and "Checking the photo" was cut to "Checking the p…".)
                .frame(maxWidth: .infinity, alignment: .leading)
                Image(systemName: "chevron.right")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(Palette.faint)
            }
            }
            .padding(10)
            .padding(.trailing, 4)
            .background(.white, in: RoundedRectangle(cornerRadius: 20, style: .continuous))
            .shadow(color: .black.opacity(0.22), radius: 18, y: 6)
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder
    private var leading: some View {
        if let shot, shot.image != nil {
            ShotImage(image: shot.image)
                .frame(width: 46, height: 46)
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .overlay(alignment: .bottomTrailing) {
                    Image(systemName: banner.status?.icon ?? banner.icon)
                        .font(.system(size: 9, weight: .bold))
                        .foregroundStyle(.white)
                        .frame(width: 18, height: 18)
                        .background(tone, in: Circle())
                        .overlay(Circle().strokeBorder(.white, lineWidth: 1.5))
                        .offset(x: 4, y: 4)
                }
        } else {
            Image(systemName: banner.status?.icon ?? banner.icon)
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(tone)
                .frame(width: 46, height: 46)
                .background(soft, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
    }
}

/// Grey bars where the verdict's lines will be, while the engine checks the photo.
struct VerdictSkeleton: View {
    var widths: [CGFloat] = [190, 130]

    var body: some View {
        Pulse {
            VStack(alignment: .leading, spacing: 6) {
                ForEach(Array(widths.enumerated()), id: \.offset) { _, width in
                    RoundedRectangle(cornerRadius: 4, style: .continuous)
                        .fill(Palette.fillStrong)
                        .frame(width: width, height: 10)
                }
            }
        }
        .accessibilityLabel("Checking the photo")
    }
}

/// Fades its content in and out while something is loading; still when reduced motion is on.
struct Pulse<Content: View>: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var dim = false
    @ViewBuilder var content: () -> Content

    var body: some View {
        content()
            .opacity(dim ? 0.4 : 1)
            .onAppear {
                guard !reduceMotion else { return }
                withAnimation(.easeInOut(duration: 0.8).repeatForever(autoreverses: true)) { dim = true }
            }
    }
}

struct RecordingPill: View {
    var locked = false
    @State private var started = Date()

    var body: some View {
        TimelineView(.periodic(from: started, by: 1)) { context in
            let seconds = max(0, Int(context.date.timeIntervalSince(started)))
            HStack(spacing: 7) {
                Circle().fill(.white).frame(width: 8, height: 8)
                Text("REC").font(.geist(13, .semibold))
                Text(String(format: "%d:%02d", seconds / 60, seconds % 60))
                    .font(.geist(13, .medium))
                    .monospacedDigit()
                if locked {
                    Image(systemName: "lock.fill").font(.system(size: 10, weight: .bold))
                }
            }
            .foregroundStyle(.white)
            .padding(.horizontal, 12)
            .frame(height: 30)
            .background(Palette.redDark, in: Capsule())
        }
        .transition(.opacity)
    }
}

/// Shown from "hey agent" until "bye agent": what is said now goes to the agent. A tap ends it.
struct AgentPill: View {
    let thinking: Bool
    let speaking: Bool
    /// What it is doing while it thinks ("searching the web"), or empty.
    var stage = ""
    /// The microphone's loudness, for the graph while it listens.
    var levels: [CGFloat] = []
    let onEnd: () -> Void

    var body: some View {
        Button(action: onEnd) {
            HStack(spacing: 8) {
                // The voice graph always moves in this mode: with the rep's own voice while it listens, as a
                // running wave while it thinks, searches or answers.
                Group {
                    if thinking || speaking {
                        VoiceGlyph(on: true, speaking: true)
                    } else {
                        VoiceBars(levels: Array(levels.suffix(5)).map { max($0, 0.18) }, height: 18)
                    }
                }
                .frame(width: 26, height: 20)
                Text(thinking ? "Agent · \(stage.isEmpty ? "thinking" : stage)" : speaking ? "Agent · answering" : "Agent · listening")
                    .font(.geist(13, .semibold))
                    .contentTransition(.opacity)
                Text("tap to end")
                    .font(.geist(12))
                    .opacity(0.8)
            }
            .foregroundStyle(.white)
            .padding(.horizontal, 12)
            .frame(height: 32)
            .background(Palette.blue, in: Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("The agent is listening. Tap to end.")
        .transition(.opacity)
    }
}

// MARK: - Bottom pieces

/// The last thing that was said, one line. Before listening starts it is the button that starts it.
struct CaptionLine: View {
    let text: String?
    let listening: Bool
    var levels: [CGFloat] = []
    let onTap: () -> Void

    var body: some View {
        Button(action: onTap) {
            HStack(alignment: .top, spacing: 8) {
                if let text {
                    Text(text)
                        .font(.geist(15))
                        .lineLimit(2)
                        .multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                    // The voice graph: it moves with whoever is speaking.
                    if listening { VoiceBars(levels: levels).padding(.top, 1) }
                } else if listening {
                    Circle().fill(Palette.red).frame(width: 8, height: 8).padding(.top, 5)
                    VoiceBars(levels: levels)
                } else {
                    Image(systemName: "mic").font(.system(size: 12, weight: .semibold)).padding(.top, 1)
                    Text("Listen to the conversation").font(.geist(13, .semibold))
                }
            }
            .foregroundStyle(.white)
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .glass(in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        }
        .buttonStyle(.plain)
        .frame(maxWidth: .infinity, alignment: .leading)
        .animation(nil, value: text)
    }
}

/// Shown only while the next photo will replace one the engine asked to retake.
struct RetakeChip: View {
    let title: String
    let onCancel: () -> Void

    var body: some View {
        HStack(spacing: 8) {
            Text("Next photo replaces")
                .font(.geist(13, .medium))
                .foregroundStyle(.white.opacity(0.7))
            Text(title)
                .font(.geist(15, .semibold))
                .foregroundStyle(.white)
                .lineLimit(1)
            Button(action: onCancel) {
                CloseGlyph(size: 9).frame(width: 22, height: 22).background(.white.opacity(0.2), in: Circle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Don't replace")
        }
        .padding(.leading, 14)
        .padding(.trailing, 7)
        .frame(height: 36)
        .glass(in: Capsule())
    }
}

/// Toggle + status pill for hands-free Live Mode (clearest-frame picker + cheap gate before full 4 s check).
struct LiveModeChip: View {
    let active: Bool
    let checking: Bool
    let status: String
    let onToggle: () -> Void

    var body: some View {
        Button(action: onToggle) {
            HStack(spacing: 7) {
                if active {
                    Circle()
                        .fill(checking ? Palette.amber : Palette.green)
                        .frame(width: 8, height: 8)
                    Text("Live")
                        .font(.geist(13, .semibold))
                        .foregroundStyle(.white)
                    Text("· \(status)")
                        .font(.geist(13, .medium))
                        .foregroundStyle(.white.opacity(0.9))
                        .lineLimit(1)
                } else {
                    Image(systemName: "viewfinder")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(.white)
                    Text("Live scan")
                        .font(.geist(13, .semibold))
                        .foregroundStyle(.white)
                }
            }
            .padding(.horizontal, 12)
            .frame(height: 34)
            .glass(in: Capsule(), tint: active ? Palette.blue : nil)
        }
        .buttonStyle(.plain)
        .accessibilityLabel(active ? "Live scan on: \(status)" : "Start live scan")
    }
}

struct PhotosButton: View {
    let last: Shot?
    let checking: Bool
    let attention: Int

    var body: some View {
        Group {
            if let last {
                ShotImage(image: last.image, dark: true)
            } else {
                Color.black.opacity(0.5)
                    .overlay(Image(systemName: "photo.on.rectangle").font(.system(size: 18, weight: .medium)).foregroundStyle(.white))
            }
        }
        .frame(width: 52, height: 52)
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).strokeBorder(.white.opacity(last == nil ? 0 : 1), lineWidth: 2))
        .overlay {
            if checking {
                Pulse { RoundedRectangle(cornerRadius: 14, style: .continuous).fill(.white.opacity(0.45)) }
                    .frame(width: 52, height: 52)
                    .accessibilityLabel("Checking")
            }
        }
        // No red count on the photos either: a photo to retake is already in the checklist's count.
    }
}

struct CountBadge: View {
    let count: Int
    /// Red for what needs fixing; grey for a plain count.
    var tone: Color = Palette.red
    var body: some View {
        Text("\(count)")
            .font(.geist(12, .bold))
            .foregroundStyle(.white)
            .padding(.horizontal, 6)
            .frame(minWidth: 22, minHeight: 22)
            .background(tone, in: Capsule())
            .overlay(Capsule().strokeBorder(.white, lineWidth: 2))
            .contentTransition(.numericText())
    }
}

/// The shutter. Tap: a photo. Hold: it turns into record and a lock appears to its left;
/// let go to stop, or slide onto the lock to keep recording hands-free. A locked recording
/// only stops after a confirmation.
struct RecordShutter: View {
    @Binding var recording: Bool
    @Binding var locked: Bool
    let onPhoto: () -> Void
    let onAskStop: () -> Void
    /// Hold-to-record with its lock is part of the design and is on. It changes the look only: no video is saved yet.
    var allowsRecording = true

    @State private var holding = false
    @State private var slide: CGFloat = 0
    @State private var holdEnded = Date.distantPast

    private let lockOffset: CGFloat = 76
    /// The lock sits to the left of the shutter (the notification and checklist buttons are on the right).
    private var armed: Bool { slide < -(lockOffset - 26) }

    var body: some View {
        ZStack {
            if holding {
                LockTarget(armed: armed)
                    .offset(x: -lockOffset)
                    .transition(.scale(scale: 0.4).combined(with: .opacity))
                Text(armed ? "Release to lock" : "Slide to lock")
                    .font(.geist(12, .semibold))
                    .foregroundStyle(.white)
                    .padding(.horizontal, 10)
                    .frame(height: 24)
                    .background(.black.opacity(0.55), in: Capsule())
                    .fixedSize()
                    .offset(y: -58)
                    .transition(.opacity)
            }
            ShutterButton(recording: recording, locked: locked)
                .scaleEffect(holding ? 1.12 : 1)
        }
        .frame(width: 76, height: 76)
        .contentShape(Circle())
        .gesture(hold, including: allowsRecording ? .all : .subviews)
        .simultaneousGesture(TapGesture().onEnded { tapped() })
        .accessibilityLabel(locked ? "Stop recording" : (allowsRecording ? "Take photo. Hold to record, slide left to lock." : "Take photo"))
        .accessibilityAddTraits(.isButton)
    }

    private var hold: some Gesture {
        LongPressGesture(minimumDuration: 0.3)
            .sequenced(before: DragGesture(minimumDistance: 0))
            .onChanged { value in
                guard !locked, case .second(true, let drag) = value else { return }
                if !holding {
                    withAnimation(.snappy(duration: 0.2)) {
                        holding = true
                        recording = true
                    }
                }
                slide = drag?.translation.width ?? 0
            }
            .onEnded { _ in
                guard holding else { return }
                holdEnded = Date()
                withAnimation(.snappy(duration: 0.25)) {
                    if armed { locked = true } else { recording = false }
                    holding = false
                    slide = 0
                }
            }
    }

    private func tapped() {
        // Letting go after a hold can also register as a tap; ignore that one.
        guard Date().timeIntervalSince(holdEnded) > 0.4, !holding else { return }
        if locked {
            onAskStop()
        } else if recording {
            withAnimation(.snappy) { recording = false }
        } else {
            onPhoto()
        }
    }
}

struct LockTarget: View {
    let armed: Bool

    var body: some View {
        Image(systemName: armed ? "lock.fill" : "lock.open.fill")
            .font(.system(size: 17, weight: .semibold))
            .foregroundStyle(armed ? Palette.redDark : .white)
            .frame(width: 46, height: 46)
            .background(armed ? Color.white : Color.black.opacity(0.55), in: Circle())
            .overlay(Circle().strokeBorder(.white.opacity(armed ? 0 : 0.5), lineWidth: 1))
            .scaleEffect(armed ? 1.18 : 1)
            .animation(.snappy(duration: 0.15), value: armed)
    }
}

struct ShutterButton: View {
    let recording: Bool
    var locked = false

    var body: some View {
        ZStack {
            Circle().strokeBorder(.white, lineWidth: 4).frame(width: 76, height: 76)
            if locked {
                RoundedRectangle(cornerRadius: 8, style: .continuous).fill(Palette.red).frame(width: 30, height: 30)
            } else if recording {
                Circle().fill(Palette.red).frame(width: 62, height: 62)
            } else {
                Circle().fill(.white).frame(width: 62, height: 62)
            }
        }
        .frame(width: 76, height: 76)
        .overlay(alignment: .topTrailing) {
            if locked {
                Image(systemName: "lock.fill")
                    .font(.system(size: 10, weight: .bold))
                    .foregroundStyle(Palette.redDark)
                    .frame(width: 24, height: 24)
                    .background(.white, in: Circle())
                    .offset(x: 3, y: -3)
            }
        }
        .contentShape(Circle())
    }
}

// MARK: - The card that opens on-site mode (shown while an appointment is running)

struct OnSiteCard: View {
    let started: Bool
    let openCount: Int

    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: "camera.viewfinder")
                .font(.system(size: 19, weight: .semibold))
                .foregroundStyle(.white)
                .frame(width: 46, height: 46)
                .background(.white.opacity(0.16), in: RoundedRectangle(cornerRadius: 13, style: .continuous))
            VStack(alignment: .leading, spacing: 3) {
                Text(started ? "Back to on-site mode" : "On-site mode")
                    .font(.geist(18, .semibold))
                    .foregroundStyle(.white)
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
                Text(started ? "CODE University · \(openCount) still open" : "CODE University")
                    .font(.geist(14))
                    .foregroundStyle(.white.opacity(0.8))
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
            }
            Spacer(minLength: 0)
            Image(systemName: "chevron.right")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(.white)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 13)
        .background(Palette.blue, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
        .shadow(color: Palette.blue.opacity(0.28), radius: 12, y: 6)
    }
}
