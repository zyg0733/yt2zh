//
//  JobViewModel.swift
//  yt2zh
//
//  单任务视图模型：订阅 SSE、维护五段进度、日志缓冲、取消/重跑、译文编辑。
//

import Foundation
import Combine

/// 单条日志（SSE "log" 事件 + 本地事件）
struct LogEntry: Identifiable, Sendable {
    let id: Int
    let timestamp: Date
    let level: LogLevel
    let message: String
}

/// 某阶段的进度（SSE "progress" 事件）
struct StageProgress: Sendable, Equatable {
    var done: Int
    var total: Int
    var message: String?
    var isDeterminate: Bool { total > 0 }
    var fraction: Double {
        guard total > 0 else { return 0 }
        return min(max(Double(done) / Double(total), 0), 1)
    }
}

@MainActor
final class JobViewModel: ObservableObject, Identifiable {

    // MARK: - 发布状态

    let id: String
    @Published private(set) var status: JobStatus
    /// 每个 pipeline 阶段的最新进度
    @Published private(set) var progress: [Stage: StageProgress] = [:]
    @Published private(set) var inferenceActivity: NativeInferenceActivity?
    /// 日志环形缓冲（封顶 maxLogEntries 条）
    @Published private(set) var logs: [LogEntry] = []
    /// 任务完成后的产物（SSE "job" 事件）
    @Published private(set) var outputs: JobOutputs?
    /// SSE 连接是否处于活跃状态（用于 UI 指示）
    @Published private(set) var isStreamConnected = false
    /// 最近一次错误（UI 横幅展示）
    @Published var lastError: String?
    /// Shared across detail views: switching windows cannot bypass a local file operation.
    @Published var fileOperation: JobFileOperation?
    @Published private(set) var reviewDocument: ReviewDocument?
    @Published private(set) var reviewStatusError: String?
    @Published private(set) var outputQuality: OutputQualityReport?
    @Published private(set) var qualityError: String?
    @Published private(set) var transcriptionDiagnostic: TranscriptionDiagnostic?
    @Published private(set) var transcriptionRecoveryError: String?
    private var transcriptionDiagnosticGeneration = 0
    private var transcriptionRecoveryIdentity: TranscriptionRecoveryIdentity?
    @Published private(set) var reviewCheckpointStatus: ReviewCheckpointStatus?
    @Published private(set) var reviewCheckpointError: String?
    private var checkpointGeneration = 0
    private var checkpointConnectionID: UUID?
    private let checkpointDrafts: ReviewDraftStore
    @Published private(set) var sourceCheckpointStatus: SourceReviewCheckpointStatus?
    @Published private(set) var sourceCheckpointDocument: SourceReviewDocument?
    @Published private(set) var sourceCheckpointError: String?
    private var sourceCheckpointGeneration = 0
    private var sourceCheckpointConnectionID: UUID?
    private let sourceCheckpointDrafts: SourceReviewDraftStore
    var isAwaitingSourceReview: Bool { status.state == .awaitingReview && status.reviewCheckpointKind == .source }
    /// A list request must not replace status observed or mutated after it began.
    private(set) var statusRevision = 0

    private static let maxLogEntries = 2000
    private var logCounter = 0

    /// 由 JobStore 注入：sidecar 重启后 client 会换（端口/token 变化），
    /// 因此每次（重）连都通过 provider 取最新实例。weak 持有避免循环引用。
    /// @MainActor 闭包：访问 JobStore.client 这个 MainActor 隔离属性
    /// （@Sendable 非隔离闭包在 Swift 6 严格并发下无法编译）。
    private let clientProvider: @MainActor () -> SidecarClient?

    /// 创建任务时的选项快照（服务端 JobStatus 不回传 options；
    /// 仅 createJob 路径能拿到，restoreJobs 恢复的为 nil → 读取处回退默认值）
    let optionsSnapshot: JobOptions?

    var subtitleOnly: Bool {
        status.outputFormat == .srt || optionsSnapshot?.output == .srt || outputQuality?.media.actualFormat == "srt"
    }
    var importedSubtitles: Bool {
        status.subtitleImported == true || optionsSnapshot?.subtitleInputPath != nil
    }
    var hasNoMedia: Bool { subtitleOnly && importedSubtitles }
    var workflowGroups: [StageGroup] {
        StageGroup.allCases.filter { !(subtitleOnly && $0 == .synthesize) && !(hasNoMedia && $0 == .download) }
    }
    var workflowStages: [Stage] {
        Stage.allCases.filter { stage in
            if stage == .download && hasNoMedia { return false }
            if stage == .separate && importedSubtitles { return false }
            return !subtitleOnly || ![Stage.separate, .synthesize, .align].contains(stage)
        }
    }
    func stageTitle(_ stage: Stage) -> String {
        if stage == .transcribe && importedSubtitles { return "导入字幕" }
        if stage == .mux && subtitleOnly { return "生成字幕" }
        return stage.displayName
    }

    /// 译文编辑器的单行字数上限基准（来自 options.maxCharsPerLine）
    var maxCharsPerLine: Int {
        optionsSnapshot?.maxCharsPerLine ?? JobOptions.default.maxCharsPerLine
    }

    /// 服务端返回 404（任务已被清理）时由 streamLoop 触发；
    /// 由 JobStore 注入，用于把本 VM 从队列中移除。
    var onJobMissing: (@MainActor (JobViewModel) -> Void)?

    /// 任意状态/进度变化后触发（JobStore 用它刷新 Dock 聚合进度徽标）
    var onJobDidChange: (@MainActor (JobViewModel) -> Void)?

    /// 状态从非终态迁移到终态（done/failed/canceled）时触发一次；
    /// 由 JobStore 注入，用于发系统通知。任务以终态被创建/恢复时不触发，
    /// rerun() 后复位允许再次触发。
    var onTerminalState: (@MainActor (JobViewModel) -> Void)?

    /// SSE "engine" 终态事件（引擎更新，与 job 事件分离）：不在本 VM 内消费，
    /// 转发给 JobStore 广播给设置页/错误引导（v2 §4）
    var onEngineEvent: (@MainActor (EngineUpdateOutcome) -> Void)?

    /// 是否已对本个终态发过通知（防重；rerun 时复位）
    private var notifiedTerminal = false

    private var streamTask: Task<Void, Never>?
    private var started = false
    /// 流代际：stopStreaming 后立即 startStreaming 时，旧 loop 的 defer 复位
    /// 不得覆盖新 loop 的 started 状态（代际不匹配则跳过复位）
    private var streamGeneration = 0
    private var reviewGeneration = 0
    private var sourceReviewGeneration = 0
    private var referenceSettingsGeneration = 0
    @Published private(set) var referenceSettingsEpoch = 0
    var currentServiceIdentity: UUID? { clientProvider()?.connectionID }
    @Published private(set) var isActionInProgress = false

    var canFillSourcePreview: Bool {
        status.state.isIdle && YouTubeURL.normalize(status.url) != nil &&
            (status.sourcePreview?.title?.isEmpty != false || status.sourcePreview?.coverSHA256 == nil)
    }

    func fillSourcePreview() async throws {
        guard canFillSourcePreview else { return }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        let revision = statusRevision
        let source = status.url
        let preview = try await client.fillSourcePreview(id: id)
        guard isCurrent(client), statusRevision == revision, status.url == source, status.state.isIdle else {
            throw CancellationError()
        }
        status.sourcePreview = preview
        statusRevision += 1
        onJobDidChange?(self)
    }

    func sourceCover(digest: String) async -> Data? {
        guard status.sourcePreview?.coverSHA256 == digest, let client = clientProvider() else { return nil }
        let data = try? await client.jobCover(id: id, digest: digest)
        return isCurrent(client) && status.sourcePreview?.coverSHA256 == digest ? data : nil
    }

