//
//  JobDetailView.swift
//  yt2zh
//
//  任务详情：五段进度条、产物列表、译文编辑入口、从某阶段重跑、可折叠日志。
//

import SwiftUI
import AppKit // NSWorkspace / NSOpenPanel

struct JobDetailView: View {
    @EnvironmentObject private var store: JobStore
    @ObservedObject var job: JobViewModel
    @StateObject private var preview = JobPreviewOwner()
    private var mediaPlayer: ReviewPlayerModel { preview.player }

    @State private var showLogPanel = false
    @State private var showArtifacts = false
    @State private var showRuntimeInsights = false
    @State private var showErrorDetails = false
    @State private var actionError: String?
    private var isExportingFile: Bool { job.fileOperation == .exporting }
    /// SRT 文本预览 sheet 的目标文件
    @State private var srtPreview: PreviewTarget?
    @State private var pendingQualityPath: String?
    @State private var pendingQualityToken: String?
    @State private var showQualityConfirmation = false
    /// 引擎更新引导（YTDLP_OUTDATED 横幅按钮）：更新中状态与结果提示
    @State private var isEngineUpdating = false
    @State private var engineUpdateHint: String?
    /// U3b：yt-dlp 更新成功后显示「重跑下载阶段」按钮
    @State private var canRerunAfterUpdate = false
    /// U3a：取消任务确认对话框
    @State private var showCancelConfirm = false
    @State private var showRestartConfirm = false
    @State private var restartIncludesUnknown = false
    @State private var unknownRetryStage: Stage?
    @State private var showTranscriptionRecovery = false
    @State private var checkpointRevisionToConfirm: String?
    @State private var sourceCheckpointTokenToConfirm: String?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                header
                if let error = job.lastError ?? job.status.error?.message {
                    VStack(alignment: .leading, spacing: 8) {
                        let displayError = error == job.status.error?.message
                            ? TaskPresentationPolicy.failureSummary(
                                code: job.status.error?.code,
                                stageName: job.status.error?.stage.flatMap(Stage.init(rawValue:)).map(job.stageTitle),
                                authenticationFailure: isAuthenticationFailure)
                            : error
                        // S6：✕ 仅对瞬时错误（lastError，本地可清除）展示。
                        // status.error 是服务端持久失败态；applyStatus 会把它同步进
                        // lastError，两者相同即持久来源——✕点了也会随下次刷新重现，故不提供。
                        ErrorBanner(text: displayError,
                                    onDismiss: (job.lastError != nil
                                                && job.lastError != job.status.error?.message)
                                               ? { job.lastError = nil } : nil)
                        if displayError != error {
                            DisclosureGroup("查看错误详情", isExpanded: $showErrorDetails) {
                                Text(error).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                            }.accessibilityIdentifier("job.errorDetails")
                        }
                        // v2 §3 错误引导：yt-dlp 过期 → 横幅内提供「更新 yt-dlp」入口
                        if job.status.state == .failed,
                           job.status.error?.code == ErrorCodes.ytdlpOutdated {
                            engineUpdateGuidance
                        }
                    }
                }
                if let wait = job.status.runtimeWait {
                    HStack(spacing: 10) {
                        Image(systemName: "clock.arrow.circlepath")
                            .foregroundStyle(.orange)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(wait.reason)
                                .font(.callout.weight(.medium))
                            Text("\(wait.resource.displayName) · 队列第 \(wait.position) 位；任务会在资源释放后自动继续")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            if let required = wait.requiredMemoryGB {
                                Text(String(format: "预计需要 %.1f GB", required) + (wait.availableMemoryGB.map { String(format: " · 当前可准入 %.1f GB", $0) } ?? ""))
                                    .font(.caption.monospacedDigit())
                                    .foregroundStyle(.secondary)
                            }
                            if !wait.models.isEmpty {
                                Text(wait.models.joined(separator: " · "))
                                    .font(.caption2.monospaced())
                                    .foregroundStyle(.tertiary)
                                    .lineLimit(1)
                                    .truncationMode(.middle)
                            }
                        }
                        Spacer()
                        ProgressView()
                            .controlSize(.small)
                    }
                    .padding(12)
                    .background(.orange.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
                }
                WorkflowProgressView(job: job)
                if job.isStreamConnected, let current = job.inferenceActivity {
                    InferenceActivityView(sample: current)
                }
                if job.status.state == .awaitingReview { checkpointCard }
                controls
                if !job.hasNoMedia && !isProcessing && job.status.stageStatus(.download) == .done {
                    JobPreviewSection(model: mediaPlayer, job: job)
                }
                ReviewStatusBanner(job: job)
                if !job.isAwaitingSourceReview && showsOutputCheck { OutputQualityView(job: job) }
                if let outputs = job.outputs, !outputs.entries.isEmpty {
                    outputsSection(outputs)
                }
                if isExportingFile {
                    ProgressView("正在安全导出文件…")
                        .controlSize(.small)
                        .accessibilityIdentifier("export.inProgress")
                }
                Divider()
                if !job.isAwaitingSourceReview && !job.subtitleOnly && job.status.stageStatus(.synthesize) != .pending { TaskVoiceReferenceView(job: job) }
                DisclosureGroup("运行耗时与诊断", isExpanded: $showRuntimeInsights) {
                    if showRuntimeInsights { RuntimeInsightsView(job: job) }
                }
                artifactsSection
                LogView(job: job, isExpanded: $showLogPanel)
            }
            .padding(20)
            .frame(maxWidth: 1260, alignment: .leading)
            .frame(maxWidth: .infinity)
        }
        .accessibilityIdentifier("job.detailScroll")
        .navigationTitle("配音工作台")
        .onDisappear { mediaPlayer.stop() }
        .onChange(of: job.status.state) { _, value in if !value.isTerminal { mediaPlayer.stop() } }
        .sheet(item: $srtPreview) { target in
            SRTPreviewView(url: target.url)
        }
        .sheet(isPresented: $showTranscriptionRecovery) {
            TranscriptionRecoveryView(job: job, mediaPlayer: mediaPlayer)
                .environmentObject(store)
        }
        .confirmationDialog("确认导出含警告的结果？", isPresented: $showQualityConfirmation, titleVisibility: .visible) {
            Button("已校对当前报告，继续导出") {
                let path = pendingQualityPath; let token = pendingQualityToken
                pendingQualityPath = nil; pendingQualityToken = nil
                if let path { exportFile(path, relativeTo: job.status.jobDir, acknowledgementToken: token) }
            }
            Button("取消", role: .cancel) { pendingQualityPath = nil; pendingQualityToken = nil }
        } message: {
            Text(job.subtitleOnly ? "请先查看输出检查。本次确认只对当前报告生效。"
                : "当前结果存在降级警告。请先查看“输出检查”中的问题和实际配音文本；本次确认只对当前报告生效。")
        }
        .alert("文件操作", isPresented: actionErrorPresented, actions: {
            Button("好") { actionError = nil }
        }, message: {
            Text(actionError ?? "")
        })
        // 引擎更新终态广播（/engine/events SSE → JobStore）：引导提示收敛为「请重跑任务」
        .onChange(of: store.engineUpdateOutcome) { _, outcome in
            guard let outcome,
                  job.status.state == .failed,
                  job.status.error?.code == ErrorCodes.ytdlpOutdated else { return }
            engineUpdateHint = outcome.ok
                ? "yt-dlp 已更新（\(outcome.from ?? "?") → \(outcome.to ?? "?")），请重跑任务"
                : "yt-dlp 更新失败：\(outcome.message ?? "未知原因")"
            // U3b：更新成功后直接在横幅旁给出重跑入口，闭环「请重跑任务」
            canRerunAfterUpdate = outcome.ok
        }
        // U3a：取消确认（长任务一键销毁需二次确认）
        .alert("取消任务？", isPresented: $showCancelConfirm) {
            Button("取消任务", role: .destructive) { Task { await job.cancel() } }
            Button("继续运行", role: .cancel) {}
        } message: {
            Text("取消将丢弃当前进度（中间产物已落盘，之后可从对应阶段续跑）。")
        }
        .confirmationDialog("从头重新生成？", isPresented: $showRestartConfirm, titleVisibility: .visible) {
            Button("从头重新生成", role: .destructive) {
                restart(from: job.hasNoMedia ? .transcribe : .download, retryUnknown: restartIncludesUnknown)
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text((job.subtitleOnly ? "将重新生成字幕，并先备份可验证的旧成品。"
                : "将重新执行任务，并先备份可验证的旧成品。有效源素材优先从缓存复用。")
                 + (restartIncludesUnknown ? "\n上次推理可能已经执行。本次确认允许再次提交未确认请求，可能重复生成并产生额外费用。" : ""))
        }
        .confirmationDialog("重新执行未确认请求？", isPresented: unknownRetryPresented, titleVisibility: .visible) {
            Button("确认重新执行", role: .destructive) {
                guard let stage = unknownRetryStage else { return }
                unknownRetryStage = nil
                restart(from: stage, retryUnknown: true)
            }
            Button("取消", role: .cancel) { unknownRetryStage = nil }
        } message: {
            Text("服务可能已经完成上次推理，但本机没有确认结果。继续将从\(unknownRetryStage.map(job.stageTitle) ?? "未完成步骤")重新提交，可能重复生成并产生额外费用。此前有效步骤和源素材可复用。")
        }
        .confirmationDialog(job.subtitleOnly ? "确认已保存译文并生成字幕？" : "确认已保存译文并开始配音？", isPresented: Binding(
            get: { checkpointRevisionToConfirm != nil }, set: { if !$0 { checkpointRevisionToConfirm = nil } }), titleVisibility: .visible) {
            Button(job.subtitleOnly ? "确认并生成字幕" : "确认并开始配音") {
                guard let revision = checkpointRevisionToConfirm else { return }
                checkpointRevisionToConfirm = nil
                Task { _ = await job.confirmReviewCheckpoint(baseRevision: revision, confirmed: true,
                    releasingPlayback: { await mediaPlayer.stopAndRelease() }) }
            }
            Button("继续校对", role: .cancel) { checkpointRevisionToConfirm = nil }
        } message: {
            Text(job.subtitleOnly ? "将使用已保存的译文生成字幕。修改译文后，需要重新确认对应修订。"
                : "将使用已保存的译文修订开始配音；未提交草稿不会被采用。保存内容变化后，需要重新确认对应修订。")
        }
        .confirmationDialog("确认已保存原文与任务术语并开始翻译？", isPresented: Binding(
            get: { sourceCheckpointTokenToConfirm != nil }, set: { if !$0 { sourceCheckpointTokenToConfirm = nil } }), titleVisibility: .visible) {
            Button("确认并开始翻译") {
                guard let token = sourceCheckpointTokenToConfirm else { return }
                sourceCheckpointTokenToConfirm = nil
                Task { _ = await job.confirmSourceReviewCheckpoint(baseToken: token, confirmed: true,
                    releasingPlayback: { await mediaPlayer.stopAndRelease() }) }
            }
            Button("继续校订", role: .cancel) { sourceCheckpointTokenToConfirm = nil }
        } message: {
            Text("将使用当前已保存原文和任务术语开始翻译。未提交的原文草稿不会被采用；原文、术语或翻译设置变化后需要重新确认。")
        }
        .onAppear { job.startStreaming() }
        // JobViewModel 不能用 deinit 做清理（@MainActor + Swift 6 严格并发）。
        // S4：仅终态任务在视图退出时停止订阅；非终态任务保持 SSE 存活，
        // 否则切走详情页后系统通知 / Dock 徽标聚合会失去数据源。
        .onDisappear {
            if job.status.state.isIdle { job.stopStreaming() }
        }
    }

    // MARK: - 头部

    private var isProcessing: Bool {
        !job.status.state.isIdle
    }

    private var showsOutputCheck: Bool {
        TaskPresentationPolicy.showsOutputCheck(jobState: job.status.state.rawValue,
            hasReport: job.outputQuality != nil, hasOutput: job.outputs?.entries.isEmpty == false,
            muxCompleted: job.status.stageStatus(.mux) == .done)
    }

    @ViewBuilder private var checkpointCard: some View {
        if job.isAwaitingSourceReview { sourceCheckpointCard }
        else { translationCheckpointCard }
    }

    private var sourceCheckpointCard: some View {
        GroupBox("翻译前原文确认") {
            VStack(alignment: .leading, spacing: 10) {
                Text(job.importedSubtitles ? "原文字幕已导入，尚未开始翻译。请校订原文、核对任务术语，再明确确认。"
                    : "原文识别已完成，尚未开始翻译。请回听校订原文、核对任务术语，再明确确认。")
                if let document = job.sourceCheckpointDocument {
                    Text("已保存原文修订 \(document.revisionNumber) · \(document.revision.prefix(8))")
                        .font(.caption.monospaced()).foregroundStyle(.secondary)
                }
                if let error = job.sourceCheckpointError {
                    Text(error).font(.caption).foregroundStyle(.orange).textSelection(.enabled)
                }
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 190), alignment: .leading)], alignment: .leading, spacing: 8) {
                    Button("回听与校订原文…") { store.perform(.sourceReview, job: job) }
                        .disabled(!store.desktopContext(for: job).permits(.sourceReview))
                    Button("核对本任务术语…") { store.perform(.taskGlossary, job: job) }
                        .disabled(!store.desktopContext(for: job).permits(.taskGlossary))
                    Button("确认原文并开始翻译…") { sourceCheckpointTokenToConfirm = job.sourceCheckpointStatus?.token }
                        .buttonStyle(.borderedProminent)
                        .disabled(!job.canConfirmSourceReviewCheckpoint || !store.sidecarState.isRunning)
                        .accessibilityIdentifier("job.confirmSourceCheckpoint")
                }
                Text("保存原文或术语不会自动继续；关闭校订窗口后刷新确认依据。")
                    .font(.caption).foregroundStyle(.secondary)
                Button("刷新原文确认状态") { Task { await job.loadSourceReviewCheckpoint() } }
                    .disabled(job.isActionInProgress || job.fileOperation != nil)
                    .accessibilityIdentifier("job.refreshSourceCheckpoint")
            }.frame(maxWidth: .infinity, alignment: .leading)
        }
        .task(id: "\(job.status.reviewCheckpointKind?.rawValue ?? "")|\(job.status.sourceReviewCheckpoint?.token ?? "")|\(store.connectionIdentity?.uuidString ?? "")") {
            await job.loadSourceReviewCheckpoint()
        }
        .accessibilityIdentifier("job.sourceReviewCheckpoint")
    }

    private var translationCheckpointCard: some View {
        GroupBox(job.subtitleOnly ? "字幕生成前校对" : "配音前校对") {
            VStack(alignment: .leading, spacing: 10) {
                Text(job.subtitleOnly ? "翻译已完成。请先校对并保存译文，再确认生成字幕。"
                    : "翻译已完成，尚未开始配音。请先校对并保存译文，再确认开始。")
                if let revision = job.reviewDocument {
                    Text("当前已保存修订 \(revision.revisionNumber) · \(revision.revision.prefix(8))")
                        .font(.caption.monospaced()).foregroundStyle(.secondary)
                }
                if let error = job.reviewCheckpointError {
                    Text(error).font(.caption).foregroundStyle(.orange).textSelection(.enabled)
                }
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 190), alignment: .leading)], alignment: .leading, spacing: 8) {
                    Button("查看原文与校对译文…") { store.perform(.review, job: job) }
                        .disabled(!store.desktopContext(for: job).permits(.review))
                        .accessibilityIdentifier("job.checkpointReview")
                    Button(job.subtitleOnly ? "确认已保存译文并生成字幕…" : "确认已保存译文并开始配音…") {
                        checkpointRevisionToConfirm = job.reviewCheckpointStatus?.revision
                    }.buttonStyle(.borderedProminent)
                        .disabled(!job.canConfirmReviewCheckpoint || !store.sidecarState.isRunning)
                        .accessibilityIdentifier("job.confirmCheckpoint")
                }
                Button("刷新校对状态") { Task { await job.refreshReview(); await job.loadReviewCheckpoint() } }
                    .disabled(job.isActionInProgress || job.fileOperation != nil)
                    .accessibilityIdentifier("job.refreshCheckpoint")
            }.frame(maxWidth: .infinity, alignment: .leading)
        }
        .task(id: "\(job.status.state.rawValue)|\(job.reviewDocument?.revision ?? "")|\(store.connectionIdentity?.uuidString ?? "")") {
            await job.loadReviewCheckpoint()
        }
        .accessibilityIdentifier("job.reviewCheckpoint")
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 12) {
                JobSourceCover(job: job, width: 84)
                VStack(alignment: .leading, spacing: 5) {
                    Text(job.workspaceTitle)
                        .font(.title2.bold())
                        .textSelection(.enabled)
                    Text(job.status.url)
                        .font(.callout)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .textSelection(.enabled)
                }
                Spacer()
                StateBadge(state: job.status.state)
                    .accessibilityIdentifier("job.state.\(job.status.state.rawValue)")
            }

            if job.canFillSourcePreview {
                FillSourcePreviewButton(job: job).id(job.id)
            }

            // S7：连接正常时不占视觉噪音；仅在非终态任务断线/重连期间提示
            if !job.isStreamConnected, isProcessing {
                Label("连接中断，正在重连…",
                      systemImage: "antenna.radiowaves.left.and.right.slash")
                    .font(.caption2)
                    .foregroundStyle(.orange)
            }
        }
    }

    // MARK: - 操作区

    private var controls: some View {
        VStack(alignment: .leading, spacing: 10) {
            if job.status.state.isTerminal {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 190), alignment: .leading)], alignment: .leading, spacing: 8) {
                    if job.needsTranscriptionDiagnostic {
                        Button { showTranscriptionRecovery = true } label: {
                            Label("检查转写异常", systemImage: "waveform.badge.exclamationmark")
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(job.isActionInProgress || job.fileOperation != nil || !store.sidecarState.isRunning)
                        .accessibilityIdentifier("job.transcriptionDiagnostic")
                    } else if hasUnknownRequest, let stage = explicitUnknownRetryStage {
                        Button {
                            unknownRetryStage = stage
                        } label: {
                            Label("重新执行未确认请求…", systemImage: "arrow.clockwise")
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(!canRestartIncludingUnknown)
                        .accessibilityIdentifier("job.retryUnknown")
                    } else if let retryStage {
                        Button { restart(from: retryStage) } label: {
                            Label(job.status.state == .canceled ? "继续处理" : "重试失败步骤", systemImage: "arrow.clockwise")
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(!canRestart)
                        .help("重试\(job.stageTitle(retryStage))及后续步骤，复用此前有效结果")
                        .accessibilityIdentifier("job.retry")
                    }
                }
                if job.needsTranscriptionDiagnostic {
                    Text("先试听异常窗口，再确认是否保留无对白尾段。直接重跑不会解决重复识别问题。")
                        .font(.caption).foregroundStyle(.secondary)
                } else if hasUnknownRequest {
                    Text("上次请求的结果尚未确认，普通重试不会再次提交。核对服务后，可明确确认重新执行；这可能重复生成或产生额外费用。")
                        .font(.caption).foregroundStyle(.orange)
                } else if job.status.error?.code == "REQUEST_STATE_INVALID" {
                    Text("请求记录不可用，暂不能重新执行。请导出任务日志以便排查。")
                        .font(.caption).foregroundStyle(.orange)
                } else if isAuthenticationFailure {
                    HStack {
                        Text("请检查服务地址与访问设置：oMLX 可更新 API Key，LM Studio 无需 API Key。")
                        SettingsLink { Text("打开服务设置") }
                    }.font(.caption).foregroundStyle(.secondary)
                } else if let retryStage {
                    Text("从\(job.stageTitle(retryStage))继续；此前已完成且有效的步骤可复用。")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 8) { taskActions }.fixedSize(horizontal: true, vertical: false)
                VStack(alignment: .leading, spacing: 8) { taskActions }
            }
        }
    }

    @ViewBuilder private var taskActions: some View {
        if job.status.state != .awaitingReview {
            Button { store.perform(.review, job: job) } label: {
                Label("校对译文…", systemImage: "character.cursor.ibeam")
            }
            .buttonStyle(.borderedProminent)
            .disabled(!store.desktopContext(for: job).permits(.review))
            .help(canEditTranslation ? "对照原文逐句校对，并保存译文修订（⇧⌘E）" : "翻译完成后可校对")
        }
        Menu {
            Button("修订原文…") { store.perform(.sourceReview, job: job) }
                .disabled(!store.desktopContext(for: job).permits(.sourceReview))
            Button("本任务术语…") { store.perform(.taskGlossary, job: job) }
                .disabled(!store.desktopContext(for: job).permits(.taskGlossary))
            Divider()
            Menu("从某阶段重跑…") {
                ForEach(job.workflowStages) { stage in
                    Button(stageLabel(stage)) { restart(from: stage) }
                        .help("stage id: \(stage.rawValue)")
                }
            }
            .disabled(!canRestart)
            Button("打开任务目录") { store.perform(.reveal, job: job) }
                .disabled(!store.desktopContext(for: job).permits(.reveal))
        } label: { Label("任务工具", systemImage: "ellipsis.circle") }
        .fixedSize()

        if job.status.state.isTerminal {
            Button("从头重新生成…") {
                restartIncludesUnknown = hasUnknownRequest
                showRestartConfirm = true
            }
            .buttonStyle(.borderless)
            .disabled(!canRestartIncludingUnknown)
            .accessibilityIdentifier("job.restart")
        } else {
            Button("取消任务…", role: .destructive) { store.perform(.cancel, job: job) }
                .disabled(!store.desktopContext(for: job).permits(.cancel))
        }
        Button { store.perform(.storage, job: job) } label: { Image(systemName: "externaldrive") }
            .help("管理任务存储")
            .accessibilityLabel("管理存储")
            .disabled(!store.desktopContext(for: job).permits(.storage))
            .accessibilityIdentifier("job.manageStorage")
        if job.isActionInProgress { ProgressView().controlSize(.small) }
    }

    private var restartSnapshot: JobRestartSnapshot {
        JobRestartSnapshot(state: job.status.state.rawValue,
                           stages: job.status.stages.mapValues(\.rawValue),
                           errorCode: job.status.error?.code, errorStage: job.status.error?.stage)
    }

    private var retryStage: Stage? {
        JobRestartPolicy.retryStage(for: restartSnapshot).flatMap(Stage.init(rawValue:))
    }

    private var hasUnknownRequest: Bool { JobRestartPolicy.hasUnknownRequest(for: restartSnapshot) }
    private var explicitUnknownRetryStage: Stage? {
        JobRestartPolicy.retryStage(for: restartSnapshot, retryUnknownRequests: true).flatMap(Stage.init(rawValue:))
    }
    private var unknownRetryPresented: Binding<Bool> {
        Binding(get: { unknownRetryStage != nil }, set: { if !$0 { unknownRetryStage = nil } })
    }

    private var canRestart: Bool {
        mayRestart(retryUnknown: false)
    }
    private var canRestartIncludingUnknown: Bool {
        mayRestart(retryUnknown: hasUnknownRequest)
    }
    private func mayRestart(retryUnknown: Bool) -> Bool {
        JobRestartPolicy.mayRestart(status: restartSnapshot,
                                   serviceReady: store.sidecarState.isRunning,
                                   operationInProgress: job.isActionInProgress || job.fileOperation != nil,
                                   modalPresented: store.modalPresented,
                                   retryUnknownRequests: retryUnknown)
    }

    /// Message matching only selects guidance; it never authorizes a request.
    private var isAuthenticationFailure: Bool {
        let message = job.status.error?.message ?? job.lastError ?? ""
        return message.range(of: #"HTTP (401|403)\b"#, options: .regularExpression) != nil
    }

    private func restart(from stage: Stage, retryUnknown: Bool = false) {
        guard mayRestart(retryUnknown: retryUnknown) else { return }
        Task {
            guard mayRestart(retryUnknown: retryUnknown) else { return }
            _ = await job.rerun(from: stage, retryUnknown: retryUnknown,
                                releasingPlayback: { await mediaPlayer.stopAndRelease() })
        }
    }

    /// 翻译阶段产出了 04_translation.json 才允许编辑
    private var canEditTranslation: Bool {
        guard job.status.state.isIdle else { return false }
        switch job.status.stageStatus(.translate) {
        case .done: return true
        default: return false
        }
    }

    private func stageLabel(_ stage: Stage) -> String {
        job.stageTitle(stage)
    }

    // MARK: - 产物

    private func outputsSection(_ outputs: JobOutputs) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Label(job.reviewDocument?.canExportLatest == true ? "当前修订产物" : "已有产物（非最新版或尚未验证）", systemImage: "square.and.arrow.up")
                .font(.headline).padding(.bottom, 8)
            ForEach(outputs.entries) { entry in
                Divider()
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 10) {
                        outputTitle(entry).fixedSize(horizontal: true, vertical: false)
                        Spacer(minLength: 8)
                        outputActions(entry).fixedSize()
                    }
                    VStack(alignment: .leading, spacing: 7) {
                        outputTitle(entry)
                        outputActions(entry)
                    }
                }.padding(.vertical, 7)
            }
        }
    }

    private func outputTitle(_ entry: JobOutputs.Entry) -> some View {
        HStack(spacing: 9) {
            Image(systemName: MediaPreviewView.isSubtitle(entry.path) ? "captions.bubble" : (entry.path == job.outputs?.video ? "film" : "waveform"))
                .font(.title3).foregroundStyle(.secondary).frame(width: 24)
            VStack(alignment: .leading, spacing: 2) {
                Text(entry.name).font(.callout.weight(.medium))
                Text(URL(fileURLWithPath: entry.path).lastPathComponent)
                    .font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
            }
        }.help(entry.path)
    }

    private func outputActions(_ entry: JobOutputs.Entry) -> some View {
        HStack(spacing: 10) {
            if MediaPreviewView.isSubtitle(entry.path),
               let url = absoluteURL(entry.path, relativeTo: job.status.jobDir),
               FileManager.default.fileExists(atPath: url.path) {
                Button("预览字幕") { srtPreview = PreviewTarget(url: url) }.buttonStyle(.link)
            }
            Button { revealInFinder(entry.path, relativeTo: job.status.jobDir) } label: {
                Image(systemName: "folder")
            }
            .buttonStyle(.borderless)
            .help("在 Finder 中显示")
            .accessibilityLabel("在 Finder 中显示\(entry.name)")
            Button("导出最新版…") { exportFile(entry.path, relativeTo: job.status.jobDir) }
                .disabled(!canExportLatest(entry.path))
        }.controlSize(.small)
    }

    /// 中间产物（按 ARCHITECTURE §4 固定文件名探测存在性）
    private var artifactsSection: some View {
        DisclosureGroup("中间产物与诊断文件", isExpanded: $showArtifacts) {
            VStack(alignment: .leading, spacing: 8) {
                let artifacts = existingArtifacts()
                if artifacts.isEmpty {
                    Text("任务运行后会逐步落盘，可用于断点续跑与排障。")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(artifacts, id: \.self) { name in
                        HStack {
                            Image(systemName: "doc")
                                .foregroundStyle(.secondary)
                            Text(name)
                                .font(.callout.monospaced())
                            Spacer()
                            Button("显示") { revealInFinder(name, relativeTo: job.status.jobDir) }
                                .controlSize(.small)
                        }
                    }
                }
            }
        }
        .font(.headline)
    }

    private static let knownArtifactNames = [
        "01_source.mp4", "01_source.wav",
        "02_vocals.wav", "02_accompaniment.wav",
        "03_transcript.json",
        "04_translation.json",
        "05_synthesis.json", "05_ref.wav", "05_voice_ref.json", "05_audio",
        "06_aligned.json", "06_dubbed.wav", "06_audio",
        "07_outputs.json", "07_quality.json", "07_mixed.wav", "07_output.wav",
        "07_output.mp4", "07_output.m4a",
        "07_subtitles.zh.srt", "07_bilingual.srt",
    ]

    private func existingArtifacts() -> [String] {
        guard !job.status.jobDir.isEmpty else { return [] }
        let fm = FileManager.default
        return Self.knownArtifactNames.filter {
            fm.fileExists(atPath: (job.status.jobDir as NSString).appendingPathComponent($0))
        }
    }

    // MARK: - 引擎更新引导（YTDLP_OUTDATED，v2 §3）

    private var engineUpdateGuidance: some View {
        HStack(spacing: 12) {
            if (try? SidecarManager.runtimeLocation().bundled) == true {
                Text("内置下载引擎需要随应用升级，不会修改签名资源。请使用更新后的应用版本重试。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Button {
                triggerEngineUpdate()
            } label: {
                if isEngineUpdating {
                    Label("更新进行中…", systemImage: "arrow.triangle.2.circlepath")
                } else {
                    Label("更新 yt-dlp", systemImage: "arrow.down.circle")
                }
            }
            .disabled(isEngineUpdating || (try? SidecarManager.runtimeLocation().bundled) == true)
            .help("yt-dlp 过旧会导致下载失败；托管模式下由 App 自动升级")

            if isEngineUpdating {
                ProgressView().controlSize(.small)
            }
            if let engineUpdateHint {
                Text(engineUpdateHint)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            // U3b：更新成功后直接闭环「请重跑任务」（下载阶段才依赖 yt-dlp）
            if canRerunAfterUpdate, !isEngineUpdating {
                Button {
                    canRerunAfterUpdate = false
                    restart(from: .download)
                } label: {
                    Label("重跑下载阶段", systemImage: "arrow.clockwise")
                }
                .help("POST /jobs/{id}/rerun {\"from_stage\":\"download\"}")
            }
        }
        .padding(.leading, 4)
    }

    private func triggerEngineUpdate() {
        guard !isEngineUpdating else { return }
        isEngineUpdating = true
        engineUpdateHint = nil
        canRerunAfterUpdate = false
        Task {
            do {
                let result = try await store.triggerEngineUpdate()
                if result.started == false {
                    // 与 SettingsView 对齐：服务端明确拒绝启动（非 409 形态）
                    engineUpdateHint = "服务端未启动更新"
                    isEngineUpdating = false
                    return
                }
                // 即时响应仅表示"已启动"；终态经 /engine/events SSE 广播（见 onChange）
                engineUpdateHint = "更新已开始，进行中…（完成后会提示重跑任务）"
            } catch {
                if case SidecarError.api(_, let code, let message, _) = error {
                    switch code {
                    case ErrorCodes.engineUnmanaged:
                        engineUpdateHint = "yt-dlp 为自装，App 不托管更新，请自行 brew/pip 升级"
                    case ErrorCodes.engineUpdateBusy:
                        engineUpdateHint = "引擎更新进行中，请稍候再试"
                    default:
                        engineUpdateHint = "更新失败：\(message)"
                    }
                } else {
                    engineUpdateHint = "更新失败：\(error.localizedDescription)"
                }
            }
            isEngineUpdating = false
        }
    }

    private var actionErrorPresented: Binding<Bool> {
        Binding(
            get: { actionError != nil },
            set: { if !$0 { actionError = nil } }
        )
    }

    // MARK: - 文件操作

    private func absoluteURL(_ path: String, relativeTo jobDir: String) -> URL? {
        if path.hasPrefix("/") { return URL(fileURLWithPath: path) }
        guard !jobDir.isEmpty else { return nil }
        return URL(fileURLWithPath: jobDir).appendingPathComponent(path)
    }

    private func revealInFinder(_ path: String, relativeTo jobDir: String = "") {
        guard let url = absoluteURL(path, relativeTo: jobDir) else { return }
        var isDir: ObjCBool = false
        if FileManager.default.fileExists(atPath: url.path, isDirectory: &isDir) {
            if isDir.boolValue {
                NSWorkspace.shared.open(url)
            } else {
                NSWorkspace.shared.activateFileViewerSelecting([url])
            }
        } else {
            actionError = "文件不存在：\(url.path)"
        }
    }

    private func canExportLatest(_ path: String) -> Bool {
        guard job.fileOperation == nil, job.status.state.isTerminal,
              let document = job.reviewDocument, document.canExportLatest,
              let report = job.outputQuality, report.canOfferExport(revision: document.revision) else { return false }
        return document.result.outputs?.values.compactMap { $0 }.contains(path) == true
    }

    private func exportFile(_ path: String, relativeTo jobDir: String, acknowledgementToken: String? = nil) {
        guard job.fileOperation == nil, let client = store.client else { return }
        guard canExportLatest(path), let document = job.reviewDocument, let report = job.outputQuality else {
            actionError = "该结果不对应当前保存版本，或尚未验证。请刷新修订状态并重新生成。"
            Task { await job.refreshReview() }
            return
        }
        if report.requiresAcknowledgement && acknowledgementToken == nil {
            pendingQualityPath = path; pendingQualityToken = report.reportToken
            showQualityConfirmation = true
            return
        }
        guard report.permitsExport(revision: document.revision, acknowledgementToken: acknowledgementToken) else {
            actionError = "质量报告已变化，请刷新并重新校对确认。"
            return
        }
        guard job.status.state.isTerminal else {
            actionError = "请等待任务结束或取消完成后再导出，以免文件在复制期间变化。"
            return
        }
        guard let source = absoluteURL(path, relativeTo: jobDir),
              FileManager.default.fileExists(atPath: source.path) else {
            actionError = "文件不存在：\(path)"
            return
        }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = source.lastPathComponent
        panel.canCreateDirectories = true
        guard panel.runModal() == .OK, let dest = panel.url else { return }
        // NSSavePanel has obtained the user's overwrite confirmation. The core
        // exporter still rejects aliases of the source and unsafe destinations.
        job.fileOperation = .exporting
        actionError = nil
        Task { @MainActor in
            defer { job.fileOperation = nil }
            var lease: StorageReadLease?
            do {
                lease = try await client.acquireReviewExportLease(id: job.id, document: document,
                                                                 quality: report, acknowledgementToken: acknowledgementToken, destination: dest)
                // Large media copies must not block the main actor. No progress
                // percentage or cancellation is claimed for an indivisible copy.
                try await Task.detached(priority: .userInitiated) {
                    try SafeFileExporter().export(source: source, destination: dest, overwrite: true)
                }.value
            } catch {
                actionError = "导出失败：\(error.localizedDescription)"
            }
            if let lease {
                do { try await client.releaseStorageLease(id: job.id, leaseID: lease.leaseID) }
                catch {
                    actionError = (actionError.map { $0 + "\n" } ?? "")
                        + "文件访问保护未能释放。请先确认没有文件操作，再重启应用；服务端不会自动解除保护。"
                }
            }
        }
    }
}

/// The detail owns the session across redraws. Only the preview subscribes to its clock.
@MainActor
private final class JobPreviewOwner: ObservableObject {
    let player = ReviewPlayerModel()
}

private struct JobPreviewSection: View {
    @EnvironmentObject private var store: JobStore
    @ObservedObject var model: ReviewPlayerModel
    @ObservedObject var job: JobViewModel
    @State private var openRequest: UUID?
    @State private var openError: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Label(job.subtitleOnly ? "原始媒体预览" : "视频与音轨预览", systemImage: "play.rectangle")
                    .font(.headline)
                Spacer(minLength: 4)
                if openRequest != nil {
                    ProgressView().controlSize(.small).accessibilityLabel("正在打开媒体")
                } else if model.ownsPlayback && model.player.currentItem != nil && model.error == nil {
                    Button("关闭预览") {
                        Task {
                            if !(await model.stopAndRelease()) { openError = model.error ?? "媒体读取保护仍在使用。" }
                        }
                    }
                    .accessibilityIdentifier("job.closeMedia")
                } else {
                    Button { open() } label: { Label(openError == nil ? "打开预览" : "重新打开", systemImage: "play.fill") }
                        .disabled(store.client == nil)
                        .accessibilityIdentifier("job.openMedia")
                }
            }
            if model.ownsPlayback && model.player.currentItem != nil {
                ReviewMediaPane(model: model)
            } else if let error = openError {
                Label(error, systemImage: "exclamationmark.triangle")
                    .font(.caption).foregroundStyle(.orange).textSelection(.enabled)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(12)
        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 10))
        .overlay { RoundedRectangle(cornerRadius: 10).strokeBorder(Color(nsColor: .separatorColor).opacity(0.45)) }
        .onDisappear {
            openRequest = nil
            model.stop()
        }
    }

    private func open() {
        guard openRequest == nil, let client = store.client else { return }
        let request = UUID()
        let connection = store.connectionIdentity
        openRequest = request
        openError = nil
        Task {
            let opened = await model.open(client: client, jobID: job.id)
            guard openRequest == request, store.connectionIdentity == connection else {
                if opened { _ = await model.stopAndRelease() }
                if openRequest == request { openRequest = nil }
                return
            }
            openRequest = nil
            if !opened { openError = model.error ?? "媒体未能打开，请重试。" }
        }
    }
}

