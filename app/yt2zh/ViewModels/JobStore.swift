//
//  JobStore.swift
//  yt2zh
//
//  任务队列状态中心：持有 SidecarManager 与最新 SidecarClient，
//  sidecar 重启后自动换 client 并恢复任务列表 / SSE 订阅。
//

import Foundation
import AppKit
import Combine
import SwiftUI
import Darwin
import UniformTypeIdentifiers

enum GlossaryTarget: Identifiable, Equatable {
    case library
    case task(String)
    var id: String {
        switch self {
        case .library: return "library"
        case .task(let jobID): return "task-\(jobID)"
        }
    }
}

@MainActor
final class JobStore: ObservableObject {

    // MARK: - 发布状态

    /// 任务队列（新任务插入队首）
    @Published private(set) var jobs: [JobViewModel] = []
    /// sidecar 生命周期状态（UI 状态栏展示）
    @Published private(set) var sidecarState: SidecarState = .stopped
    /// sidecar 自身日志（握手后 stdout/stderr 转发）
    @Published private(set) var sidecarLogs: [LogEntry] = []
    /// 「新建任务」sheet 展示状态
    @Published var isNewJobPresented = false
    @Published var isStorageLibraryPresented = false
    @Published private(set) var storageLibraryOperationOwner: UUID?
    /// 拖拽/Dock 导入时的预填 URL（NewJobView onAppear 消费后清空）
    @Published var newJobPrefillURL: String?
    /// 当前选中的任务 id（通知点击/外部跳转时选中对应任务）
    @Published var selectedJobId: String?
    /// 全局错误横幅
    @Published var globalError: String?
    /// 最近一次引擎（yt-dlp）更新终态（v2 §2/§4）：
    /// 来源为 GET /engine/events SSE 的 "engine" 终态事件（startEngineEventsSubscription 收敛）；
    /// SettingsView / JobDetailView 订阅此值收敛"更新中"状态
    @Published private(set) var engineUpdateOutcome: EngineUpdateOutcome?

    private static let maxSidecarLogs = 500
    private var sidecarLogCounter = 0

    private let manager: SidecarManager
    /// Available before the backend starts and after it fails. Never stores credentials or raw process output.
    let startupDiagnostics: StartupDiagnosticsLog
    /// oMLX 服务状态联动（轮询 /v1/models、一键启动、打开面板）
    let omlxMonitor = OmlxMonitor()
    let lmstudioMonitor = OmlxMonitor(service: .lmstudio)
    /// 当前可用 client（sidecar 重启后端口/token 变化 → 整体替换）
    @Published private(set) var client: SidecarClient?
    var connectionIdentity: UUID? { client?.connectionID }

    enum ModelCheck: Equatable {
        case checking, result(ManagedAudioInspection), failed(String)
        var report: ManagedAudioInspection? {
            if case .result(let value) = self { return value }; return nil
        }
    }
    @Published private(set) var modelChecks: [InferenceRole: ModelCheck] = [:]
    private var modelRequests: [InferenceRole: UUID] = [:]

    private var modelTasks: [InferenceRole: Task<Void, Never>] = [:]

    func inspectLocalModel(_ role: InferenceRole, refresh: Bool = false) async {
        guard let current = client else { return }
        if !refresh {
            if let task = modelTasks[role] { await task.value; return }
            if modelChecks[role] != nil { return }
        }
        let path: String?
        if DevelopmentTestSession.isRequested {
            // Only ask about the exact fixture directory, never discover across the
            // host's engines or read the user's stored role path in an isolated run.
            guard let session = try? DevelopmentTestSession.current() else { return }
            let fixture = session.home.appendingPathComponent(BuiltInModels.binding(for: role).modelID)
            guard fixture.resolvingSymlinksInPath().path == fixture.path else { return }
            path = fixture.path
        } else {
            path = UserDefaults.standard.string(forKey: "builtinModel.path." + role.rawValue)
        }
        let requestID = UUID()
        modelTasks[role]?.cancel()
        modelRequests[role] = requestID
        modelChecks[role] = .checking
        let task = Task { @MainActor in
            do {
                let report = try await current.inspectModel(role: role, modelPath: path)
                guard modelRequests[role] == requestID, current.connectionID == client?.connectionID else { return }
                modelChecks[role] = .result(report)
            } catch {
                guard modelRequests[role] == requestID, current.connectionID == client?.connectionID else { return }
                modelChecks[role] = Task.isCancelled ? nil : .failed(error.localizedDescription)
            }
            modelTasks[role] = nil
        }
        modelTasks[role] = task
        await task.value
    }

