//
//  SettingsView.swift
//  yt2zh
//
//  设置窗口（macOS Settings 场景，TabView 风格，API_CONTRACT_V2）：
//  「引擎」页 = GET /engine/status 展示（yt-dlp/ffmpeg 版本、managed）+ yt-dlp 托管更新；
//  服务页：oMLX 音频地址与 App 保存的 API Key；LM Studio 文本地址。
//

import SwiftUI

// OmlxSettings（UserDefaults 存取约定，v2 §1）已移至 Services/OmlxMonitor.swift，
// 供 SettingsView（写）/ NewJobView（读）/ OmlxMonitor（探测）三方共用，
// 避免 Service 层反向依赖 View 文件。

struct SettingsView: View {
    @EnvironmentObject private var store: JobStore

    var body: some View {
        TabView {
            ScrollView { LocalModelCenter().padding(20) }
                .tabItem { Label("模型中心", systemImage: "cpu") }
            EngineSettingsTab()
                .tabItem { Label("媒体工具", systemImage: "gearshape.2") }
            ModelServiceSettingsTab(service: .omlx, monitor: store.omlxMonitor)
                .tabItem { Label("外部音频", systemImage: "waveform") }
            ModelServiceSettingsTab(service: .lmstudio, monitor: store.lmstudioMonitor)
                .tabItem { Label("外部文本", systemImage: "text.bubble") }
            RuntimeSettingsTab()
                .tabItem { Label("资源调度", systemImage: "square.stack.3d.up") }
        }
        .frame(minWidth: 560, idealWidth: 670, minHeight: 460, idealHeight: 570)
    }
}

// MARK: - 「引擎」页

private struct EngineSettingsTab: View {
    @EnvironmentObject private var store: JobStore

    @State private var status: EngineStatus?
    @State private var isLoading = false
    @State private var isUpdating = false
    @State private var loadError: String?
    /// 更新/检查操作的结果或引导提示
    @State private var actionHint: String?