/// SRT 预览 sheet 的目标（sheet(item:) 需要 Identifiable；包一层 URL 避免依赖其 Identifiable 一致性）
private struct PreviewTarget: Identifiable {
    let url: URL
    var id: String { url.path }
}

// MARK: - 状态徽标

struct StateBadge: View {
    let state: JobState

    var body: some View {
        Text(text)
            .font(.caption)
            .bold()
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(color.opacity(0.15), in: Capsule())
            .foregroundStyle(color)
    }

    private var text: String {
        switch state {
        case .queued: return "排队中"
        case .running: return "进行中"
        case .paused: return "已暂停"
        case .awaitingReview: return "待校对"
        case .done: return "已完成"
        case .failed: return "失败"
        case .canceled: return "已取消"
        case .unknown: return "未知状态"
        }
    }

    private var color: Color {
        switch state {
        case .queued: return .secondary
        case .running: return .accentColor
        case .paused: return .orange
        case .awaitingReview: return .orange
        case .done: return .green
        case .failed: return .red
        case .canceled: return .secondary
        case .unknown: return .secondary
        }
    }
}

// MARK: - 错误横幅

struct ErrorBanner: View {
    let text: String
    /// nil 时不显示 ✕（S6：持久失败态错误不可本地消除，不提供关闭按钮）
    let onDismiss: (() -> Void)?

