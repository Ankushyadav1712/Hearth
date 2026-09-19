import SwiftUI

/// What the menu's buttons do. The app wires these to the system (System/AppModel.swift); the
/// render tests pass stand-ins that do nothing.
@MainActor
protocol MenuActions: AnyObject {
    func openNotes()
    func showLog()
    func quit()
}

/// The panel under the menu-bar icon. It only draws a MenuState: every decision (which
/// warnings, which cards, what the header says) is made in Core/Menu.swift. All text that comes
/// from Hearth goes through Text(verbatim:), so nothing in it is read as Markdown or a link.
struct MenuView: View {
    let state: MenuState
    let actions: MenuActions
    let scrolls: Bool

    @State private var open: Set<Int>

    /// `scrolls: false` and `open` are for the render tests, which draw everything at once.
    init(state: MenuState, actions: MenuActions, scrolls: Bool = true, open: Set<Int> = []) {
        self.state = state
        self.actions = actions
        self.scrolls = scrolls
        _open = State(initialValue: open)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            header
            if !state.warnings.isEmpty {
                Divider()
                warnings
            }
            Divider()
            cardSection
            Divider()
            footer
        }
        .padding(12)
        .frame(width: 380)
    }

    // --- header -----------------------------------------------------------------------------

    private var header: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 6) {
                MenuIcon(state: state)
                Text("Hearth").font(.headline)
            }
            ForEach(Array(state.header.enumerated()), id: \.offset) { _, line in
                wrapped(line).font(.callout)
            }
            ForEach(Array(state.summary.enumerated()), id: \.offset) { _, line in
                wrapped(line).font(.caption).foregroundStyle(.secondary)
            }
            if let next = state.nextRun {
                wrapped(next).font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    // --- warnings ---------------------------------------------------------------------------

    private var warnings: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(Array(state.warnings.enumerated()), id: \.offset) { _, warning in
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Image(systemName: symbol(for: warning.level))
                        .foregroundStyle(color(for: warning.level))
                    VStack(alignment: .leading, spacing: 2) {
                        wrapped(warning.text).font(.callout)
                        if !warning.fix.isEmpty {
                            wrapped("→ " + warning.fix)
                                .font(.caption.monospaced())
                                .foregroundStyle(.secondary)
                                .textSelection(.enabled)
                        }
                    }
                }
            }
        }
    }

    private func symbol(for level: String) -> String {
        switch level {
        case "error": return "xmark.octagon.fill"
        case "warn": return "exclamationmark.triangle.fill"
        default: return "info.circle"
        }
    }

    private func color(for level: String) -> Color {
        switch level {
        case "error": return .red
        case "warn": return .orange
        default: return .secondary
        }
    }

    // --- cards ------------------------------------------------------------------------------

    @ViewBuilder
    private var cardSection: some View {
        if state.cards.isEmpty && state.more > 0 {
            Text("Cards are waiting: see them in the dashboard.")
                .font(.callout)
                .foregroundStyle(.secondary)
        } else if state.cards.isEmpty {
            Text("No cards waiting.").font(.callout).foregroundStyle(.secondary)
        } else if scrolls {
            // Always: one card's details (a long email body, say) can be taller than the screen.
            ScrollView { cardList }.frame(maxHeight: 420)
        } else {
            cardList
        }
    }

    private var cardList: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Waiting").font(.subheadline.weight(.semibold))
            ForEach(state.cards, id: \.id) { card in
                cardRow(card)
            }
            if state.more > 0 {
                wrapped("\(state.more) more in the dashboard")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func cardRow(_ card: CardView) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            wrapped(card.title).font(.callout.weight(.medium))
            if !card.why.isEmpty {
                wrapped(card.why).font(.caption).foregroundStyle(.secondary)
            }
            Button(open.contains(card.id) ? "Hide details" : "Details") {
                if open.contains(card.id) { open.remove(card.id) } else { open.insert(card.id) }
            }
            .controlSize(.small)
            if open.contains(card.id) {
                details(card)
            }
        }
    }

    private func details(_ card: CardView) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            if !card.verb.isEmpty {
                wrapped(card.verb).font(.caption.weight(.semibold))
            }
            ForEach(Array(card.details.enumerated()), id: \.offset) { _, detail in
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Text(verbatim: detail.label)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .frame(width: 72, alignment: .leading)
                    wrapped(detail.value).font(.caption).textSelection(.enabled)
                }
            }
            if !card.consequence.isEmpty {
                wrapped(card.consequence).font(.caption.italic())
            }
            Text("Run or dismiss it in the dashboard, or with `hearth cards`.")
                .font(.caption2)
                .foregroundStyle(.secondary)
        }
        .padding(8)
        .background(RoundedRectangle(cornerRadius: 6).fill(Color.secondary.opacity(0.08)))
    }

    // --- footer -----------------------------------------------------------------------------

    private var footer: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Button("Open notes") { actions.openNotes() }
                    .disabled(!notesAvailable)
                Button("Show log") { actions.showLog() }
                    .disabled(!state.logAvailable)
                Spacer()
                Button("Quit") { actions.quit() }
            }
            if state.notes == .protected {
                Text("Your notes are in a protected folder: open them in Finder.")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var notesAvailable: Bool {
        if case .open = state.notes { return true }
        return false
    }

    private func wrapped(_ text: String) -> some View {
        Text(verbatim: text).fixedSize(horizontal: false, vertical: true)
    }
}

/// The menu-bar icon: a flame, the flame and a number when cards are waiting, an hourglass
/// during a run, a warning triangle when something needs attention.
struct MenuIcon: View {
    let state: MenuState

    var body: some View {
        switch state.icon {
        case .ok:
            Image(systemName: "flame").accessibilityLabel("Hearth")
        case .cards:
            HStack(spacing: 2) {
                Image(systemName: "flame")
                Text(verbatim: String(state.count))
            }
            .accessibilityLabel("Hearth: cards waiting")
        case .running:
            Image(systemName: "hourglass").accessibilityLabel("Hearth: running")
        case .attention:
            Image(systemName: "exclamationmark.triangle").accessibilityLabel("Hearth: attention")
        }
    }
}