    private func isCurrent(_ client: SidecarClient) -> Bool {
        !Task.isCancelled && clientProvider()?.connectionID == client.connectionID
    }

    var needsTranscriptionDiagnostic: Bool {
        TranscriptionRecoveryPolicy.needsDiagnostic(state: status.state.rawValue, errorCode: status.error?.code)
    }

    func invalidateTranscriptionDiagnostic() {
        transcriptionDiagnosticGeneration += 1
        transcriptionDiagnostic = nil
        transcriptionRecoveryIdentity = nil
        transcriptionRecoveryError = nil
    }

    func loadReviewCheckpoint() async {
        guard status.state == .awaitingReview, !isAwaitingSourceReview, !isActionInProgress,
              fileOperation == nil || fileOperation == .reviewing,
              let client = clientProvider() else { return }
        checkpointGeneration += 1
        let generation = checkpointGeneration
        reviewCheckpointStatus = nil; checkpointConnectionID = nil; reviewCheckpointError = nil
        do {
            let value = try await client.reviewCheckpoint(id: id)
            guard isCurrent(client), generation == checkpointGeneration, status.state == .awaitingReview else { return }
            guard value.isSupported, value.state == status.state.rawValue else {
                throw SidecarError.underlying("配音前校对状态已变化，请重新读取。")
            }
            reviewCheckpointStatus = value; checkpointConnectionID = client.connectionID
        } catch {
            guard isCurrent(client), generation == checkpointGeneration,
                  status.state == .awaitingReview, !(error is CancellationError) else { return }
            reviewCheckpointError = error.localizedDescription
        }
    }

    var canConfirmReviewCheckpoint: Bool {
        guard status.state == .awaitingReview, !isAwaitingSourceReview, !isActionInProgress, fileOperation == nil,
              let client = clientProvider(), client.connectionID == checkpointConnectionID,
              let report = reviewCheckpointStatus, report.isSupported, report.canContinue,
              let document = reviewDocument else { return false }
        return report.revision == document.revision && document.isSupported && document.sourceIsCurrent
    }

    private func invalidateSourceCheckpoint() {
        sourceCheckpointGeneration += 1
        sourceCheckpointStatus = nil; sourceCheckpointDocument = nil; sourceCheckpointConnectionID = nil
    }

    func loadSourceReviewCheckpoint() async {
        guard isAwaitingSourceReview, !isActionInProgress,
              fileOperation == nil || fileOperation == .sourceReviewing, let client = clientProvider() else { return }
        invalidateSourceCheckpoint()
        let generation = sourceCheckpointGeneration
        sourceCheckpointError = nil
        do {
            let document = try await client.sourceReview(id: id)
            guard isCurrent(client), generation == sourceCheckpointGeneration, isAwaitingSourceReview else { return }
            let checkpoint = try await client.sourceReviewCheckpoint(id: id)
            guard isCurrent(client), generation == sourceCheckpointGeneration, isAwaitingSourceReview else { return }
            guard document.isSupported, checkpoint.matches(document), checkpoint.state == status.state.rawValue else {
                throw SidecarError.underlying("原文确认依据已变化，请刷新后重新核对。")
            }
            sourceCheckpointDocument = document; sourceCheckpointStatus = checkpoint
            sourceCheckpointConnectionID = client.connectionID
        } catch {
            guard isCurrent(client), generation == sourceCheckpointGeneration, isAwaitingSourceReview,
                  !(error is CancellationError) else { return }
            sourceCheckpointError = error.localizedDescription
        }
    }

    var canConfirmSourceReviewCheckpoint: Bool {
        guard isAwaitingSourceReview, !isActionInProgress, fileOperation == nil,
              let client = clientProvider(), client.connectionID == sourceCheckpointConnectionID,
              let checkpoint = sourceCheckpointStatus, checkpoint.canContinue,
              let document = sourceCheckpointDocument else { return false }
        return checkpoint.matches(document)
    }

    @discardableResult
    func confirmSourceReviewCheckpoint(baseToken: String, confirmed: Bool,
                                      releasingPlayback: @MainActor () async -> Bool) async -> Bool {
        guard confirmed, canConfirmSourceReviewCheckpoint, let client = clientProvider(),
              let checkpoint = sourceCheckpointStatus, checkpoint.token == baseToken,
              let document = sourceCheckpointDocument else { return false }
        let generation = sourceCheckpointGeneration
        isActionInProgress = true; sourceCheckpointError = nil
        var submitted = false
        defer {
            isActionInProgress = false
            if submitted, clientProvider()?.connectionID == client.connectionID { stopStreaming(); startStreaming() }
        }
        func current() -> Bool {
            isCurrent(client) && generation == sourceCheckpointGeneration && isAwaitingSourceReview && fileOperation == nil
                && sourceCheckpointConnectionID == client.connectionID && sourceCheckpointStatus == checkpoint
                && sourceCheckpointDocument == document
        }
        do {
            // Revalidate saved source and its glossary/config-bound token before
            // considering local drafts or releasing a playback lease.
            let freshDocument = try await client.sourceReview(id: id)
            guard current() else { return false }
            let freshCheckpoint = try await client.sourceReviewCheckpoint(id: id)
            guard current() else { return false }
            guard freshDocument == document, freshCheckpoint == checkpoint, freshCheckpoint.matches(freshDocument), freshCheckpoint.canContinue else {
                sourceCheckpointError = "原文、术语或翻译设置已变化，请刷新并重新确认。"
                invalidateSourceCheckpoint(); return false
            }
            let identity = status.jobDir + "\u{1f}" + id + "\u{1f}source"
            if let draft = try await sourceCheckpointDrafts.load(identity: identity) {
                guard draft.schemaVersion == 1, draft.operations?.isEmpty != false,
                      draft.baseline.isSupported, draft.baseline.sameOriginal(as: document),
                      draft.edits == document.edits, draft.unresolvedIDs.isEmpty else {
                    if current() { sourceCheckpointError = "还有未提交或冲突的原文草稿，请打开原文校订保存或放弃后再确认翻译。" }
                    return false
                }
            }
        } catch {
            if current() { sourceCheckpointError = "无法核对原文与本地草稿，未开始翻译：\(error.localizedDescription)" }
            return false
        }
        guard current() else { return false }
        guard await releasingPlayback() else {
            if current() { sourceCheckpointError = "无法释放播放资源，未开始翻译。请停止播放后重试。" }
            return false
        }
        guard current() else { return false }
        statusRevision += 1; stopStreaming(); submitted = true
        do {
            let updated = try await client.confirmSourceReviewCheckpoint(id: id, baseToken: baseToken)
            guard current() else { return false }
            guard updated.jobId == id else { throw SidecarError.underlying("原文确认响应的任务标识不匹配，正在只读核对。") }
            applyStatus(updated); progress = [:]; notifiedTerminal = false
            invalidateSourceCheckpoint()
            appendLocalLog(level: .info, message: "已明确确认保存的原文与任务术语，开始翻译。")
            return true
        } catch {
            guard clientProvider()?.connectionID == client.connectionID, generation == sourceCheckpointGeneration else { return false }
            invalidateSourceCheckpoint(); sourceCheckpointError = error.localizedDescription
            appendLocalLog(level: .error, message: "原文确认结果未取得：\(error.localizedDescription)；只读对账，不自动重发。")
            return false
        }
    }

