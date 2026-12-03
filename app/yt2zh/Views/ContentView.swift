//
//  ContentView.swift
//  yt2zh
//
//  主窗口：NavigationSplitView，左侧任务队列，右侧任务详情。
//

import SwiftUI
import AppKit
import ImageIO
import UniformTypeIdentifiers // onDrop 的 UTType 标识

struct ContentView: View {
    @Environment(\.openWindow) private var openWindow
    @EnvironmentObject private var store: JobStore
    @State private var searchText = ""
    @State private var queueFilter = QueueFilter.all
    @State private var showsServices = false

    /// 选中态放在 JobStore：系统通知点击 / 外部跳转也能选中任务
    private var selection: Binding<String?> {
        Binding(
            get: { store.selectedJobId },
            set: { store.selectedJobId = $0 }
        )
    }

    var body: some View {
        NavigationSplitView {
            sidebar
                .navigationSplitViewColumnWidth(min: 240, ideal: 280, max: 360)
        } detail: {
            detail
        }
        .focusedSceneValue(\.desktopActions, DesktopActions(
            enabled: Set(DesktopCommand.allCases.filter { store.desktopContext().permits($0) }),
            perform: { store.perform($0) }))
        .sheet(isPresented: $store.isSetupPresented) {
            SetupGuideView().environmentObject(store)
        }
        .sheet(item: $store.referenceSettingsTarget) { target in
            if let job = store.jobs.first(where: { $0.id == target.id }) {
                ReferenceSettingsView(job: job).environmentObject(store)
                    .onDisappear { Task { await job.refreshReview() } }
            } else {
                VStack { Text("任务已不可用。"); Button("关闭") { store.referenceSettingsTarget = nil } }.padding(24)
            }
        }
        .sheet(item: $store.glossaryTarget) { target in
            switch target {
            case .library:
                GlossaryWorkspaceView(store: store)
            case .task(let id):
                if let job = store.jobs.first(where: { $0.id == id }) {
                    GlossaryWorkspaceView(store: store, job: job)
                        .onDisappear { Task { await job.refreshReview() } }
                } else {
                    VStack {
                        Text("任务已不可用。")
                        Button("关闭") { store.glossaryTarget = nil }
                    }.padding(24)
                }
            }
        }
        .sheet(item: $store.sourceReviewTarget) { target in
            if let job = store.jobs.first(where: { $0.id == target.id }) {
                SourceReviewEditorView(job: job)
                    .onDisappear { Task { await job.refreshReview() } }
            } else {
                VStack(spacing: 12) {
                    Text("任务已不可用；原文草稿仍保存在本机。")
                    Button("关闭") { store.sourceReviewTarget = nil }
                }.padding(24)
            }
        }
        .sheet(item: $store.reviewTarget) { target in
            if let job = store.jobs.first(where: { $0.id == target.id }) {
                TranslationEditorView(job: job, qualityQueue: target.qualityQueue).environmentObject(store)
            } else {
                VStack(spacing: 12) {
                    Text("任务已不可用；未提交草稿仍保存在本机。")
                    Button("关闭") { store.reviewTarget = nil }
                }.padding(24)
            }
        }
        .sheet(isPresented: $store.isNewJobPresented) {
            NewJobView()
                .environmentObject(store)
        }
        .sheet(item: $store.storageTarget) { target in
            if let job = store.jobs.first(where: { $0.id == target.id }) {
                JobStorageView(job: job).environmentObject(store)
            } else {
                VStack(spacing: 12) {
                    Text("该任务已不在服务端列表中。")
                    Button("关闭") { store.storageTarget = nil }
                }.padding(24)
            }
        }
        .sheet(isPresented: $store.isStorageLibraryPresented) {
            StorageLibraryView(store: store)
        }
        // 拖拽导入：把 YouTube 链接拖到窗口任意位置，直接弹新建任务并预填
        .onDrop(of: [.fileURL, .url, .plainText], isTargeted: nil) { providers in
            handleDrop(providers)
        }
        .task {
            // #Preview 下跳过 bootstrap：预览进程不应真的 spawn Python sidecar
            if ProcessInfo.processInfo.environment["XCODE_RUNNING_FOR_PREVIEWS"] == nil {
                store.bootstrap()
                store.presentSetupIfNeeded()
            }
        }
        .alert("错误", isPresented: globalErrorPresented, actions: {
            Button("查看启动日志") { openWindow(id: "startup-diagnostics"); store.globalError = nil }
            Button("好") { store.globalError = nil }
        }, message: {
            Text(store.globalError ?? "")
        })
        .confirmationDialog(
            "取消这个任务？",
            isPresented: cancelConfirmationPresented,
            titleVisibility: .visible
        ) {
            Button("取消任务", role: .destructive) {
                guard let id = store.pendingCancelJobID,
                      let job = store.jobs.first(where: { $0.id == id }) else { return }
                store.pendingCancelJobID = nil
                Task { await job.cancel() }
            }
            Button("继续处理", role: .cancel) { store.pendingCancelJobID = nil }
        } message: {
            Text("已完成的阶段与中间产物会保留，之后可以从任一阶段重新运行。")
        }
        .confirmationDialog(deletionTitle, isPresented: deletionConfirmationPresented, titleVisibility: .visible) {
            Button(store.pendingDeletion?.mode.title ?? "删除任务", role: .destructive) {
                guard let target = store.pendingDeletion,
                      let job = store.jobs.first(where: { $0.id == target.id }) else { return }
                store.pendingDeletion = nil
                Task {
                    do { try await store.deleteRecord(job, mode: target.mode) }
                    catch is CancellationError { }
                    catch { store.globalError = "任务移除未确认完成：\(error.localizedDescription)。请刷新列表核对。" }
                }
            }
            Button("取消", role: .cancel) { store.pendingDeletion = nil }
        } message: {
            Text((store.pendingDeletion?.mode.explanation ?? "")
                 + (store.pendingDeletion.map { "\n任务编号：\($0.id)" } ?? ""))
        }
        .alert("任务处理结果", isPresented: deletionResultPresented) {
            if let url = store.deletionResult?.recoveryURL {
                Button("在 Finder 打开回收位置") {
                    NSWorkspace.shared.open(url)
                    store.deletionResult = nil
                }
            }
            Button("好") { store.deletionResult = nil }
        } message: {
            Text(store.deletionResult?.summary ?? "")
        }
    }

