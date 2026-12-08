import SwiftUI
import ZopediaKit

enum AppTab: Hashable {
    case chat
    case wiki
    case research
    case settings
}

struct MainView: View {
    @Environment(AppEnvironment.self) private var app

    @State private var tab: AppTab = .chat
    @State private var store: ChatStore?
    @State private var wikiPendingPath: String?

    var body: some View {
        Group {
            if let store {
                tabs(store)
            } else {
                ProgressView()
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(ZTheme.background)
            }
        }
        .onAppear {
            guard store == nil else { return }
            let created = ChatStore(app: app)
            store = created
            Task {
                await created.load(forceRefresh: false)
            }
        }
    }

    private func tabs(_ store: ChatStore) -> some View {
        TabView(selection: $tab) {
            ChatTabView(store: store)
                .tabItem {
                    Label("Chat", systemImage: "bubble.left.and.text.bubble.right")
                }
                .tag(AppTab.chat)

            WikiHomeView(pendingPath: $wikiPendingPath)
                .tabItem {
                    Label("Wiki", systemImage: "books.vertical")
                }
                .tag(AppTab.wiki)

            ResearchHomeView()
                .tabItem {
                    Label("Research", systemImage: "flask")
                }
                .tag(AppTab.research)

            SettingsView()
                .tabItem {
                    Label("Settings", systemImage: "gearshape")
                }
                .tag(AppTab.settings)
        }
        .tint(ZTheme.primary)
        .background(TabBarTapObserver())
        .environment(\.openURL, OpenURLAction { url in
            if let path = WikiLinkPreprocessor.pagePath(from: url) {
                wikiPendingPath = path
                tab = .wiki
                return .handled
            }
            return .systemAction
        })
        .onReceive(NotificationCenter.default.publisher(for: .selectChatTab)) { _ in
            tab = .chat
        }
    }
}

private struct ChatTabView: View {
    @Environment(\.horizontalSizeClass) private var sizeClass

    let store: ChatStore

    var body: some View {
        if sizeClass == .regular {
            NavigationSplitView {
                ChatSidebarList(store: store)
            } detail: {
                conversation
            }
        } else {
            ChatDrawerContainer(store: store)
        }
    }

    private var conversation: some View {
        ChatDetailView(
            thread: store.activeThread,
            isNew: store.isNewActive,
            onThreadUpdated: store.applyUpdate
        )
        .id("\(store.activeThread.id)-\(store.refreshTick)")
    }
}

/// Phone Chat tab: the conversation with a left-edge swipe that reveals the
/// chat history drawer. The iPad split view keeps its permanent sidebar.
private struct ChatDrawerContainer: View {
    let store: ChatStore

    @State private var isOpen = false
    @State private var translation: CGFloat = 0

    var body: some View {
        GeometryReader { geometry in
            let width = min(340, geometry.size.width * 0.86)
            let offset = drawerOffset(width: width)
            let progress = Double((offset + width) / width)

            ZStack(alignment: .leading) {
                NavigationStack {
                    ChatDetailView(
                        thread: store.activeThread,
                        isNew: store.isNewActive,
                        onThreadUpdated: store.applyUpdate
                    )
                    .id("\(store.activeThread.id)-\(store.refreshTick)")
                    .toolbar {
                        ToolbarItem(placement: .topBarLeading) {
                            Button(action: openDrawer) {
                                Image(systemName: "line.3.horizontal")
                            }
                            .accessibilityLabel("Chats")
                        }
                    }
                }

                if progress > 0.01 {
                    Color.black.opacity(0.28 * progress)
                        .ignoresSafeArea()
                        .onTapGesture(perform: closeDrawer)
                }

                ChatHistoryDrawer(store: store, onClose: closeDrawer)
                    .frame(width: width)
                    .background(ZTheme.sidebar)
                    .background(ZTheme.sidebar.ignoresSafeArea(edges: .vertical))
                    .offset(x: offset)
                    .shadow(color: .black.opacity(0.18 * progress), radius: 16, x: 4)
                    .zIndex(1)
            }
            .simultaneousGesture(drawerGesture(width: width))
        }
    }

    private func drawerOffset(width: CGFloat) -> CGFloat {
        let base: CGFloat = isOpen ? 0 : -width
        return min(0, max(-width, base + translation))
    }

    private func openDrawer() {
        withAnimation(.interactiveSpring(response: 0.32, dampingFraction: 0.86)) {
            isOpen = true
            translation = 0
        }
    }

    private func closeDrawer() {
        withAnimation(.interactiveSpring(response: 0.32, dampingFraction: 0.86)) {
            isOpen = false
            translation = 0
        }
    }

    private func drawerGesture(width: CGFloat) -> some Gesture {
        DragGesture(minimumDistance: 12, coordinateSpace: .local)
            .onChanged { value in
                let horizontal = abs(value.translation.width) > abs(value.translation.height)
                guard horizontal else { return }
                if isOpen {
                    translation = min(0, value.translation.width)
                } else if value.startLocation.x < 28, value.translation.width > 0 {
                    translation = value.translation.width
                }
            }
            .onEnded { value in
                let horizontal = abs(value.translation.width) > abs(value.translation.height)
                guard horizontal else {
                    snapBack()
                    return
                }
                if isOpen {
                    let shouldClose = value.translation.width < -width * 0.35
                        || value.predictedEndTranslation.width < -width * 0.5
                    withAnimation(.interactiveSpring(response: 0.3, dampingFraction: 0.86)) {
                        isOpen = !shouldClose
                        translation = 0
                    }
                } else if value.startLocation.x < 28 {
                    let shouldOpen = value.translation.width > width * 0.3
                        || value.predictedEndTranslation.width > width * 0.5
                    withAnimation(.interactiveSpring(response: 0.3, dampingFraction: 0.86)) {
                        isOpen = shouldOpen
                        translation = 0
                    }
                } else {
                    snapBack()
                }
            }
    }

    private func snapBack() {
        guard translation != 0 else { return }
        withAnimation(.interactiveSpring(response: 0.3, dampingFraction: 0.86)) {
            translation = 0
        }
    }
}
