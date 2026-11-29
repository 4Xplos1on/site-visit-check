import SwiftUI

/// The project's checklist. It is the same checklist on-site mode fills from the photos and the conversation:
/// what is still needed, and every line with its answer. A tap on a line answers or changes it, "Add a line" adds
/// the rep's own, and "Edit" takes lines off the list (they can be put back).
/// Questions and photos outside this visit's job (the engine reads that from the client note) are not listed.
struct ChecklistView: View {
    @Environment(OnSiteSession.self) private var session

    var body: some View {
        OnSiteChecklistSheet(answersFirst: true)
            .navigationTitle("Checklist")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar(.visible, for: .navigationBar)
            .onAppear { session.prepare() }
    }
}

#Preview { NavigationStack { ChecklistView() }.environment(OnSiteSession()) }