    private var pendingModelChoices: [InferenceRole: UUID] = [:]

    func localModelCandidates(for role: InferenceRole) async throws -> [LocalModelCandidate] {
        guard !DevelopmentTestSession.isRequested else { return [] }
        let installed = try await withCurrentClient { try await $0.localModelCandidates(for: role) }
        let known = Set(installed.map(\.path))
        let recent = UserDefaults.standard.stringArray(forKey: "builtinModel.recent." + role.rawValue) ?? []
        return installed + recent.prefix(4).compactMap { path in
            guard !known.contains(path) else { return nil }
            return LocalModelCandidate(name: URL(fileURLWithPath: path).lastPathComponent, origin: "最近使用", path: path)
        }
    }

    func selectModelDirectory(for role: InferenceRole, path: String?) async throws {
        guard !DevelopmentTestSession.isRequested else { throw CancellationError() }
        let choice = UUID()
        pendingModelChoices[role] = choice
        defer { if pendingModelChoices[role] == choice { pendingModelChoices[role] = nil } }
        let report = try await withCurrentClient { try await $0.inspectModel(role: role, modelPath: path) }
        guard pendingModelChoices[role] == choice else { throw CancellationError() }
        if path != nil && !report.usable {
            throw SidecarError.underlying(report.error ?? "这个目录未通过该角色的模型检查。")
        }
        modelTasks.removeValue(forKey: role)?.cancel()
        modelRequests[role] = nil
        UserDefaults.standard.set(path, forKey: "builtinModel.path." + role.rawValue)
        if let path {
            let key = "builtinModel.recent." + role.rawValue
            let recent = UserDefaults.standard.stringArray(forKey: key) ?? []
            UserDefaults.standard.set(Array(([path] + recent.filter { $0 != path }).prefix(4)), forKey: key)
        }
        modelChecks[role] = .result(report)
    }

    private var bootstrapped = false
    private var wakeObserver: AnyCancellable?
    private var restoreGeneration = 0
    private func requireCurrent(_ requestedClient: SidecarClient) throws {
        guard !Task.isCancelled, client?.connectionID == requestedClient.connectionID else { throw CancellationError() }
    }
    private func withCurrentClient<Value: Sendable>(
        _ request: @MainActor (SidecarClient) async throws -> Value
    ) async throws -> Value {
        guard let client else { throw SidecarError.notReady }
        do {
            let value = try await request(client)
            try requireCurrent(client)
            return value
        } catch {
            try requireCurrent(client)
            throw error
        }
    }
    private var jobSubscriptions: [String: AnyCancellable] = [:]
    struct TranslationReviewTarget: Identifiable {
        let id: String
        let qualityQueue: OutputQualityReviewQueue?
    }
    @Published var reviewTarget: TranslationReviewTarget?
    @Published var sourceReviewTarget: StorageTarget?
    @Published var referenceSettingsTarget: StorageTarget?
    @Published var glossaryTarget: GlossaryTarget?
    @Published var pendingCancelJobID: String?
    @Published var pendingDeletion: StorageDeletionTarget?
    @Published var deletionResult: StorageDeleteResult?
    @Published var isSetupPresented = false
    @Published private(set) var pendingImport: String?
    private var isolatedSetupDismissed = {
        let arguments = ProcessInfo.processInfo.arguments
        guard let index = arguments.firstIndex(of: "-yt2zh.setup.dismissed.v1"), index + 1 < arguments.count else { return false }
        return arguments[index + 1].uppercased() == "YES"
    }()

    var modalPresented: Bool {
        isNewJobPresented || storageTarget != nil || reviewTarget != nil || sourceReviewTarget != nil || referenceSettingsTarget != nil || glossaryTarget != nil || isSetupPresented
            || pendingCancelJobID != nil || pendingDeletion != nil || deletionResult != nil || isStorageLibraryPresented || storageLibraryOperationOwner != nil
    }

    func desktopContext(for job: JobViewModel? = nil) -> DesktopContext {
        let target = job ?? jobs.first(where: { $0.id == selectedJobId })
        var context = DesktopContext()
        context.serviceReady = sidecarState.isRunning
        context.hasSelection = target != nil
        context.selectionTerminal = target?.status.state.isTerminal ?? false
        context.selectionAwaitingReview = target?.status.state == .awaitingReview
        context.selectionBusy = target?.fileOperation != nil || (target?.isActionInProgress ?? false)
        context.reviewAvailable = target?.status.stageStatus(.translate) == .done && target?.isAwaitingSourceReview != true
        context.sourceReviewAvailable = target?.status.stageStatus(.transcribe) == .done
        context.selectionSubtitleOnly = target?.subtitleOnly == true
        context.hasDirectory = !(target?.status.jobDir.isEmpty ?? true)
        context.modalPresented = modalPresented
        return context
    }