    /// One explicit mutation of an already saved revision. A lost response is
    /// reconciled by GET/SSE; it never causes an automatic second POST.
    @discardableResult
    func confirmReviewCheckpoint(baseRevision: String, confirmed: Bool,
                                 releasingPlayback: @MainActor () async -> Bool) async -> Bool {
        guard confirmed, canConfirmReviewCheckpoint, let client = clientProvider(),
              let document = reviewDocument, document.revision == baseRevision else { return false }
        let generation = checkpointGeneration
        isActionInProgress = true; reviewCheckpointError = nil
        var submitted = false
        defer {
            isActionInProgress = false
            if submitted, clientProvider()?.connectionID == client.connectionID {
                stopStreaming(); startStreaming()
            }
        }
        func isCurrentCheckpoint() -> Bool {
            isCurrent(client) && generation == checkpointGeneration && status.state == .awaitingReview
                && fileOperation == nil && checkpointConnectionID == client.connectionID
                && reviewCheckpointStatus?.revision == baseRevision && reviewDocument?.revision == baseRevision
        }
        do {
            let identity = status.jobDir + "\u{1f}" + id
            if let draft = try await checkpointDrafts.load(identity: identity) {
                guard draft.baseline.count == document.segments.count,
                      zip(draft.baseline, document.segments).allSatisfy({ $0.hasSameSource(as: $1) }),
                      draft.edits == document.edits, draft.unresolvedIDs.isEmpty else {
                    if isCurrentCheckpoint() { reviewCheckpointError = "还有未提交或冲突的本地草稿，请打开校对保存或放弃后再开始配音。" }
                    return false
                }
            }
        } catch {
            if isCurrentCheckpoint() { reviewCheckpointError = "无法核对本地草稿，未开始配音：\(error.localizedDescription)" }
            return false
        }
        guard isCurrentCheckpoint() else { return false }
        guard await releasingPlayback() else {
            if isCurrentCheckpoint() { reviewCheckpointError = "无法释放播放资源，未开始配音。请停止播放后重试。" }
            return false
        }
        guard isCurrentCheckpoint() else { return false }
        statusRevision += 1; stopStreaming(); submitted = true
        do {
            let updated = try await client.confirmReviewCheckpoint(id: id, baseRevision: baseRevision)
            guard isCurrentCheckpoint() else { return false }
            guard updated.jobId == id else { throw SidecarError.underlying("确认响应的任务标识不匹配，正在重新读取任务状态。") }
            applyStatus(updated)
            progress = [:]; notifiedTerminal = false
            reviewCheckpointStatus = nil; checkpointConnectionID = nil
            appendLocalLog(level: .info, message: "已明确确认保存的译文修订，开始配音。")
            return true
        } catch {
            guard clientProvider()?.connectionID == client.connectionID, generation == checkpointGeneration else { return false }
            checkpointGeneration += 1; reviewCheckpointStatus = nil; checkpointConnectionID = nil
            reviewCheckpointError = error.localizedDescription
            appendLocalLog(level: .error, message: "配音确认结果未取得：\(error.localizedDescription)；只读对账，不自动重发。")
            return false
        }
    }

    func loadTranscriptionDiagnostic() async {
        guard needsTranscriptionDiagnostic, !isActionInProgress, fileOperation == nil else { return }
        guard let client = clientProvider() else {
            transcriptionRecoveryError = SidecarError.notReady.description; return
        }
        invalidateTranscriptionDiagnostic()
        let generation = transcriptionDiagnosticGeneration
        isActionInProgress = true
        defer { isActionInProgress = false }
        do {
            let report = try await client.transcriptionDiagnostic(id: id)
            guard isCurrent(client), generation == transcriptionDiagnosticGeneration,
                  needsTranscriptionDiagnostic else { return }
            guard report.isSupported else { throw SidecarError.underlying("转写诊断内容无效，请重新检查。") }
            transcriptionDiagnostic = report
            if let token = report.diagnosticToken {
                transcriptionRecoveryIdentity = TranscriptionRecoveryIdentity(
                    jobID: id, connectionID: client.connectionID, diagnosticToken: token)
            }
        } catch {
            guard isCurrent(client), generation == transcriptionDiagnosticGeneration,
                  needsTranscriptionDiagnostic, !(error is CancellationError) else { return }
            transcriptionRecoveryError = error.localizedDescription
        }
    }

    @discardableResult
    func confirmSourceAudioTail(diagnosticToken: String, confirmedNonSpeech: Bool,
                               releasingPlayback: @MainActor () async -> Bool) async -> Bool {
        guard confirmedNonSpeech, needsTranscriptionDiagnostic, !isActionInProgress,
              fileOperation == nil, let report = transcriptionDiagnostic, report.canRecoverTail,
              report.diagnosticToken == diagnosticToken,
              let client = clientProvider() else { return false }
        let identity = TranscriptionRecoveryIdentity(jobID: id, connectionID: client.connectionID,
                                                     diagnosticToken: diagnosticToken)
        guard transcriptionRecoveryIdentity == identity else {
            transcriptionRecoveryError = "服务连接已变化，请重新检查转写异常。"; return false
        }
        let generation = transcriptionDiagnosticGeneration
        isActionInProgress = true
        transcriptionRecoveryError = nil
        var submitted = false
        defer {
            isActionInProgress = false
            // A lost/stale mutation response never triggers a second POST.
            // Reconcile the accepted task through the ordinary read/SSE flow.
            if submitted, clientProvider()?.connectionID == client.connectionID {
                stopStreaming(); startStreaming()
            }
        }
        guard await releasingPlayback() else {
            if isCurrent(client), generation == transcriptionDiagnosticGeneration {
                transcriptionRecoveryError = "无法释放播放资源，任务未继续。请停止播放后重试。"
            }
            return false
        }
        guard isCurrent(client), generation == transcriptionDiagnosticGeneration,
              transcriptionRecoveryIdentity == identity, needsTranscriptionDiagnostic,
              fileOperation == nil else { return false }
        statusRevision += 1
        stopStreaming()
        submitted = true
        do {
            let updated = try await client.confirmSourceAudioTail(id: id, diagnosticToken: diagnosticToken)
            guard isCurrent(client), generation == transcriptionDiagnosticGeneration,
                  transcriptionRecoveryIdentity == identity else { return false }
            guard updated.jobId == id else {
                throw SidecarError.underlying("恢复响应的任务标识不匹配，正在重新读取任务状态。")
            }
            applyStatus(updated)
            outputs = nil; reviewDocument = nil; outputQuality = nil; qualityError = nil
            reviewGeneration += 1; progress = [:]; notifiedTerminal = false
            invalidateTranscriptionDiagnostic()
            appendLocalLog(level: .info, message: "已确认尾段无须翻译的人声：保留尾段原声并继续转写，原始识别响应保留。")
            return true
        } catch {
            guard isCurrent(client), generation == transcriptionDiagnosticGeneration,
                  !(error is CancellationError) else { return false }
            transcriptionDiagnostic = nil
            transcriptionRecoveryIdentity = nil
            transcriptionRecoveryError = error.localizedDescription
            lastError = error.localizedDescription
            appendLocalLog(level: .error, message: "尾段恢复失败：\(error.localizedDescription)")
            return false
        }
    }

    private func isCurrentStream(_ generation: Int, client: SidecarClient) -> Bool {
        RequestIdentity(generation: generation, connectionID: client.connectionID)
            .isCurrent(generation: streamGeneration, connectionID: clientProvider()?.connectionID,
                       cancelled: Task.isCancelled)
    }