    // MARK: - 拖拽导入

    /// 接受 URL / 纯文本两类拖拽负载；解析出合法 YouTube 链接才消费，否则交还系统
    private func handleDrop(_ providers: [NSItemProvider]) -> Bool {
        guard let provider = providers.first else { return false }
        if provider.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier)
            || provider.hasItemConformingToTypeIdentifier(UTType.url.identifier) {
            _ = provider.loadObject(ofClass: URL.self) { item, _ in
                guard let url = item else { return }
                Task { @MainActor in
                    store.receiveExternalURL(url)
                }
            }
            return true
        }
        if provider.hasItemConformingToTypeIdentifier(UTType.plainText.identifier) {
            _ = provider.loadObject(ofClass: String.self) { item, _ in
                guard let text = item else { return }
                Task { @MainActor in
                    if let normalized = YouTubeURL.extract(from: text) {
                        store.beginNewJob(prefillURL: normalized)
                    } else {
                        store.globalError = "拖入的文本中没有找到 YouTube 链接"
                    }
                }
            }
            return true
        }
        return false
    }

    // MARK: - 左侧：任务队列

    private var sidebar: some View {
        List(selection: selection) {
            Section {
                ForEach(filteredJobs) { job in
                    SidebarJobRow(job: job)
                        .tag(job.id)
                        .contextMenu {
                            Button("打开任务文件夹") { store.perform(.reveal, job: job) }
                                .disabled(!store.desktopContext(for: job).permits(.reveal))
                            Divider()
                            Button("取消任务") {
                                store.perform(.cancel, job: job)
                            }
                            .disabled(!store.desktopContext(for: job).permits(.cancel))
                            Divider()
                            Button("删除任务及文件…", role: .destructive) {
                                store.requestDeletion(job, mode: .taskAndFiles)
                            }
                            .disabled(!store.desktopContext(for: job).permits(.storage))
                            Button("仅移除任务记录…") {
                                store.requestDeletion(job, mode: .recordOnly)
                            }
                            .disabled(!store.desktopContext(for: job).permits(.storage))
                            Divider()
                            Button("管理存储…") {
                                store.perform(.storage, job: job)
                            }
                            .disabled(!store.desktopContext(for: job).permits(.storage))
                        }
                }
            } header: {
                HStack {
                    Text("任务队列")
                    Spacer()
                    Text("\(filteredJobs.count)")
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                }
            }
        }
        .listStyle(.sidebar)
        .searchable(text: $searchText, placement: .sidebar, prompt: "搜索标题、文件名或链接")
        .safeAreaInset(edge: .top, spacing: 0) {
            if !store.jobs.isEmpty {
                Picker("筛选任务", selection: $queueFilter) {
                    ForEach(QueueFilter.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .accessibilityLabel("筛选任务")
            }
        }
        .overlay {
            if !store.jobs.isEmpty && filteredJobs.isEmpty && !searchText.isEmpty {
                ContentUnavailableView.search(text: searchText)
            } else if !store.jobs.isEmpty && filteredJobs.isEmpty {
                ContentUnavailableView {
                    Label("没有\(queueFilter.rawValue)任务", systemImage: "tray")
                } actions: {
                    Button("显示全部任务") { queueFilter = .all }
                }
            }
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            VStack(spacing: 0) {
                Divider()
                Button { showsServices.toggle() } label: {
                    HStack(spacing: 9) {
                        Image(systemName: "cpu")
                        Text("模型中心")
                        Spacer()
                        Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                    }
                    .padding(.horizontal, 14).padding(.vertical, 10)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("workspace.modelCenter")
                .popover(isPresented: $showsServices, arrowEdge: .trailing) {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 12) {
                            LocalModelCenter()
                            Divider()
                            SidecarStatusBadge(state: store.sidecarState) { store.retrySidecar() }
                            Button {
                                showsServices = false
                                openWindow(id: "startup-diagnostics")
                            } label: { Label("启动日志…", systemImage: "doc.text.magnifyingglass") }
                            .accessibilityIdentifier("toolbar.startupDiagnostics")
                        }.padding(16).frame(maxWidth: .infinity, alignment: .leading)
                    }.frame(width: 420, height: 480)
                }
            }.background(.bar)
        }
        .toolbar {
            ToolbarItem(placement: .primaryAction) {
                Button {
                    store.perform(.newJob)
                } label: {
                    Label("新建任务", systemImage: "plus")
                }
                .help("新建任务（⌘N）")
                .disabled(!store.desktopContext().permits(.newJob))
                .accessibilityLabel("新建任务")
                .accessibilityIdentifier("toolbar.newJob")
            }
            ToolbarItem(placement: .automatic) {
                Button { store.perform(.storageLibrary) } label: { Image(systemName: "externaldrive.badge.timemachine") }
                    .help("素材与任务恢复")
                    .accessibilityLabel("素材与任务恢复")
                    .accessibilityIdentifier("toolbar.storageLibrary")
                    .disabled(!store.desktopContext().permits(.storageLibrary))
            }
            ToolbarItem(placement: .automatic) {
                Button { store.perform(.setup) } label: { Image(systemName: "questionmark.circle") }
                    .help("使用引导与环境检查")
                    .accessibilityLabel("使用引导与环境检查")
                    .accessibilityIdentifier("toolbar.setup")
                    .disabled(!store.desktopContext().permits(.setup))
            }

        }
    }

    // MARK: - 右侧：详情

    @ViewBuilder
    private var detail: some View {
        if let selectedId = store.selectedJobId,
           let job = store.jobs.first(where: { $0.id == selectedId }) {
            JobDetailView(job: job).id(job.id)
        } else {
            ContentUnavailableView {
                Label(store.jobs.isEmpty ? "创建配音或字幕任务" : "选择任务", systemImage: "captions.bubble")
            } description: {
                Text(store.jobs.isEmpty ? "粘贴 YouTube 链接，或将音视频、SRT 文件拖入此窗口。" : "从侧栏打开任务，查看进度、校对字幕和导出成品。")
            } actions: {
                if store.jobs.isEmpty {
                    Button("新建任务…") { store.perform(.newJob) }
                        .buttonStyle(.borderedProminent)
                        .disabled(!store.desktopContext().permits(.newJob))
                        .accessibilityIdentifier("queue.newJob")
                    Button("导入本地媒体…") { store.perform(.importMedia) }
                        .disabled(!store.desktopContext().permits(.importMedia))
                }
            }
        }
    }

    private var globalErrorPresented: Binding<Bool> {
        Binding(
            get: { store.globalError != nil },
            set: { if !$0 { store.globalError = nil } }
        )
    }

    private var cancelConfirmationPresented: Binding<Bool> {
        Binding(
            get: { store.pendingCancelJobID != nil },
            set: { if !$0 { store.pendingCancelJobID = nil } }
        )
    }

    private var deletionTitle: String { (store.pendingDeletion?.mode.title ?? "删除任务") + "？" }
    private var deletionConfirmationPresented: Binding<Bool> {
        Binding(get: { store.pendingDeletion != nil }, set: { if !$0 { store.pendingDeletion = nil } })
    }
    private var deletionResultPresented: Binding<Bool> {
        Binding(get: { store.deletionResult != nil }, set: { if !$0 { store.deletionResult = nil } })
    }

    private var filteredJobs: [JobViewModel] {
        let query = searchText.trimmingCharacters(in: .whitespacesAndNewlines)
        return store.jobs.filter { job in
            guard queueFilter.includes(job.status.state) else { return false }
            return query.isEmpty || job.workspaceTitle.localizedCaseInsensitiveContains(query)
                || (job.status.sourcePreview?.title?.localizedCaseInsensitiveContains(query) ?? false)
                || job.status.url.localizedCaseInsensitiveContains(query)
                || job.status.state.rawValue.localizedCaseInsensitiveContains(query)
                || (job.status.currentStage?.displayName.localizedCaseInsensitiveContains(query) ?? false)
        }
    }

}