    var quitDisposition: QuitDisposition {
        QuitDisposition.resolve(runningJobs: jobs.filter { !$0.status.state.isIdle || $0.isActionInProgress }.count,
            fileOperations: jobs.filter { $0.fileOperation != nil && ($0.fileOperation != .reviewing || reviewTarget == nil) && ($0.fileOperation != .sourceReviewing || sourceReviewTarget == nil) && ($0.fileOperation != .referenceEditing || referenceSettingsTarget == nil) }.count + (storageLibraryOperationOwner == nil ? 0 : 1),
            reviewOpen: reviewTarget != nil || sourceReviewTarget != nil,
            dialogOpen: referenceSettingsTarget != nil || glossaryTarget != nil || isNewJobPresented || storageTarget != nil || isSetupPresented || pendingDeletion != nil || deletionResult != nil || isStorageLibraryPresented)
    }

    /// Menus and buttons share this dispatcher; recheck current state when invoked.
    func perform(_ command: DesktopCommand, job: JobViewModel? = nil, qualityQueue: OutputQualityReviewQueue? = nil) {
        guard desktopContext(for: job).permits(command) else { return }
        let target = job ?? jobs.first(where: { $0.id == selectedJobId })
        switch command {
        case .newJob: newJobPrefillURL = nil; isNewJobPresented = true
        case .importMedia:
            let panel = NSOpenPanel()
            panel.canChooseFiles = true; panel.canChooseDirectories = false
            panel.allowsMultipleSelection = false
            panel.title = "导入本地音视频或 SRT"
            panel.allowedContentTypes = [.movie, .audio, UTType(filenameExtension: "srt") ?? .plainText]
            guard panel.runModal() == .OK, let url = panel.url else { return }
            receiveExternalURL(url)
        case .setup: isSetupPresented = true
        case .referenceSettings: if let target { referenceSettingsTarget = StorageTarget(id: target.id) }
        case .glossaryLibrary: glossaryTarget = .library
        case .taskGlossary: if let target { glossaryTarget = .task(target.id) }
        case .sourceReview: if let target { sourceReviewTarget = StorageTarget(id: target.id) }
        case .review:
            if let target {
                reviewTarget = TranslationReviewTarget(id: target.id, qualityQueue: qualityQueue)
            }
        case .storage: if let target { storageTarget = StorageTarget(id: target.id) }
        case .storageLibrary: isStorageLibraryPresented = true
        case .cancel: pendingCancelJobID = target?.id
        case .reveal: if let target { revealJobFolder(target) }
        case .refresh: Task { await restoreJobs() }
        }
    }

    func presentSetupIfNeeded() {
        let dismissed = DevelopmentTestSession.isRequested ? isolatedSetupDismissed : UserDefaults.standard.bool(forKey: "yt2zh.setup.dismissed.v1")
        guard !dismissed, !modalPresented, pendingImport == nil else { return }
        isSetupPresented = true
    }

    func finishSetup() {
        if DevelopmentTestSession.isRequested { isolatedSetupDismissed = true }
        else { UserDefaults.standard.set(true, forKey: "yt2zh.setup.dismissed.v1") }
        isSetupPresented = false
        // Marked as seen, not as model/media readiness certified.
        if let pendingImport, sidecarState.isRunning { self.pendingImport = nil; beginNewJob(prefillURL: pendingImport) }
    }

    func environmentReport() async throws -> EnvironmentReport {
        try await withCurrentClient { try await $0.environmentReport() }
    }

    func glossaryLibrary() async throws -> GlossaryLibrary {
        try await withCurrentClient { try await $0.glossaryLibrary() }
    }

    func saveGlossaryLibrary(_ request: GlossarySaveRequest) async throws -> GlossaryLibrary {
        try await withCurrentClient { try await $0.saveGlossaryLibrary(request) }
    }

    func inspectMedia(source: String, output: OutputFormat) async throws -> MediaInspectionReport {
        try await withCurrentClient { try await $0.inspectMedia(source: source, output: output) }
    }

    func inspectAlignment(modelPath: String? = nil) async throws -> ManagedAlignmentInspection {
        try await withCurrentClient { try await $0.inspectAlignment(modelPath: modelPath) }
    }

