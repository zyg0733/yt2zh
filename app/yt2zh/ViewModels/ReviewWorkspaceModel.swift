import Foundation
import Combine

@MainActor
final class ReviewWorkspaceModel: ObservableObject {
    let job: JobViewModel
    let mediaPlayer = ReviewPlayerModel()
    let identity: String
    @Published private(set) var state = ReviewEditorState()
    @Published private(set) var isLoading = false
    @Published private(set) var isRegenerating = false
    @Published private(set) var loadError: String?
    @Published private(set) var draftError: String?
    @Published private(set) var draftStatus = "尚未编辑"
    @Published private(set) var notice: String?
    @Published private(set) var suggestingID: Int?
    @Published private var durationCandidate: ReviewDurationCandidate?
    @Published var search = ""
    private let drafts: ReviewDraftStore
    private var draftTask: Task<Void, Never>?
    private var mediaObservation: AnyCancellable?
    private var ownsSession = false
    private var sessionGeneration = 0
    private var draftRevision = 0
    private var documentConnection: UUID?
    var fileActionInProgress: Bool { isWorking || suggestingID != nil }
    var isWorking: Bool { isLoading || isRegenerating || state.isSaving }

    init(job: JobViewModel, drafts: ReviewDraftStore? = nil) {
        self.job = job
        self.identity = job.status.jobDir + "\u{1f}" + job.id
        self.drafts = drafts ?? ReviewDraftStore(directory: (try? DevelopmentTestSession.current())?.drafts ?? ReviewDraftStore.defaultDirectory)
        mediaObservation = mediaPlayer.objectWillChange.sink { [weak self] _ in self?.objectWillChange.send() }
    }
    func activate() async {
        guard !ownsSession else { return }
        guard job.fileOperation == nil else { loadError = "任务已有文件操作或校对窗口。请先关闭另一窗口。"; return }
        sessionGeneration += 1
        ownsSession = true; job.fileOperation = .reviewing
        await reload()
    }
    func deactivate() async {
        guard ownsSession else { return }
        sessionGeneration += 1 // a load/save from the closing session cannot install later
        durationCandidate = nil; documentConnection = nil; suggestingID = nil
        let generation = sessionGeneration
        _ = await mediaPlayer.stopAndRelease()
        isLoading = false; isRegenerating = false
        if state.isSaving { state.failed("校对窗口已关闭；请重新载入核对保存状态。", conflict:true) }
        _ = await persistNow()
        guard generation == sessionGeneration else { return }
        if job.fileOperation == .reviewing { job.fileOperation = nil }
        ownsSession = false
    }
    func reload() async {
        guard !isWorking, ownsSession else { return }
        let generation = sessionGeneration
        isLoading = true; loadError = nil; notice = nil
        durationCandidate = nil; documentConnection = nil
        draftTask?.cancel()
        defer { if generation == sessionGeneration { isLoading = false } }
        do {
            let local: ReviewDraft?
            if let unsaved = state.draft(identity:identity) { local = unsaved }
            else { local = try await drafts.load(identity:identity) }
            guard isCurrentSession(generation) else { return }
            let connection = job.currentServiceIdentity
            let fresh = try await job.loadReview()
            guard isCurrentSession(generation), connection == job.currentServiceIdentity else { return }
            try state.install(fresh, recovering:local)
            documentConnection = connection
            draftRevision += 1
            if local != nil { notice = state.isDirty ? "已恢复本地草稿；冲突需逐句确认。" : "服务端已保存相同文本，本地草稿已对账。" }
            _ = await persistNow()
        } catch {
            guard isCurrentSession(generation), !(error is CancellationError) else { return }
            loadError = error.localizedDescription
        }
    }
    private func isCurrentSession(_ generation: Int) -> Bool {
        ownsSession && generation == sessionGeneration && !Task.isCancelled
    }
    func update(id: Int, text: String) {
        guard ownsSession, !isWorking else { return }
        durationCandidate = nil
        state.update(id:id,text:text); draftRevision += 1; scheduleDraft()
    }
    func resolve(id: Int, useServer: Bool) {
        guard ownsSession, !isWorking else { return }
        durationCandidate = nil
        state.resolve(id:id,useServer:useServer); draftRevision += 1; scheduleDraft()
    }
    private func savedDurationSegment(id: Int) -> ReviewSegment? {
        guard ownsSession, !isWorking, !job.isActionInProgress, job.fileOperation == .reviewing,
              job.status.state.isIdle, !job.subtitleOnly, let documentConnection,
              job.currentServiceIdentity == documentConnection, !state.needsRefresh,
              state.incompatibleDraft == nil, !state.conflicts.contains(id),
              let document = state.document, document.sourceIsCurrent, job.reviewDocument?.revision == document.revision,
              let saved = document.segments.first(where: { $0.id == id }), let assessment = saved.durationReview,
              assessment.isSupported, assessment.risk != "unavailable",
              state.segments.first(where: { $0.id == id })?.textZH == saved.textZH else { return nil }
        return saved
    }
    func canSuggestDuration(id: Int) -> Bool {
        suggestingID == nil && savedDurationSegment(id: id) != nil
    }
    func candidate(for id: Int) -> ReviewDurationCandidate? {
        guard let candidate = durationCandidate, candidate.segmentID == id,
              savedDurationSegment(id: id)?.textZH == candidate.originalText else { return nil }
        return candidate
    }
    func suggestDuration(id: Int) async {
        guard suggestingID == nil, let saved = savedDurationSegment(id: id),
              let revision = state.document?.revision else { return }
        let generation = sessionGeneration
        let draft = draftRevision
        func current() -> Bool {
            isCurrentSession(generation) && draft == draftRevision && state.document?.revision == revision
                && savedDurationSegment(id: id)?.textZH == saved.textZH
        }
        suggestingID = id; durationCandidate = nil; notice = nil
        defer { if generation == sessionGeneration { suggestingID = nil } }
        guard await mediaPlayer.stopAndRelease() else {
            if current() { notice = mediaPlayer.error ?? "媒体读取凭据未能释放，短译建议尚未请求。" }
            return
        }
        guard current() else { return }
        do {
            let request = ReviewDurationRequest(baseRevision: revision, segmentIDs: [id])
            let suggestions = try await job.suggestDuration(request)
            guard current() else { return }
            guard suggestions.matches(request), let candidate = suggestions.candidates.first,
                  candidate.originalText == saved.textZH else { throw ReviewEditingError.unsupportedDocument }
            durationCandidate = candidate
        } catch {
            guard current(), !(error is CancellationError) else { return }
            notice = "短译建议未取得：\(error.localizedDescription)"
        }
    }
    func adoptDurationCandidate(id: Int) {
        guard let candidate = candidate(for: id) else { return }
        update(id: id, text: candidate.textZH)
    }
    func dismissDurationCandidate() { durationCandidate = nil }
    private func scheduleDraft() {
        draftTask?.cancel(); draftStatus = "草稿待写入本机…"
        let generation = sessionGeneration
        draftTask = Task { [weak self] in
            do { try await Task.sleep(for:.milliseconds(250)) } catch { return }
            guard let self, self.isCurrentSession(generation) else { return }
            _ = await self.persistNow(cancelScheduled:false)
        }
    }
    /// Explicit close awaits this flush. Abrupt termination during debounce is
    /// not claimed lossless. Saving errors are visible and prevent normal close.
    @discardableResult
    func persistNow(cancelScheduled: Bool = true) async -> Bool {
        if cancelScheduled { draftTask?.cancel(); draftTask = nil }
        guard state.document != nil else { return true } // never erase an unread draft
        let revision = draftRevision
        let draft = state.draft(identity:identity)
        do {
            if let draft {
                try await drafts.save(draft)
            } else {
                try await drafts.remove(identity:identity)
            }
            // Editing while IO was suspended needs one final flush of the
            // current text before a caller may close the workspace.
            if revision != draftRevision { return await persistNow() }
            draftStatus = draft == nil ? "已与服务端保存版本一致" : "草稿已保存到本机（未提交）"
            draftError = nil; return true
        } catch {
            if revision != draftRevision { return await persistNow() }
            draftError = "本地草稿写入/清理失败：\(error.localizedDescription)"; return false
        }
    }
    func save() async -> Bool {
        guard ownsSession, !fileActionInProgress, let request = state.beginSave() else { return false }
        durationCandidate = nil
        let generation = sessionGeneration
        // A failed recovery write cannot be followed by a mutation whose lost
        // response would leave the user's edits without a durable baseline.
        guard await persistNow() else {
            if ownsSession, generation == sessionGeneration { state.failed(draftError ?? "本地草稿未能保存，未提交译文。") }
            return false
        }
        guard isCurrentSession(generation) else {
            if ownsSession, generation == sessionGeneration { state.failed("保存已取消，本地草稿已保留。") }
            return false
        }
        guard await mediaPlayer.stopAndRelease() else {
            state.failed(mediaPlayer.error ?? "媒体读取凭据未能释放；未提交译文。")
            return false
        }
        guard isCurrentSession(generation) else { return false }
        do {
            let response = try await job.saveReview(request)
            guard isCurrentSession(generation) else {
                if ownsSession, generation == sessionGeneration { state.failed("保存请求已中断；请重新载入核对服务端状态。", conflict:true) }
                return false
            }
            try state.saved(response)
            draftRevision += 1
            guard await persistNow() else {
                notice = "译文已提交，但本地草稿清理失败；请处理后再关闭或重新生成。"
                return false
            }
            guard isCurrentSession(generation) else { return false }
            notice = job.status.state == .awaitingReview
                ? "译文已保存。请关闭校对，在任务详情确认本次修订后开始配音。"
                : "译文已保存。请重新生成配音和成品；符合当前配置的有效句级音频会优先复用。已启用配音前校对时，会先等待本次修订确认。"
            return true
        } catch {
            guard ownsSession, generation == sessionGeneration else { return false }
            let conflict: Bool
            if case SidecarError.api(_, let code, _, _) = error {
                conflict = code == "REVIEW_CONFLICT" || code == "REVIEW_PRECONDITION_REQUIRED"
            } else { conflict = RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) }
            state.failed(error.localizedDescription, conflict:conflict)
            _ = await persistNow()
            return false
        }
    }
    func regenerate(saveFirst: Bool) async -> Bool {
        guard ownsSession, !fileActionInProgress else { return false }
        durationCandidate = nil
        guard job.status.state != .awaitingReview else {
            notice = job.subtitleOnly ? "请先保存译文并关闭，再在任务详情确认生成字幕。"
                : "请先保存并关闭校对，在任务详情明确确认已保存译文后开始配音。"
            return false
        }
        let generation = sessionGeneration
        if saveFirst {
            let saved = await save()
            if !saved { return false }
        }
        guard isCurrentSession(generation), state.canRegenerate, !isWorking else { return false }
        isRegenerating = true; defer { if generation == sessionGeneration { isRegenerating = false } }
        guard await mediaPlayer.stopAndRelease(), isCurrentSession(generation) else {
            notice = mediaPlayer.error ?? "媒体读取凭据未能释放；未开始重新生成。"
            return false
        }
        let success = await job.rerun(from: job.subtitleOnly ? .mux : .synthesize, allowingReview: true)
        guard isCurrentSession(generation) else { return false }
        if !success { notice = "译文已保存，但重新生成未能启动：\(job.lastError ?? "请重试")" }
        return success
    }
    var singleSegmentGuidance: String {
        if job.status.state == .awaitingReview {
            return "当前等待配音前校对。请保存译文并关闭，在任务详情确认本次修订；逐句入口不会跳过确认。"
        }
        if !state.conflicts.isEmpty || state.incompatibleDraft != nil || state.needsRefresh {
            return "请先处理草稿冲突或重新载入，逐句重配暂不可用。"
        }
        let changed = state.dirtySegmentIDs
        if changed.count > 1 {
            return "已有 \(changed.count) 句未保存修改。逐句重配暂不可用；请先保存全部修改，或放弃其他句的修改。"
        }
        if let id = changed.first {
            return "只有第 \(id) 句有未保存修改，可用该句的“保存此句并重配”。其他句需先处理这处修改。"
        }
        return "逐句入口复用有效音频，不强制相同文本再次推理；修改或失效句段重新合成后，会重新对齐并生成成品。"
    }
    func singleSegmentBlockReason(id: Int) -> String? {
        guard ownsSession, state.document != nil,
              state.segments.contains(where: { $0.id == id }) else { return "请先载入当前校对工作区。" }
        guard job.status.state != .awaitingReview else {
            return "请保存译文并关闭，在任务详情确认本次修订后开始配音。"
        }
        guard job.status.state.isTerminal else { return "请等待当前处理停止。" }
        guard !fileActionInProgress, !job.isActionInProgress else { return "请等待当前保存或生成操作结束。" }
        guard state.conflicts.isEmpty, state.incompatibleDraft == nil, !state.needsRefresh else {
            return "请先处理草稿冲突或重新载入。"
        }
        guard state.dirtySegmentIDs.subtracting([id]).isEmpty else {
            return "其他句还有未保存修改，请先保存或放弃；本操作不会连带提交这些草稿。"
        }
        guard state.isDirty ? state.canSave : state.canRegenerate else {
            return "请检查译文是否为空或无效，再重配此句。"
        }
        return nil
    }
    /// No sentence-specific backend mutation is needed: the existing CAS and
    /// synthesis rerun reuse every valid sentence object. Never silently save
    /// another sentence's draft just because the user acted on this row.
    func regenerateSegment(id: Int) async -> Bool {
        if let reason = singleSegmentBlockReason(id: id) { notice = reason; return false }
        return await regenerate(saveFirst: state.isDirty)
    }
    func discardAndClose() async -> Bool {
        guard ownsSession, !isWorking else { return false }
        durationCandidate = nil
        let generation = sessionGeneration
        draftTask?.cancel()
        do {
            try await drafts.remove(identity:identity)
            guard isCurrentSession(generation) else { return false }
            state.discard(); draftRevision += 1; draftError = nil; return true
        } catch {
            guard isCurrentSession(generation) else { return false }
            draftError = error.localizedDescription; return false
        }
    }
}
