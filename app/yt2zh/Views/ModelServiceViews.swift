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
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Label("模型中心", systemImage: "cpu").font(.headline)
                Spacer()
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
                    Text(role.modelName).font(showsRole ? .caption : .callout)
                        .foregroundStyle(showsRole ? .secondary : .primary)
                }
                Spacer(minLength: 4)
                if check == .checking { ProgressView().controlSize(.small) }
                Text(title).font(.caption.weight(.medium))
                    .foregroundStyle(check?.report?.usable == true ? Color.green : (issue == nil ? Color.secondary : Color.orange))
                    .accessibilityIdentifier("models.\(role.rawValue).status")
                Menu {
                    Button("重新检查") { Task { await store.inspectLocalModel(role, refresh: true) } }
                    Button("选择模型目录…", action: chooseDirectory).disabled(DevelopmentTestSession.isRequested)
                    Button("恢复自动查找") { Task { await store.selectModelDirectory(for: role, path: nil) } }.disabled(DevelopmentTestSession.isRequested)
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
            if let report = check?.report, report.usable, let path = report.modelPath {
                Text((report.installationSource.map { $0 + " · " } ?? "") + path)
                    .font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                    .help(path).textSelection(.enabled)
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
    }
    private func chooseDirectory() {
        guard canCheck, !DevelopmentTestSession.isRequested else { return }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true; panel.canChooseFiles = false; panel.allowsMultipleSelection = false
        panel.prompt = "使用此目录"
        panel.message = "选择 \(role.modelName) 的完整模型目录。"
        if panel.runModal() == .OK, let url = panel.url {
            Task { await store.selectModelDirectory(for: role, path: url.path) }
        }
    }
}