    func receiveExternalURL(_ url: URL) {
        if url.isFileURL {
            let directory = (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) ?? false
            guard MediaImportPolicy.accepts(url, isDirectory: directory), FileManager.default.isReadableFile(atPath: url.path) else {
                globalError = "请选择可读取的音视频或 SRT 文件。"; return
            }
            beginNewJob(prefillURL: url.path)
        } else if let normalized = YouTubeURL.normalize(url.absoluteString) {
            beginNewJob(prefillURL: normalized)
        } else { globalError = "请选择 YouTube 链接、本地音视频或 SRT 文件。" }
    }


    init() {
        let directory: URL?
        if DevelopmentTestSession.isRequested {
            // A malformed opt-in must never fall back to real user storage.
            if let session = try? DevelopmentTestSession.current(), let path = realpath(session.home.path, nil) {
                defer { free(path) }
                directory = URL(fileURLWithPath: String(cString: path), isDirectory: true)
                    .appendingPathComponent("startup-logs", isDirectory: true)
            } else { directory = nil }
        } else {
            directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?
                .appendingPathComponent("yt2zh/startup-logs", isDirectory: true)
        }
        #if DEBUG
        let configuration = "Debug"
        #else
        let configuration = "Release"
        #endif
        let diagnostics = StartupDiagnosticsLog(directory: directory, metadata: [
            "app_version": Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.7.0",
            "build_number": Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "1",
            "build_configuration": configuration,
            "source_identity": Bundle.main.object(forInfoDictionaryKey: "YT2ZHSourceIdentity") as? String ?? ""
        ])
        startupDiagnostics = diagnostics
        manager = SidecarManager(diagnostics: diagnostics)
        diagnostics.record(event: "app_launch")
        // SidecarManager 回调在任意线程触发，统一切回 MainActor
        manager.onStateChange = { [weak self] state in
            Task { @MainActor [weak self] in
                guard let self, self.manager.state == state else { return }
                self.handleSidecarState(state)
            }
        }
        manager.onHandshake = { [weak self] baseURL, token in
            Task { @MainActor [weak self] in
                guard let self, self.manager.isCurrentHandshake(baseURL: baseURL, token: token) else { return }
                self.handleHandshake(baseURL: baseURL, token: token)
            }
        }
        manager.onLogLine = { [weak self] line in
            Task { @MainActor [weak self] in
                self?.appendSidecarLog(line)
            }
        }
    }

    // MARK: - 生命周期

