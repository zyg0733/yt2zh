import SwiftUI
import AppKit

/// Edits only a non-secret request snapshot. No discovery or inference requests.
struct ProviderConfigurationView: View {
    @Binding var configuration: ProviderServiceConfig
    @Binding var alignmentSetupPending: Bool
    @Binding var audioSetupPending: Bool
    var activeRoles: [InferenceRole] = InferenceRole.allCases
    var showsAlignment = true
    @State private var audioSetup = ManagedAudioSetupState()
    @State private var expanded = false

    var body: some View {
        Group {
            ForEach(activeRoles) { role in
                Section {

                    if ManagedAudioConfiguration.supports(role) {
                        ManagedAudioRoleEditor(role: role, configuration: $configuration,
                            setupPending: Binding(get: { role == .asr ? audioSetup.asrPending : audioSetup.ttsPending },
                                set: { audioSetup.setPending($0, for: role); publishAudioReadiness() }))
                    } else {
                        ProviderRoleEditor(role: role, configuration: $configuration)
                    }
                } header: {
                    Label(role.displayName, systemImage: roleSymbol(role))
                }
            }
            if showsAlignment {
                Section("字幕时间定位") {
                    ProviderAlignmentEditor(configuration: $configuration, setupPending: $alignmentSetupPending)
                }
            }
            DisclosureGroup("服务地址与能力声明", isExpanded: $expanded) {
                ForEach($configuration.providers) { $profile in
                    if profile.id == ManagedAudioConfiguration.providerID {
                        Label("本机语音 · 由 App 按需运行", systemImage: "waveform")
                            .font(.callout)
                        Text("识别与配音各自绑定已检查的模型目录；不使用外部服务地址或密钥。")
                            .font(.caption).foregroundStyle(.secondary)
                    } else if profile.id == ManagedAlignmentConfiguration.providerID {
                        Label("本机字幕对齐 · 由 App 按需启动", systemImage: "text.word.spacing")
                            .font(.callout)
                        Text("模型目录与校验值随任务保存；运行端口和会话凭据由 App 管理。")
                            .font(.caption).foregroundStyle(.secondary)
                    } else {
                        ProviderProfileEditor(profile: $profile)
                    }
                    Button("移除此服务") {
                        let identifier = profile.id
                        configuration.providers.removeAll { $0.id == identifier }
                    }.disabled(InferenceRole.allCases.contains { configuration.roles[$0]?.providerID == profile.id }
                        || configuration.alignment?.providerID == profile.id)
                    Divider()
                }
                Button("添加服务") {
                    configuration.providers.append(ProviderProfile(id: "provider-" + UUID().uuidString.lowercased(),
                        name: "新服务", dialect: .openAICompatible, baseURL: "", deployment: .remote,
                        discovery: .disabled))
                }.disabled(configuration.providers.count >= 16)
                Text("服务 ID 随任务保存。自定义密钥引用需要在启动 App 时由环境提供；oMLX 密钥在设置中保存，LM Studio 无需密钥。能力声明仍需实际验证。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if activeRoles.contains(where: { configuration.profile(for: $0)?.deployment == .cloud })
                || (showsAlignment && configuration.alignmentProfile?.deployment == .cloud) {
                Text(activeRoles == [.translate]
                    ? "开始翻译会向所选云端服务发送字幕文字。"
                    : (showsAlignment ? "开始处理会向所选云端服务发送对应文字、源音频或克隆参考。"
                                      : "开始处理会向所选云端服务发送字幕文字或待转写的音频。"))
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .onAppear(perform: publishAudioReadiness)
        .onChange(of: activeRoles) { _, _ in publishAudioReadiness() }
    }

    private func roleSymbol(_ role: InferenceRole) -> String {
        switch role {
        case .asr: "waveform"
        case .translate: "character.bubble"
        case .rewrite: "text.badge.minus"
        case .tts: "speaker.wave.2"
        }
    }

    private func publishAudioReadiness() {
        audioSetupPending = (activeRoles.contains(.asr) && audioSetup.asrPending)
            || (activeRoles.contains(.tts) && audioSetup.ttsPending)
    }
}

private struct ProviderAlignmentEditor: View {
    @EnvironmentObject private var store: JobStore
    @Binding var configuration: ProviderServiceConfig
    @Binding var setupPending: Bool
    @State private var choice = "none"
    @State private var modelPath = ""
    @State private var isInspecting = false
    @State private var inspectionHint: String?
    @State private var needsModelFiles = false
    @State private var inspectionID = UUID()
    @State private var inspectionTask: Task<Void, Never>?
    @State private var preservedSourceLanguage: String?
    @State private var preservedResolutionPolicy: ProviderAlignmentResolutionPolicy?
    @State private var hasPreviousAlignment = false
    @State private var showResolutionPolicy = false
    private func field(_ key: WritableKeyPath<ProviderAlignmentBinding, String>) -> Binding<String> {
        Binding(get: { configuration.alignment?[keyPath: key] ?? "" }, set: { value in
            guard var binding = configuration.alignment else { return }
            binding[keyPath: key] = value; configuration.alignment = binding
        })
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Picker("字幕时间定位服务", selection: $choice) {
                Text("未启用").tag("none")
                Text("App 内置 MLX").tag("managed")
                Text("外部 HTTP 服务").tag("external")
            }
                .accessibilityIdentifier("newJob.alignment.enabled")
            if choice == "managed" {
                Text("使用已下载的 Qwen3-ForcedAligner；首次对齐时由 App 启动本机服务，无需填写地址或 API Key。")
                    .font(.caption).foregroundStyle(.secondary)
                TextField("模型目录（留空检查本机已下载位置）", text: $modelPath)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("newJob.alignment.localModelPath")
                HStack {
                    Button("选择模型目录…", action: chooseModelDirectory)
                        .disabled(isInspecting || DevelopmentTestSession.isRequested)
                    Button(isInspecting ? "正在检查…" : "检查已下载模型") { inspectModel() }
                        .disabled(isInspecting || store.client == nil || DevelopmentTestSession.isRequested)
                        .accessibilityIdentifier("newJob.alignment.inspect")
                    if isInspecting { ProgressView().controlSize(.small) }
                }
                if configuration.alignment?.protocol == .managedMLX {
                    Label("模型文件已检查，将在任务首次对齐时加载", systemImage: "checkmark.circle")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if let inspectionHint {
                    Text(inspectionHint).font(.caption).foregroundStyle(.secondary)
                }
                if needsModelFiles { ModelDownloadHelp(name: "Qwen3-ForcedAligner-0.6B-8bit") }
                Text("文件检查不执行推理；实际对齐结果会在任务中验证。ASR 原文有错词或重复时仍需先校对。")
                    .font(.caption).foregroundStyle(.secondary)
                if configuration.alignment?.protocol == .managedMLX {
                    Text(configuration.alignment?.effectiveResolutionPolicy == .wordOrPhrase
                        ? "定位策略：允许短语定位；短语只整组高亮，并在报告中提示。"
                        : "定位策略：\((configuration.alignment?.effectiveResolutionPolicy ?? .wordGroups).displayName)")
                        .font(.caption).foregroundStyle(.secondary)
                    DisclosureGroup("对齐精度与异常处理", isExpanded: $showResolutionPolicy) {
                        Picker("时间定位策略", selection: Binding(
                            get: { configuration.alignment?.effectiveResolutionPolicy ?? .wordGroups },
                            set: { configuration.alignment?.resolutionPolicy = $0 })) {
                            ForEach(ProviderAlignmentResolutionPolicy.allCases, id: \.self) { policy in
                                Text(policy.displayName).tag(policy)
                            }
                        }.accessibilityIdentifier("newJob.alignment.resolutionPolicy")
                        Text((configuration.alignment?.effectiveResolutionPolicy ?? .wordGroups).detail)
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
            } else if choice == "external", configuration.alignment != nil {
                Picker("对齐服务", selection: field(\.providerID)) {
                    ForEach(configuration.providers.filter { $0.id != ManagedAlignmentConfiguration.providerID && $0.dialect != .managedMLXAudio }) { profile in
                        Text(profile.displayName).tag(profile.id)
                    }
                }.accessibilityIdentifier("newJob.alignment.provider")
                TextField("对齐模型 ID", text: field(\.modelID))
                    .accessibilityIdentifier("newJob.alignment.model")
                Picker("对齐接口", selection: Binding(get: { configuration.alignment?.protocol ?? .mlxAudio }, set: { value in
                    guard var binding = configuration.alignment else { return }
                    binding.protocol = value; configuration.alignment = binding
                })) {
                    ForEach(ProviderAlignmentProtocol.allCases.filter { $0 != .managedMLX }, id: \.self) { value in Text(value.displayName).tag(value) }
                }.accessibilityIdentifier("newJob.alignment.protocol")
                Text("服务需接收音频、已知正文和语言并返回完整词时间。模型已安装不代表接口已提供此能力；当前配置尚未通过实际对齐验证。")
                    .font(.caption).foregroundStyle(.secondary)
                if configuration.alignment?.protocol == .omlxKnownText || configuration.alignmentProfile?.dialect == .omlx {
                    Text("oMLX 0.7.0 的标准转写接口未提供已知正文 text 字段；此选项要求服务已扩展支持，不能仅凭模型清单判断可用。")
                        .font(.caption).foregroundStyle(.orange)
                }
            }
        }
        .onAppear {
            choice = configuration.alignment == nil ? "none" : (configuration.alignment?.protocol == .managedMLX ? "managed" : "external")
            modelPath = configuration.alignment?.localModelPath ?? ""
            preservedSourceLanguage = configuration.alignment?.sourceLanguage
            preservedResolutionPolicy = configuration.alignment?.resolutionPolicy
            hasPreviousAlignment = configuration.alignment != nil
            publishReadiness()
        }
        .onChange(of: choice) { _, value in
            cancelInspection()
            inspectionHint = nil
            if value == "none" {
                configuration.alignment = nil
                hasPreviousAlignment = false; preservedResolutionPolicy = nil
            }
            else if value == "managed", configuration.alignment?.protocol != .managedMLX { configuration.alignment = nil }
            else if value == "external", configuration.alignment == nil || configuration.alignment?.protocol == .managedMLX {
                configuration.alignment = ProviderAlignmentBinding(providerID: configuration.roles.asr.providerID,
                    modelID: "Qwen3-ForcedAligner-0.6B-8bit", protocol: .mlxAudio)
            }
            publishReadiness()
        }
        .onChange(of: modelPath) { _, value in
            if configuration.alignment?.protocol == .managedMLX,
               configuration.alignment?.localModelPath == value { return }
            cancelInspection()
            inspectionHint = nil
            if configuration.alignment?.protocol == .managedMLX,
               configuration.alignment?.localModelPath != value {
                configuration.alignment = nil
            }
            publishReadiness()
        }
        .onChange(of: configuration.alignment) { _, value in
            if let value {
                preservedSourceLanguage = value.sourceLanguage
                preservedResolutionPolicy = value.resolutionPolicy
                hasPreviousAlignment = true
            }
            publishReadiness()
        }
        .onChange(of: isInspecting) { _, _ in publishReadiness() }
        .onDisappear { cancelInspection() }
    }

    private func publishReadiness() {
        setupPending = choice == "managed" && (isInspecting || configuration.alignment?.protocol != .managedMLX)
    }

    private func cancelInspection() {
        needsModelFiles = false
        inspectionTask?.cancel(); inspectionTask = nil
        inspectionID = UUID(); isInspecting = false
    }

    private func chooseModelDirectory() {
        guard !DevelopmentTestSession.isRequested else { return }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true; panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "选择模型目录"
        panel.message = "选择已下载的 Qwen3-ForcedAligner 模型目录，不会复制或修改模型文件。"
        if panel.runModal() == .OK, let url = panel.url { modelPath = url.path }
    }

    private func inspectModel() {
        guard !DevelopmentTestSession.isRequested, !isInspecting else { return }
        cancelInspection()
        let id = inspectionID
        let path = modelPath
        let connection = store.connectionIdentity
        isInspecting = true; inspectionHint = "正在读取并校验本机模型文件…"
        inspectionTask = Task { @MainActor in
            do {
                let report = try await store.inspectAlignment(modelPath: path.isEmpty ? nil : path)
                try Task.checkCancellation()
                guard inspectionID == id, choice == "managed", connection == store.connectionIdentity,
                      modelPath == path else { return }
                if report.usable {
                    var checked = try ManagedAlignmentConfiguration.applying(report, to: configuration)
                    if configuration.alignment == nil {
                        checked.alignment?.sourceLanguage = preservedSourceLanguage
                        if hasPreviousAlignment { checked.alignment?.resolutionPolicy = preservedResolutionPolicy }
                    }
                    try checked.validate()
                    configuration = checked
                    // Keep the draft and accepted binding equal so the onChange
                    // handler cannot invalidate the just-inspected model.
                    modelPath = report.modelPath ?? path
                    inspectionHint = "已复用\(report.installationSource ?? "所选目录")中的模型。请在下方选择原声／配音的对齐范围。"
                } else {
                    if configuration.alignment?.protocol == .managedMLX { configuration.alignment = nil }
                    needsModelFiles = report.issue == "model_files"
                    inspectionHint = report.error ?? "未找到可用模型，请选择已下载的模型目录后重试。"
                }
                isInspecting = false; inspectionTask = nil
            } catch {
                guard inspectionID == id else { return }
                isInspecting = false; inspectionTask = nil
                if !RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) {
                    inspectionHint = "模型检查失败：\(error.localizedDescription)"
                }
            }
        }
    }
}

struct ProviderRoleEditor: View {
    let role: InferenceRole
    @Binding var configuration: ProviderServiceConfig
    @State private var advanced = false

    private var enabled: Binding<Bool> {
        Binding(get: { configuration.roles[role] != nil }, set: { value in
            if !value { configuration.roles[role] = nil }
            else if configuration.roles[role] == nil {
                configuration.roles[role] = ProviderRoleBinding(providerID: configuration.roles.translate.providerID,
                    modelID: configuration.roles.translate.modelID, temperature: 0.3)
            }
        })
    }
    private var binding: ProviderRoleBinding? { configuration.roles[role] }
    private var canAddMLXServe: Bool {
        role != .tts && configuration.providers.count < 16
            && !configuration.providers.contains { $0.id == ProviderProfile.localMLXServe.id || $0.dialect == .mlxServe }
    }
    private var providerSelection: Binding<String> {
        Binding(get: { binding?.providerID ?? "" }, set: { id in
            if id == ProviderProfile.localMLXServe.id && canAddMLXServe {
                configuration.providers.append(.localMLXServe)
            }
            text(\.providerID).wrappedValue = id
        })
    }
    private func text(_ field: WritableKeyPath<ProviderRoleBinding, String>) -> Binding<String> {
        Binding(get: { binding?[keyPath: field] ?? "" }, set: { value in
            guard var current = binding else { return }; current[keyPath: field] = value
            configuration.roles[role] = current
        })
    }
    private func optionalText(_ field: WritableKeyPath<ProviderRoleBinding, String?>) -> Binding<String> {
        Binding(get: { binding?[keyPath: field] ?? "" }, set: { value in
            guard var current = binding else { return }
            current[keyPath: field] = value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : value
            configuration.roles[role] = current
        })
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if role == .rewrite { Toggle("配音过长时尝试改写", isOn: enabled) }
            if binding != nil {
                Picker("服务", selection: providerSelection) {
                    Text("请选择外部服务").tag("")
                    ForEach(configuration.providers.filter { $0.id != ManagedAlignmentConfiguration.providerID
                        && $0.dialect != .managedMLXAudio && $0.capabilities.state(for: role) != .unsupported
                        && (role != .tts || $0.dialect != .mlxServe)
                        && (!ManagedAudioConfiguration.supports(role) || $0.dialect != .lmstudio) }) { profile in
                        Text(profile.name.isEmpty ? profile.dialect.displayName : profile.name).tag(profile.id)
                    }
                    if canAddMLXServe {
                        Text("MLX-Serve（本机）").tag(ProviderProfile.localMLXServe.id)
                    }
                }
                LabeledContent("模型 ID") {
                    TextField("模型 ID", text: text(\.modelID))
                        .labelsHidden().textFieldStyle(.roundedBorder)
                        .frame(maxWidth: 320)
                        .accessibilityLabel("\(role.displayName)模型 ID")
                        .accessibilityIdentifier("newJob.role.\(role.rawValue).model")
                }
                if configuration.profile(for: role)?.dialect == .mlxServe {
                    Text("先在「检查模型与内存」查看本机模型，再填写清单中的完整 ID。")
                        .font(.caption).foregroundStyle(.secondary)
                    if role == .asr,
                       let id = binding?.modelID.lowercased(),
                       ["qwen3-asr-1.7b-8bit", "mlx-community/qwen3-asr-1.7b-8bit"].contains(id),
                       let page = URL(string: "https://huggingface.co/mlx-community/Qwen3-ASR-1.7B-8bit") {
                        Link("手动下载 Qwen3-ASR 模型（Hugging Face）", destination: page)
                            .font(.caption).disabled(DevelopmentTestSession.isRequested)
                    }
                }
                if let binding, let profile = configuration.profile(for: role),
                   let page = profile.manualIndexModelPage(modelID: binding.modelID) {
                    if profile.dialect == .mlxServe && binding.modelID.caseInsensitiveCompare("index-translate-9b") == .orderedSame {
                        Link("查看社区 MLX 权重（Hugging Face）", destination: page)
                            .font(.caption).disabled(DevelopmentTestSession.isRequested)
                        Text("已验证本机 oQ4 版本。链接中的 MXFP8 量化待验证。")
                            .font(.caption).foregroundStyle(.secondary)
                    } else if profile.dialect == .mlxServe {
                        Link("查看 Index 作者模型说明（Hugging Face）", destination: page)
                            .font(.caption).disabled(DevelopmentTestSession.isRequested)
                        Text("请选择该服务可读的本机模型，Homura 在此服务的效果待验证。")
                            .font(.caption).foregroundStyle(.secondary)
                    } else {
                        Link("手动下载 GGUF 权重（Hugging Face）", destination: page)
                            .font(.caption).disabled(DevelopmentTestSession.isRequested)
                    }
                }
                DisclosureGroup("\(role.displayName)参数", isExpanded: $advanced) {
                    if role == .translate {
                        Picker("摘要输出协议", selection: Binding<ProviderContextOutput?>(get: { binding?.contextOutput }, set: { value in
                            guard var current = binding else { return }; current.contextOutput = value; configuration.roles[role] = current
                        })) {
                            Text("默认提示").tag(Optional<ProviderContextOutput>.none)
                            Text("提示 JSON").tag(Optional(ProviderContextOutput.promptJSON))
                            Text("JSON Schema").tag(Optional(ProviderContextOutput.jsonSchema))
                        }.accessibilityIdentifier("newJob.role.translate.contextOutput")
                    }
                    if role == .asr {
                        TextField("原语言（留空自动识别）", text: optionalText(\.language))
                        TextField("术语提示（方言支持时）", text: optionalText(\.prompt))
                        if configuration.profile(for: role)?.dialect != .siliconflow {
                            Picker("时间定位", selection: Binding<ProviderTimestampMode?>(
                                get: { binding?.timestampMode }, set: { value in
                                    guard var current = binding else { return }
                                    current.timestampMode = value
                                    configuration.roles[role] = current
                                })) {
                                    Text("按服务现有设置").tag(Optional<ProviderTimestampMode>.none)
                                    Text("要求完整词级时间").tag(Optional(ProviderTimestampMode.word))
                                    Text("段级估算").tag(Optional(ProviderTimestampMode.segment))
                                }
                                .accessibilityIdentifier("newJob.role.asr.timestampMode")
                            if binding?.timestampMode == .word {
                                Text("服务必须返回覆盖全文的真实词时间。Qwen3-ASR 模型名称不代表服务已提供声学对齐；缺失或不完整时会停止，不改成估算。")
                                    .foregroundStyle(.secondary)
                            } else {
                                Text("没有完整词时间时会标记估算，字幕时间仍需校对，不能视为逐词对齐。")
                                    .foregroundStyle(.secondary)
                            }
                        } else if binding?.timestampMode != nil {
                            Text("此转写方言未声明时间定位参数，请清除后继续。")
                                .foregroundStyle(.orange)
                            Button("清除时间定位要求") {
                                guard var current = binding else { return }
                                current.timestampMode = nil
                                configuration.roles[role] = current
                            }
                        }
                    }
                    if role == .tts {
                        TextField("预置音色（参考克隆时留空）", text: optionalText(\.voice))
                        if configuration.profile(for: role)?.dialect == .omlx {
                            TextField("配音语言", text: optionalText(\.language))
                        } else if binding?.language != nil {
                            Text("此方言没有独立语言参数。请清除该参数，中文由输入文字表达。")
                                .font(.caption).foregroundStyle(.orange)
                            Button("清除语言参数") { optionalText(\.language).wrappedValue = "" }
                        }
                    }
                    if role == .translate || role == .rewrite {
                        TextField("温度（0–2）", text: Binding(get: { binding?.temperature.map { String($0) } ?? "" }, set: { value in
                            guard var current = binding else { return }; current.temperature = Double(value)
                            configuration.roles[role] = current
                        }))
                        TextField("量化规格（仅本机内存估算，可留空）", text: optionalText(\.quantization))
                    }
                }.font(.caption)
            }
        }
    }
}

private struct ProviderProfileEditor: View {
    @Binding var profile: ProviderProfile
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            TextField("服务名称", text: $profile.name)
            HStack {
                Picker("协议", selection: $profile.dialect) {
                    ForEach(ProviderDialect.allCases.filter { $0 != .managedMLXAudio }, id: \.self) { value in Text(value.displayName).tag(value) }
                }
                if profile.dialect == .mlxServe {
                    Text("本机").foregroundStyle(.secondary)
                } else {
                    Picker("位置", selection: $profile.deployment) {
                        ForEach(ProviderDeployment.allCases, id: \.self) { value in Text(value.displayName).tag(value) }
                    }
                }
            }
            TextField("完整服务地址，例如 https://host/gateway/v1", text: Binding(get: { profile.baseURL }, set: {
                profile.baseURL = $0; profile.credentialEnv = nil
            }))
            TextField("密钥环境引用（不是密钥）", text: Binding(get: { profile.credentialEnv ?? "" }, set: {
                profile.credentialEnv = $0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : $0
            }))
            if profile.deployment == .remote { Toggle("允许此自建服务使用 HTTP", isOn: $profile.allowInsecureHTTP) }
            Toggle("支持文本聊天", isOn: capability(\.chat))
            Toggle("支持语音识别", isOn: capability(\.asr))
            if profile.dialect != .mlxServe {
                Toggle("支持普通配音", isOn: capability(\.tts))
                Toggle("支持参考音频克隆", isOn: capability(\.voiceClone))
            }
            Stepper("上传上限：\(min(profile.maxUploadBytes / 1024 / 1024, uploadLimitMiB)) MiB", value: Binding(
                get: { min(profile.maxUploadBytes / 1024 / 1024, uploadLimitMiB) },
                set: { profile.maxUploadBytes = $0 * 1024 * 1024 }), in: 1...uploadLimitMiB)
            Stepper("并发：\(profile.concurrency)", value: $profile.concurrency, in: 1...32)
            Text("协议上限可能更低。此页不会请求服务或查询模型。")
                .font(.caption).foregroundStyle(.secondary)
        }
        .onChange(of: profile.dialect) { _, dialect in
            profile.credentialEnv = nil
            if dialect == .mlxServe {
                let preset = ProviderProfile.localMLXServe
                profile.name = preset.name
                profile.baseURL = preset.baseURL
                profile.deployment = .local
                profile.allowInsecureHTTP = false
                profile.capabilities = preset.capabilities
                profile.discovery = preset.discovery
            } else {
                profile.capabilities = ProviderCapabilities()
                profile.discovery = .disabled
            }
            profile.maxUploadBytes = min(profile.maxUploadBytes, uploadLimitMiB * 1024 * 1024)
        }
        .onChange(of: profile.deployment) { _, value in
            if value == .cloud { profile.discovery = .disabled; profile.allowInsecureHTTP = false }
        }
    }
    private var uploadLimitMiB: Int {
        switch profile.dialect {
        case .openai, .mlxServe: 25_000_000 / (1024 * 1024)
        case .siliconflow: 50_000_000 / (1024 * 1024)
        default: 100
        }
    }
    private func capability(_ field: WritableKeyPath<ProviderCapabilities, ProviderCapabilityState>) -> Binding<Bool> {
        Binding(get: { [.declared, .verified].contains(profile.capabilities[keyPath: field]) }, set: {
            profile.capabilities[keyPath: field] = $0 ? .declared : .unsupported
        })
    }
}