    var body: some View {
        HStack(alignment: .top) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(.red)
            Text(text)
                .font(.callout)
                .textSelection(.enabled)
            Spacer()
            if let onDismiss {
                Button(action: onDismiss) {
                    Image(systemName: "xmark")
                }
                .buttonStyle(.borderless)
            }
        }
        .padding(10)
        .background(Color.red.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
    }
}


/// Starting this control is the only history action that contacts YouTube.
/// Leaving the selected detail cancels its task and detaches its response.
private struct FillSourcePreviewButton: View {
    @ObservedObject var job: JobViewModel
    @State private var request: UUID?
    @State private var feedback: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            if request == nil {
                Button {
                    feedback = nil
                    request = UUID()
                } label: {
                    Label("补全标题与封面", systemImage: "photo.badge.arrow.down")
                }
                .help("从 YouTube 获取这个视频的公开展示信息")
                .accessibilityIdentifier("job.fillSourcePreview")
            } else {
                HStack(spacing: 6) {
                    ProgressView().controlSize(.small)
                    Text("正在从 YouTube 获取视频信息…")
                    Button("取消") { request = nil }
                }
            }
            if let feedback { Text(feedback).font(.caption).foregroundStyle(.secondary) }
        }
        .buttonStyle(.borderless)
        .task(id: request) {
            guard let current = request else { return }
            defer { if request == current { request = nil } }
            do {
                try await job.fillSourcePreview()
                if !Task.isCancelled, job.status.sourcePreview?.coverSHA256 == nil {
                    feedback = "已取得标题，封面暂时不可用。"
                }
            } catch is CancellationError {
                return
            } catch {
                if !Task.isCancelled { feedback = error.localizedDescription }
            }
        }
    }
}

