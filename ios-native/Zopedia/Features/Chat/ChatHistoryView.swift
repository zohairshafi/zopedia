import SwiftUI
import ZopediaKit

/// The slide-out chat history pane. Selecting a thread or starting a new chat
/// closes the drawer through `onClose`.
struct ChatHistoryDrawer: View {
    @Environment(\.scenePhase) private var scenePhase

    let store: ChatStore
    let onClose: () -> Void

    @State private var renameTarget: ChatThread?
    @State private var renameText = ""

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Text("Chats")
                    .font(.title3.weight(.semibold))
                    .foregroundStyle(ZTheme.foreground)
                Spacer(minLength: 0)
                Button(action: onClose) {
                    Image(systemName: "xmark")
                        .font(.body.weight(.semibold))
                        .foregroundStyle(ZTheme.mutedForeground)
                        .frame(width: 36, height: 36)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Close chats")
            }
            .padding(.horizontal, 16)
            .padding(.top, 8)
            .padding(.bottom, 4)

            List {
                if let errorMessage = store.errorMessage {
                    Section {
                        Text(errorMessage)
                            .font(.callout)
                            .foregroundStyle(ZTheme.destructive)
                            .listRowBackground(Color.clear)
                    }
                }

                ForEach(store.threads) { thread in
                    Button {
                        store.open(thread)
                        onClose()
                    } label: {
                        ChatThreadRow(thread: thread)
                    }
                    .buttonStyle(.plain)
                    .listRowBackground(
                        thread.id == store.activeThread.id
                            ? ZTheme.muted
                            : Color.clear
                    )
                    .swipeActions(edge: .leading) {
                        Button {
                            beginRename(thread)
                        } label: {
                            Label("Rename", systemImage: "pencil")
                        }
                        .tint(ZTheme.primary)
                    }
                    .swipeActions(edge: .trailing) {
                        Button(role: .destructive) {
                            Task { await store.delete(thread) }
                        } label: {
                            Label("Delete", systemImage: "trash")
                        }
                        .tint(ZTheme.destructive)
                    }
                    .contextMenu {
                        Button("Rename") { beginRename(thread) }
                        Button("Delete", role: .destructive) {
                            Task { await store.delete(thread) }
                        }
                    }
                }
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
            .overlay { emptyOverlay }
            .refreshable { await store.load(forceRefresh: true) }

            Divider()
                .overlay(ZTheme.border)

            Button {
                store.startNewChat()
                onClose()
            } label: {
                Label("New Chat", systemImage: "square.and.pencil")
                    .font(.body.weight(.medium))
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 12)
            }
            .buttonStyle(.borderedProminent)
            .tint(ZTheme.primary)
            .padding(12)
        }
        .frame(maxHeight: .infinity)
        .background(ZTheme.sidebar)
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                Task { await store.load(forceRefresh: true) }
            }
        }
        .alert("Rename chat", isPresented: renameAlertBinding) {
            TextField("Title", text: $renameText)
            Button("Cancel", role: .cancel) {}
            Button("Save") {
                if let thread = renameTarget {
                    Task { await store.rename(thread, to: renameText) }
                }
            }
        }
    }

    @ViewBuilder
    private var emptyOverlay: some View {
        if store.isLoading && store.threads.isEmpty {
            ProgressView()
        } else if store.threads.isEmpty && store.errorMessage == nil {
            ContentUnavailableView(
                "No chats yet",
                systemImage: "bubble.left.and.bubble.right",
                description: Text("Start a chat and it will appear here.")
            )
        }
    }

    private var renameAlertBinding: Binding<Bool> {
        Binding(
            get: { renameTarget != nil },
            set: { if !$0 { renameTarget = nil } }
        )
    }

    private func beginRename(_ thread: ChatThread) {
        renameTarget = thread
        renameText = thread.title
    }
}

struct ChatThreadRow: View {
    let thread: ChatThread

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(thread.title)
                .lineLimit(1)
                .foregroundStyle(ZTheme.foreground)
            HStack(spacing: 6) {
                Text(thread.updatedAt, format: .relative(presentation: .named))
                Text("·")
                Text(thread.messageCount == 1 ? "1 message" : "\(thread.messageCount) messages")
            }
            .font(.caption)
            .foregroundStyle(ZTheme.mutedForeground)
        }
        .padding(.vertical, 2)
    }
}
