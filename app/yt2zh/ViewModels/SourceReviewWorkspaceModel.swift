import Foundation
import Combine

/// Separate source drafts never overwrite translation drafts or raw ASR.
@MainActor
final class SourceReviewWorkspaceModel: ObservableObject {
    let job: JobViewModel
    let identity: String
    @Published private(set) var state = SourceReviewEditorState()
    @Published private(set) var isLoading = false
    @Published private(set) var isRetranslating = false
    @Published private(set) var isPreparingPlayback = false
    @Published private(set) var loadError: String?
    @Published private(set) var draftError: String?
    @Published private(set) var draftStatus = "尚未编辑"
    @Published private(set) var notice: String?
    @Published var search = ""
    private let drafts: SourceReviewDraftStore
    private let releasePlayback: @MainActor () async -> Bool
    private var draftTask: Task<Void, Never>?
    private var ownsSession = false
    private var generation = 0
    private var draftRevision = 0
    private var connection: UUID?
    var isWorking: Bool { isLoading || isRetranslating || isPreparingPlayback || state.isSaving }
    var canPrepareSourcePlayback: Bool {
        ownsSession && !isWorking && connection != nil && connection == job.currentServiceIdentity
            && job.status.state.isIdle && job.fileOperation == .sourceReviewing && !job.isActionInProgress && !state.needsRefresh
            && state.document != nil && state.incompatibleDraft == nil && state.conflicts.isEmpty && !state.hasPendingStructure
    }
    init(job: JobViewModel, drafts: SourceReviewDraftStore? = nil,
         releasePlayback: @escaping @MainActor () async -> Bool) {
        self.job = job; self.releasePlayback = releasePlayback
        identity = job.status.jobDir + "\u{1f}" + job.id + "\u{1f}source"
        self.drafts = drafts ?? SourceReviewDraftStore(directory:
            (try? DevelopmentTestSession.current())?.drafts.appendingPathComponent("source", isDirectory: true)
                ?? SourceReviewDraftStore.defaultDirectory)
    }
    private func current(_ value: Int) -> Bool { ownsSession && generation == value && !Task.isCancelled }
    func activate() async {
        guard !ownsSession else { return }
        guard job.fileOperation == nil else { loadError = "请先关闭另一校对或文件操作窗口。"; return }
        generation += 1; ownsSession = true; job.fileOperation = .sourceReviewing
        await reload()
    }
    func deactivate() async {
        guard ownsSession else { return }
        generation += 1; let captured = generation
        isLoading = false; isRetranslating = false; isPreparingPlayback = false; connection = nil
        if state.isSaving { state.failed("窗口已关闭，请重新载入核对保存结果。", refresh: true) }
        _ = await persistNow()
        guard generation == captured else { return }
        if job.fileOperation == .sourceReviewing { job.fileOperation = nil }
        ownsSession = false
    }
    func reload() async {
        guard ownsSession, !isWorking else { return }
        let captured = generation
        isLoading = true; loadError = nil; connection = nil; notice = nil
        draftTask?.cancel()
        defer { if generation == captured { isLoading = false } }
        do {
            let local: SourceReviewDraft?
            if let unsaved = state.draft(identity: identity) { local = unsaved }
            else { local = try await drafts.load(identity: identity) }
            guard current(captured) else { return }
            let fresh = try await job.loadSourceReview()
            guard current(captured) else { return }
            try state.install(fresh, draft: local)
            connection = job.currentServiceIdentity; draftRevision += 1
            if local != nil { notice = state.isDirty ? "已恢复原文草稿，请先处理冲突。" : "服务端已保存相同原文，本地草稿已对账。" }
            _ = await persistNow()
        } catch {
            guard current(captured) else { return }
            loadError = error.localizedDescription
            if state.document != nil { state.failed("未能重新核对原文，请载入成功后再提交。", refresh: true) }
        }
    }
    func update(id: Int, text: String) {
        guard ownsSession, !isWorking else { return }
        state.update(id: id, text: text); draftRevision += 1; scheduleDraft()
    }
    func resolve(id: Int, useServer: Bool) {
        guard ownsSession, !isWorking else { return }
        state.resolve(id: id, useServer: useServer); draftRevision += 1; scheduleDraft()
    }
    func applyStructure(_ operation: SourceStructureOperation) -> Bool {
        guard ownsSession, !isWorking, !isPreparingPlayback, !job.isActionInProgress else { return false }
        do { try state.applyStructure(operation); draftRevision += 1; scheduleDraft(); notice = "结构与时间仅进入本地草稿；保存后新区间才用于播放和翻译。"; return true }
        catch { notice = error.localizedDescription; return false }
    }
    private func scheduleDraft() {
        draftTask?.cancel(); draftStatus = "草稿待写入本机…"; let captured = generation
        draftTask = Task { [weak self] in
            do { try await Task.sleep(for: .milliseconds(250)) } catch { return }
            guard let self, self.current(captured) else { return }
            _ = await self.persistNow(cancelScheduled: false)
        }
    }
    @discardableResult func persistNow(cancelScheduled: Bool = true) async -> Bool {
        if cancelScheduled { draftTask?.cancel(); draftTask = nil }
        guard state.document != nil else { return true }
        let version = draftRevision, draft = state.draft(identity: identity)
        do {
            if let draft { try await drafts.save(draft) } else { try await drafts.remove(identity: identity) }
            if version != draftRevision { return await persistNow() }
            draftStatus = draft == nil ? "与已保存原文一致" : "原文草稿已保存在本机（未提交）"
            draftError = nil; return true
        } catch {
            if version != draftRevision { return await persistNow() }
            draftError = "原文草稿保存失败：\(error.localizedDescription)"; return false
        }
    }
    private func canSubmit(_ captured: Int) -> Bool {
        current(captured) && connection != nil && connection == job.currentServiceIdentity && job.status.state.isIdle
    }
    /// Read after the player has acquired its lease. Never save, translate or
    /// replace the editor's draft as a consequence of opening/playing media.
    func verifySourcePlaybackDocument(_ expected: SourceReviewDocument) async -> SourceReviewDocument? {
        guard canPrepareSourcePlayback, state.document == expected else { return nil }
        let captured = generation
        isPreparingPlayback = true
        defer { if generation == captured { isPreparingPlayback = false } }
        do {
            let fresh = try await job.loadSourceReview()
            guard canSubmit(captured), job.fileOperation == .sourceReviewing, state.document == expected else { return nil }
            guard fresh == expected else {
                state.failed("原文或来源依据已变化，请重新载入后再试听或保存。", refresh: true)
                return nil
            }
            return fresh
        } catch {
            if current(captured), !(error is CancellationError) { notice = "无法核对原声与当前原文，请重新打开媒体：\(error.localizedDescription)" }
            return nil
        }
    }
    func save() async -> Bool {
        guard ownsSession, !isWorking else { return false }
        let structure = state.hasPendingStructure ? state.beginStructureSave() : nil
        let request = structure == nil ? state.beginSave() : nil
        guard structure != nil || request != nil else { return false }
        let captured = generation
        guard await persistNow() else { if current(captured) { state.failed(draftError ?? "草稿尚未保留，未提交原文。") }; return false }
        guard canSubmit(captured) else { if current(captured) { state.failed("连接或任务已变化，请重新载入后保存。", refresh: true) }; return false }
        guard await releasePlayback(), canSubmit(captured) else {
            if current(captured) { state.failed("播放资源未能释放或连接已变化，未提交原文。请重新载入。", refresh: true) }
            return false
        }
        do {
            let fresh: SourceReviewDocument
            if let structure { fresh = try await job.saveSourceStructure(structure) }
            else if let request { fresh = try await job.saveSourceReview(request) }
            else { return false }
            guard current(captured) else { return false }
            try state.saved(fresh); draftRevision += 1
            guard await persistNow(), current(captured) else { return false }
            notice = fresh.translationState == "current" ? "原文已保存，现有译文对应此版本。" : "原文已保存。请重新翻译；旧译文、音频和字幕仍保留，但不能作为最新版继续生成或导出。"
            return true
        } catch {
            guard current(captured) else { return false }
            state.failed("\(error.localizedDescription)；原文草稿已保留，请重新载入核对后再操作。", refresh: true)
            _ = await persistNow(); return false
        }
    }
    func retranslate() async -> Bool {
        guard ownsSession, !job.isAwaitingSourceReview, !isWorking, draftError == nil, state.canRetranslate, let document = state.document else { return false }
        let captured = generation
        isRetranslating = true
        defer { if generation == captured { isRetranslating = false } }
        guard canSubmit(captured), await releasePlayback(), canSubmit(captured) else {
            if current(captured) { state.failed("播放资源或服务连接已变化，未开始翻译。请重新载入。", refresh: true) }
            return false
        }
        do {
            try await job.retranslateSource(SourceReviewBase(baseRevision: document.revision, baseTranslationRevision: document.translationRevision))
            guard current(captured) else { return false }
            return true
        } catch {
            guard current(captured) else { return false }
            state.failed("\(error.localizedDescription)；请重新载入核对执行状态，本次不会自动重发。", refresh: true)
            return false
        }
    }
    func discardAndClose() async -> Bool {
        guard ownsSession, !isWorking else { return false }
        draftTask?.cancel()
        do { try await drafts.remove(identity: identity); state.discard(); draftRevision += 1; draftError = nil; return true }
        catch { draftError = "草稿未能清除：\(error.localizedDescription)"; return false }
    }
}
