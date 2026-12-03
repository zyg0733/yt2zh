import SwiftUI

/// Onboarding is guidance, never a model-quality or release-readiness certificate.
@MainActor
struct SetupGuideView: View {
    @Environment(\.openWindow) private var openWindow
    @EnvironmentObject private var store: JobStore
    @State private var report: EnvironmentReport?
    @State private var error: String?
    @State private var isChecking = false
    @State private var requestID = UUID()
    @State private var notificationMessage: String?
    @State private var askingNotifications = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            WorkspaceHeading(title: "开始使用 yt2zh", symbol: "waveform.and.mic",
                             detail: "导入媒体、准备服务，再试听和校对中文成品。")
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    GroupBox("本地媒体工具") {
                        VStack(alignment: .leading, spacing: 8) {
                            Label(store.sidecarState.isRunning ? "本地服务已连接" : "本地服务尚未就绪",
                                  systemImage: store.sidecarState.isRunning ? "checkmark.circle" : "exclamationmark.circle")
                            Text(runtimeDescription).font(.caption).textSelection(.enabled)
                            if let report {
                                Text(report.localPrerequisitesFound ? "本地媒体必需工具已找到；尚未执行媒体验证。" : "本地工具缺失、未知或报告不受支持。")
                                    .font(.callout)
                                Text("Python \(report.pythonVersion)").font(.caption.monospaced())
                                ForEach(report.tools) { tool in
                                    LabeledContent(tool.id, value: tool.label)
                                        .accessibilityIdentifier("setup.tool.\(tool.id)")
                                }
                            }
                            if let error { Text(error).font(.caption).foregroundStyle(.orange) }
                            HStack {
                                Button("启动日志…") { openWindow(id: "startup-diagnostics") }
                                    .accessibilityIdentifier("setup.startupDiagnostics")
                                Button("重新检查本地工具") { Task { await refresh() } }
                                    .disabled(!store.sidecarState.isRunning || isChecking)
                                    .accessibilityIdentifier("setup.check")
                                if isChecking { ProgressView().controlSize(.small) }
                                if !store.sidecarState.isRunning {
                                    Button("重试启动服务") { store.retrySidecar() }
                                        .disabled(isStarting)
                                }
                            }
                            Text("检查不会执行安装命令、下载模型或上传诊断。yt-dlp 与 deno 用于在线来源；仅导入本地文件时不作为必需项。")
                                .font(.caption).foregroundStyle(.secondary)
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                    }
                    GroupBox("推理服务") {
                        VStack(alignment: .leading, spacing: 8) {
                            OmlxStatusBadge(monitor: store.omlxMonitor)
                            OmlxStatusBadge(monitor: store.lmstudioMonitor)
                            Text("服务可连接不代表已安装转写、翻译和配音模型。请在新建任务的“模型与服务”页检查所用模型。")
                            SettingsLink { Label("配置音频与文本服务", systemImage: "gearshape") }
                            Text("识别与配音可在新建任务中选择 App 内置 MLX 或外部服务。文本角色默认使用 LM Studio，可按任务更换。")
                                .font(.caption).foregroundStyle(.secondary)
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                    }
                    GroupBox("数据与通知") {
                        VStack(alignment: .leading, spacing: 8) {
                            Text("原始素材不会被清缓存操作删除。译文草稿明文保存在本机。配置远程模型服务时，提交的数据会发往你选择的服务，并非始终只在本机处理。")
                            Text("任务完成不等于配音合格；导出前请检查版本、缺音与字幕状态，并试听。")
                            Button("允许任务完成通知…") {
                                guard !askingNotifications else { return }
                                askingNotifications = true
                                Task { notificationMessage = await NativeFeedback.requestPermission(); askingNotifications = false }
                            }.disabled(askingNotifications).accessibilityIdentifier("setup.notifications")
                            if let notificationMessage { Text(notificationMessage).font(.caption) }
                            Text("通知仅显示任务状态，不显示媒体标题、字幕或错误详情。拒绝通知不影响处理任务。")
                                .font(.caption).foregroundStyle(.secondary)
                        }.frame(maxWidth: .infinity, alignment: .leading).padding(6)
                    }
                    GroupBox("常用快捷键") {
                        VStack(alignment: .leading, spacing: 5) {
                            Text("⌘N 新建 · ⌘O 导入 · ⇧⌘E 校对 · ⇧⌘R 打开任务目录")
                            Text("校对中：⌘S 保存 · ⌘F 搜索 · ⌥⌘P 播放/暂停原声")
                            Text("不拦截输入框中的空格；关闭主窗口不会结束任务，请从应用菜单明确退出。")
                        }.font(.caption).frame(maxWidth: .infinity, alignment: .leading).padding(6)
                    }
                }
            }
            HStack {
                Spacer()
                Button("关闭引导") { store.finishSetup() }
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier("setup.close")
            }
        }.padding(20).frame(minWidth: 560, idealWidth: 640, minHeight: 460, idealHeight: 660)
        .task(id: store.sidecarState) { await refresh() }
        .onDisappear { requestID = UUID() }
    }
    private var isStarting: Bool {
        switch store.sidecarState { case .starting, .restarting: return true; default: return false }
    }
    private var runtimeDescription: String {
        do { return try SidecarManager.runtimeLocation().bundled ? "应用内运行环境（仍需原生发布验证）" : "显式开发 Python；不是自包含安装包。" }
        catch { return error.localizedDescription }
    }
    private func refresh() async {
        requestID = UUID(); let request = requestID; let state = store.sidecarState
        report = nil; error = nil; isChecking = false
        guard state.isRunning else { return }
        isChecking = true
        defer { if requestID == request { isChecking = false } }
        do {
            let value = try await store.environmentReport()
            guard requestID == request, store.sidecarState == state, !Task.isCancelled else { return }
            report = value
        } catch {
            guard requestID == request, !Task.isCancelled else { return }
            self.error = "检查未完成：\(error.localizedDescription)"
        }
    }
}
