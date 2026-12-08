import Foundation
import Observation
import os
import ZopediaKit

struct ChatBranchInfo: Equatable {
    let index: Int
    let count: Int
}

@MainActor
@Observable
final class ChatViewModel {
    private static let logger = Logger(subsystem: "com.zopedia.client", category: "chat")

    let thread: ChatThread

    /// Every stored message, including alternate branches.
    private(set) var allMessages: [ChatMessage] = []
    /// The single root-to-leaf path currently displayed.
    private(set) var messages: [ChatMessage] = []
    private(set) var liveMessage: ChatMessage?
    private(set) var liveRevision = 0
    private(set) var toolStatus: String?
    private(set) var toolStatusSince: Date?
    private(set) var isStreaming = false
    private(set) var isCompacting = false
    /// The server is still generating this thread's answer after the client
    /// lost the stream; the UI shows a placeholder while polling.
    private(set) var isWaitingForServer = false
    private(set) var isLoading = true
    private(set) var errorMessage: String?
    private(set) var title: String
    private(set) var needsRecovery = false

    var draft = ""

    var canSend: Bool {
        !isStreaming
            && !isWaitingForServer
            && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    /// Completed messages plus the in-flight one, in a single list so SwiftUI
    /// keeps the assistant row's identity when the stream finishes.
    var displayMessages: [ChatMessage] {
        var result = messages
        if let liveMessage { result.append(liveMessage) }
        return result
    }

    var userMessages: [ChatMessage] {
        messages.filter { $0.role == .user }
    }

    var lastVisibleAssistantID: String? {
        messages.last(where: { $0.role == .assistant })?.id
    }

    var isLogging: Bool {
        app.chatOptions.isLogging(threadID: thread.id)
    }

    private var savesHistory: Bool {
        (app.permissions?.canSaveChatHistory ?? true) && isLogging
    }

    private let app: AppEnvironment
    private var isNewThread: Bool
    private var assembler = ChatStreamAssembler()
    private var streamTask: Task<Void, Never>?
    private var generationPollTask: Task<Void, Never>?
    private var publishTask: Task<Void, Never>?
    private var firstUserText: String?
    private var currentUserMessageID: String?
    private var assistantMessageID: String?
    private var assistantCreatedAt = Date()
    private var partialAppended = false
    private var isBackgroundSuspended = false
    private var didAttemptTitle = false
    private var didScheduleTitle = false
    private var didSaveThread = false
    private var selectedBranches: [String: String] = [:]
    private var streamingParentID: String?
    private let onThreadUpdated: ((ChatThread) -> Void)?

    init(
        thread: ChatThread,
        app: AppEnvironment,
        isNew: Bool,
        onThreadUpdated: ((ChatThread) -> Void)? = nil
    ) {
        self.thread = thread
        self.app = app
        self.isNewThread = isNew
        self.title = thread.title
        self.onThreadUpdated = onThreadUpdated
    }

    func load() async {
        if let cache = app.cache, let cached = await cache.loadThread(thread.id) {
            allMessages = cached.messages.map { $0.normalized() }
            rebuildVisiblePath()
            title = cached.thread.title
        }

        isLoading = messages.isEmpty
        defer { isLoading = false }

        // A generation may still be running server-side from before this view
        // existed (navigated away, app relaunched, SSE dropped). Ask the
        // server and poll instead of assuming the chat has no answer.
        if let chat = app.chat {
            _ = await resumePendingGeneration(chat)
        }

        guard !isNewThread, let chat = app.chat else {
            generateTitleIfNeeded()
            return
        }

        do {
            let response = try await chat.getThread(thread.id)
            allMessages = mergeServerMessages(response.messages)
            rebuildVisiblePath()
            applyServerTitle(response.thread.title)
            await app.cache?.saveThread(response.thread, messages: allMessages)
            errorMessage = nil
        } catch let error as APIError {
            if case .http(let status, _) = error, status == 404 {
                // A local-only thread has no server row yet; keep the cache.
                if allMessages.isEmpty {
                    rebuildVisiblePath()
                }
            } else if error != .cancelled {
                errorMessage = errorText(error)
            }
        } catch {
            errorMessage = error.localizedDescription
        }

        generateTitleIfNeeded()
    }

    func send(
        imageBase64: String? = nil,
        imageData: Data? = nil,
        imageName: String? = nil,
        extractedText: String? = nil,
        attachmentName: String? = nil
    ) async {
        let typed = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        var pieces: [String] = []
        if !typed.isEmpty {
            pieces.append(typed)
        }
        if let extractedText, !extractedText.isEmpty {
            let label = attachmentName.map { "[PDF: \($0)]" } ?? "[PDF]"
            pieces.append("\(label)\n\(extractedText)")
        }
        var contentText = pieces.joined(separator: "\n\n")
        if contentText.isEmpty, imageBase64 != nil {
            contentText = "[image attachment]"
        }

        guard !contentText.isEmpty,
              !isStreaming,
              !isWaitingForServer,
              let client = app.client,
              let chat = app.chat else {
            return
        }

        draft = ""
        errorMessage = nil

        var localImageName: String?
        if let imageData, let imageName {
            do {
                try AttachmentProcessor.save(
                    imageData,
                    named: imageName,
                    in: app.cacheRoot.appendingPathComponent("attachments", isDirectory: true)
                )
                localImageName = imageName
            } catch {
                errorMessage = "Could not save the image locally: \(errorText(error))"
            }
        }

        let parentID = messages.last?.id
        let userMessage = ChatMessage(
            id: UUID().uuidString,
            role: .user,
            content: .text(contentText),
            parentID: parentID,
            createdAt: Date(),
            localImageName: localImageName
        )
        allMessages.append(userMessage)
        if let parentID {
            selectedBranches[parentID] = userMessage.id
        }
        rebuildVisiblePath()
        currentUserMessageID = userMessage.id
        if firstUserText == nil {
            firstUserText = typed.isEmpty ? (attachmentName ?? "Attachment") : typed
        }

        // Persist the prompt before the answer arrives. If the user navigates
        // away mid-generation, the recovered view and drawer still have the
        // conversation; the server's answer is merged back into it later.
        let pendingThread = snapshot(messageCount: allMessages.count)
        await app.cache?.saveThread(pendingThread, messages: allMessages)
        onThreadUpdated?(pendingThread)

        if savesHistory {
            do {
                _ = try await chat.appendMessages(
                    threadID: thread.id,
                    title: isNewThread ? title : nil,
                    messages: [userMessage]
                )
                if isNewThread {
                    isNewThread = false
                    didSaveThread = true
                    onThreadUpdated?(snapshot(messageCount: allMessages.count))
                }
            } catch {
                errorMessage = "Could not save your message: \(errorText(error))"
            }
        }

        let outgoing = messages.map {
            OutgoingMessage(
                role: $0.role.rawValue,
                content: $0.visibleText,
                subtype: $0.subtype
            )
        }
        startStreaming(
            client: client,
            outgoing: outgoing,
            parentID: userMessage.id,
            imageBase64: imageBase64
        )
    }

    /// Create a sibling response for an assistant message and make it the
    /// selected branch. The previous sibling stays stored and switchable.
    func regenerate(assistantMessageID id: String) async {
        guard !isStreaming,
              let client = app.client,
              let target = allMessages.first(where: { $0.id == id }),
              target.role == .assistant,
              let parentID = target.parentID,
              let parentIndex = messages.firstIndex(where: { $0.id == parentID }) else {
            return
        }

        let outgoing = messages[...parentIndex].map {
            OutgoingMessage(
                role: $0.role.rawValue,
                content: $0.visibleText,
                subtype: $0.subtype
            )
        }
        currentUserMessageID = parentID
        startStreaming(
            client: client,
            outgoing: outgoing,
            parentID: parentID,
            imageBase64: nil
        )
    }

    func branchInfo(for message: ChatMessage) -> ChatBranchInfo? {
        guard message.role == .assistant,
              let parent = message.parentID,
              allMessages.contains(where: { $0.id == message.id }) else {
            return nil
        }
        let siblings = allMessages.filter {
            $0.role == .assistant && $0.parentID == parent
        }
        guard siblings.count > 1,
              let index = siblings.firstIndex(where: { $0.id == message.id }) else {
            return nil
        }
        return ChatBranchInfo(index: index, count: siblings.count)
    }

    func selectSibling(of message: ChatMessage, offset: Int) {
        guard !isStreaming,
              let parent = message.parentID else { return }
        let siblings = allMessages.filter {
            $0.role == .assistant && $0.parentID == parent
        }
        guard siblings.count > 1,
              let index = siblings.firstIndex(where: { $0.id == message.id }) else {
            return
        }
        let next = (index + offset + siblings.count) % siblings.count
        selectedBranches[parent] = siblings[next].id
        rebuildVisiblePath()
    }

    func stopWaiting() {
        isBackgroundSuspended = false
        streamTask?.cancel()
        streamTask = nil
    }

    /// Called when the app backgrounds mid-stream. The server keeps generating
    /// and persists the answer; recovery picks it up on return.
    func prepareForBackground() {
        guard isStreaming else { return }
        isBackgroundSuspended = true
        streamTask?.cancel()
    }

    /// Called when the scene becomes active. Polls for a background-completed
    /// answer, or quietly refreshes the thread when nothing was interrupted.
    func recover() async {
        guard !isStreaming, let chat = app.chat else { return }

        if await resumePendingGeneration(chat) {
            return
        }

        guard !isNewThread else { return }
        if needsRecovery {
            await pollForRecovery(chat)
        } else {
            await refreshQuietly(chat)
        }
    }

    /// Explicit refresh for the open chat (3-dot menu). Picks up a server
    /// generation that is still running or an answer that landed meanwhile.
    func reloadFromServer() async {
        guard !isStreaming, let chat = app.chat else { return }
        if await resumePendingGeneration(chat) { return }
        await refreshQuietly(chat)
    }

    func answerQuestion(sessionID: String, toolCallID: String, answer: String) async {
        guard let chat = app.chat else { return }
        do {
            try await chat.answerQuestion(
                sessionID: sessionID,
                toolCallID: toolCallID,
                answer: answer
            )
        } catch APIError.conflict {
            errorMessage = "This question is no longer waiting for an answer."
        } catch {
            errorMessage = errorText(error)
        }
    }

    func decideApproval(sessionID: String, toolCallID: String, approve: Bool) async {
        guard let chat = app.chat else { return }
        do {
            try await chat.decideApproval(
                sessionID: sessionID,
                toolCallID: toolCallID,
                approve: approve
            )
        } catch APIError.conflict {
            errorMessage = "This approval is no longer pending. Nothing was placed."
        } catch {
            errorMessage = errorText(error)
        }
    }

    // MARK: - Streaming

    private func startStreaming(
        client: APIClient,
        outgoing: [OutgoingMessage],
        parentID: String,
        imageBase64: String?
    ) {
        let assistantID = UUID().uuidString
        assistantMessageID = assistantID
        currentUserMessageID = parentID
        assistantCreatedAt = Date()
        assembler = ChatStreamAssembler()
        partialAppended = false
        toolStatus = nil
        toolStatusSince = nil
        errorMessage = nil
        isStreaming = true
        streamingParentID = parentID
        selectedBranches[parentID] = assistantID
        rebuildVisiblePath()
        publishNow()

        let options = app.chatOptions
        let request = ChatRequest(
            messages: outgoing,
            enabledTools: options.enabledTools,
            sessionID: thread.id,
            assistantMessageID: assistantID,
            parentID: parentID,
            imageBase64: imageBase64,
            reasoningEffort: options.reasoningEffort,
            enableThinking: options.enableThinking,
            maxTokens: nil
        )

        streamTask = Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let stream = await client.streamChat(request)
                for try await event in stream {
                    self.handle(event)
                    if event == .done { break }
                }
                await self.finish()
            } catch let error as APIError where error == .cancelled {
                self.stopCleanly()
            } catch {
                self.fail(error)
            }
        }
    }

    private func handle(_ event: ChatStreamEvent) {
        assembler.apply(event)

        switch event {
        case .toolStatus(let status):
            if status != toolStatus {
                toolStatusSince = Date()
            }
            toolStatus = status
        case .error(let message):
            errorMessage = message
        case .toolStart, .toolEnd:
            schedulePublish(immediate: true)
        case .textDelta, .reasoningDelta:
            schedulePublish(immediate: false)
        default:
            break
        }
    }

    /// Text deltas arrive far faster than a phone can re-render Markdown. Coalesce
    /// them; tool events publish immediately so cards show up without a lag.
    private func schedulePublish(immediate: Bool) {
        guard assistantMessageID != nil, isStreaming else { return }

        if immediate {
            publishTask?.cancel()
            publishTask = nil
            publishNow()
            return
        }

        guard publishTask == nil else { return }
        publishTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 100_000_000)
            guard !Task.isCancelled, let self else { return }
            self.publishTask = nil
            self.publishNow()
        }
    }

    private func publishNow() {
        guard let assistantMessageID, isStreaming else { return }
        liveMessage = assembler.message(
            id: assistantMessageID,
            parentID: currentUserMessageID,
            createdAt: assistantCreatedAt
        )
        liveRevision &+= 1
    }

    private func cancelScheduledPublish() {
        publishTask?.cancel()
        publishTask = nil
    }

    private func finish() async {
        streamTask = nil
        cancelScheduledPublish()
        isStreaming = false
        streamingParentID = nil
        toolStatus = nil
        toolStatusSince = nil

        guard assembler.hasContent, let assistantMessageID else {
            liveMessage = nil
            rebuildVisiblePath()

            // An empty SSE can happen when the client's stream detached while
            // the server kept generating. Check the server before declaring
            // the answer empty.
            if let chat = app.chat {
                if await resumePendingGeneration(chat) { return }
                await refreshQuietly(chat)
                if messages.last?.role == .assistant {
                    errorMessage = nil
                    return
                }
            }

            errorMessage = "The model returned an empty response."
            return
        }

        let final = assembler.message(
            id: assistantMessageID,
            parentID: currentUserMessageID,
            createdAt: assistantCreatedAt
        )
        allMessages.append(final)
        if let parent = currentUserMessageID {
            selectedBranches[parent] = assistantMessageID
        }
        liveMessage = nil
        rebuildVisiblePath()

        if savesHistory, let chat = app.chat {
            do {
                _ = try await chat.appendMessages(
                    threadID: thread.id,
                    title: nil,
                    messages: [final]
                )
            } catch {
                errorMessage = "Answer received, but it could not be saved: \(errorText(error))"
            }
        }

        let updated = snapshot(messageCount: allMessages.count)
        await app.cache?.saveThread(updated, messages: allMessages)
        onThreadUpdated?(updated)

        await maybeGenerateTitle(assistantText: final.visibleText)
    }

    /// Log or stop logging the whole thread. Enabling backfills the current
    /// device transcript so the server copy is complete.
    func setLogging(_ logging: Bool) async {
        guard app.permissions?.canSaveChatHistory ?? true else {
            errorMessage = "This account cannot save chat history."
            return
        }
        guard !isStreaming else { return }

        if logging {
            guard let chat = app.chat, let wiki = app.wiki else {
                errorMessage = "Not connected to a server."
                return
            }
            app.chatOptions.setLogging(true, threadID: thread.id)
            guard !allMessages.isEmpty else { return }
            do {
                _ = try await chat.saveThread(
                    id: thread.id,
                    title: title,
                    messages: allMessages
                )
                // The wiki endpoint writes the transcript and enqueues durable
                // server-side ingestion before returning.
                _ = try await wiki.saveChatHistory(
                    threadID: thread.id,
                    title: title,
                    messages: allMessages
                )
                isNewThread = false
                didSaveThread = true
                let updated = snapshot(messageCount: allMessages.count)
                await app.cache?.saveThread(updated, messages: allMessages)
                onThreadUpdated?(updated)
                errorMessage = nil
            } catch {
                app.chatOptions.setLogging(false, threadID: thread.id)
                errorMessage = "Could not log this chat: \(errorText(error))"
            }
        } else {
            app.chatOptions.setLogging(false, threadID: thread.id)
        }
    }

    /// Summarize older messages and insert a `compact` boundary. The server
    /// replaces everything before the boundary with the summary when building
    /// the next LLM request, while the UI keeps the full transcript.
    func compact() async {
        guard !isStreaming,
              !isCompacting,
              let chat = app.chat,
              messages.count > 2 else { return }

        isCompacting = true
        errorMessage = nil
        defer { isCompacting = false }

        do {
            let response = try await chat.compactThread(id: thread.id, messages: messages)
            let boundary = insertCompactBoundary(
                summary: response.summary,
                keptCount: response.keptMessageCount
            )
            guard let boundary else { return }
            await app.cache?.saveThread(snapshot(messageCount: allMessages.count), messages: allMessages)
            onThreadUpdated?(snapshot(messageCount: allMessages.count))

            if savesHistory, !isNewThread {
                do {
                    _ = try await chat.appendMessages(
                        threadID: thread.id,
                        title: nil,
                        messages: [boundary]
                    )
                } catch {
                    errorMessage = "Compacted here, but the server copy was not updated: \(errorText(error))"
                }
            }
        } catch {
            errorMessage = errorText(error)
        }
    }

    @discardableResult
    private func insertCompactBoundary(summary: String, keptCount: Int) -> ChatMessage? {
        guard !summary.isEmpty else { return nil }

        let visible = messages
        let split = min(max(0, visible.count - max(0, keptCount)), visible.count)
        let firstKept = split < visible.count ? visible[split] : nil
        let boundary = ChatMessage(
            id: "compact-\(UUID().uuidString)",
            role: .system,
            content: .text(summary),
            parentID: firstKept?.parentID,
            createdAt: Date(),
            subtype: "compact"
        )

        if let firstKept,
           let index = allMessages.firstIndex(where: { $0.id == firstKept.id }) {
            let oldParent = firstKept.parentID
            allMessages.insert(boundary, at: index)
            if let updated = allMessages.firstIndex(where: { $0.id == firstKept.id }) {
                allMessages[updated].parentID = boundary.id
            }
            if let oldParent {
                selectedBranches[oldParent] = boundary.id
            }
            selectedBranches[boundary.id] = firstKept.id
        } else {
            allMessages.append(boundary)
        }

        rebuildVisiblePath()
        return boundary
    }

    private func stopCleanly() {
        streamTask = nil
        cancelScheduledPublish()
        isStreaming = false
        streamingParentID = nil
        toolStatus = nil
        toolStatusSince = nil
        appendPartialIfNeeded()
        rebuildVisiblePath()

        if isBackgroundSuspended {
            isBackgroundSuspended = false
            needsRecovery = true
            errorMessage = "Finishing this response in the background…"
        } else {
            errorMessage = "Stopped waiting. The server may finish this response in the background."
        }
    }

    private func fail(_ error: Error) {
        streamTask = nil
        cancelScheduledPublish()
        isStreaming = false
        streamingParentID = nil
        toolStatus = nil
        toolStatusSince = nil
        appendPartialIfNeeded()
        rebuildVisiblePath()

        if let apiError = error as? APIError, apiError == .streamLost {
            needsRecovery = true
            errorMessage = "Connection lost — the server may finish this response in the background."
            if let chat = app.chat {
                Task { [weak self] in
                    _ = await self?.resumePendingGeneration(chat)
                }
            }
        } else {
            errorMessage = errorText(error)
        }
    }

    /// Ask the server whether a generation is still running for this thread.
    /// If it is, show the waiting placeholder and poll until it finishes.
    @discardableResult
    private func resumePendingGeneration(_ chat: ChatService) async -> Bool {
        guard !isStreaming, generationPollTask == nil else { return false }

        do {
            let status = try await chat.generationStatus(threadID: thread.id)
            guard status.pending != nil else { return false }
            isWaitingForServer = true
            needsRecovery = false
            errorMessage = nil
            startGenerationPolling(chat)
            return true
        } catch {
            return false
        }
    }

    private func startGenerationPolling(_ chat: ChatService) {
        generationPollTask?.cancel()
        generationPollTask = Task { @MainActor [weak self] in
            let deadline = Date().addingTimeInterval(900)
            while !Task.isCancelled, Date() < deadline {
                try? await Task.sleep(nanoseconds: 2_000_000_000)
                guard let self, !Task.isCancelled else { return }

                // Merge whatever the server already has. The client's own copy
                // often lands before the server's persistence grace expires.
                do {
                    let response = try await chat.getThread(self.thread.id)
                    let merged = self.mergeServerMessages(response.messages)
                    self.allMessages = merged
                    self.rebuildVisiblePath()
                    self.applyServerTitle(response.thread.title)
                    await self.app.cache?.saveThread(response.thread, messages: self.allMessages)

                    if let answer = merged.last,
                       answer.role == .assistant,
                       !answer.visibleText.isEmpty {
                        self.isWaitingForServer = false
                        self.needsRecovery = false
                        self.errorMessage = nil
                        self.generationPollTask = nil
                        if self.title == "New Chat" {
                            await self.maybeGenerateTitle(
                                assistantText: answer.visibleText
                            )
                        }
                        return
                    }
                } catch APIError.cancelled {
                    return
                } catch {
                    // 404 while a local-only thread has no server row yet, or a
                    // transient failure: keep polling.
                }

                do {
                    let status = try await chat.generationStatus(threadID: self.thread.id)
                    if status.pending == nil {
                        self.isWaitingForServer = false
                        self.needsRecovery = false
                        self.generationPollTask = nil
                        self.errorMessage = "The server finished without an answer. Try regenerating."
                        return
                    }
                } catch APIError.cancelled {
                    return
                } catch let error as APIError {
                    if case .http(let status, _) = error, status == 404 {
                        break
                    }
                } catch {
                    // Transient; keep polling while the server works.
                }
            }

            guard let self else { return }
            self.isWaitingForServer = false
            self.needsRecovery = false
            self.generationPollTask = nil
            self.errorMessage = "The server did not finish this response. Pull to refresh or regenerate."
        }
    }

    private func pollForRecovery(_ chat: ChatService) async {
        let delays: [Double] = [1, 2, 4, 8, 16, 16]

        for delay in delays {
            if Task.isCancelled { return }
            try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))

            do {
                let response = try await chat.getThread(thread.id)
                let merged = mergeServerMessages(response.messages)
                let recovered = hasRecoveredAnswer(in: merged)

                allMessages = merged
                rebuildVisiblePath()
                applyServerTitle(response.thread.title)
                await app.cache?.saveThread(response.thread, messages: allMessages)

                if recovered {
                    needsRecovery = false
                    errorMessage = nil
                    if title == "New Chat",
                       let answer = merged.last(where: { $0.role == .assistant }),
                       !answer.visibleText.isEmpty {
                        await maybeGenerateTitle(assistantText: answer.visibleText)
                    }
                    return
                }
            } catch APIError.cancelled {
                return
            } catch {
                // Keep polling; the server may still be finishing.
            }
        }

        needsRecovery = false
        errorMessage = "The background response never arrived. Pull to refresh."
    }

    private func refreshQuietly(_ chat: ChatService) async {
        do {
            let response = try await chat.getThread(thread.id)
            allMessages = mergeServerMessages(response.messages)
            rebuildVisiblePath()
            applyServerTitle(response.thread.title)
            await app.cache?.saveThread(response.thread, messages: allMessages)
            if messages.last?.role == .assistant {
                errorMessage = nil
            }
        } catch {
            // Offline or transient failure: keep the cached view.
        }
    }

    /// Merge server messages with local-only metadata (image names) and with
    /// tool cards the server's fallback persistence drops.
    private func mergeServerMessages(_ serverMessages: [ChatMessage]) -> [ChatMessage] {
        var localByID: [String: ChatMessage] = [:]
        for message in allMessages {
            localByID[message.id] = message
        }
        let serverHasUser = serverMessages.contains { $0.role == .user }

        // A chat that was never synced to the server (logging disabled) only
        // has the fallback assistant there. The local cache is the full
        // conversation, so insert the server answer into it instead of
        // replacing the history with a one-message thread.
        if !serverHasUser, !allMessages.isEmpty {
            var merged = allMessages
            for remote in serverMessages {
                let message = remote.normalized()
                if let index = merged.firstIndex(where: { $0.id == message.id }) {
                    merged[index] = mergeRemote(message, with: merged[index])
                } else if let parent = message.parentID,
                          let parentIndex = merged.firstIndex(where: { $0.id == parent }) {
                    merged.insert(message, at: parentIndex + 1)
                } else {
                    merged.append(message)
                }
            }
            return merged
        }

        let remoteIDs = Set(serverMessages.map(\.id))
        var merged = serverMessages.map { remote in
            let message = remote.normalized()
            guard let local = localByID[message.id] else { return message }
            return mergeRemote(message, with: local)
        }
        merged.append(contentsOf: allMessages.filter { !remoteIDs.contains($0.id) })
        return merged
    }

    private func mergeRemote(_ remote: ChatMessage, with local: ChatMessage) -> ChatMessage {
        var message = remote

        if message.localImageName == nil {
            message.localImageName = local.localImageName
        }
        if message.subtype == nil {
            message.subtype = local.subtype
        }
        if message.reasoningContent == nil {
            message.reasoningContent = local.reasoningContent
        }

        // Keep locally ordered reasoning/tool parts when the server copy
        // carries the same visible text but stored reasoning separately.
        let localHasReasoningParts: Bool = {
            guard case .parts(let parts) = local.content else { return false }
            return parts.contains { part in
                if case .reasoning = part { return true }
                return false
            }
        }()
        if localHasReasoningParts,
           local.visibleText == message.visibleText,
           case .parts = local.content,
           case .parts = message.content {
            message.content = local.content
        }

        if case .parts(let localParts) = local.content, case .text(let remoteText) = message.content {
            let localText = local.visibleText
            if remoteText == localText || remoteText.isEmpty {
                message.content = local.content
            } else if remoteText.count > localText.count {
                // The server's fallback persisted only text after a background
                // completion. Keep the local tool positions and put the longer
                // text where the first text segment was.
                message.content = Self.replacingText(in: localParts, with: remoteText)
            } else {
                message.content = local.content
            }
        }
        return message
    }

    /// Replace every text segment with one authoritative text segment,
    /// preserving the positions of tool parts relative to the first segment.
    private static func replacingText(in parts: [MessagePart], with text: String) -> MessageContent {
        let firstTextIndex = parts.firstIndex { part in
            if case .text = part { return true }
            return false
        }
        var result = parts.filter { part in
            if case .text = part { return false }
            return true
        }
        let index = min(firstTextIndex ?? result.count, result.count)
        result.insert(.text(text), at: index)

        if result.count == 1, case .text = result[0] {
            return .text(text)
        }
        return .parts(result)
    }

    private func hasRecoveredAnswer(in newMessages: [ChatMessage]) -> Bool {
        guard let assistantMessageID else {
            return newMessages.count > allMessages.count
        }
        guard let remote = newMessages.first(where: { $0.id == assistantMessageID }) else {
            return false
        }
        let localText = allMessages.first(where: { $0.id == assistantMessageID })?.visibleText ?? ""
        return !remote.visibleText.isEmpty && remote.visibleText.count > localText.count
    }

    private func appendPartialIfNeeded() {
        guard !partialAppended,
              assembler.hasContent,
              let assistantMessageID else { return }
        partialAppended = true
        allMessages.append(assembler.message(
            id: assistantMessageID,
            parentID: currentUserMessageID,
            createdAt: assistantCreatedAt
        ))
        if let parent = currentUserMessageID {
            selectedBranches[parent] = assistantMessageID
        }
        liveMessage = nil
    }

    /// Rebuild the single visible root-to-leaf path. Legacy messages with no
    /// parent are chained linearly; explicit parents preserve branches.
    private func rebuildVisiblePath() {
        guard !allMessages.isEmpty else {
            messages = []
            return
        }

        let ids = Set(allMessages.map(\.id))
        var previous: String?
        for index in allMessages.indices {
            if index == 0 {
                allMessages[index].parentID = nil
            } else if let parent = allMessages[index].parentID, ids.contains(parent) {
                // Keep an explicit, resolvable parent.
            } else {
                allMessages[index].parentID = previous
            }
            previous = allMessages[index].id
        }

        var children: [String: [ChatMessage]] = [:]
        var roots: [ChatMessage] = []
        for message in allMessages {
            if let parent = message.parentID, ids.contains(parent) {
                children[parent, default: []].append(message)
            } else {
                roots.append(message)
            }
        }

        for (parent, siblings) in children {
            if isStreaming, parent == streamingParentID { continue }
            if let selected = selectedBranches[parent],
               siblings.contains(where: { $0.id == selected }) {
                continue
            }
            selectedBranches[parent] = siblings.last?.id
        }

        var path: [ChatMessage] = []
        var cursor = roots.first
        var seen = Set<String>()
        while let message = cursor, !seen.contains(message.id) {
            seen.insert(message.id)
            path.append(message)
            if isStreaming, message.id == streamingParentID { break }
            let siblings = children[message.id] ?? []
            guard !siblings.isEmpty else { break }
            if let selected = selectedBranches[message.id],
               let match = siblings.first(where: { $0.id == selected }) {
                cursor = match
            } else {
                cursor = siblings.last
            }
        }
        messages = path
    }

    /// Generate a title for a chat that was completed while this view was not
    /// open (server fallback, app relaunch, navigation away).
    private func generateTitleIfNeeded() {
        guard !didScheduleTitle,
              !didAttemptTitle,
              title == "New Chat",
              let answer = allMessages.last(where: { $0.role == .assistant }),
              !answer.visibleText.isEmpty else { return }

        didScheduleTitle = true
        Task { [weak self] in
            await self?.maybeGenerateTitle(assistantText: answer.visibleText)
        }
    }

    private func maybeGenerateTitle(assistantText: String) async {
        let userText = firstUserText
            ?? allMessages.first(where: { $0.role == .user })?.visibleText
        guard !didAttemptTitle,
              title == "New Chat",
              let chat = app.chat,
              let userText,
              !userText.isEmpty else { return }

        didAttemptTitle = true
        let fallback = TitleSanitizer.fallback(from: userText)

        do {
            let raw = try await chat.generateTitle(
                userText: userText,
                assistantText: assistantText
            )
            let cleaned = TitleSanitizer.clean(raw, fallback: fallback)
            title = cleaned
            if savesHistory {
                // Only synced threads exist on the server to rename.
                try? await chat.renameThread(id: thread.id, title: cleaned)
            }
            await app.cache?.updateTitle(threadID: thread.id, title: cleaned)
            onThreadUpdated?(snapshot(messageCount: allMessages.count))
        } catch {
            Self.logger.error(
                "title generation failed: \(error.localizedDescription, privacy: .public)"
            )
            title = fallback
            await app.cache?.updateTitle(threadID: thread.id, title: fallback)
            onThreadUpdated?(snapshot(messageCount: allMessages.count))
        }
    }

    /// Keep a locally generated title when the server's fallback thread has none.
    private func applyServerTitle(_ serverTitle: String) {
        guard !serverTitle.isEmpty, serverTitle != "New Chat" else { return }
        title = serverTitle
    }

    private func snapshot(messageCount: Int) -> ChatThread {
        ChatThread(
            id: thread.id,
            title: title,
            createdAt: thread.createdAt,
            updatedAt: Date(),
            messageCount: messageCount
        )
    }

    private func errorText(_ error: Error) -> String {
        (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
    }
}