    init(status: JobStatus, options: JobOptions? = nil, checkpointDrafts: ReviewDraftStore? = nil,
         sourceCheckpointDrafts: SourceReviewDraftStore? = nil,
         clientProvider: @escaping @MainActor () -> SidecarClient?) {
        self.id = status.jobId
        self.status = status
        self.optionsSnapshot = options
        self.clientProvider = clientProvider
        self.checkpointDrafts = checkpointDrafts ?? ReviewDraftStore(directory:
            (try? DevelopmentTestSession.current())?.drafts ?? ReviewDraftStore.defaultDirectory)
        self.sourceCheckpointDrafts = sourceCheckpointDrafts ?? SourceReviewDraftStore(directory:
            (try? DevelopmentTestSession.current())?.drafts.appendingPathComponent("source", isDirectory: true)
                ?? SourceReviewDraftStore.defaultDirectory)
        // 以终态创建/恢复的任务不补发系统通知（只有「观测期内」非终态→终态才通知）
        self.notifiedTerminal = status.state.isTerminal
    }

    // MARK: - SSE 订阅（断线重连：先 GET /jobs/{id} 恢复状态再重开流）

    /// 开始/确保订阅进行中（幂等）
    func startStreaming() {
        guard !started else { return }
        started = true
        streamGeneration += 1
        let generation = streamGeneration
        streamTask = Task { [weak self] in
            await self?.streamLoop(generation: generation)
        }
    }

    func stopStreaming() {
        started = false
        streamGeneration += 1 // 使旧 loop 的 defer 复位失效
        streamTask?.cancel()
        streamTask = nil
        isStreamConnected = false
        inferenceActivity = nil
    }

    private func streamLoop(generation: Int) async {
        var backoff: UInt64 = 1 // 秒，指数退避封顶 30s
        var jobMissing = false
        defer {
            // 关键：无论因何退出（终态 break / 取消 / 404），都复位 started，
            // 否则 rerun() 后 startStreaming() 的 guard !started 永远拦截，
            // 重跑期间 UI 不再更新（SSE 永不重连）。
            // 代际不匹配说明已有新 loop 接管（或外部已 stop），不覆盖其状态。
            if streamGeneration == generation {
                started = false
                isStreamConnected = false
            }
        }
        while !Task.isCancelled {
            guard let client = clientProvider() else {
                // sidecar 未就绪（启动/重启中）：等待后重试，不视为错误
                try? await Task.sleep(for: .seconds(2))
                continue
            }
            do {
                // 1) 重连前先拉一次全量状态，恢复 UI（错过的事件由状态兜底）
                let fresh = try await client.job(id: id)
                guard isCurrentStream(generation, client: client) else { break }
                applyStatus(fresh)
                if fresh.state.isIdle {
                    await refreshTerminalErrorIfNeeded(client: client, generation: generation)
                    guard isCurrentStream(generation, client: client) else { break }
                    appendLocalLog(level: .info, message: "任务已停止执行（\(fresh.state.rawValue)），停止订阅")
                    break
                }

                // 2) 打开 SSE 流（AsyncThrowingStream 构建即发起连接）
                appendLocalLog(level: .info, message: "已连接事件流 /jobs/\(id)/events")
                isStreamConnected = true
                let stream = client.events(jobID: id)
                // 3) 连接发起后立刻补一次 GET 兜底：消除「GET → 订阅」之间
                //    错过终态事件的窗口（此 GET 完成时 SSE 通常已建立）
                if let afterConnect = try? await client.job(id: id) {
                    guard isCurrentStream(generation, client: client) else { break }
                    applyStatus(afterConnect)
                }
                if status.state.isIdle {
                    await refreshTerminalErrorIfNeeded(client: client, generation: generation)
                    break
                }
                for try await event in stream {
                    guard isCurrentStream(generation, client: client) else { break }
                    apply(event: event)
                    backoff = 1 // 收到任何事件说明连接健康，重置退避
                    // 收到终态 job 事件立即收敛：失败时先 one-shot 刷新拿 error（S1），
                    // 不依赖服务端是否随后收流（即使流挂着心跳也能及时退出）
                    if status.state.isIdle {
                        await refreshTerminalErrorIfNeeded(client: client, generation: generation)
                        break
                    }
                }
                guard isCurrentStream(generation, client: client) else { break }
                isStreamConnected = false

                // 流正常结束：若任务已到终态则退出，否则视为被服务端断开，重连
                if status.state.isIdle {
                    // S1：SSE .job 终态事件不携带 error 负载；失败终态退出前
                    // 一次性 GET 刷新 status 拿 error（驱动错误横幅与错误码引导）
                    await refreshTerminalErrorIfNeeded(client: client, generation: generation)
                    break
                }
                appendLocalLog(level: .warn, message: "事件流结束，准备重连")
            } catch is CancellationError {
                break
            } catch {
                guard isCurrentStream(generation, client: client) else { break }
                isStreamConnected = false
                if Self.isJobNotFound(error) {
                    // 任务在服务端已不存在（被清理/换实例）：无限退避重试无意义，
                    // 标记后退出循环，交由 onJobMissing 让 JobStore 移除本 VM
                    jobMissing = true
                    appendLocalLog(level: .error, message: "服务端返回 404：任务已不存在，停止订阅")
                    lastError = "任务在服务端已不存在（可能被清理）"
                    break
                }
                appendLocalLog(level: .error, message: "事件流错误：\(error.localizedDescription)")
            }

            guard generation == streamGeneration, !Task.isCancelled else { break }
            try? await Task.sleep(for: .seconds(Double(backoff)))
            backoff = min(backoff * 2, 30)
        }
        if jobMissing, generation == streamGeneration, !Task.isCancelled { onJobMissing?(self) }
    }

    /// S1：SSE "job" 终态事件只带 state/outputs，不带 error 对象；
    /// 失败终态时 one-shot GET /jobs/{id} 刷新完整 status（含 error），
    /// 让错误横幅 / YTDLP_OUTDATED 引导在主路径（实时订阅）下也能出现。
    /// 刷新失败静默记日志：终态本身已足以收敛 UI，error 是增强信息。
    private func refreshTerminalErrorIfNeeded(client: SidecarClient, generation: Int) async {
        guard isCurrentStream(generation, client: client) else { return }
        if status.state == .awaitingReview {
            do {
                let fresh = try await client.job(id: id)
                guard isCurrentStream(generation, client: client), status.state == .awaitingReview else { return }
                applyStatus(fresh)
                if status.state == .awaitingReview {
                    if isAwaitingSourceReview { await loadSourceReviewCheckpoint() }
                    else { await refreshReview(); await loadReviewCheckpoint() }
                }
            } catch {
                if isCurrentStream(generation, client: client) {
                    reviewCheckpointError = "读取校对检查点失败：\(error.localizedDescription)"
                }
            }
            return
        }
        // A restored done task may never receive a terminal SSE event. Recover
        // its output list from the persisted mux artifact rather than hiding it.
        if status.state == .done, outputs == nil {
            do {
                let restored = try await client.jobOutputs(id: id)
                guard isCurrentStream(generation, client: client), status.state == .done else { return }
                outputs = restored
            } catch {
                if isCurrentStream(generation, client: client) { appendLocalLog(level: .warn, message: "产物清单恢复失败：\(error.localizedDescription)") }
            }
            return
        }
        guard status.state == .failed, status.error == nil else { return }
        do {
            let fresh = try await client.job(id: id)
            guard isCurrentStream(generation, client: client), status.state == .failed else { return }
            applyStatus(fresh)
        } catch {
            guard isCurrentStream(generation, client: client) else { return }
            appendLocalLog(level: .warn, message: "终态错误信息拉取失败：\(error.localizedDescription)")
        }
    }

    /// 判断错误是否为「任务不存在」的 HTTP 404（结构化 error body 或原始 HTTP 形态）
    private static func isJobNotFound(_ error: Error) -> Bool {
        guard let sidecarError = error as? SidecarError else { return false }
        switch sidecarError {
        case .api(let statusCode, _, _, _): return statusCode == 404
        case .http(let statusCode, _): return statusCode == 404
        default: return false
        }
    }