private enum QueueFilter: String, CaseIterable {
    case all = "全部", active = "进行中", attention = "待处理"

    func includes(_ state: JobState) -> Bool {
        switch self {
        case .all: return true
        case .active: return state == .queued || state == .running
        case .attention: return [.awaitingReview, .failed, .paused, .unknown].contains(state)
        }
    }
}

// MARK: - 侧栏行

private struct SidebarJobRow: View {
    @ObservedObject var job: JobViewModel

    var body: some View {
        HStack(alignment: .top, spacing: 9) {
            JobSourceCover(job: job, width: 54)
            VStack(alignment: .leading, spacing: 2) {
                Text(job.workspaceTitle)
                    .font(.body.weight(.medium))
                    .lineLimit(2)
                    .truncationMode(.tail)
                HStack(spacing: 4) {
                    stateIcon.accessibilityHidden(true)
                    Text(stateText)
                    if let duration = job.status.sourcePreview?.durationLabel {
                        Text("·")
                        Text(duration).monospacedDigit()
                    }
                    if let stage = job.status.currentStage, job.status.state == .running {
                        Text("·")
                        Text(stage.displayName)
                    }
                    if let progress = job.currentProgressText {
                        Text("·")
                        Text(progress)
                    }
                }
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(1)

                if job.reviewDocument?.result.state == "stale" {
                    Label("译文有更新 · 需要重新生成", systemImage: "pencil.circle")
                        .font(.caption2).foregroundStyle(.orange)
                }
                if !job.status.state.isIdle {
                    ProgressView(value: job.overallIsIndeterminate ? nil : job.overallFraction)
                        .progressViewStyle(.linear)
                        .controlSize(.small)
                        .padding(.top, 2)
                }
            }
        }
        .padding(.vertical, 4)
    }

