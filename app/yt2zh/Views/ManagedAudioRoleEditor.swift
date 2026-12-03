import SwiftUI
import AppKit

/// Each audio role has an explicit execution choice. A pending native choice
/// never inherits the external binding that happened to seed the new draft.
struct ManagedAudioRoleEditor: View {
    @EnvironmentObject private var store: JobStore
    let role: InferenceRole
    @Binding var configuration: ProviderServiceConfig
    @Binding var setupPending: Bool
    @State private var choice = "managed"
    @State private var modelPath = ""
    @State private var externalBinding: ProviderRoleBinding?
    @State private var isInspecting = false
    @State private var hint: String?
    @State private var needsModelFiles = false
    @State private var inspectionID = UUID()
    @State private var inspectionTask: Task<Void, Never>?
    @State private var showDetails = false

    private var binding: ProviderRoleBinding? { configuration.roles[role] }
    private var hasCheckedModel: Bool {
        configuration.profile(for: role)?.dialect == .managedMLXAudio
            && binding?.localModelPath == modelPath
            && ManagedAlignmentConfiguration.validDigest(binding?.localModelSHA256)
    }
    private var externalProfiles: [ProviderProfile] {
        configuration.providers.filter { $0.id != ManagedAlignmentConfiguration.providerID
            && $0.dialect != .managedMLXAudio && $0.dialect != .lmstudio
            && $0.capabilities.state(for: role) != .unsupported }
    }
    private func optionalText(_ field: WritableKeyPath<ProviderRoleBinding, String?>) -> Binding<String> {
        Binding(get: { binding?[keyPath: field] ?? "" }, set: { value in
            guard var binding else { return }
            binding[keyPath: field] = value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : value
            configuration.roles[role] = binding
        })
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Picker("运行方式", selection: $choice) {
                Text("App 内置 MLX").tag("managed")
                Text("外部服务").tag("external")
            }
            .accessibilityLabel("\(role.displayName)执行方式")
            .accessibilityIdentifier("newJob.role.\(role.rawValue).execution")
            if choice == "managed" {
                Label(role == .asr ? "Qwen3-ASR · 本机语音识别" : "Qwen3-TTS Base · 参考音色克隆",
                      systemImage: role == .asr ? "text.bubble" : "waveform")
                    .font(.callout)
                if role == .asr && binding?.timestampMode == .word {
                    Text("当前要求独立词时间。内置识别不提供词级定位；请明确清除该要求，再单独配置字幕时间定位。")
                        .font(.caption).foregroundStyle(.orange)
                    Button("清除识别的独立词时间要求") {
                        configuration.roles.asr.timestampMode = nil
                        externalBinding?.timestampMode = nil
                    }
                }
                if role == .tts && binding?.voice != nil {
                    Text("当前选择了预置音色。内置 Base 模型使用参考音频克隆，需要先清除预置音色。")
                        .font(.caption).foregroundStyle(.orange)
                    Button("清除预置音色") {
                        configuration.roles.tts.voice = nil
                        externalBinding?.voice = nil
                    }
                }
                HStack(spacing: 8) {
                    Button(isInspecting ? "正在检查…" : "检查已下载模型", action: inspectModel)
                        .disabled(isInspecting || store.client == nil || DevelopmentTestSession.isRequested)
                        .accessibilityIdentifier("newJob.role.\(role.rawValue).inspect")
                    if isInspecting { ProgressView().controlSize(.small) }
                    if hasCheckedModel && !isInspecting {
                        Label("模型文件已检查", systemImage: "checkmark.circle")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
                if let hint { Text(hint).font(.caption).foregroundStyle(.secondary) }
                if needsModelFiles {
                    ModelDownloadHelp(name: role == .asr ? "Qwen3-ASR-1.7B-8bit" : "Qwen3-TTS-12Hz-1.7B-Base-8bit")
                }
                DisclosureGroup("模型目录与\(role.displayName)参数", isExpanded: $showDetails) {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("留空会查找 oMLX、LM Studio、mlx-serve 和本地模型缓存。也可以选择其他位置。")
                            .font(.caption).foregroundStyle(.secondary)
                        TextField("留空检查本机已下载位置", text: $modelPath)
                            .textFieldStyle(.roundedBorder).multilineTextAlignment(.leading)
                            .frame(maxWidth: .infinity)
                            .accessibilityIdentifier("newJob.role.\(role.rawValue).localModelPath")
                        Button("选择模型目录…", action: chooseDirectory)
                            .disabled(isInspecting || DevelopmentTestSession.isRequested)
                        if role == .asr {
                            TextField("原语言（留空自动识别）", text: optionalText(\.language))
                            TextField("术语提示", text: optionalText(\.prompt))
                            Text("文件检查不会推理。识别原文与字幕时间定位分别验证，不能把模型文件齐全视为词时间已准确。")
                                .font(.caption).foregroundStyle(.secondary)
                        } else {
                            TextField("配音语言", text: optionalText(\.language))
                            Text("需要开启“保留演讲者音色”。参考音频与完整原文在任务中检查；模型文件检查不代表音色或发声已验证。")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }.font(.caption)
            } else {
                ProviderRoleEditor(role: role, configuration: $configuration)
                if externalProfiles.isEmpty {
                    Text("请在下方添加支持\(role.displayName)的外部服务，再选择该服务和模型。")
                        .font(.caption).foregroundStyle(.orange)
                }
            }
        }
        .onAppear {
            if configuration.profile(for: role)?.dialect != .managedMLXAudio { externalBinding = binding }
            modelPath = binding?.localModelPath ?? ""
            publishReadiness()
        }
        .onChange(of: choice) { _, value in
            cancelInspection(); hint = nil
            if value == "managed" {
                if configuration.profile(for: role)?.dialect != .managedMLXAudio { externalBinding = binding }
            } else if configuration.profile(for: role)?.dialect == .managedMLXAudio {
                if let externalBinding, externalProfiles.contains(where: { $0.id == externalBinding.providerID }) {
                    configuration.roles[role] = externalBinding
                } else if let profile = externalProfiles.first {
                    var replacement = ProviderServiceConfig.localDual.roles[role]!
                    replacement.providerID = profile.id
                    configuration.roles[role] = replacement
                } else {
                    configuration.roles[role] = ProviderRoleBinding(providerID: "", modelID: "")
                }
            }
            publishReadiness()
        }
        .onChange(of: modelPath) { _, _ in
            if hasCheckedModel { publishReadiness(); return }
            cancelInspection(); hint = nil; publishReadiness()
        }
        .onChange(of: configuration.roles[role]) { _, _ in publishReadiness() }
        .onChange(of: configuration.providers) { _, _ in publishReadiness() }
        .onChange(of: store.connectionIdentity) { _, _ in cancelInspection(); publishReadiness() }
        .onDisappear { cancelInspection() }
    }

    private func publishReadiness() {
        if choice == "managed" { setupPending = isInspecting || !hasCheckedModel }
        else { setupPending = configuration.profile(for: role)?.dialect == .managedMLXAudio || binding?.providerID.isEmpty != false }
    }
    private func cancelInspection() {
        inspectionTask?.cancel(); inspectionTask = nil
        inspectionID = UUID(); isInspecting = false; needsModelFiles = false
    }
    private func chooseDirectory() {
        guard !DevelopmentTestSession.isRequested else { return }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true; panel.canChooseFiles = false; panel.allowsMultipleSelection = false
        panel.prompt = "选择模型目录"
        panel.message = "选择已下载的\(role == .asr ? "Qwen3-ASR" : "Qwen3-TTS Base")目录，不会复制或修改模型文件。"
        if panel.runModal() == .OK, let url = panel.url { modelPath = url.path }
    }
    private func inspectModel() {
        guard !DevelopmentTestSession.isRequested, !isInspecting else { return }
        cancelInspection()
        let id = inspectionID, path = modelPath, connection = store.connectionIdentity
        isInspecting = true; hint = "正在检查已下载模型文件…"; publishReadiness()
        inspectionTask = Task { @MainActor in
            do {
                let report = try await store.inspectAudio(role: role, modelPath: path.isEmpty ? nil : path)
                try Task.checkCancellation()
                guard inspectionID == id, choice == "managed", modelPath == path,
                      store.connectionIdentity == connection else { return }
                if report.usable {
                    configuration = try ManagedAudioConfiguration.applying(report, for: role, to: configuration)
                    modelPath = report.modelPath ?? path
                    hint = "已复用\(report.installationSource ?? "所选目录")中的模型。首次\(role.displayName)时加载，实际结果由任务验证。"
                } else {
                    if configuration.profile(for: role)?.dialect == .managedMLXAudio {
                        configuration.roles[role]?.localModelSHA256 = nil
                    }
                    needsModelFiles = report.issue == "model_files"
                    hint = report.error ?? "未找到可用模型，请选择完整模型目录后重试。"
                }
                isInspecting = false; inspectionTask = nil; publishReadiness()
            } catch {
                guard inspectionID == id else { return }
                isInspecting = false; inspectionTask = nil
                if !RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) {
                    hint = "模型检查失败：\(error.localizedDescription)"
                }
                publishReadiness()
            }
        }
    }
}


struct ModelDownloadHelp: View {
    /// These three repository names are chosen by the App, never supplied by a service.
    let name: String

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            if let address = URL(string: "https://huggingface.co/mlx-community/" + name) {
                Link(destination: address) {
                    Label("在 Hugging Face 查看模型", systemImage: "arrow.up.right.square")
                }.disabled(DevelopmentTestSession.isRequested)
            }
            Text(name).font(.caption.monospaced()).textSelection(.enabled)
            Text("手动下载完整模型后，选择本地目录并重新检查。使用 Hugging Face CLI 时可用 --local-dir 保存独立文件。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }
}