    // MARK: - 事件应用

    /// REST reconciliation after wake/restart. Never reruns a job implicitly.
    func reconcile(_ newStatus: JobStatus) {
        guard !isActionInProgress else { return }
        stopStreaming()
        applyStatus(newStatus)
        if !newStatus.state.isTerminal || (newStatus.state == .done && outputs == nil) { startStreaming() }
    }

    private func applyStatus(_ newStatus: JobStatus) {
        statusRevision += 1
        let wasTerminal = status.state.isTerminal
        let previousError = status.error
        status = newStatus
        if newStatus.state != .running || newStatus.currentStage != inferenceActivity?.stage {
            inferenceActivity = nil
        }
        if !isAwaitingSourceReview || newStatus.sourceReviewCheckpoint?.token != sourceCheckpointStatus?.token {
            invalidateSourceCheckpoint()
        }
        if !newStatus.state.isIdle { referenceSettingsGeneration += 1; sourceReviewGeneration += 1; reviewGeneration += 1; reviewDocument = nil; outputQuality = nil; qualityError = nil; outputs = nil }
        if newStatus.state != .awaitingReview || newStatus.reviewCheckpoint?.revision != reviewCheckpointStatus?.revision {
            checkpointGeneration += 1; reviewCheckpointStatus = nil; checkpointConnectionID = nil
        }
        if let error = newStatus.error { lastError = error.message }
        else if newStatus.state != .failed { lastError = nil }
        if newStatus.state == .failed, let error = newStatus.error,
           !wasTerminal || previousError != error {
            // A REST reconciliation may be the only delivery after a lost SSE
            // stream. Keep the failure reason in the user's exported log too.
            let recorded = logs.suffix(12).contains {
                $0.level == .error && ($0.message == error.message || $0.message.hasSuffix(": " + error.message))
            }
            if !recorded { appendLocalLog(level: .error, message: error.message) }
        }
        notifyTerminalTransitionIfNeeded(wasTerminal: wasTerminal)
        onJobDidChange?(self)
    }

    private func apply(event: JobEvent) {
        statusRevision += 1
        switch event {
        case .stage(let stage, let stageStatus, let preview):
            if let activity = inferenceActivity, stage == activity.stage || stageStatus == .running {
                inferenceActivity = nil
            }
            if stage == .download {
                if stageStatus == .running { status.sourcePreview = nil }
                if stageStatus == .done, let preview { status.sourcePreview = preview }
            }
            var stages = status.stages
            stages[stage.rawValue] = stageStatus
            status.stages = stages
            if stageStatus == .running {
                status.currentStage = stage
                // 迟到的 running 事件不得把终态（如 canceled）刷回 running
                if !status.state.isTerminal {
                    status.state = .running
                }
            }
            onJobDidChange?(self)
        case .progress(let stage, let done, let total, let message):
            progress[stage] = StageProgress(done: done, total: total, message: message)
            onJobDidChange?(self)
        case .inference(let sample):
            guard status.state == .running, status.currentStage == sample.stage,
                  status.stageStatus(sample.stage) == .running else { return }
            inferenceActivity = sample
        case .log(let level, let message):
            appendLocalLog(level: level, message: message)
        case .job(let state, let outputs, let kind, let checkpoint):
            inferenceActivity = nil
            let wasTerminal = status.state.isTerminal
            status.state = state
            status.reviewCheckpointKind = kind; status.sourceReviewCheckpoint = checkpoint
            if state != .awaitingReview || kind != .source { invalidateSourceCheckpoint() }
            if state.isIdle { status.runtimeWait = nil; status.currentStage = nil }
            if let outputs { self.outputs = outputs }
            if state == .failed, let error = status.error { lastError = error.message }
            notifyTerminalTransitionIfNeeded(wasTerminal: wasTerminal)
            onJobDidChange?(self)
        case .queue(let queueStatus, let resource, let reason, let position, let requiredMemoryGB, let availableMemoryGB, let models):
            if queueStatus == "waiting" {
                status.runtimeWait = RuntimeWaitInfo(
                    resource: resource,
                    reason: reason ?? "等待 \(resource.displayName) 资源",
                    position: max(1, position ?? 1),
                    queuedAt: ISO8601DateFormatter().string(from: Date()),
                    requiredMemoryGB: requiredMemoryGB,
                    availableMemoryGB: availableMemoryGB,
                    models: models)
            } else {
                status.runtimeWait = nil
            }
            onJobDidChange?(self)
        case .heartbeat:
            break // 仅保活；收到即说明连接健康（backoff 重置在调用处完成）
        case .engine(let outcome):
            // 引擎事件与 job 事件分离：本 VM 只记一条日志，结果经 JobStore 层广播
            appendLocalLog(
                level: outcome.ok ? .info : .warn,
                message: "引擎更新\(outcome.ok ? "成功" : "失败")：\(outcome.message ?? "\(outcome.from ?? "?") → \(outcome.to ?? "?")")")
            onEngineEvent?(outcome)
        }
    }

    /// 非终态 → 终态迁移时触发一次 onTerminalState（done/failed/canceled）
    private func notifyTerminalTransitionIfNeeded(wasTerminal: Bool) {
        guard !wasTerminal, status.state.isTerminal, !notifiedTerminal else { return }
        notifiedTerminal = true
        onTerminalState?(self)
    }

    private func appendLocalLog(level: LogLevel, message: String) {
        logCounter += 1
        logs.append(LogEntry(id: logCounter, timestamp: Date(), level: level, message: message))
        if logs.count > Self.maxLogEntries {
            logs.removeFirst(logs.count - Self.maxLogEntries)
        }
    }

    // MARK: - 历史日志（GET /jobs/{id}/logs?tail=200，v2 §2）

    /// 是否已拉取过落盘历史日志（幂等保护：LogView 每次出现都调用）
    private var historyLogsLoaded = false

    /// 打开日志查看器时先拉取 job.log 落盘历史日志，拼接在实时 SSE 日志之前。
    /// 幂等；失败仅记一条 warn（历史日志是增强路径，不影响实时流）。
    func loadHistoricalLogs(tail: Int = 200) async {
        guard !historyLogsLoaded else { return }
        guard let client = clientProvider() else { return }
        historyLogsLoaded = true
        do {
            let lines = try await client.jobLogs(jobID: id, tail: tail)
            guard isCurrent(client) else { historyLogsLoaded = false; return }
            guard !lines.isEmpty else { return }
            // 落盘行是已格式化文本（含时间戳/级别），原样作为 message 展示；
            // id 用负数段，与实时日志的正数 logCounter 段互不冲突
            let loadedAt = Date()
            let history = lines.enumerated().map { index, line in
                LogEntry(id: -(index + 1), timestamp: loadedAt,
                         level: Self.level(ofHistoricalLine: line), message: line)
            }
            logs = Array((history + logs).suffix(Self.maxLogEntries))
        } catch {
            historyLogsLoaded = false
            guard isCurrent(client) else { return }
            appendLocalLog(level: .warn, message: "历史日志拉取失败：\(error.localizedDescription)")
        }
    }

    /// 从落盘行文本（"… [info|warn|error] …"）推断级别用于着色
    private static func level(ofHistoricalLine line: String) -> LogLevel {
        if line.contains("[error]") { return .error }
        if line.contains("[warn]") { return .warn }
        return .info
    }

    // MARK: - 操作（取消 / 重跑 / 译文编辑）