    private var stateIcon: some View {
        let (name, color): (String, Color) = {
            switch job.status.state {
            case .queued: return ("clock", .secondary)
            case .running: return ("play.circle.fill", .accentColor)
            case .paused: return ("pause.circle", .orange)
            case .awaitingReview: return ("text.bubble", .orange)
            case .done: return ("checkmark.circle.fill", .green)
            case .failed: return ("xmark.circle.fill", .red)
            case .canceled: return ("stop.circle", .secondary)
            case .unknown: return ("questionmark.circle", .secondary)
            }
        }()
        return Image(systemName: name).foregroundStyle(color)
    }

    private var stateText: String {
        switch job.status.state {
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
}

/// List restoration transfers text only. The view asks the local sidecar for a
/// bounded image when the item is visible; the cache is shared with the detail pane.
@MainActor
struct JobSourceCover: View {
    @ObservedObject var job: JobViewModel
    let width: CGFloat
    @State private var picture: NSImage?
    @State private var loadedDigest: String?
    private static let images: NSCache<NSString, NSImage> = {
        let cache = NSCache<NSString, NSImage>()
        cache.totalCostLimit = 8 * 1024 * 1024
        return cache
    }()

    var body: some View {
        let digest = job.status.sourcePreview?.coverSHA256
        ZStack {
            Rectangle().fill(.quaternary)
            if let picture, digest != nil, loadedDigest == digest {
                Image(nsImage: picture).resizable().aspectRatio(contentMode: .fit)
            } else {
                Image(systemName: job.subtitleOnly ? "captions.bubble" : "film")
                    .foregroundStyle(.secondary)
            }
        }
        .frame(width: width, height: width * 9 / 16)
        .clipShape(RoundedRectangle(cornerRadius: 4))
        .accessibilityHidden(true)
        .task(id: digest) {
            picture = nil
            loadedDigest = nil
            guard let digest else { return }
            if let cached = Self.images.object(forKey: digest as NSString) {
                picture = cached
                loadedDigest = digest
                return
            }
            guard let data = await job.sourceCover(digest: digest), !Task.isCancelled,
                  let source = CGImageSourceCreateWithData(data as CFData, nil),
                  CGImageSourceGetType(source) as String? == UTType.jpeg.identifier,
                  let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
                  let w = properties[kCGImagePropertyPixelWidth] as? Int, (1...192).contains(w),
                  let h = properties[kCGImagePropertyPixelHeight] as? Int, (1...108).contains(h),
                  let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else { return }
            let decoded = NSImage(cgImage: image, size: NSSize(width: w, height: h))
            Self.images.setObject(decoded, forKey: digest as NSString, cost: image.bytesPerRow * h)
            picture = decoded
            loadedDigest = digest
        }
    }
}

extension JobViewModel {
    /// Use the known media identity while a title has not been received.
    var workspaceTitle: String {
        if let title = status.title, !title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { return title }
        if let title = status.sourcePreview?.title, !title.isEmpty { return title }
        let source = status.url
        if source.hasPrefix("/") { return URL(fileURLWithPath: source).lastPathComponent }
        if let url = URL(string: source), url.isFileURL { return url.lastPathComponent }
        if let url = YouTubeURL.normalize(source),
           let videoID = URLComponents(string: url)?.queryItems?.first(where: { $0.name == "v" })?.value {
            return "YouTube · \(videoID)"
        }
        return subtitleOnly ? "字幕翻译" : "中文配音"
    }
}

// MARK: - sidecar 状态徽标

struct SidecarStatusBadge: View {
    let state: SidecarState
    let onRetry: () -> Void

    var body: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(dotColor)
                .frame(width: 8, height: 8)
                .accessibilityHidden(true)
            Text(text)
                .font(.caption)
                .foregroundStyle(.secondary)
            if case .failed = state {
                Button("重试", action: onRetry)
                    .font(.caption)
            }
        }
        .help(helpText)
    }

