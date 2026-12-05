import SwiftUI

struct ModelServiceReadinessRow: View {
    @ObservedObject var monitor: OmlxMonitor
    private var isolated: Bool { DevelopmentTestSession.isRequested }
    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 10) {
                Circle().fill(color).frame(width: 9, height: 9)
                VStack(alignment: .leading, spacing: 2) {
                    Text(title)
                    Text(isolated ? monitor.service.defaultBaseURL : monitor.effectiveBaseURL)
                        .font(.caption.monospaced()).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer()
                Button("刷新清单") { Task { await monitor.probe() } }.disabled(isolated)
                if monitor.service == .omlx {
                    if monitor.state == .stopped {
                        Button("启动") { monitor.startServer() }.disabled(isolated)
                    }
                    Button("打开面板") { monitor.openAdmin() }.disabled(isolated)
                }
                SettingsLink { Image(systemName: "gearshape") }
                    .help(monitor.service == .omlx ? "oMLX 地址与 API Key 设置" : "LM Studio 地址设置，无需 API Key")
            }
            if let error = monitor.lastError { Text(error).font(.caption).foregroundStyle(.orange) }
            Text(monitor.service == .lmstudio
                 ? "LM Studio 的启动与模型管理在其应用内完成；清单不证明模型已驻留或可推理。"
                 : "清单不证明 ASR/TTS 已通过或模型已驻留。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }
    private var color: Color {
        switch monitor.state { case .running: .green; case .checking, .starting: .orange; case .stopped: .secondary }
    }
    private var title: String {
        switch monitor.state {
        case .running(let count): "\(monitor.service.displayName) 已连接 · \(count) 个模型"
        case .checking: "正在检查 \(monitor.service.displayName)"
        case .starting: "正在启动 \(monitor.service.displayName)"
        case .stopped: "\(monitor.service.displayName) 未连接"
        }
    }
}

struct ServiceModelField: View {
    let label: String
    @Binding var modelID: String
    @ObservedObject var monitor: OmlxMonitor
    var body: some View {
        HStack {
            TextField(label, text: $modelID).font(.caption.monospaced())
            Menu("从清单选择") {
                ForEach(monitor.modelIDs, id: \.self) { id in
                    Button(id) { modelID = id }
                }
            }
            .disabled(monitor.modelIDs.isEmpty || DevelopmentTestSession.isRequested)
            .help("仅从 \(monitor.service.displayName) 本次模型清单选择实际 ID")
        }
    }
}

extension InferenceRole {
    var modelName: String {
        switch self {
        case .asr: "Qwen3-ASR 1.7B"
        case .translate: "Index-Translate 9B"
        case .rewrite: "Index-Homura 9B"
        case .tts: "Qwen3-TTS Base 1.7B"
        }
    }
    var symbol: String {
        switch self {
        case .asr: "waveform"
        case .translate: "character.bubble"
        case .rewrite: "text.badge.minus"
        case .tts: "speaker.wave.2"
        }
    }
    var downloadRepository: String {
        switch self {
        case .asr: "mlx-community/Qwen3-ASR-1.7B-8bit"
        case .translate: "mlx-community/Index-Translate-9B-MLX-mxfp8"
        case .rewrite: "IndexTeam/Index-Homura-9B"
        case .tts: "mlx-community/Qwen3-TTS-12Hz-1.7B-Base-8bit"
        }
    }
}

struct LocalModelCenter: View {
    @EnvironmentObject private var store: JobStore
    @State private var showsSystem = false
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Label("模型中心", systemImage: "cpu").font(.headline)
                Spacer()
                Button { showsSystem = true } label: { Label("系统状态", systemImage: "gauge.with.dots.needle.50percent") }
                    .accessibilityIdentifier("models.system")
                Button("检查全部") {
                    Task { for role in InferenceRole.allCases { await store.inspectLocalModel(role, refresh: true) } }
                }
                .disabled(!canCheck || store.modelChecks.values.contains(.checking))
                .accessibilityIdentifier("models.checkAll")
            }
            Text("按需加载本机权重。首次使用可复用其他应用已下载的模型，或自行下载到指定目录。")
                .font(.callout).foregroundStyle(.secondary)
            ForEach(InferenceRole.allCases) { role in
                Divider()
                LocalModelRow(role: role)
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("models.center")
        .sheet(isPresented: $showsSystem) { SystemStatusView() }
        .task(id: store.connectionIdentity) {
            guard canCheck else { return }
            for role in InferenceRole.allCases {
                guard !Task.isCancelled else { return }
                await store.inspectLocalModel(role)
            }
        }
    }
    private var canCheck: Bool { store.client != nil }
}