    var body: some View {
        Form {
            WorkspaceHeading(title: "媒体工具", symbol: "gearshape.2", detail: "下载、读取和转换媒体所用的组件")
                .listRowBackground(Color.clear)
            Section("组件状态") {
                if let status {
                    componentRow(name: "yt-dlp", component: status.ytdlp)
                    componentRow(name: "ffmpeg", component: status.ffmpeg)
                } else if isLoading {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text("查询中…")
                            .foregroundStyle(.secondary)
                    }
                } else if let loadError {
                    Text("状态查询失败：\(loadError)")
                        .font(.caption)
                        .foregroundStyle(.red)
                } else {
                    Text("尚未查询")
                        .foregroundStyle(.secondary)
                }
            }

            Section("yt-dlp 更新") {
                if let update = status?.update {
                    LabeledContent("最新版本") {
                        Text(update.latest ?? "未知（离线或检查失败）")
                            .foregroundStyle(.secondary)
                    }
                    LabeledContent("最近检查") {
                        Text(update.checkedAt ?? "从未")
                            .foregroundStyle(.secondary)
                    }
                    if update.available == true {
                        Label("有新版本可用", systemImage: "arrow.down.circle.fill")
                            .font(.caption)
                            .foregroundStyle(.orange)
                    }
                }

                HStack(spacing: 12) {
                    Button(updateAvailable ? "更新 yt-dlp" : "检查更新") {
                        if updateAvailable { triggerUpdate() } else { Task { await refresh() } }
                    }
                    .disabled(isLoading || isUpdating || !managed)

                    if isUpdating {
                        HStack(spacing: 8) {
                            ProgressView().controlSize(.small)
                            Text("更新进行中…")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                }

                if status?.ytdlp.updatePolicy == "application_release_only" {
                    Text("内置引擎属于应用版本，请通过更新整个应用升级。不会写入签名资源或回退到用户目录引擎。")
                        .font(.caption).foregroundStyle(.secondary)
                } else if !managed, status != nil {
                    Text("yt-dlp 为自装（PATH 中的版本），App 不托管其更新，请自行用 brew/pip 升级")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                if let actionHint {
                    Text(actionHint)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                // 引擎更新终态广播（SSE "engine" 事件，可能由其它入口触发）
                if let outcome = store.engineUpdateOutcome {
                    Text("上次更新：\(outcome.ok ? "成功" : "失败")（\(outcome.from ?? "?") → \(outcome.to ?? "?")）")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .formStyle(.grouped)
        .padding()
        .task { await refresh() }
        // 更新终态经 /engine/events SSE 广播收敛（POST 即时响应仅表示"已启动"）
        .onChange(of: store.engineUpdateOutcome) { _, outcome in
            guard isUpdating, let outcome else { return }
            isUpdating = false
            actionHint = outcome.ok
                ? "已更新：\(outcome.from ?? "?") → \(outcome.to ?? "?")"
                : "更新失败：\(outcome.message ?? "未知原因")"
            // 终态后刷新状态（版本号/检查时间随之变化）
            Task { await refresh() }
        }
    }

    private var managed: Bool { status?.ytdlp.managed ?? false }
    private var updateAvailable: Bool { status?.update?.available ?? false }

    private func componentRow(name: String, component: EngineComponentStatus) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            LabeledContent(name) {
                Text(component.version ?? "未知")
                    .foregroundStyle(.secondary)
            }
            if let path = component.path, !path.isEmpty {
                Text(path)
                    .font(.caption.monospaced())
                    .foregroundStyle(.tertiary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
            }
        }
    }

    private func refresh() async {
        isLoading = true
        do {
            status = try await store.engineStatus()
            loadError = nil
        } catch {
            loadError = error.localizedDescription
        }
        isLoading = false
    }

    private func triggerUpdate() {
        isUpdating = true
        actionHint = nil
        Task {
            do {
                let result = try await store.triggerEngineUpdate()
                if result.started == false {
                    // 防御：服务端明确拒绝启动（非 409 形态）
                    actionHint = "服务端未启动更新"
                    isUpdating = false
                }
                // started=true/缺省：保持 spinner，终态由 engineUpdateOutcome 广播收敛（见 onChange）
            } catch {
                actionHint = Self.updateErrorHint(error)
                isUpdating = false
            }
        }
    }

    /// 409 冲突错误码 → 引导文案（v2 §3）
    static func updateErrorHint(_ error: Error) -> String {
        if case SidecarError.api(_, let code, let message, _) = error {
            switch code {
            case ErrorCodes.engineUnmanaged:
                return "yt-dlp 为自装，请自行 brew/pip 升级"
            case ErrorCodes.engineUpdateBusy:
                return "引擎更新进行中，请稍候再试"
            default:
                return "更新失败：\(message)"
            }
        }
        return "更新失败：\(error.localizedDescription)"
    }
}

// MARK: - 「Runtime」页

private struct RuntimeSettingsTab: View {
    @EnvironmentObject private var store: JobStore

    @AppStorage(RuntimeSettings.inferenceSlotsKey) private var inferenceSlots = 1
    @AppStorage(RuntimeSettings.mediaCPUSlotsKey) private var mediaCPUSlots = 2
    @AppStorage(RuntimeSettings.downloadSlotsKey) private var downloadSlots = 2
    @AppStorage(RuntimeSettings.maxMemoryPercentKey) private var maxMemoryPercent = 78
    @AppStorage(RuntimeSettings.memoryReserveGBKey) private var memoryReserveGB = 4

    @State private var status: RuntimeStatusResponse?
    @State private var isLoading = false
    @State private var hint: String?

    private var hasActiveJobs: Bool {
        !store.canRestartRuntimeConfiguration
    }

    var body: some View {
        Form {
            WorkspaceHeading(title: "资源调度", symbol: "cpu", detail: "设置推理、媒体处理和下载可使用的本机资源")
                .listRowBackground(Color.clear)
            Section("资源预算") {
                Stepper("音频与文本共享推理并发：\(inferenceSlots)", value: $inferenceSlots, in: 1...4)
                Stepper("媒体处理并发：\(mediaCPUSlots)", value: $mediaCPUSlots, in: 1...8)
                Stepper("下载并发：\(downloadSlots)", value: $downloadSlots, in: 1...8)
                Stepper("Runtime 最大内存占比：\(maxMemoryPercent)%", value: $maxMemoryPercent, in: 30...95, step: 5)
                Stepper("系统保留内存：\(memoryReserveGB) GB", value: $memoryReserveGB, in: 1...32)
                Text("推理阶段除了并发 slot，还会按模型估算占用和当前可用统一内存做动态准入；保留内存用于系统、App 与其它进程，避免 32B 模型把机器推入高压状态。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            Section("外部服务能力（按需检查）") { RuntimeCapabilitiesPanel() }

            Section("当前占用") {
                if let status {
                    runtimeRow("模型推理", key: "inference", status: status)
                    runtimeRow("媒体处理", key: "media_cpu", status: status)
                    runtimeRow("下载", key: "download", status: status)
                    if let memory = status.memory {
                        Divider()
                        LabeledContent("统一内存") {
                            Text(String(format: "%.1f / %.1f GB 可用", memory.availableGB, memory.totalGB))
                                .monospacedDigit().foregroundStyle(.secondary)
                        }
                        LabeledContent("当前可准入") {
                            Text(memory.admissibleGB.map { String(format: "%.1f GB", $0) } ?? "未知")
                                .monospacedDigit().foregroundStyle(.secondary)
                        }
                        LabeledContent("推理预留") {
                            Text(String(format: "%.1f GB", memory.reservedActiveGB))
                                .monospacedDigit().foregroundStyle(.secondary)
                        }
                        Label(memoryPressureText(memory.pressure), systemImage: memoryPressureIcon(memory.pressure))
                            .font(.caption)
                            .foregroundStyle(memory.pressure == "critical" ? .red : (memory.pressure == "warning" ? .orange : .secondary))
                    }
                } else if isLoading {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text("读取 Runtime 状态…").foregroundStyle(.secondary)
                    }
                } else {
                    Text("sidecar 就绪后可查看资源占用与等待队列")
                        .foregroundStyle(.secondary)
                }
            }

            if let models = status?.residency?.recentModels, !models.isEmpty {
                Section("最近模型使用") {
                    ForEach(models.prefix(5)) { item in
                        HStack {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(item.model).lineLimit(1).truncationMode(.middle)
                                Text("\(item.serviceName) · \(item.origin ?? "端点未知")")
                                    .font(.caption).foregroundStyle(.secondary)
                                    .lineLimit(1).truncationMode(.middle)
                                Text("估算 \(item.estimatedGB, specifier: "%.1f") GB · 使用 \(item.uses) 次")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            if item.active > 0 {
                                Label("使用中", systemImage: "bolt.fill").font(.caption).foregroundStyle(.orange)
                            }
                        }
                    }
                    Text("这是 Runtime 的最近使用与活跃预留视图；真实模型加载与卸载由各自服务管理，同机服务共享物理内存。")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }

            Section {
                HStack {
                    Button("刷新状态") { Task { await refresh() } }
                        .disabled(!store.sidecarState.isRunning || isLoading)
                    Button("应用并重启 Runtime") {
                        guard store.canRestartRuntimeConfiguration else { return }
                        inferenceSlots = RuntimeSettings.clamped(inferenceSlots, fallback: 1)
                        mediaCPUSlots = RuntimeSettings.clamped(mediaCPUSlots, fallback: 2)
                        downloadSlots = RuntimeSettings.clamped(downloadSlots, fallback: 2)
                        if store.restartSidecarForRuntimeSettings() {
                            hint = "正在重启 sidecar，新资源预算将在新进程中生效…"
                            status = nil
                        }
                    }
                    .disabled(hasActiveJobs)
                }
                if hasActiveJobs {
                    Label("请先结束运行任务、文件操作、校对与任务弹窗，再应用新预算。",
                          systemImage: "exclamationmark.triangle")
                        .font(.caption)
                        .foregroundStyle(.orange)
                } else if let hint {
                    Text(hint).font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .formStyle(.grouped)
        .padding()
        .task { await refresh() }
        .onChange(of: store.sidecarState) { _, state in
            if state.isRunning {
                hint = "Runtime 已按新预算启动"
                Task { await refresh() }
            }
        }
    }

    @ViewBuilder
    private func runtimeRow(_ name: String, key: String, status: RuntimeStatusResponse) -> some View {
        if let item = status.resources[key] {
            LabeledContent(name) {
                Text("\(item.active)/\(item.limit) 使用中 · \(item.waiting) 等待")
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
            }
        } else {
            LabeledContent(name) { Text("未知").foregroundStyle(.secondary) }
        }
    }

    private func memoryPressureText(_ pressure: String) -> String {
        switch pressure {
        case "critical": return "可用内存比例过低：新推理任务会等待"
        case "warning": return "可用内存比例偏低：按预算准入"
        case "normal": return "可用内存比例正常（非系统压力测量）"
        default: return "无法读取内存数据，退回 slot 保护"
        }
    }

    private func memoryPressureIcon(_ pressure: String) -> String {
        pressure == "critical" ? "exclamationmark.triangle.fill" : (pressure == "warning" ? "exclamationmark.triangle" : "memorychip")
    }

    private func refresh() async {
        guard store.sidecarState.isRunning else { return }
        isLoading = true
        defer { isLoading = false }
        do {
            status = try await store.runtimeStatus()
        } catch {
            hint = "Runtime 状态读取失败：\(error.localizedDescription)"
        }
    }
}

// MARK: - 服务配置

private struct ModelServiceSettingsTab: View {
    @EnvironmentObject private var store: JobStore
    let service: ModelService
    @ObservedObject var monitor: OmlxMonitor
    @State private var baseURL = ""
    @State private var apiKeyInput = ""
    @State private var credentialState: ServiceCredentialStore.State = .notLoaded
    @State private var actionRequest: UUID?
    @State private var statusRequest = UUID()
    @State private var viewGeneration = UUID()
    @State private var initialized = false
    @State private var testRequest: UUID?
    @State private var testTask: Task<Void, Never>?
    @State private var testFeedback: ConnectionTestFeedback?
    @State private var showDeleteConfirmation = false
    @State private var configurationError: String?
    @State private var hint: String?

    private struct InputSnapshot: Sendable {
        let baseURL: String
        let apiKey: String
        let appliedURL: String
        let connectionID: UUID?
        let credentialRevision: Int?
        let viewGeneration: UUID
    }

    private enum ConnectionTestFeedback {
        case connected(modelCount: Int, elapsed: String)
        case failed(message: String, elapsed: String)
        case interrupted(String)

        var text: String {
            switch self {
            case .connected(let modelCount, let elapsed):
                return "本次连接检查成功：/models 可访问，返回 \(modelCount) 个模型（\(elapsed)）。未运行模型推理。"
            case .failed(let message, let elapsed):
                return "连接测试失败（\(elapsed)）：\(message)"
            case .interrupted(let message): return message
            }
        }

        var color: Color {
            switch self {
            case .connected: return .green
            case .failed: return .red
            case .interrupted: return .orange
            }
        }
    }

    private var isIsolated: Bool { DevelopmentTestSession.isRequested }
    private var isWorking: Bool { actionRequest != nil }
    private var isTesting: Bool { testRequest != nil }
    private var canSave: Bool { !isIsolated && !isWorking && !isTesting && store.canRestartRuntimeConfiguration }
    private var savedURL: String? { isIsolated ? nil : service.effectiveBaseURL }
    private var currentCredentialRevision: Int? {
        guard !isIsolated, service == .omlx else { return nil }
        return try? ServiceCredentialStore.shared.revision(for: .omlx)
    }
    private var endpoint: OmlxEndpoint? { try? service.resolve(baseURL) }
    private var appliedEndpoint: OmlxEndpoint? {
        isIsolated ? nil : try? service.resolve(service.effectiveBaseURL)
    }
    private var hasEndpointChanges: Bool { endpoint?.canonicalBaseURL != appliedEndpoint?.canonicalBaseURL }
    private var hasNewKey: Bool {
        service == .omlx && !apiKeyInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }
    private var hasDraftChanges: Bool { hasEndpointChanges || hasNewKey }
    private var hasOriginChanges: Bool { endpoint?.origin != appliedEndpoint?.origin }
    private var canDeleteKey: Bool {
        canSave && (credentialState == .ready || credentialState == .unavailable)
    }
    private var testDisabledReason: String? {
        if isIsolated { return "隔离开发会话不测试真实服务连接。" }
        if isWorking { return "正在保存连接配置，请稍候再测试。" }
        if isTesting { return nil }
        if hasDraftChanges { return "存在未保存的修改，请先保存并连接，再测试连接。" }
        if appliedEndpoint == nil { return "已保存的服务地址无效，请修正后保存并连接。" }
        return nil
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                HStack(alignment: .top, spacing: 12) {
                    WorkspaceHeading(title: service == .omlx ? "音频服务 · oMLX" : "文本服务 · LM Studio",
                                     symbol: service == .omlx ? "waveform" : "character.bubble",
                                     detail: service == .omlx ? "外部语音识别与中文配音" : "翻译与配音时长调整")
                    Spacer(minLength: 12)
                    connectionStatus
                }

                GroupBox("连接配置") {
                    Grid(alignment: .leading, horizontalSpacing: 14, verticalSpacing: 12) {
                        GridRow {
                            fieldLabel("Base URL")
                            TextField("服务地址", text: $baseURL, prompt: Text(service.defaultBaseURL))
                                .labelsHidden()
                                .textFieldStyle(.roundedBorder)
                                .multilineTextAlignment(.leading)
                                .frame(minWidth: 200, maxWidth: .infinity)
                                .disabled(isIsolated || isWorking)
                                .accessibilityLabel("\(service.displayName) Base URL")
                                .accessibilityIdentifier("service.\(service.rawValue).baseURL")
                        }
                        if service == .omlx {
                            GridRow {
                                fieldLabel("API Key")
                                SecureField("API Key", text: $apiKeyInput,
                                            prompt: Text("留空保留已保存的 Key"))
                                    .labelsHidden()
                                    .textFieldStyle(.roundedBorder)
                                    .frame(minWidth: 200, maxWidth: .infinity)
                                    .disabled(isIsolated || isWorking)
                                    .accessibilityLabel("oMLX API Key")
                                    .accessibilityIdentifier("service.omlx.apiKey")
                            }
                            GridRow(alignment: .top) {
                                Color.clear.frame(width: 76, height: 1).accessibilityHidden(true)
                                VStack(alignment: .leading, spacing: 6) {
                                    Text(keyStatusText).font(.caption).foregroundStyle(.secondary)
                                        .accessibilityIdentifier("service.omlx.keyStatus")
                                    if credentialState == .ready || credentialState == .unavailable {
                                        Button("删除已保存的 API Key…", role: .destructive) {
                                            showDeleteConfirmation = true
                                        }
                                        .buttonStyle(.link).font(.caption)
                                        .disabled(!canDeleteKey)
                                        .accessibilityIdentifier("service.omlx.deleteKey")
                                    }
                                }
                            }
                        } else {
                            GridRow {
                                Color.clear.frame(width: 76, height: 1).accessibilityHidden(true)
                                Text("无需 API Key").font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }.padding(12).frame(maxWidth: .infinity, alignment: .leading)
                }

                HStack(spacing: 12) {
                    Button("保存并连接", action: saveAndConnect)
                        .buttonStyle(.borderedProminent)
                        .keyboardShortcut(.defaultAction)
                        .disabled(!canSave || endpoint == nil)
                        .accessibilityIdentifier("service.\(service.rawValue).saveAndConnect")
                    Button(isTesting ? "测试中…" : "测试连接", action: testConnection)
                        .disabled(isIsolated || isWorking || isTesting || hasDraftChanges || appliedEndpoint == nil)
                        .help(testDisabledReason ?? "检查已保存服务的连通与访问权限，不运行模型推理")
                        .accessibilityIdentifier("service.\(service.rawValue).testConnection")
                    if isWorking || isTesting { ProgressView().controlSize(.small) }
                    Spacer()
                }
                if !baseURL.isEmpty && endpoint == nil {
                    Text("请输入有效的 HTTP 或 HTTPS 服务地址。")
                        .font(.caption).foregroundStyle(.red)
                }
                if isIsolated {
                    Text("隔离开发会话不读取或修改真实服务配置。")
                        .font(.caption).foregroundStyle(.secondary)
                } else if !store.canRestartRuntimeConfiguration {
                    Text("请先结束运行任务、文件操作或任务弹窗，再保存连接。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if isTesting {
                    Text("正在检查已保存服务的 /models 连通与访问权限…")
                        .font(.callout).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("service.\(service.rawValue).testProgress")
                } else if let testDisabledReason, !isIsolated {
                    Text(testDisabledReason).font(.caption).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("service.\(service.rawValue).testDisabledReason")
                }
                if let configurationError {
                    Text(configurationError).font(.callout).foregroundStyle(.red)
                        .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                        .accessibilityIdentifier("service.\(service.rawValue).error")
                } else if let testFeedback {
                    Text(testFeedback.text).font(.callout).foregroundStyle(testFeedback.color)
                        .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                        .accessibilityIdentifier("service.\(service.rawValue).testResult")
                } else if let hint {
                    Text(hint).font(.callout).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                } else if !isTesting, !hasDraftChanges, let error = monitor.lastError {
                    Text(error).font(.callout).foregroundStyle(.orange)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }.padding(20).frame(maxWidth: .infinity, alignment: .leading)
        }
        .onAppear {
            guard !isIsolated else { baseURL = service.defaultBaseURL; return }
            if !initialized { baseURL = service.effectiveBaseURL; initialized = true }
            refreshKeyStatus()
        }
        .onChange(of: baseURL) { _, _ in invalidateConnectionTest() }
        .onChange(of: apiKeyInput) { _, _ in invalidateConnectionTest() }
        .onChange(of: savedURL) { _, _ in invalidateConnectionTest() }
        .onChange(of: store.connectionIdentity) { _, _ in invalidateConnectionTest() }
        .onChange(of: currentCredentialRevision) { _, _ in invalidateConnectionTest() }
        .onDisappear {
            statusRequest = UUID(); viewGeneration = UUID()
            invalidateConnectionTest()
        }
        .confirmationDialog("删除已保存的 oMLX API Key？", isPresented: $showDeleteConfirmation, titleVisibility: .visible) {
            Button("删除 API Key", role: .destructive, action: deleteSavedKey)
            Button("取消", role: .cancel) { }
        } message: {
            Text("将删除本应用保存的 oMLX API Key，服务地址保持不变。之后可填写新 Key 并保存；保存文件无法读取时，也可先删除后重新保存。")
        }
    }

    private func fieldLabel(_ value: String) -> some View {
        Text(value).frame(width: 76, alignment: .trailing)
    }
    private var connectionStatus: some View {
        HStack(spacing: 6) {
            Circle().fill(stateColor).frame(width: 7, height: 7)
            Text(stateText).font(.caption).foregroundStyle(.secondary).lineLimit(1)
        }.padding(.top, 5).accessibilityElement(children: .combine)
    }
    private var stateColor: Color {
        if hasDraftChanges || isTesting { return .orange }
        switch monitor.state {
        case .running: return .green
        case .starting, .checking: return .orange
        case .stopped: return .secondary
        }
    }
    private var stateText: String {
        if hasDraftChanges { return "待保存" }
        if isTesting { return "正在测试" }
        switch monitor.state {
        case .checking: return "正在检查"
        case .running: return "已连接"
        case .starting: return "正在启动"
        case .stopped: return "未连接"
        }
    }
    private var keyStatusText: String {
        if hasNewKey { return "新 API Key 待保存" }
        if hasOriginChanges { return "新地址使用独立的 API Key；不会发送原地址的 Key。" }
        switch credentialState {
        case .ready: return "已保存 · 输入框留空会保留现有 Key"
        case .missing: return "未保存 API Key"
        case .unavailable: return "已保存的 Key 无法读取，请删除后重新保存。"
        case .notLoaded, .loading: return "正在检查已保存的 API Key…"
        case .notRequired: return "无需 API Key"
        }
    }

    private func refreshKeyStatus() {
        guard service == .omlx, !isIsolated, let applied = appliedEndpoint ?? endpoint else { return }
        let request = UUID(); statusRequest = request
        let savedEndpoint = applied.canonicalBaseURL
        Task {
            let state = await Task.detached(priority: .userInitiated) { () -> ServiceCredentialStore.State in
                do {
                    _ = try ServiceCredentialStore.shared.cachedAPIKey(for: .omlx, endpoint: savedEndpoint)
                    return try ServiceCredentialStore.shared.state(for: .omlx, endpoint: savedEndpoint)
                } catch { return .unavailable }
            }.value
            guard statusRequest == request, !isWorking,
                  (appliedEndpoint ?? endpoint)?.canonicalBaseURL == savedEndpoint else { return }
            credentialState = state
        }
    }

    private func snapshot() -> InputSnapshot? {
        guard !isIsolated else { return nil }
        return InputSnapshot(baseURL: baseURL, apiKey: apiKeyInput,
            appliedURL: service.effectiveBaseURL, connectionID: store.connectionIdentity,
            credentialRevision: service == .omlx ? try? ServiceCredentialStore.shared.revision(for: .omlx) : nil,
            viewGeneration: viewGeneration)
    }
    private func isCurrent(_ snapshot: InputSnapshot, request: UUID) -> Bool {
        actionRequest == request && !Task.isCancelled && !isIsolated
            && baseURL == snapshot.baseURL && apiKeyInput == snapshot.apiKey
            && service.effectiveBaseURL == snapshot.appliedURL
            && store.connectionIdentity == snapshot.connectionID
            && viewGeneration == snapshot.viewGeneration
    }

    private func saveAndConnect() {
        guard canSave, let selected = endpoint, let input = snapshot() else { return }
        invalidateConnectionTest()
        let request = UUID(); actionRequest = request; statusRequest = UUID()
        configurationError = nil; hint = nil
        let selectedService = service
        let target = selected.canonicalBaseURL
        let key = hasNewKey ? input.apiKey : nil
        Task {
            let result = await Task.detached(priority: .userInitiated) { () -> Result<Int?, Error> in
                do {
                    guard selectedService == .omlx else { return .success(nil) }
                    guard try ServiceCredentialStore.shared.revision(for: .omlx) == input.credentialRevision else {
                        throw ServiceCredentialStore.AccessError.superseded
                    }
                    if let key {
                        return .success(try ServiceCredentialStore.shared.save(key, for: .omlx, endpoint: target))
                    }
                    _ = try ServiceCredentialStore.shared.cachedAPIKey(for: .omlx, endpoint: target)
                    let revision = try ServiceCredentialStore.shared.revision(for: .omlx)
                    guard revision == input.credentialRevision else { throw ServiceCredentialStore.AccessError.superseded }
                    return .success(revision)
                } catch { return .failure(error) }
            }.value
            guard isCurrent(input, request: request) else {
                if actionRequest == request {
                    actionRequest = nil
                    configurationError = key == nil
                        ? "连接配置已变化，本次连接设置尚未应用。请核对后重新保存。"
                        : "密钥可能已保存，连接设置尚未应用。请核对后重新保存并连接。"
                }
                return
            }
            switch result {
            case .failure(let error):
                actionRequest = nil
                configurationError = error.localizedDescription
                refreshKeyStatus()
            case .success(let revision):
                guard store.canRestartRuntimeConfiguration,
                      revision == nil || (try? ServiceCredentialStore.shared.revision(for: .omlx)) == revision else {
                    actionRequest = nil
                    configurationError = key == nil
                        ? "当前任务或服务配置已变化，连接设置尚未应用。请结束操作后再次保存并连接。"
                        : "密钥可能已保存，连接设置尚未应用。请结束当前操作后再次保存并连接。"
                    refreshKeyStatus()
                    return
                }
                if selectedService == .omlx {
                    do { _ = try ServiceCredentialStore.shared.invalidate(for: .omlx) }
                    catch {
                        actionRequest = nil
                        configurationError = "密钥可能已保存，连接设置尚未应用：\(error.localizedDescription)"
                        return
                    }
                }
                UserDefaults.standard.set(target, forKey: selectedService.baseURLDefaultsKey)
                guard UserDefaults.standard.string(forKey: selectedService.baseURLDefaultsKey) == target else {
                    actionRequest = nil
                    configurationError = key == nil
                        ? "服务地址未确认保存，未重新连接。"
                        : "密钥可能已保存，服务地址未确认保存，未重新连接。"
                    return
                }
                baseURL = target; apiKeyInput = ""
                actionRequest = nil
                if store.restartSidecarForRuntimeSettings() {
                    hint = "设置已保存，正在连接…"
                } else {
                    configurationError = "设置已保存，尚未重新连接；请结束当前操作后再次保存并连接。"
                }
                refreshKeyStatus()
            }
        }
    }

    private func deleteSavedKey() {
        guard service == .omlx, canDeleteKey, let applied = appliedEndpoint ?? endpoint, let input = snapshot() else { return }
        invalidateConnectionTest()
        let request = UUID(); actionRequest = request; statusRequest = UUID()
        configurationError = nil; hint = nil
        let target = applied.canonicalBaseURL
        Task {
            let result = await Task.detached(priority: .userInitiated) { () -> Result<Int, Error> in
                do {
                    guard try ServiceCredentialStore.shared.revision(for: .omlx) == input.credentialRevision else {
                        throw ServiceCredentialStore.AccessError.superseded
                    }
                    return .success(try ServiceCredentialStore.shared.delete(for: .omlx, endpoint: target))
                }
                catch { return .failure(error) }
            }.value
            guard isCurrent(input, request: request) else {
                if actionRequest == request {
                    actionRequest = nil
                    configurationError = "密钥可能已删除，连接配置已变化。请重新检查后连接。"
                }
                return
            }
            actionRequest = nil
            switch result {
            case .failure(let error): configurationError = error.localizedDescription
            case .success(let revision):
                guard (try? ServiceCredentialStore.shared.revision(for: .omlx)) == revision else {
                    configurationError = "密钥设置已变化，请重新检查后连接。"
                    refreshKeyStatus(); return
                }
                if store.canRestartRuntimeConfiguration, store.restartSidecarForRuntimeSettings() {
                    hint = "已删除保存的 API Key。"
                } else {
                    hint = "API Key 已删除；当前操作结束后请点击“保存并连接”。"
                }
            }
            refreshKeyStatus()
        }
    }

    private func testConnection() {
        guard !isIsolated, !isWorking, !isTesting, !hasDraftChanges,
              let applied = appliedEndpoint, let input = snapshot() else { return }
        let request = UUID()
        testRequest = request; testFeedback = nil; configurationError = nil; hint = nil
        testTask = Task { @MainActor in
            let clock = ContinuousClock()
            let started = clock.now
            let outcome = await monitor.probe()
            let elapsed = elapsedText(started.duration(to: clock.now))
            guard testRequest == request else { return }
            testRequest = nil; testTask = nil
            guard !Task.isCancelled, !isIsolated,
                  baseURL == input.baseURL, apiKeyInput == input.apiKey,
                  service.effectiveBaseURL == input.appliedURL,
                  store.connectionIdentity == input.connectionID,
                  currentCredentialRevision == input.credentialRevision,
                  viewGeneration == input.viewGeneration else {
                if viewGeneration == input.viewGeneration, !isIsolated {
                    testFeedback = .interrupted("连接配置已变化，本次测试结果未使用。请重新测试。")
                }
                return
            }
            switch outcome {
            case .connected(let testedEndpoint, let modelCount):
                guard monitor.service == service, testedEndpoint == applied.canonicalBaseURL else {
                    testFeedback = .interrupted("服务地址已变化，本次测试结果未使用。请重新测试。")
                    return
                }
                testFeedback = .connected(modelCount: modelCount, elapsed: elapsed)
            case .failed(let message):
                testFeedback = .failed(message: message, elapsed: elapsed)
            case .superseded:
                testFeedback = .interrupted("本次检查已被新的连接检查替代，请重新测试。")
            case .canceled:
                testFeedback = .interrupted("连接测试已取消，请重新测试。")
            case .isolated:
                testFeedback = .interrupted("隔离开发会话未测试真实服务连接。")
            }
        }
    }

    private func invalidateConnectionTest() {
        testTask?.cancel()
        testTask = nil; testRequest = nil; testFeedback = nil
    }

    private func elapsedText(_ duration: Duration) -> String {
        let parts = duration.components
        let seconds = max(0, Double(parts.seconds) + Double(parts.attoseconds) / 1_000_000_000_000_000_000)
        if seconds < 1 { return "\(Int((seconds * 1000).rounded())) 毫秒" }
        return String(format: "%.1f 秒", seconds)
    }
}

#Preview {
    SettingsView()
        .environmentObject(JobStore())
}