    private var dotColor: Color {
        switch state {
        case .running: return .green
        case .starting, .restarting: return .orange
        case .stopped: return .secondary
        case .failed: return .red
        }
    }

    private var text: String {
        switch state {
        case .stopped: return "引擎未启动"
        case .starting: return "引擎启动中…"
        // 端口号属诊断信息，不占工具栏视觉（移入 helpText）
        case .running: return "引擎就绪"
        case .restarting(let attempt, _): return "引擎重启中（第 \(attempt) 次）"
        case .failed: return "引擎故障"
        }
    }

    private var helpText: String {
        switch state {
        case .running(let port): return "sidecar 就绪，监听 127.0.0.1:\(port)"
        case .failed(let reason): return reason
        default: return text
        }
    }
}

// MARK: - oMLX 服务状态胶囊

/// 工具栏 oMLX 状态胶囊：绿点=运行中（显示模型数），灰点=未运行（提供启动/面板按钮）
struct OmlxStatusBadge: View {
    @ObservedObject var monitor: OmlxMonitor

    var body: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(dotColor)
                .frame(width: 8, height: 8)
                .accessibilityHidden(true)
            Text(text)
                .font(.caption)
                .foregroundStyle(.secondary)
            switch monitor.state {
            case .running:
                if monitor.service == .omlx { Button("打开面板") { monitor.openAdmin() }.font(.caption) }
            case .stopped:
                if monitor.service == .omlx {
                    Button("启动 oMLX") { monitor.startServer() }.font(.caption)
                    Button("打开面板") { monitor.openAdmin() }.font(.caption)
                } else {
                    Button("检查连接") { Task { await monitor.probe() } }.font(.caption)
                }
            case .starting:
                ProgressView()
                    .controlSize(.mini)
            case .checking:
                EmptyView()
            }
        }
        .help(helpText)
    }

    private var dotColor: Color {
        switch monitor.state {
        case .running: return .green
        case .starting, .checking: return .orange
        case .stopped: return .secondary
        }
    }

    private var text: String {
        switch monitor.state {
        case .checking: return "\(monitor.service.displayName) 检测中…"
        case .running(let count): return "\(monitor.service.displayName) 清单 \(count) 个模型"
        case .starting: return "\(monitor.service.displayName) 启动中…"
        case .stopped: return "\(monitor.service.displayName) 未连接"
        }
    }

    private var helpText: String {
        if let error = monitor.lastError { return error }
        switch monitor.state {
        case .running: return "模型清单已连接；不代表模型已驻留或推理已通过"
        case .stopped: return monitor.service == .omlx ? "点击「启动 oMLX」拉起本机默认服务" : "请在 LM Studio 中启动服务并配置连接"
        default: return text
        }
    }
}

#Preview {
    ContentView()
        .environmentObject(JobStore())
}