    /// POST /jobs/{id}/cancel
    func cancel() async {
        guard !isActionInProgress, !status.state.isTerminal else { return }
        guard let client = clientProvider() else { lastError = SidecarError.notReady.description; return }
        isActionInProgress = true
        statusRevision += 1
        stopStreaming()
        defer {
            isActionInProgress = false
            if clientProvider()?.connectionID == client.connectionID,
               !status.state.isTerminal || (status.state == .done && outputs == nil) { startStreaming() }
        }
        do {
            let updated = try await client.cancelJob(id: id)
            guard isCurrent(client) else { return }
            applyStatus(updated)
            appendLocalLog(level: .info, message: "已请求取消")
        } catch {
            guard isCurrent(client), !(error is CancellationError) else { return }
            lastError = error.localizedDescription
            appendLocalLog(level: .error, message: "取消失败：\(error.localizedDescription)")
        }
    }

    /// POST /jobs/{id}/rerun  {"from_stage": ...}
    @discardableResult
    func rerun(from stage: Stage, allowingReview: Bool = false, retryUnknown: Bool = false,
               releasingPlayback: (@MainActor () async -> Bool)? = nil) async -> Bool {
        guard !isActionInProgress, status.state.isTerminal else { return false }
        guard restartRequestAllowed(retryUnknown: retryUnknown) else { return false }
        guard fileOperation == nil || (allowingReview && fileOperation == .reviewing) else {
            lastError = "文件操作进行中，暂时不能重跑"
            return false
        }
        guard let client = clientProvider() else { lastError = SidecarError.notReady.description; return false }
        isActionInProgress = true
        var preparedRerun = false
        defer {
            isActionInProgress = false
            if preparedRerun, clientProvider()?.connectionID == client.connectionID,
               !status.state.isTerminal || (status.state == .done && outputs == nil) { startStreaming() }
        }
        if let releasingPlayback {
            let released = await releasingPlayback()
            // Lease release can suspend while the runtime reconnects or the job
            // changes. A late completion must never post to the captured client.
            guard isCurrent(client), status.state.isTerminal else { return false }
            guard restartRequestAllowed(retryUnknown: retryUnknown) else { return false }
            guard released else {
                lastError = "无法释放播放资源，任务未重新开始。请停止播放后重试。"
                return false
            }
            guard fileOperation == nil || (allowingReview && fileOperation == .reviewing) else {
                lastError = "文件操作进行中，暂时不能重跑"
                return false
            }
        }
        statusRevision += 1
        stopStreaming()
        preparedRerun = true
        reviewGeneration += 1
        do {
            let updated = try await client.rerunJob(id: id, fromStage: stage, retryUnknown: retryUnknown)
            guard isCurrent(client) else { return false }
            applyStatus(updated)
            outputs = nil
            reviewDocument = nil; outputQuality = nil; qualityError = nil
            progress = [:] // 重跑后旧阶段进度作废，避免 UI 显示过期进度
            notifiedTerminal = false // 重跑后允许再次发终态通知
            appendLocalLog(level: .info, message: "从 \(stage.rawValue) 阶段重跑"
                           + (retryUnknown ? "；已明确确认重新执行未确认请求" : ""))
            // 任务重新进入非终态，确保 SSE 订阅存活
            // （终态退出后 started 已在 streamLoop defer 中复位，此处可重新启动）
            stopStreaming()
            startStreaming()
            return true
        } catch {
            guard isCurrent(client), !(error is CancellationError) else { return false }
            lastError = error.localizedDescription
            appendLocalLog(level: .error, message: "重跑失败：\(error.localizedDescription)")
            return false
        }
    }

    private func restartRequestAllowed(retryUnknown: Bool) -> Bool {
        let snapshot = JobRestartSnapshot(state: status.state.rawValue,
            stages: status.stages.mapValues(\.rawValue), errorCode: status.error?.code,
            errorStage: status.error?.stage)
        guard JobRestartPolicy.mayRestart(status: snapshot, serviceReady: true,
            operationInProgress: false, modalPresented: false, retryUnknownRequests: retryUnknown) else {
            if needsTranscriptionDiagnostic {
                lastError = "识别结果出现异常重复，请先检查转写异常并试听原声。"
            } else {
                lastError = status.error?.code == "REQUEST_STATE_INVALID"
                    ? "请求记录不可用，不能重新执行。请导出日志排查。"
                    : "上次请求结果尚未确认；请使用明确确认的重新执行入口。"
            }
            return false
        }
        return true
    }

    /// The service selects and moves managed paths. A failed/unknown response
    /// never authorizes the UI to remove a task or perform local file deletion.
    func deleteStorage(mode: StorageDeletionMode,
                       releasingPlayback: @MainActor () async -> Bool) async throws -> StorageDeleteResult {
        guard status.state.isIdle, !isActionInProgress, fileOperation == nil else {
            throw SidecarError.underlying("请等待任务或文件操作结束后再删除")
        }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        isActionInProgress = true
        fileOperation = .storage
        defer { isActionInProgress = false; fileOperation = nil }
        let released = await releasingPlayback()
        guard isCurrent(client), status.state.isIdle else { throw CancellationError() }
        guard released else { throw SidecarError.underlying("无法释放播放资源，任务未删除。请停止播放后重试。") }
        let result = try await client.deleteJobRecord(id: id, keepFiles: mode.keepFiles)
        guard isCurrent(client) else { throw CancellationError() }
        guard result.isConfirmed else { throw SidecarError.underlying("服务端未确认任务记录和文件的处理结果，请刷新列表核对") }
        return result
    }

    /// GET /jobs/{id}/artifacts/translate → 供 TranslationEditorView 编辑
    func loadTranslation() async throws -> TranslationArtifact {
        guard let client = clientProvider() else { throw SidecarError.notReady }
        let value = try await client.translationArtifact(id: id)
        guard isCurrent(client) else { throw CancellationError() }
        return value
    }

    /// PUT /jobs/{id}/artifacts/translate 保存人工修订译文
    func saveTranslation(segments: [Segment]) async throws {
        guard fileOperation == nil else { throw SidecarError.underlying("文件操作进行中，暂时不能保存") }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        try await client.saveTranslation(id: id, segments: segments)
        guard isCurrent(client) else { throw CancellationError() }
        appendLocalLog(level: .info, message: "已保存人工修订译文（\(segments.count) 句）")
    }

    func loadTaskGlossary() async throws -> TaskGlossary {
        guard let client = clientProvider() else { throw SidecarError.notReady }
        let value = try await client.taskGlossary(id: id)
        guard isCurrent(client) else { throw CancellationError() }
        return value
    }

    func saveTaskGlossary(_ request: TaskGlossarySaveRequest) async throws -> TaskGlossary {
        guard status.state.isIdle, !isActionInProgress, fileOperation == nil else {
            throw SidecarError.underlying("任务正在处理，请稍后重新载入术语。")
        }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        isActionInProgress = true
        defer { isActionInProgress = false }
        reviewGeneration += 1; checkpointGeneration += 1; statusRevision += 1
        invalidateSourceCheckpoint()
        // A lost response can still have made the existing output stale.
        reviewDocument = nil; outputQuality = nil; qualityError = nil
        reviewCheckpointStatus = nil; checkpointConnectionID = nil
        let value = try await client.saveTaskGlossary(id: id, request: request)
        guard status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        appendLocalLog(level: .info, message: "已保存任务固定术语，可从翻译阶段重新生成")
        return value
    }