    /// App 启动时调用（幂等）
    func bootstrap() {
        guard !bootstrapped else { return }
        bootstrapped = true
        // 注册 App 退出终止钩子（yt2zhApp.AppDelegate.applicationWillTerminate 调用）
        Self.terminationRequest = { [manager, diagnostics = startupDiagnostics] in
            manager.terminateSync()
            diagnostics.record(event: "app_terminate")
        }
        // AppKit asks the same conservative quit policy used by the desktop state.
        Self.quitDispositionRequest = { [weak self] in
            MainActor.assumeIsolated { self?.quitDisposition ?? .allow }
        }
        // 注册系统通知点击钩子（NotificationDelegate 转发）：聚焦 App 并选中任务
        Self.selectJobRequest = { [weak self] jobId in
            Task { @MainActor [weak self] in
                self?.selectedJobId = jobId
            }
        }
        // 注册 Dock 拖入链接钩子（AppDelegate.application(_:open:) 转发）：
        // 打开「新建任务」并预填 URL
        Self.openURLRequest = { [weak self] url in
            Task { @MainActor [weak self] in
                guard let value = URL(string: url) else { return }
                self?.receiveExternalURL(value)
            }
        }
        if let raw = Self.pendingOpenURL, let url = URL(string: raw) {
            Self.pendingOpenURL = nil
            receiveExternalURL(url)
        }
        wakeObserver = NSWorkspace.shared.notificationCenter
            .publisher(for: NSWorkspace.didWakeNotification)
            .sink { [weak self] _ in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    self.appendSidecarLog("[app] 系统唤醒，重新同步任务状态；不会自动重跑任务")
                    for vm in self.jobs where !vm.status.state.isTerminal { vm.stopStreaming() }
                    await self.restoreJobs()
                }
            }
        manager.start()

    }

    /// App 退出路径（applicationWillTerminate，同步调用）
    nonisolated func terminateSidecarSync() {
        manager.terminateSync()
    }

    /// sidecar failed 后手动重试
    func retrySidecar() {
        switch sidecarState { case .running, .starting, .restarting: return; default: break }
        globalError = nil
        manager.retry()
    }

    var canRestartRuntimeConfiguration: Bool {
        !jobs.contains(where: { $0.fileOperation != nil || $0.isActionInProgress || !$0.status.state.isIdle })
            && reviewTarget == nil && sourceReviewTarget == nil && referenceSettingsTarget == nil && glossaryTarget == nil
            && storageTarget == nil && !isNewJobPresented && pendingCancelJobID == nil
            && !isStorageLibraryPresented && storageLibraryOperationOwner == nil
    }

    /// Settings must check this guard before saving an endpoint, credential, or budget.
    @discardableResult
    func restartSidecarForRuntimeSettings() -> Bool {
        guard canRestartRuntimeConfiguration else {
            globalError = "请先结束运行任务、文件操作、校对与任务弹窗，再应用服务配置。"
            return false
        }
        globalError = nil
        invalidateConnection()
        client = nil
        omlxMonitor.settingsDidChange()
        lmstudioMonitor.settingsDidChange()
        manager.restart()
        return true
    }

    /// GET /runtime/status
    func runtimeStatus() async throws -> RuntimeStatusResponse {
        try await withCurrentClient { try await $0.runtimeStatus() }
    }

    /// POST /runtime/preflight
    func runtimePreflight(options: JobOptions) async throws -> RuntimePreflightResponse {
        try await withCurrentClient { try await $0.runtimePreflight(options: options) }
    }

    func runtimeCapabilities(options: JobOptions) async throws -> RuntimeCapabilities {
        try await withCurrentClient { try await $0.runtimeCapabilities(options: options) }
    }

    // MARK: - Sidecar 事件处理

    private func handleSidecarState(_ state: SidecarState) {
        sidecarState = state
        switch state {
        case .starting, .restarting, .stopped, .failed:
            invalidateConnection()
            client = nil
        case .running:
            break
        }
        if state.isRunning, !modalPresented, let pendingImport {
            self.pendingImport = nil
            beginNewJob(prefillURL: pendingImport)
        }
        if case .failed(let reason) = state, !isSetupPresented {
            globalError = "Python sidecar 启动失败：\(reason)"
        }
    }

    private func handleHandshake(baseURL: URL, token: String) {
        // 新握手（含重启后）：整体替换 client。
        // 各 JobViewModel 的 SSE 会因旧连接断开而进入重连循环，
        // 通过 clientProvider 拿到新 client 自动恢复。
        // sidecar 只使用自己的本地握手 token；oMLX API Key 由 SidecarManager
        // 通过 OMLX_API_KEY 注入 Python 进程，避免在本地控制面请求中重复携带外部凭据。
        invalidateConnection()
        client = SidecarClient(baseURL: baseURL, token: token)
        appendSidecarLog("[app] sidecar 握手成功: \(baseURL.absoluteString)")
        // 从服务端恢复任务列表（App 重启 / sidecar 重启后队列不丢）
        Task { await restoreJobs() }
    }

    private func invalidateConnection() {
        for task in modelTasks.values { task.cancel() }
        modelTasks.removeAll()
        modelRequests.removeAll()
        modelChecks.removeAll()
        restoreGeneration += 1
        engineEventsGeneration += 1
        engineEventsTask?.cancel()
        engineEventsTask = nil
        for vm in jobs { vm.stopStreaming() }
    }

    private func restoreJobs() async {
        guard let client else { return }
        restoreGeneration += 1
        let generation = restoreGeneration
        let request = RequestIdentity(generation: generation, connectionID: client.connectionID)
        let revisions = Dictionary(uniqueKeysWithValues: jobs.map { ($0.id, $0.statusRevision) })
        func isCurrent() -> Bool {
            request.isCurrent(generation: restoreGeneration, connectionID: self.client?.connectionID,
                              cancelled: Task.isCancelled)
        }
        defer {
            // A stale request from the old sidecar must not overwrite new state.
            if isCurrent() {
                for vm in jobs where !vm.status.state.isTerminal { vm.startStreaming() }
            }
        }
        do {
            let statuses = try await client.listJobs()
            guard isCurrent() else { return }
            let present = Set(statuses.map(\.jobId))
            for missing in jobs.filter({ !present.contains($0.id) }) {
                guard revisions[missing.id] == missing.statusRevision else { continue }
                if selectedJobId == missing.id { selectedJobId = nil }
                removeLocal(missing)
            }
            for status in statuses {
                if let vm = jobs.first(where: { $0.id == status.jobId }) {
                    if revisions[vm.id] == vm.statusRevision { vm.reconcile(status) }
                } else {
                    jobs.append(makeViewModel(status: status))
                }
            }
            // 按创建时间排序（新→旧）
            jobs.sort { $0.status.createdAt > $1.status.createdAt }
            // 非终态任务恢复 SSE 订阅
            for vm in jobs where !vm.status.state.isTerminal {
                vm.startStreaming()
            }
            updateDockBadge()
        } catch {
            guard isCurrent(), !(error is CancellationError) else { return }
            appendSidecarLog("[app] 恢复任务列表失败：\(error.localizedDescription)")
        }
    }

    private func makeViewModel(status: JobStatus, options: JobOptions? = nil) -> JobViewModel {
        // clientProvider 为 @MainActor 闭包：访问 MainActor 隔离的 client 属性
        let vm = JobViewModel(status: status, options: options) { [weak self] in
            self?.client
        }
        // 服务端 404（任务被清理/换实例）→ 从本地队列移除该 VM
        vm.onJobMissing = { [weak self] missing in
            guard let self, self.jobs.contains(where: { $0 === missing }) else { return }
            self.restoreGeneration += 1
            self.appendSidecarLog("[app] 任务 \(missing.id) 在服务端已不存在，从队列移除")
            self.removeLocal(missing)
        }
        // 状态/进度变化 → 刷新 Dock 聚合进度徽标
        vm.onJobDidChange = { [weak self] _ in
            self?.updateDockBadge()
        }
        // 非终态 → 终态迁移 → 发系统通知（done/failed；canceled 内部静默忽略）
        vm.onTerminalState = { [weak self] job in
            NativeFeedback.notifyJobFinished(
                jobId: job.id,
                title: job.status.title,
                state: job.status.state,
                errorMessage: job.status.error?.message)
            self?.updateDockBadge()
        }
        // SSE "engine" 事件（引擎更新终态，可能出现在任一 job 的事件流上）→ 统一广播
        vm.onEngineEvent = { [weak self] outcome in
            self?.publishEngineUpdateOutcome(outcome)
        }
        jobSubscriptions[vm.id] = vm.objectWillChange.sink { [weak self] _ in
            Task { @MainActor [weak self] in self?.objectWillChange.send() }
        }
        return vm
    }

    // MARK: - 引擎管理（API_CONTRACT_V2 §2）

    /// GET /engine/status（设置页「引擎」页数据源）
    func engineStatus() async throws -> EngineStatus {
        try await withCurrentClient { try await $0.engineStatus() }
    }

    /// POST /engine/update → 触发 yt-dlp 托管更新。
    /// 即时响应仅表示"已启动"（{"ok":true,"started":true}，from/to 为 null），
    /// **不是终态**；终态 {"type":"engine",...} 只经 GET /engine/events SSE 下发，
    /// 故 POST 成功后启动引擎事件订阅，收到终态才 publishEngineUpdateOutcome。
    /// 409（ENGINE_UNMANAGED / ENGINE_UPDATE_BUSY）以 SidecarError.api 原样抛给调用方引导。
    /// - Returns: 即时响应（ok/started），供调用方区分"已启动"与冲突
    @discardableResult
    func triggerEngineUpdate() async throws -> EngineUpdateResult {
        guard let client else { throw SidecarError.notReady }
        let result = try await client.triggerEngineUpdate()
        try requireCurrent(client)
        if result.ok {
            // S2 配套：开启新一轮更新前清空上次终态，保证新终态（哪怕与上次
            // 完全相同）能再次发布，UI spinner 必然收敛
            engineUpdateOutcome = nil
            startEngineEventsSubscription(client: client)
        }
        return result
    }

    /// 引擎事件流订阅任务（GET /engine/events）
    private var engineEventsTask: Task<Void, Never>?
    private var engineEventsGeneration = 0

    /// 订阅 /engine/events 直到收到终态 engine 事件（Python 侧终态后收流，流结束即退出）。
    /// 重复触发时先取消旧订阅，避免双订阅双通知；App 退出时随 Task 池一并销毁。
    private func startEngineEventsSubscription(client: SidecarClient) {
        engineEventsTask?.cancel()
        engineEventsGeneration += 1
        let request = RequestIdentity(generation: engineEventsGeneration, connectionID: client.connectionID)
        // client 是 Sendable 值类型，先取出再进 Task 闭包（不捕获 MainActor 隔离的 self 属性）
        engineEventsTask = Task { [weak self] in
            do {
                for try await event in client.engineEvents() {
                    guard let self, request.isCurrent(generation: self.engineEventsGeneration,
                        connectionID: self.client?.connectionID, cancelled: Task.isCancelled) else { return }
                    if case .engine(let outcome) = event {
                        self.publishEngineUpdateOutcome(outcome)
                        return // 终态已达：主动结束订阅
                    }
                    // progress/log 形态的引擎进度事件暂不在 UI 展示
                    //（"更新中"已由调用方 spinner 表达，终态广播收敛）
                }
                guard let self, request.isCurrent(generation: self.engineEventsGeneration,
                    connectionID: self.client?.connectionID, cancelled: Task.isCancelled) else { return }
                // S3：流结束但未收到终态（服务端异常收流）→ 发布失败 outcome 收敛 spinner
                self.appendSidecarLog("[engine] 引擎事件流结束（未收到终态事件）")
                self.publishEngineUpdateOutcome(
                    EngineUpdateOutcome(ok: false, from: nil, to: nil, message: "事件流中断，请重试"))
            } catch is CancellationError {
                // 外部取消（重复触发更新 / App 退出），静默
            } catch {
                guard let self, request.isCurrent(generation: self.engineEventsGeneration,
                    connectionID: self.client?.connectionID, cancelled: Task.isCancelled) else { return }
                // S3：流错误（sidecar 重启/断网）→ 同样发布失败 outcome 收敛 spinner
                self.appendSidecarLog("[engine] 引擎事件流错误：\(error.localizedDescription)")
                self.publishEngineUpdateOutcome(
                    EngineUpdateOutcome(ok: false, from: nil, to: nil, message: "事件流中断，请重试"))
            }
        }
    }

    /// 引擎更新终态统一入口：记录（@Published 广播给 SettingsView / JobDetailView）
    /// + sidecar 日志 + 系统通知。防御性去重：重复到达的相同终态按
    /// (ok, from, to, message) 跳过（S2：同版本重复失败 from/to 相同但 message
    /// 不同，不含 message 会导致第二次失败被吞、spinner 永久卡死）。
    func publishEngineUpdateOutcome(_ outcome: EngineUpdateOutcome) {
        if let last = engineUpdateOutcome,
           last.ok == outcome.ok, last.from == outcome.from,
           last.to == outcome.to, last.message == outcome.message {
            return
        }
        engineUpdateOutcome = outcome
        appendSidecarLog("[engine] yt-dlp 更新\(outcome.ok ? "成功" : "失败")："
            + (outcome.message ?? "\(outcome.from ?? "?") → \(outcome.to ?? "?")"))
        NativeFeedback.notifyEngineUpdate(outcome: outcome)
    }

    @Published var storageTarget: StorageTarget?

    func mayRestoreStorage(owner: UUID) -> Bool {
        sidecarState.isRunning && !jobs.contains { $0.fileOperation != nil || $0.isActionInProgress }
            && (storageLibraryOperationOwner == nil || storageLibraryOperationOwner == owner)
    }

    func setStorageLibraryOperation(owner: UUID, active: Bool) {
        if active {
            guard storageLibraryOperationOwner == nil || storageLibraryOperationOwner == owner else { return }
            storageLibraryOperationOwner = owner
        } else if storageLibraryOperationOwner == owner {
            storageLibraryOperationOwner = nil
        }
    }

    /// Restoration registers a task; it never resumes it or authorizes requests.
    func refreshStorageRestoredTask(_ receipt: StorageRestoreReceipt) async throws {
        guard receipt.isSupported, let client else { throw SidecarError.notReady }
        let status = try await client.job(id: receipt.jobID)
        try requireCurrent(client)
        guard status.jobId == receipt.jobID, status.jobDir == receipt.jobDir else {
            throw SidecarError.underlying("任务列表与恢复回执不一致，请重新刷新。")
        }
        restoreGeneration += 1
        if let existing = jobs.first(where: { $0.id == status.jobId }) {
            guard existing.status.jobDir == receipt.jobDir, existing.fileOperation == nil, !existing.isActionInProgress else {
                throw SidecarError.underlying("任务列表已有不同或正在操作的记录，请重新刷新。")
            }
            existing.reconcile(status)
        } else {
            jobs.append(makeViewModel(status: status))
        }
        jobs.sort { $0.status.createdAt > $1.status.createdAt }
        selectedJobId = receipt.jobID
        updateDockBadge()
    }

    /// The server commits a persistent tombstone first. Failed requests do not
    /// optimistically erase local state; a later REST restore is authoritative.
    func deleteRecord(_ job: JobViewModel, mode: StorageDeletionMode = .recordOnly) async throws {
        guard let client else { throw SidecarError.notReady }
        guard jobs.contains(where: { $0 === job }) else { throw CancellationError() }
        let result = try await job.deleteStorage(mode: mode,
            releasingPlayback: { await PlaybackSession.shared.stopAndRelease() })
        try requireCurrent(client)
        guard jobs.contains(where: { $0 === job }) else { throw CancellationError() }
        restoreGeneration += 1  // invalidate list requests that predate the deletion
        if selectedJobId == job.id { selectedJobId = nil }
        removeLocal(job)
        storageTarget = nil
        pendingDeletion = nil
        deletionResult = result
    }

    func requestDeletion(_ job: JobViewModel, mode: StorageDeletionMode) {
        guard desktopContext(for: job).permits(.storage) else { return }
        pendingDeletion = StorageDeletionTarget(id: job.id, mode: mode)
    }

    func revealJobFolder(_ job: JobViewModel) {
        guard !job.status.jobDir.isEmpty else { return }
        let url = URL(fileURLWithPath: job.status.jobDir, isDirectory: true)
        var directory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: url.path, isDirectory: &directory), directory.boolValue else {
            globalError = "任务文件夹已不存在；可从右键菜单移除残留记录。"
            return
        }
        if !NSWorkspace.shared.open(url) { globalError = "无法打开任务文件夹，请检查文件位置或访问权限。" }
    }

    // MARK: - 任务操作

    /// POST /jobs → 创建任务并入队
    @discardableResult
    func createJob(url: String, options: JobOptions) async -> JobViewModel? {
        guard let client else {
            globalError = SidecarError.notReady.description
            return nil
        }
        do {
            let status = try await client.createJob(url: url, options: options)
            try requireCurrent(client)
            restoreGeneration += 1 // discard list snapshots requested before this creation
            // 留存 options 快照（服务端 JobStatus 不回传 options；译文编辑器读 maxCharsPerLine）
            let vm = makeViewModel(status: status, options: options)
            jobs.insert(vm, at: 0)
            vm.startStreaming()
            updateDockBadge()
            return vm
        } catch {
            guard !Task.isCancelled, self.client?.connectionID == client.connectionID,
                  !(error is CancellationError) else { return nil }
            globalError = "创建任务失败：\(error.localizedDescription)"
            return nil
        }
    }

    /// 从本地列表移除（仅 UI；服务端任务保留）
    func removeLocal(_ job: JobViewModel) {
        job.stopStreaming()
        jobSubscriptions.removeValue(forKey: job.id)
        jobs.removeAll { $0.id == job.id }
        updateDockBadge()
    }

    // MARK: - 外部入口（拖拽 / Dock 拖入 / 通知点击）

    /// 打开「新建任务」sheet 并预填 URL（拖拽导入、Dock 拖入共用）
    func beginNewJob(prefillURL: String) {
        guard !modalPresented else {
            globalError = "请先完成或关闭当前窗口内的对话框；此次导入没有覆盖现有输入。"
            return
        }
        guard sidecarState.isRunning else {
            if pendingImport == nil { pendingImport = prefillURL }
            else { globalError = "已有一个待导入来源，未替换它。" }
            return
        }
        newJobPrefillURL = prefillURL
        isNewJobPresented = true
    }

    // MARK: - Dock 进度徽标

    /// 聚合所有非终态任务的五段进度，刷新 Dock 徽标；全部终态时清除。
    /// 触发时机：任务增删 + 每个任务的状态/进度事件（见 makeViewModel 注入的回调）。
    private func updateDockBadge() {
        let running = jobs.filter { !$0.status.state.isIdle }
        NativeFeedback.updateDockBadge(runningFractions: running.map(overallFraction))
    }

    /// 单任务整体进度 = 五个进度组的平均完成比例
    private func overallFraction(_ job: JobViewModel) -> Double {
        job.overallFraction
    }

    // MARK: - sidecar 日志缓冲

    private func appendSidecarLog(_ line: String) {
        #if DEBUG
        if let session = try? DevelopmentTestSession.current() {
            let target = session.home.appendingPathComponent("sidecar-test.log")
            if (try? target.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink) != true {
                if !FileManager.default.fileExists(atPath: target.path) {
                    FileManager.default.createFile(atPath: target.path, contents: Data(), attributes: [.posixPermissions: 0o600])
                }
                if let handle = try? FileHandle(forWritingTo: target) {
                    _ = try? handle.seekToEnd(); try? handle.write(contentsOf: Data((line + "\n").utf8)); try? handle.close()
                }
            }
        }
        #endif
        sidecarLogCounter += 1
        sidecarLogs.append(LogEntry(id: sidecarLogCounter, timestamp: Date(), level: .info, message: line))
        if sidecarLogs.count > Self.maxSidecarLogs {
            sidecarLogs.removeFirst(sidecarLogs.count - Self.maxSidecarLogs)
        }
    }
}