struct LocalModelRow: View {
    @EnvironmentObject private var store: JobStore
    let role: InferenceRole
    var showsRole = true
    @State private var presentsChoice = false
    @State private var directError: String?
    @State private var choosing: Task<Void, Never>?
    private var check: JobStore.ModelCheck? { store.modelChecks[role] }
    private var title: String {
        switch check {
        case nil: "未检查"
        case .checking: "正在检查"
        case .result(let result) where result.usable: "本机就绪"
        case .result(let result) where result.issue == "model_files": "缺少本机权重"
        case .result: "运行环境需处理"
        case .failed: "检查失败"
        }
    }
    private var issue: String? {
        switch check {
        case .result(let result) where !result.usable: result.error
        case .failed(let message): message
        default: nil
        }
    }
    private var selectedName: String {
        guard let report = check?.report, report.usable, let path = report.modelPath else { return role.modelName }
        let folder = URL(fileURLWithPath: path)
        if folder.deletingLastPathComponent().lastPathComponent == "snapshots" {
            return folder.deletingLastPathComponent().deletingLastPathComponent().lastPathComponent
                .replacingOccurrences(of: "models--", with: "").replacingOccurrences(of: "--", with: "/")
        }
        return folder.lastPathComponent
    }
    private var canCheck: Bool { store.client != nil }
    private var page: URL { URL(string: "https://huggingface.co/" + role.downloadRepository)! }
    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 10) {
                if showsRole {
                    Image(systemName: role.symbol).foregroundStyle(.secondary).frame(width: 19)
                }
                VStack(alignment: .leading, spacing: 2) {
                    if showsRole { Text(role.displayName).fontWeight(.medium) }
                    Text(selectedName).font(showsRole ? .caption : .callout).lineLimit(1).truncationMode(.middle)
                        .foregroundStyle(showsRole ? .secondary : .primary)
                }
                Spacer(minLength: 4)
                if check == .checking || choosing != nil { ProgressView().controlSize(.small) }
                Text(title).font(.caption.weight(.medium))
                    .foregroundStyle(check?.report?.usable == true ? Color.green : (issue == nil ? Color.secondary : Color.orange))
                    .accessibilityIdentifier("models.\(role.rawValue).status")
                Menu {
                    Button("重新检查") { Task { await store.inspectLocalModel(role, refresh: true) } }
                    Button("更换本机模型…") { presentsChoice = true }.disabled(DevelopmentTestSession.isRequested)
                    Divider()
                    Link("Hugging Face 模型页面", destination: page).disabled(DevelopmentTestSession.isRequested)
                } label: {
                    Image(systemName: "ellipsis.circle")
                }
                .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                .accessibilityLabel("\(role.displayName)模型操作")
                .accessibilityIdentifier("models.\(role.rawValue).actions")
                .disabled(!canCheck)
            }
            if let directError { Text(directError).font(.caption).foregroundStyle(.orange) }
            if let report = check?.report, report.usable, let path = report.modelPath {
                Button("更换模型…") { presentsChoice = true }.buttonStyle(.link)
                    .accessibilityIdentifier("models.\(role.rawValue).change")
                    .disabled(!canCheck || DevelopmentTestSession.isRequested)
                Text((report.installationSource.map { $0 + " · " } ?? "") + path)
                    .font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                    .help(path).textSelection(.enabled)
                    .accessibilityIdentifier("models.\(role.rawValue).path")
            } else if let issue {
                Text(issue).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                if check?.report?.issue == "model_files" {
                    HStack(spacing: 12) {
                        Link("手动下载权重 ↗", destination: page)
                        Button("选择目录…", action: chooseDirectory)
                            .buttonStyle(.link)
                    }.font(.caption).disabled(!canCheck || DevelopmentTestSession.isRequested)
                }
            }
        }
        .sheet(isPresented: $presentsChoice) { LocalModelChoiceView(role: role) }
        .onDisappear { choosing?.cancel() }
    }
    private func chooseDirectory() {
        guard canCheck, !DevelopmentTestSession.isRequested else { return }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true; panel.canChooseFiles = false; panel.allowsMultipleSelection = false
        panel.prompt = "使用此目录"
        panel.message = "选择 \(role.modelName) 的完整模型目录。"
        if panel.runModal() == .OK, let url = panel.url {
            choosing?.cancel()
            directError = nil
            choosing = Task {
                do { try await store.selectModelDirectory(for: role, path: url.path) }
                catch { if !Task.isCancelled { directError = error.localizedDescription } }
                if !Task.isCancelled { choosing = nil }
            }
        }
    }
}