    func loadReferenceSettings() async throws -> TaskReferenceSettings {
        guard !isActionInProgress, status.state.isIdle,
              fileOperation == nil || fileOperation == .referenceEditing else { throw CancellationError() }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        referenceSettingsGeneration += 1; let generation = referenceSettingsGeneration
        let value = try await client.referenceSettings(id: id)
        guard generation == referenceSettingsGeneration, status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        guard value.isSupported, value.jobID == id else { throw SidecarError.underlying("参考设置与任务不一致。") }
        return value
    }
    func saveReferenceSettings(_ request: ReferenceSettingsSaveRequest) async throws -> TaskReferenceSettings {
        guard !isActionInProgress, status.state.isIdle, fileOperation == .referenceEditing else { throw CancellationError() }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        isActionInProgress = true
        defer { isActionInProgress = false }
        referenceSettingsGeneration += 1; let generation = referenceSettingsGeneration
        referenceSettingsEpoch += 1; reviewGeneration += 1; checkpointGeneration += 1; statusRevision += 1
        // A lost PUT response may already have invalidated the downstream products.
        reviewDocument = nil; outputQuality = nil; qualityError = nil; outputs = nil
        reviewCheckpointStatus = nil; checkpointConnectionID = nil
        let value = try await client.saveReferenceSettings(id: id, request: request)
        guard generation == referenceSettingsGeneration, status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        guard value.isSupported, value.jobID == id else { throw SidecarError.underlying("参考保存响应与任务不一致，请重新载入核对。") }
        appendLocalLog(level: .info, message: "参考音频已保存；原文、译文和旧成品保留，请从配音阶段重新生成")
        return value
    }

    func previewReferenceProcessing(_ request: ReferenceProcessingRequest) async throws -> ReferenceProcessingPreview {
        guard !isActionInProgress, status.state.isIdle, fileOperation == .referenceEditing,
              let client = clientProvider() else { throw CancellationError() }
        referenceSettingsGeneration += 1; let generation = referenceSettingsGeneration
        let value = try await client.previewReferenceProcessing(id: id, request: request)
        guard generation == referenceSettingsGeneration, status.state.isIdle, fileOperation == .referenceEditing,
              isCurrent(client), value.matches(jobID: id, request: request) else { throw CancellationError() }
        return value
    }
    func loadTaskVoiceReference() async throws -> TaskVoiceReference {
        guard !isActionInProgress, status.state.isIdle, fileOperation == .referenceEditing,
              let client = clientProvider() else { throw CancellationError() }
        referenceSettingsGeneration += 1; let generation = referenceSettingsGeneration
        let value = try await client.voiceReference(id: id)
        guard generation == referenceSettingsGeneration, status.state.isIdle, isCurrent(client), value.isSupported,
              value.state == "current" else { throw SidecarError.underlying("当前没有可信的已生成参考。") }
        return value
    }
    func saveReferenceProcessing(_ request: ReferenceProcessingRequest) async throws -> TaskReferenceSettings {
        try await commitReferenceProcessing(request: request, undoToken: nil)
    }
    func undoReferenceProcessing(expectedToken: String) async throws -> TaskReferenceSettings {
        try await commitReferenceProcessing(request: nil, undoToken: expectedToken)
    }
    private func commitReferenceProcessing(request: ReferenceProcessingRequest?, undoToken: String?) async throws -> TaskReferenceSettings {
        guard !isActionInProgress, status.state.isIdle, fileOperation == .referenceEditing,
              let client = clientProvider() else { throw CancellationError() }
        isActionInProgress = true
        defer { isActionInProgress = false }
        referenceSettingsGeneration += 1; let generation = referenceSettingsGeneration
        referenceSettingsEpoch += 1; reviewGeneration += 1; checkpointGeneration += 1; statusRevision += 1
        reviewDocument = nil; outputQuality = nil; qualityError = nil; outputs = nil
        reviewCheckpointStatus = nil; checkpointConnectionID = nil
        let value: TaskReferenceSettings
        if let request { value = try await client.saveReferenceProcessing(id: id, request: request) }
        else if let undoToken { value = try await client.undoReferenceProcessing(id: id, expectedToken: undoToken) }
        else { throw CancellationError() }
        guard generation == referenceSettingsGeneration, status.state.isIdle, fileOperation == .referenceEditing,
              isCurrent(client), value.isSupported, value.jobID == id else { throw CancellationError() }
        appendLocalLog(level: .info, message: request == nil ? "已还原原始参考；请显式重新生成配音" : "已保存参考处理；请显式重新生成配音")
        return value
    }

    func loadSourceReview() async throws -> SourceReviewDocument {
        guard !isActionInProgress, status.state.isIdle,
              fileOperation == nil || fileOperation == .sourceReviewing else { throw CancellationError() }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        sourceReviewGeneration += 1; let generation = sourceReviewGeneration
        let value = try await client.sourceReview(id: id)
        guard generation == sourceReviewGeneration, status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
        return value
    }
    func saveSourceReview(_ request: SourceReviewSaveRequest) async throws -> SourceReviewDocument {
        guard !isActionInProgress, status.state.isIdle,
              fileOperation == nil || fileOperation == .sourceReviewing else { throw CancellationError() }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        isActionInProgress = true
        defer { isActionInProgress = false }
        sourceReviewGeneration += 1; let generation = sourceReviewGeneration
        reviewGeneration += 1; checkpointGeneration += 1
        invalidateSourceCheckpoint()
        // Even a lost save response may have made downstream output stale.
        reviewDocument = nil; outputQuality = nil; qualityError = nil; outputs = nil
        reviewCheckpointStatus = nil; checkpointConnectionID = nil
        let value = try await client.saveSourceReview(id: id, request: request)
        guard generation == sourceReviewGeneration, status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
        appendLocalLog(level: .info, message: "已保存原文修订；需明确重新翻译后再生成配音和字幕")
        return value
    }
    func saveSourceStructure(_ request: SourceStructureSaveRequest) async throws -> SourceReviewDocument {
        guard !isActionInProgress, status.state.isIdle,
              fileOperation == nil || fileOperation == .sourceReviewing else { throw CancellationError() }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        isActionInProgress = true
        defer { isActionInProgress = false }
        sourceReviewGeneration += 1; let generation = sourceReviewGeneration
        reviewGeneration += 1; checkpointGeneration += 1; invalidateSourceCheckpoint()
        reviewDocument = nil; outputQuality = nil; qualityError = nil; outputs = nil
        reviewCheckpointStatus = nil; checkpointConnectionID = nil
        let value = try await client.saveSourceStructure(id: id, request: request)
        guard generation == sourceReviewGeneration, status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
        appendLocalLog(level: .info, message: "已保存原文结构与时间；请重新确认原文并翻译。")
        return value
    }
    func retranslateSource(_ request: SourceReviewBase) async throws {
        guard !isActionInProgress, !isAwaitingSourceReview, status.state.isIdle,
              fileOperation == .sourceReviewing else { throw CancellationError() }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        isActionInProgress = true
        defer { isActionInProgress = false }
        sourceReviewGeneration += 1
        let generation = sourceReviewGeneration
        reviewGeneration += 1; checkpointGeneration += 1; statusRevision += 1
        reviewDocument = nil; outputQuality = nil; qualityError = nil; outputs = nil
        reviewCheckpointStatus = nil; checkpointConnectionID = nil
        stopStreaming()
        do {
            let updated = try await client.retranslateSource(id: id, request: request)
            guard generation == sourceReviewGeneration, isCurrent(client) else { throw CancellationError() }
            guard updated.jobId == id else { throw SidecarError.underlying("重译响应的任务标识不匹配，请重新载入任务。") }
            applyStatus(updated); progress = [:]; notifiedTerminal = false
            appendLocalLog(level: .info, message: "按已保存原文重新翻译，复用原始识别和素材")
            startStreaming()
        } catch {
            if isCurrent(client) {
                lastError = error.localizedDescription
                // Reading status reconciles an uncertain mutation; never resend POST.
                if let observed = try? await client.job(id: id), isCurrent(client), observed.jobId == id { applyStatus(observed) }
                startStreaming()
            }
            throw error
        }
    }