private struct InferenceActivityView: View {
    let sample: NativeInferenceActivity

    private var title: String {
        switch sample.activity.phase {
        case .loading: "正在载入本机模型"
        case .prefill: "正在读取输入"
        case .generate: "正在生成文字"
        case .complete: "本次文本生成完成"
        case .stopped: "本次生成已停止"
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 8) {
                Image(systemName: "cpu").foregroundStyle(.secondary)
                Text(title).font(.callout.weight(.medium))
                Spacer(minLength: 8)
                Text(sample.role == "rewrite" ? "时长改写" : "主翻译")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Text(sample.model).font(.caption).foregroundStyle(.secondary)
            if let prompt = sample.activity.promptTokens {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 12) { measurements(prompt) }
                    VStack(alignment: .leading, spacing: 2) { measurements(prompt) }
                }
                .font(.caption.monospacedDigit())
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 8))
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("job.nativeInference")
    }

    @ViewBuilder private func measurements(_ prompt: Int) -> some View {
        if sample.activity.phase == .prefill, let processed = sample.activity.processedTokens {
            Text("输入 \(processed) / \(prompt) tokens")
        } else {
            Text("输入 \(prompt) tokens")
        }
        if let cached = sample.activity.cachedTokens, cached > 0 { Text("复用 \(cached)") }
        if let count = sample.activity.generatedTokens { Text("已生成 \(count) tokens") }
        if let speed = sample.activity.tokensPerSecond {
            Text("\(speed.formatted(.number.precision(.fractionLength(1)))) tokens/s")
        }
    }
}
