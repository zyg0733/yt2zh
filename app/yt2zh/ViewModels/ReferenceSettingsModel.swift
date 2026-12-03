import Foundation
import Combine

/// Candidates are ephemeral. Only explicit CAS commits change the task.
@MainActor
final class ReferenceSettingsModel: ObservableObject {
    let job: JobViewModel
    let inspection = VoiceReferenceModel()
    let originalPreviewOwner: UUID
    let processedPreviewOwner: UUID
    @Published private(set) var settings: TaskReferenceSettings?
    @Published private(set) var isLoading = false
    @Published private(set) var isSaving = false
    @Published private(set) var isPreviewing = false
    @Published private(set) var isCleaning = false
    @Published private(set) var needsRefresh = false
    @Published private(set) var error: String?
    @Published private(set) var preview: ReferenceProcessingPreview?
    @Published private(set) var previewFiles: ReferencePreviewFiles?
    @Published private(set) var inputEpoch = 0
    @Published var path: String? { didSet { if path != oldValue { invalidatePreview() } } }
    @Published var text: String? { didSet { if text.map({ Array($0.utf8) }) != oldValue.map({ Array($0.utf8) }) { invalidatePreview() } } }
    @Published var startFrame: Int? { didSet { if startFrame != oldValue { invalidatePreview() } } }
    @Published var endFrame: Int? { didSet { if endFrame != oldValue { invalidatePreview() } } }
    @Published var selectionToken: String? { didSet { if selectionToken != oldValue { invalidatePreview() } } }
    @Published var recipe = ReferenceProcessingRecipe() { didSet { if recipe != oldValue { invalidatePreview() } } }
    private var ownsSession = false
    private var generation = 0
    private var previewGeneration = 0
    private var connection: UUID?
    private var previewRequest: ReferenceProcessingRequest?
    private var retiredFiles: [ReferencePreviewFiles] = []
    private var cleanupWaiters: [CheckedContinuation<Void, Never>] = []
    private var unconfirmedPreview: ReferenceProcessingPreview?
    private var unconfirmedUndo: ReferenceProcessingSavedAudio?
    private var unconfirmedUndoText: String?
    private let previewRoot: URL
    private let releasePlayback: @MainActor () async -> Bool
    private let releasePreviewPlayback: @MainActor () async -> Bool
    private var observation: AnyCancellable?
    init(job: JobViewModel, releasePlayback: @escaping @MainActor () async -> Bool,
         previewRoot: URL = FileManager.default.temporaryDirectory,
         originalPreviewOwner: UUID = UUID(), processedPreviewOwner: UUID = UUID(),
         releasePreviewPlayback: (@MainActor () async -> Bool)? = nil) {
        self.job = job; self.releasePlayback = releasePlayback; self.previewRoot = previewRoot
        self.originalPreviewOwner = originalPreviewOwner; self.processedPreviewOwner = processedPreviewOwner
        self.releasePreviewPlayback = releasePreviewPlayback ?? releasePlayback
        observation = inspection.objectWillChange.sink { [weak self] _ in self?.objectWillChange.send() }
    }
    var isWorking: Bool { isLoading || isSaving || isPreviewing || isCleaning }
    var isTaskOwnedInput: Bool {
        path.map { URL(fileURLWithPath: $0).standardizedFileURL.path.hasPrefix(URL(fileURLWithPath: job.status.jobDir).standardizedFileURL.path + "/") } ?? false
    }
    private var candidate: ReferenceSettingsSaveRequest? {
        guard let settings, let source = path?.trimmingCharacters(in: .whitespacesAndNewlines),
              let report = inspection.state.report(for: VoiceReferenceKey(source: source, connectionIdentity: connection, startFrame: startFrame, endFrame: endFrame)),
              selectionToken == report.selection.token,
              inspection.canUse(source: source, connectionIdentity: connection, startFrame: startFrame, endFrame: endFrame) else { return nil }
        let normalizedText = text.map { SourceStructurePolicy.trim($0) }
        let request = ReferenceSettingsSaveRequest(expectedToken: settings.token, source: source,
            startFrame: report.selection.startFrame, endFrame: report.selection.endFrame,
            text: normalizedText?.isEmpty == false ? normalizedText : nil, selectionToken: report.selection.token)
        return request.isSupported ? request : nil
    }
    private var canMutate: Bool {
        ownsSession && !isWorking && !needsRefresh && settings?.canEdit == true
            && connection != nil && connection == job.currentServiceIdentity && job.status.state.isIdle
    }
    var canSave: Bool { canMutate && candidate != nil }
    var canPreview: Bool {
        guard canSave, recipe.isSupported, let report = inspection.state.report,
              (8_000...48_000).contains(report.sampleRate), (1...2).contains(report.channels) else { return false }
        return (report.selection.endFrame - report.selection.startFrame) * report.channels * 2 + 44 <= 2 * 1024 * 1024
    }
    var isPreviewCurrent: Bool {
        ownsSession && !needsRefresh && !isSaving && connection == job.currentServiceIdentity && job.status.state.isIdle
            && preview != nil && previewFiles?.isCurrent == true
            && previewRequest == candidate.map { ReferenceProcessingRequest(reference: $0, recipe: recipe) }
    }
    var canSaveProcessing: Bool {
        canMutate && preview?.changesAudio == true && previewFiles?.isCurrent == true
            && previewRequest == candidate.map { ReferenceProcessingRequest(reference: $0, recipe: recipe) }
    }
    var canUndoProcessing: Bool { canMutate && settings?.processing != nil }
    private func current(_ captured: Int) -> Bool { ownsSession && generation == captured && !Task.isCancelled }
    private func candidateIsCurrent(_ request: ReferenceProcessingRequest, _ captured: Int, _ previewID: Int) -> Bool {
        current(captured) && previewID == previewGeneration && connection == job.currentServiceIdentity
            && job.status.state.isIdle && candidate == request.reference && recipe == request.recipe
    }
    private func invalidatePreview() {
        previewGeneration += 1; preview = nil; previewRequest = nil
        if let files = previewFiles { retiredFiles.append(files); previewFiles = nil }
        if !retiredFiles.isEmpty { Task { await self.cleanRetiredFiles() } }
    }
    private func cleanRetiredFiles() async {
        if isCleaning {
            await withCheckedContinuation { cleanupWaiters.append($0) }
            return
        }
        guard !retiredFiles.isEmpty else { return }
        isCleaning = true
        defer {
            isCleaning = false
            let waiters = cleanupWaiters; cleanupWaiters = []
            for waiter in waiters { waiter.resume() }
        }
        guard await releasePreviewPlayback() else {
            error = "无法确认试听资源已释放；临时副本已保留，未删除。"; return
        }
        var retained: [ReferencePreviewFiles] = []
        for files in retiredFiles {
            do { try files.removeAfterRelease() }
            catch { retained.append(files); self.error = "试听副本未清理，已保留：\(error.localizedDescription)" }
        }
        retiredFiles = retained
    }
    func discardProcessingPreview() async {
        invalidatePreview(); await cleanRetiredFiles()
    }
    func activate() async {
        guard !ownsSession else { return }
        guard job.fileOperation == nil else { error = "请先关闭另一校对或文件操作窗口。"; return }
        ownsSession = true; generation += 1; job.fileOperation = .referenceEditing
        await reload()
    }
    func deactivate() {
        guard ownsSession else { return }
        generation += 1; ownsSession = false; connection = nil; inspection.cancel(); invalidatePreview()
        if job.fileOperation == .referenceEditing { job.fileOperation = nil }
        isLoading = false; isSaving = false; isPreviewing = false
    }
    func connectionChanged() { needsRefresh = true; inspection.cancel(); invalidatePreview() }
    func reload() async {
        guard ownsSession, !isWorking else { return }
        invalidatePreview(); await cleanRetiredFiles()
        let captured = generation
        isLoading = true; error = nil; connection = nil; needsRefresh = true
        defer { if current(captured) { isLoading = false } }
        do {
            let value = try await job.loadReferenceSettings()
            guard current(captured) else { return }
            settings = value; connection = job.currentServiceIdentity; needsRefresh = false
            if let expected = unconfirmedPreview {
                error = value.processing?.matches(expected) == true ? "已只读核对：上次参考处理已保存。" : "当前设置未能确认上次处理保存；未自动重发，请核对当前参考。"
                unconfirmedPreview = nil
            } else if let expected = unconfirmedUndo {
                let matches = value.processing == nil && value.voiceRefPath == expected.path && value.voiceRefStartFrame == 0
                    && value.voiceRefEndFrame == expected.frames && value.voiceRefToken == expected.selectionToken
                    && value.voiceRefText.map({ Array($0.utf8) }) == unconfirmedUndoText.map({ Array($0.utf8) })
                error = matches ? "已只读核对：上次还原已保存。" : "当前设置未能确认上次还原；未自动重发，请核对当前参考。"
                unconfirmedUndo = nil
            }
        } catch { if current(captured) { self.error = "未能载入参考设置：\(error.localizedDescription)" } }
    }
    /// Reprocessing starts from the preserved original, never the processed WAV.
    func useCurrentReference() async {
        guard canMutate, let settings else { return }
        if let saved = settings.processing {
            setInput(path: saved.original.path, text: saved.text, frames: saved.original.frames)
        } else if let source = settings.voiceRefPath {
            path = source; text = settings.voiceRefText; startFrame = settings.voiceRefStartFrame; endFrame = settings.voiceRefEndFrame; selectionToken = nil
            inputEpoch += 1
        } else {
            let captured = generation
            isLoading = true; defer { if current(captured) { isLoading = false } }
            do {
                let value = try await job.loadTaskVoiceReference()
                guard current(captured), value.state == "current", let report = value.inspection else { return }
                setInput(path: URL(fileURLWithPath: job.status.jobDir).appendingPathComponent("05_ref.wav").path,
                    text: value.text, frames: report.totalFrames)
            } catch { if current(captured) { self.error = "当前实际参考不可用：\(error.localizedDescription)" } }
        }
    }
    private func setInput(path: String, text: String?, frames: Int) {
        self.path = path; self.text = text; startFrame = 0; endFrame = frames; selectionToken = nil
        inputEpoch += 1
    }
    func generatePreview() async -> Bool {
        guard canPreview, let reference = candidate else { return false }
        let request = ReferenceProcessingRequest(reference: reference, recipe: recipe)
        invalidatePreview(); await cleanRetiredFiles()
        guard retiredFiles.isEmpty, candidate == reference, connection == job.currentServiceIdentity else { return false }
        let captured = generation, previewID = previewGeneration
        isPreviewing = true; error = nil
        defer { if current(captured) { isPreviewing = false } }
        do {
            let value = try await job.previewReferenceProcessing(request)
            guard candidateIsCurrent(request, captured, previewID), value.matches(jobID: job.id, request: request) else { return false }
            let key = VoiceReferenceKey(source: request.reference.source, connectionIdentity: connection,
                startFrame: startFrame, endFrame: endFrame)
            guard let inspected = inspection.state.report(for: key), inspected.selection.pcmSHA256 == value.original.pcmSHA256,
                  inspected.sampleRate == value.original.sampleRate, inspected.channels == value.original.channels else {
                throw SidecarError.underlying("处理前音频与已检查的选区PCM不一致。")
            }
            let files = try ReferencePreviewFiles.create(value, root: previewRoot)
            previewFiles = files; preview = value; previewRequest = request
            return true
        } catch { if candidateIsCurrent(request, captured, previewID) { self.error = "未生成处理预览：\(error.localizedDescription)" }; return false }
    }
    func save() async -> Bool {
        guard canSave, let request = candidate else { return false }
        let captured = generation
        isSaving = true; error = nil
        defer { if current(captured) { isSaving = false } }
        guard await releasePlayback(), current(captured), connection == job.currentServiceIdentity,
              job.status.state.isIdle, candidate == request else {
            if current(captured) { error = "播放资源、连接或选段已变化，未保存。请重新载入并检查选段。"; needsRefresh = true }; return false
        }
        invalidatePreview(); await cleanRetiredFiles()
        guard retiredFiles.isEmpty else { return false }
        do {
            let value = try await job.saveReferenceSettings(request)
            guard current(captured) else { return false }
            settings = value; return true
        } catch { return mutationFailed(error, captured: captured) }
    }
    func saveProcessing() async -> Bool {
        guard canSaveProcessing, var request = previewRequest, let preview else { return false }
        let captured = generation, previewID = previewGeneration
        isSaving = true; error = nil
        defer { if current(captured) { isSaving = false } }
        guard await releasePlayback(), candidateIsCurrent(request, captured, previewID), previewFiles?.isCurrent == true else {
            if current(captured) { error = "播放资源、连接或处理候选已变化，未保存。"; needsRefresh = true }; return false
        }
        request.previewToken = preview.token
        unconfirmedPreview = preview
        invalidatePreview(); await cleanRetiredFiles()
        guard retiredFiles.isEmpty, current(captured), connection == job.currentServiceIdentity else { return false }
        do {
            let value = try await job.saveReferenceProcessing(request)
            guard current(captured) else { return false }
            guard value.processing?.matches(preview) == true else { throw SidecarError.underlying("保存后的参考与预览不一致。") }
            settings = value; unconfirmedPreview = nil; return true
        } catch { return mutationFailed(error, captured: captured) }
    }
    func undoProcessing() async -> Bool {
        guard canUndoProcessing, let settings, let saved = settings.processing else { return false }
        let captured = generation, token = settings.token
        isSaving = true; error = nil
        defer { if current(captured) { isSaving = false } }
        guard await releasePlayback(), current(captured), connection == job.currentServiceIdentity,
              job.status.state.isIdle, self.settings?.token == token else {
            if current(captured) { error = "播放资源、连接或设置已变化，未还原。"; needsRefresh = true }; return false
        }
        invalidatePreview(); await cleanRetiredFiles()
        guard retiredFiles.isEmpty, current(captured) else { return false }
        unconfirmedUndo = saved.original; unconfirmedUndoText = saved.text
        do {
            let value = try await job.undoReferenceProcessing(expectedToken: token)
            guard current(captured) else { return false }
            guard value.processing == nil, value.voiceRefPath == saved.original.path, value.voiceRefStartFrame == 0,
                  value.voiceRefEndFrame == saved.original.frames, value.voiceRefToken == saved.original.selectionToken,
                  value.voiceRefText.map({ Array($0.utf8) }) == saved.text.map({ Array($0.utf8) }) else { throw SidecarError.underlying("还原结果与保留的原始参考不一致。") }
            self.settings = value; unconfirmedUndo = nil; return true
        } catch { return mutationFailed(error, captured: captured) }
    }
    private func mutationFailed(_ error: Error, captured: Int) -> Bool {
        guard current(captured) else { return false }
        needsRefresh = true
        self.error = "保存结果尚未确认：\(error.localizedDescription)。请先只读重新载入核对；不会自动重发。"
        return false
    }
}