    func loadReview() async throws -> ReviewDocument {
        guard !isActionInProgress, !isAwaitingSourceReview else { throw CancellationError() }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        reviewGeneration += 1
        let generation = reviewGeneration
        let value = try await client.reviewDocument(id: id)
        guard generation == reviewGeneration, status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
        reviewDocument = value
        reviewStatusError = nil
        return value
    }

    func suggestDuration(_ request: ReviewDurationRequest) async throws -> ReviewDurationSuggestions {
        guard let client = clientProvider() else { throw SidecarError.notReady }
        let generation = reviewGeneration
        func current() -> Bool {
            isCurrent(client) && generation == reviewGeneration && fileOperation == .reviewing
                && !isActionInProgress && status.state.isIdle && reviewDocument?.revision == request.baseRevision
        }
        guard current() else { throw CancellationError() }
        let result = try await client.suggestDuration(id: id, request: request)
        guard current() else { throw CancellationError() }
        return result
    }

    func saveReview(_ request: ReviewSaveRequest) async throws -> ReviewDocument {
        guard !isActionInProgress else { throw CancellationError() }
        guard fileOperation == nil || fileOperation == .reviewing else {
            throw SidecarError.underlying("文件操作进行中，不能保存译文")
        }
        guard let client = clientProvider() else { throw SidecarError.notReady }
        reviewGeneration += 1
        let generation = reviewGeneration
        let value = try await client.saveReview(id: id, request: request)
        guard generation == reviewGeneration, status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
        reviewDocument = value
        if status.state == .awaitingReview { await loadReviewCheckpoint() }
        guard generation == reviewGeneration, status.state.isIdle, isCurrent(client) else { throw CancellationError() }
        appendLocalLog(level: .info, message: "已保存译文修订；下游结果需按修订状态核对")
        return value
    }

    func refreshReview() async {
        // The editor owns its CAS baseline. An older banner refresh must never
        // overwrite a just-saved revision or a newly started run.
        guard status.state.isIdle, !isAwaitingSourceReview else { reviewGeneration += 1; reviewDocument = nil; outputQuality = nil; qualityError = nil; return }
        guard fileOperation == nil, !isActionInProgress, let client = clientProvider() else { return }
        reviewGeneration += 1
        let generation = reviewGeneration
        for attempt in 0..<3 {
            do {
                let value = try await client.reviewDocument(id: id)
                guard generation == reviewGeneration, status.state.isIdle,
                      fileOperation == nil, isCurrent(client) else { return }
                guard value.isSupported else { throw ReviewEditingError.unsupportedDocument }
                reviewDocument = value; reviewStatusError = nil
                outputQuality = nil; qualityError = nil
                if status.state == .awaitingReview { return }
                do {
                    let qualityValue = try await client.outputQuality(id: id)
                    guard generation == reviewGeneration, status.state.isIdle,
                          fileOperation == nil, isCurrent(client) else { return }
                    outputQuality = qualityValue; qualityError = nil
                } catch {
                    guard generation == reviewGeneration, status.state.isIdle,
                          fileOperation == nil, isCurrent(client) else { return }
                    guard !RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) else { return }
                    outputQuality = nil; qualityError = error.localizedDescription
                }
                return
            } catch {
                guard generation == reviewGeneration, status.state.isIdle,
                      fileOperation == nil, isCurrent(client) else { return }
                guard !RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) else { return }
                reviewDocument = nil; outputQuality = nil; qualityError = nil
                reviewStatusError = error.localizedDescription
                if attempt < 2 { try? await Task.sleep(for: .milliseconds(200)) }
            }
        }
    }

    // MARK: - 展示辅助

    /// 五段进度组的聚合状态
    func groupStatus(_ group: StageGroup) -> StageStatus {
        let stages = workflowMembers(group)
        if stages != group.stages, let first = stages.first { return status.stageStatus(first) }
        return group.aggregateStatus(status.stages)
    }

    private func workflowMembers(_ group: StageGroup) -> [Stage] {
        if group == .transcribe && (subtitleOnly || importedSubtitles) { return [.transcribe] }
        if group == .mux && subtitleOnly { return [.mux] }
        return group.stages
    }

    /// 已确认的阶段完成比例；没有实测进度时只计已完成部分。
    /// 活动阶段的未知进度另由 groupIsIndeterminate 表达，不能猜测为50%。
    func groupFraction(_ group: StageGroup) -> Double {
        let memberStages = workflowMembers(group)
        // 每个成员阶段分别计算：已完成阶段始终记 1；当前阶段若有 SSE
        // 实测进度则使用实测值。旧实现一旦“部分阶段有实测进度”，会把
        // 已完成成员漏掉，例如 align=done + mux=50% 被错误显示成 25%。
        let sum = memberStages.reduce(0.0) { partial, stage in
            let value: Double
            switch status.stageStatus(stage) {
            case .done, .skipped:
                value = 1
            case .running:
                value = progress[stage]?.fraction ?? 0
            case .pending, .failed:
                value = progress[stage]?.fraction ?? 0
            }
            return partial + value
        }
        return sum / Double(memberStages.count)
    }

    func groupIsIndeterminate(_ group: StageGroup) -> Bool {
        workflowMembers(group).contains {
            status.stageStatus($0) == .running && progress[$0]?.isDeterminate != true
        }
    }

    func groupProgressText(_ group: StageGroup) -> String? {
        guard let stage = workflowMembers(group).first(where: { status.stageStatus($0) == .running }) else { return nil }
        return progressText(for: stage)
    }

    var overallIsIndeterminate: Bool {
        workflowGroups.contains { groupIsIndeterminate($0) }
    }

    var completedGroupCount: Int {
        workflowGroups.filter { [.done, .skipped].contains(groupStatus($0)) }.count
    }

    /// 用于侧栏与 Dock 的整体进度。按五个用户可理解的阶段组等权聚合，
    /// 比直接平均七个内部 stage 更稳定，也不会让可选的人声分离额外“拖慢”比例。
    var overallFraction: Double {
        let groups = workflowGroups
        guard !groups.isEmpty else { return 0 }
        return groups.reduce(0.0) { $0 + groupFraction($1) } / Double(groups.count)
    }

    /// 当前阶段的进度描述（如 "配音 12/87 · seg_0012"）
    var currentProgressText: String? {
        if let wait = status.runtimeWait {
            return "\(wait.reason) · 队列第 \(wait.position) 位"
        }
        guard let stage = status.currentStage, !status.state.isIdle else { return nil }
        return progressText(for: stage)
    }

    private func progressText(for stage: Stage) -> String {
        guard let p = progress[stage] else { return "正在\(stageTitle(stage))…" }
        let message = p.message?.trimmingCharacters(in: .whitespacesAndNewlines)
        // 下载计数是当前子操作的字节，message说明轨道、速率或缓存/校验状态；
        // 不把字节冒充句数，也不把单轨100%冒充整个下载阶段已完成。
        if stage == .download || !p.isDeterminate {
            return (message?.isEmpty == false ? message : nil) ?? "正在\(stageTitle(stage))…"
        }
        var text = "\(stageTitle(stage)) \(max(0, p.done))/\(p.total)"
        if let message, !message.isEmpty { text += " · \(message)" }
        return text
    }

    // 注：@MainActor 类的 deinit 是非隔离的，访问 streamTask 在 Swift 6 严格并发下
    // 无法编译。清理改由 JobStore.removeLocal() 与 JobDetailView.onDisappear
    // 显式调用 stopStreaming() 完成；进程退出时随 Task 池一并销毁。
}