private struct LocalModelChoiceView: View {
    @Environment(\.dismiss) private var dismiss
    @EnvironmentObject private var store: JobStore
    let role: InferenceRole
    @State private var choices: [LocalModelCandidate] = []
    @State private var loading = true
    @State private var applying: Task<Void, Never>?
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("更换\(role.displayName)模型").font(.title2.weight(.semibold))
            Text("可选择 \(role.modelName) 的兼容本地权重。检查通过后用于新任务，已有任务继续使用创建时的权重。")
                .font(.callout).foregroundStyle(.secondary)
            if loading {
                ProgressView("正在查找本机权重…").controlSize(.small)
            } else if choices.isEmpty {
                Text("已知模型目录中没有候选，可以手动选择权重目录。").foregroundStyle(.secondary)
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(choices) { candidate in
                            Button { choose(candidate.path) } label: {
                                HStack(spacing: 8) {
                                    Image(systemName: "shippingbox").foregroundStyle(.secondary)
                                    VStack(alignment: .leading) {
                                        Text(candidate.name).lineLimit(1).truncationMode(.middle)
                                        Text(candidate.origin + " · " + (candidate.path as NSString).abbreviatingWithTildeInPath)
                                            .font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                                    }
                                    Spacer()
                                    if candidate.path == store.modelChecks[role]?.report?.modelPath {
                                        Image(systemName: "checkmark").accessibilityLabel("当前使用")
                                    }
                                }
                                .padding(6)
                                .contentShape(Rectangle())
                            }.buttonStyle(.plain).help(candidate.path).disabled(applying != nil)
                                .accessibilityIdentifier("models.choice." + candidate.name)
                        }
                    }
                }
                .frame(height: min(164, CGFloat(choices.count) * 48))
            }
            if let error { Text(error).font(.caption).foregroundStyle(.orange).textSelection(.enabled).accessibilityIdentifier("models.choiceError") }
            if applying != nil { ProgressView("正在检查权重和分词器…").controlSize(.small) }
            Divider()
            HStack {
                Button("选择其他目录…") {
                    let panel = NSOpenPanel()
                    panel.canChooseDirectories = true
                    panel.canChooseFiles = false
                    panel.allowsMultipleSelection = false
                    panel.prompt = "检查并使用"
                    if panel.runModal() == .OK, let path = panel.url?.path { choose(path) }
                }
                .disabled(applying != nil)
                Button("自动查找") { choose(nil) }.disabled(applying != nil)
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction).accessibilityIdentifier("models.choiceClose")
            }
        }
        .padding(20)
        .frame(width: 480)
        .task(id: store.connectionIdentity) {
            loading = true
            do {
                let found = try await store.localModelCandidates(for: role)
                try Task.checkCancellation()
                choices = found
                error = nil
            } catch { if !Task.isCancelled { self.error = error.localizedDescription } }
            if !Task.isCancelled { loading = false }
        }
        .onDisappear { applying?.cancel() }
    }

    private func choose(_ path: String?) {
        guard applying == nil else { return }
        error = nil
        applying = Task {
            defer { applying = nil }
            do {
                try await store.selectModelDirectory(for: role, path: path)
                if !Task.isCancelled { dismiss() }
            } catch { if !Task.isCancelled { self.error = error.localizedDescription } }
        }
    }
}
