import Foundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

enum ProviderDialect: String, Codable, CaseIterable, Sendable {
    case omlx, lmstudio, openai, siliconflow
    case mlxServe = "mlx_serve"
    case openAICompatible = "openai_compatible"
    case managedMLXAudio = "managed_mlx_audio"
    case managedMLXText = "managed_mlx_text"
    var isBuiltIn: Bool { self == .managedMLXAudio || self == .managedMLXText }
    var displayName: String {
        switch self {
        case .omlx: "oMLX"
        case .lmstudio: "LM Studio"
        case .mlxServe: "MLX-Serve"
        case .openai: "OpenAI"
        case .siliconflow: "SiliconFlow"
        case .openAICompatible: "OpenAI 兼容服务"
        case .managedMLXAudio: "App 内置 MLX 音频"
        case .managedMLXText: "App 内置 MLX 文本"
        }
    }
}
enum ProviderDeployment: String, Codable, CaseIterable, Sendable {
    case local, remote, cloud
    var displayName: String {
        switch self { case .local: "本机"; case .remote: "远程自建"; case .cloud: "云端" }
    }
}
enum ProviderDiscovery: String, Codable, Sendable { case optional, disabled }
enum ProviderCapabilityState: String, Codable, CaseIterable, Sendable {
    case unknown, declared, verified, unsupported
}
enum InferenceRole: String, Codable, CaseIterable, Sendable, Identifiable {
    case asr, translate, rewrite, tts
    var id: String { rawValue }
    var displayName: String {
        switch self { case .asr: "语音识别"; case .translate: "主翻译"; case .rewrite: "时长改写"; case .tts: "中文配音" }
    }
}
struct ProviderCapabilities: Codable, Equatable, Sendable {
    var chat: ProviderCapabilityState = .unknown
    var asr: ProviderCapabilityState = .unknown
    var tts: ProviderCapabilityState = .unknown
    var voiceClone: ProviderCapabilityState = .unknown
    enum CodingKeys: String, CodingKey { case chat, asr, tts; case voiceClone = "voice_clone" }
    func state(for role: InferenceRole) -> ProviderCapabilityState {
        switch role { case .asr: asr; case .tts: tts; case .translate, .rewrite: chat }
    }
}
enum ProviderConfigurationError: Error, LocalizedError, Equatable {
    case invalid(String)
    var errorDescription: String? { if case .invalid(let message) = self { return message }; return nil }
}

enum ProviderEndpointPolicy {
    static func isLoopback(_ host: String) -> Bool {
        let host = host.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        if host == "localhost" { return true }
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        if parts.count == 4, parts.allSatisfy({ Int($0).map { 0...255 ~= $0 } ?? false }), parts[0] == "127" { return true }
        var bytes = [UInt8](repeating: 0, count: 16)
        let valid = bytes.withUnsafeMutableBytes { buffer in
            host.withCString { inet_pton(AF_INET6, $0, buffer.baseAddress) }
        }
        return valid == 1 && bytes.dropLast().allSatisfy { $0 == 0 } && bytes.last == 1
    }
    static func resolve(_ raw: String, deployment: ProviderDeployment, allowInsecureHTTP: Bool) throws -> String {
        guard !raw.isEmpty, raw.count <= 2048,
              !raw.unicodeScalars.contains(where: { CharacterSet.whitespacesAndNewlines.contains($0) || $0.value < 32 || $0.value == 127 }),
              var value = URLComponents(string: raw),
              let scheme = value.scheme, ["http", "https"].contains(scheme),
              let host = value.host, !host.isEmpty,
              value.user == nil, value.password == nil, value.query == nil, value.fragment == nil,
              value.port.map({ 1...65535 ~= $0 }) ?? true,
              !value.path.split(separator: "/").contains(where: { $0 == "." || $0 == ".." }) else {
            throw ProviderConfigurationError.invalid("请输入不含账号、查询或相对路径的完整 HTTP(S) 服务地址。")
        }
        let local = isLoopback(host)
        if deployment == .local && !local { throw ProviderConfigurationError.invalid("远程地址需要选择远程自建或云端服务。") }
        if scheme == "http" && (deployment == .cloud || (!local && !allowInsecureHTTP)) {
            throw ProviderConfigurationError.invalid("云端需要 HTTPS；远程自建 HTTP 需要显式允许。")
        }
        while value.path.hasSuffix("/") { value.path.removeLast() }
        guard let canonical = value.string else { throw ProviderConfigurationError.invalid("服务地址无效。") }
        return canonical
    }
}

struct ProviderProfile: Codable, Equatable, Sendable, Identifiable {
    var id: String
    var name: String
    var dialect: ProviderDialect
    var baseURL: String
    var deployment: ProviderDeployment = .local
    var credentialEnv: String?
    var allowInsecureHTTP = false
    var discovery: ProviderDiscovery = .optional
    var timeout = 300.0
    var connectTimeout = 10.0
    var audioTimeout = 600.0
    var maxUploadBytes = 20 * 1024 * 1024
    var concurrency = 1
    var capabilities = ProviderCapabilities()
    static let localMLXServe = Self(id: "mlx-serve", name: "MLX-Serve", dialect: .mlxServe,
        baseURL: "http://127.0.0.1:11234/v1",
        capabilities: ProviderCapabilities(chat: .declared, asr: .declared, tts: .unsupported, voiceClone: .unsupported))
    enum CodingKeys: String, CodingKey {
        case id, name, dialect, deployment, discovery, timeout, concurrency, capabilities
        case baseURL = "base_url", credentialEnv = "credential_env", allowInsecureHTTP = "allow_insecure_http"
        case connectTimeout = "connect_timeout", audioTimeout = "audio_timeout", maxUploadBytes = "max_upload_bytes"
    }
    func validate() throws {
        guard id.range(of: "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", options: .regularExpression) != nil,
              name.count <= 128, (1...100 * 1024 * 1024).contains(maxUploadBytes), (1...32).contains(concurrency),
              timeout.isFinite, timeout > 0, timeout <= 3600,
              connectTimeout.isFinite, connectTimeout > 0, connectTimeout <= 120,
              audioTimeout.isFinite, audioTimeout > 0, audioTimeout <= 7200,
              credentialEnv.map({ $0.range(of: "^[A-Z][A-Z0-9_]{0,127}$", options: .regularExpression) != nil }) ?? true else {
            throw ProviderConfigurationError.invalid("服务标识、凭据引用或请求限制无效。")
        }
        _ = try ProviderEndpointPolicy.resolve(baseURL, deployment: deployment, allowInsecureHTTP: allowInsecureHTTP)
        if dialect == .mlxServe && (deployment != .local || discovery == .disabled || maxUploadBytes > 25_000_000) {
            throw ProviderConfigurationError.invalid("MLX-Serve 使用本机服务，需要读取模型清单；单次上传上限为 25 MB。")
        }
        if id == BuiltInModels.textProfile.id || dialect == .managedMLXText {
            guard id == BuiltInModels.textProfile.id, dialect == .managedMLXText,
                  baseURL == ManagedAudioConfiguration.logicalBaseURL, deployment == .local,
                  credentialEnv == nil, discovery == .disabled, !allowInsecureHTTP, concurrency == 1,
                  capabilities == BuiltInModels.textProfile.capabilities else {
                throw ProviderConfigurationError.invalid("内置文本模型使用 App 的本机执行环境。")
            }
        }
        if id == ManagedAudioConfiguration.providerID || dialect == .managedMLXAudio {
            guard id == ManagedAudioConfiguration.providerID, dialect == .managedMLXAudio,
                  baseURL == ManagedAudioConfiguration.logicalBaseURL, deployment == .local,
                  credentialEnv == nil, discovery == .disabled, !allowInsecureHTTP,
                  concurrency == 1, maxUploadBytes == 100 * 1024 * 1024,
                  capabilities == ManagedAudioConfiguration.capabilities else {
                throw ProviderConfigurationError.invalid("App 内置音频使用固定的本机配置，无需服务地址或 API Key。")
            }
        }
    }
    var displayName: String { name.isEmpty ? dialect.displayName : name }
    func manualIndexModelPage(modelID: String) -> URL? {
        guard deployment == .local else { return nil }
        let repo: String
        switch (dialect, modelID.lowercased()) {
        case (.lmstudio, "index-translate-9b"): repo = "IndexTeam/Index-Translate-9B-GGUF"
        case (.lmstudio, "index-homura-9b"): repo = "IndexTeam/Index-Homura-9B-GGUF"
        case (.mlxServe, "index-translate-9b"): repo = "mlx-community/Index-Translate-9B-MLX-mxfp8"
        case (.mlxServe, "index-homura-9b"): repo = "IndexTeam/Index-Homura-9B"
        default: return nil
        }
        return URL(string: "https://huggingface.co/\(repo)")
    }
}

enum ProviderContextOutput: String, Codable, CaseIterable, Sendable {
    case promptJSON = "prompt_json", jsonSchema = "json_schema"
}
enum ProviderTimestampMode: String, Codable, CaseIterable, Sendable {
    case word, segment
}
enum ProviderAlignmentProtocol: String, Codable, CaseIterable, Sendable {
    case mlxAudio = "mlx_audio", omlxKnownText = "omlx_known_text", managedMLX = "managed_mlx"
    var displayName: String {
        switch self {
        case .mlxAudio: "MLX Audio 已知文本接口"
        case .omlxKnownText: "oMLX 已知文本扩展"
        case .managedMLX: "App 内置 MLX 对齐"
        }
    }
}
enum ForcedAlignmentMode: String, Codable, CaseIterable, Sendable {
    case dubbed, sourceAndDubbed = "source_and_dubbed"
    var displayName: String {
        switch self { case .dubbed: "仅最终配音"; case .sourceAndDubbed: "原声与最终配音" }
    }
}
enum ProviderAlignmentResolutionPolicy: String, Codable, CaseIterable, Sendable {
    case strictWords = "strict_words", wordGroups = "word_groups", wordOrPhrase = "word_or_phrase"
    var displayName: String {
        switch self {
        case .strictWords: "独立词，缺失时暂停"
        case .wordGroups: "相邻词组，缺失时暂停"
        case .wordOrPhrase: "允许短语定位（推荐）"
        }
    }
    var detail: String {
        switch self {
        case .strictWords: "每个发声词都需有独立的正时长定位。缺失时保留原响应并暂停。"
        case .wordGroups: "可接受相邻词共享一个已观察时间段；组内不分配独立时间，无法定位时暂停。"
        case .wordOrPhrase: "部分词缺少时间时允许按短语显示，并在报告中记录警告。短语只整组高亮，不表示组内每个词都有独立时间。"
        }
    }
}
struct ProviderAlignmentBinding: Codable, Equatable, Sendable {
    var providerID: String
    var modelID: String
    var `protocol`: ProviderAlignmentProtocol = .mlxAudio
    var localModelPath: String? = nil
    var localModelSHA256: String? = nil
    var sourceLanguage: String? = nil
    var resolutionPolicy: ProviderAlignmentResolutionPolicy? = nil
    var effectiveResolutionPolicy: ProviderAlignmentResolutionPolicy { resolutionPolicy ?? .wordGroups }
    enum CodingKeys: String, CodingKey {
        case providerID = "provider_id", modelID = "model_id", `protocol`
        case localModelPath = "local_model_path", localModelSHA256 = "local_model_sha256"
        case sourceLanguage = "source_language"
        case resolutionPolicy = "resolution_policy"
    }
    func validate() throws {
        guard [(providerID, 64), (modelID, 256)].allSatisfy({ value, limit in
            !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && value.count <= limit
                && !value.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 })
        }) else { throw ProviderConfigurationError.invalid("对齐服务或模型标识无效。") }
        if let sourceLanguage {
            guard !sourceLanguage.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  sourceLanguage.count <= 32,
                  !sourceLanguage.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }) else {
                throw ProviderConfigurationError.invalid("原文对齐语言无效。")
            }
        }
        if self.protocol == .managedMLX {
            guard providerID == ManagedAlignmentConfiguration.providerID,
                  modelID == ManagedAlignmentConfiguration.modelID,
                  ManagedAlignmentConfiguration.validModelPath(localModelPath),
                  ManagedAlignmentConfiguration.validDigest(localModelSHA256) else {
                throw ProviderConfigurationError.invalid("本机对齐模型尚未检查，或模型目录及校验值无效。请重新检查已下载模型。")
            }
        } else {
            guard localModelPath == nil && localModelSHA256 == nil else {
                throw ProviderConfigurationError.invalid("本地模型目录和校验值仅用于 App 内置 MLX 对齐。")
            }
            guard resolutionPolicy == nil else {
                throw ProviderConfigurationError.invalid("定位粒度策略仅用于 App 内置 MLX 对齐，不能作为外部服务的标准能力。")
            }
            guard providerID != ManagedAlignmentConfiguration.providerID else {
                throw ProviderConfigurationError.invalid("本机字幕对齐配置必须使用 App 内置 MLX 协议。")
            }
        }
    }
}
struct ProviderRoleBinding: Codable, Equatable, Sendable {
    var providerID: String
    var modelID: String
    var language: String?
    var prompt: String?
    var voice: String?
    var temperature: Double?
    var maxTokens = 4096
    var quantization: String?
    var contextOutput: ProviderContextOutput? = nil
    var timestampMode: ProviderTimestampMode? = nil
    var localModelPath: String? = nil
    var localModelSHA256: String? = nil
    enum CodingKeys: String, CodingKey {
        case language, prompt, voice, temperature, quantization
        case providerID = "provider_id", modelID = "model_id", maxTokens = "max_tokens"
        case contextOutput = "context_output"
        case timestampMode = "timestamp_mode"
        case localModelPath = "local_model_path", localModelSHA256 = "local_model_sha256"
    }
    func validate() throws {
        let ids = [(providerID, 64), (modelID, 256)] + [(language, 32), (voice, 256), (quantization, 16)].compactMap { value, limit in value.map { ($0, limit) } }
        guard ids.allSatisfy({ value, limit in
            !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && value.count <= limit
                && !value.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 })
        }), prompt.map({ $0.count <= 4096 }) ?? true,
              temperature.map({ $0.isFinite && (0...2).contains($0) }) ?? true,
              (1...65536).contains(maxTokens) else { throw ProviderConfigurationError.invalid("角色模型或生成参数无效。") }
        if localModelPath != nil || localModelSHA256 != nil {
            guard ManagedAlignmentConfiguration.validModelPath(localModelPath),
                  ManagedAlignmentConfiguration.validDigest(localModelSHA256) else {
                throw ProviderConfigurationError.invalid("本机模型目录与校验值必须完整有效，请重新检查模型。")
            }
        }
    }
}

struct ProviderRoles: Codable, Equatable, Sendable {
    var asr: ProviderRoleBinding
    var translate: ProviderRoleBinding
    var rewrite: ProviderRoleBinding?
    var tts: ProviderRoleBinding
    subscript(_ role: InferenceRole) -> ProviderRoleBinding? {
        get { switch role { case .asr: asr; case .translate: translate; case .rewrite: rewrite; case .tts: tts } }
        set {
            switch role {
            case .asr: if let newValue { asr = newValue }
            case .translate: if let newValue { translate = newValue }
            case .rewrite: rewrite = newValue
            case .tts: if let newValue { tts = newValue }
            }
        }
    }
    enum CodingKeys: String, CodingKey { case asr, translate, rewrite, tts }
    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(asr, forKey: .asr); try container.encode(translate, forKey: .translate)
        if let rewrite { try container.encode(rewrite, forKey: .rewrite) } else { try container.encodeNil(forKey: .rewrite) }
        try container.encode(tts, forKey: .tts)
    }
}

struct ProviderServiceConfig: Codable, Equatable, Sendable {
    var schemaVersion = 1
    var providers: [ProviderProfile]
    var roles: ProviderRoles
    var alignment: ProviderAlignmentBinding? = nil
    enum CodingKeys: String, CodingKey { case providers, roles, alignment; case schemaVersion = "schema_version" }
    func profile(for role: InferenceRole) -> ProviderProfile? {
        guard let binding = roles[role] else { return nil }
        return providers.first { $0.id == binding.providerID }
    }
    var alignmentProfile: ProviderProfile? { providers.first { $0.id == alignment?.providerID } }
    var hasCloudProviders: Bool {
        InferenceRole.allCases.contains { profile(for: $0)?.deployment == .cloud }
            || alignmentProfile?.deployment == .cloud
    }
    var usesOnlyLoopbackProviders: Bool { InferenceRole.allCases.allSatisfy { role in
        guard let profile = profile(for: role) else { return role == .rewrite }
        return URLComponents(string: profile.baseURL)?.host.map(ProviderEndpointPolicy.isLoopback) ?? false
    } && (alignment == nil || alignmentProfile.map { profile in
        URLComponents(string: profile.baseURL)?.host.map(ProviderEndpointPolicy.isLoopback) ?? false
    } == true) }
    func validate(cloneVoice: Bool? = nil) throws {
        guard schemaVersion == 1, (1...16).contains(providers.count), Set(providers.map(\.id)).count == providers.count else {
            throw ProviderConfigurationError.invalid("服务配置版本或服务列表无效。")
        }
        for profile in providers { try profile.validate() }
        if let alignment {
            try alignment.validate()
            guard let profile = alignmentProfile else { throw ProviderConfigurationError.invalid("对齐能力引用了不存在的服务。") }
            guard [.omlx, .openAICompatible].contains(profile.dialect) else {
                throw ProviderConfigurationError.invalid("已知文本对齐需要 oMLX 扩展或显式兼容服务，不能作为所选厂商的标准接口。")
            }
            if alignment.protocol == .managedMLX {
                guard profile.id == ManagedAlignmentConfiguration.providerID,
                      profile.dialect == .openAICompatible, profile.deployment == .local,
                      profile.baseURL == ManagedAlignmentConfiguration.logicalBaseURL,
                      profile.credentialEnv == nil, profile.discovery == .disabled,
                      !profile.allowInsecureHTTP,
                      !InferenceRole.allCases.contains(where: { roles[$0]?.providerID == profile.id }) else {
                    throw ProviderConfigurationError.invalid("App 内置对齐需要独立的本机配置，不能修改其地址、绑定密钥或供其他推理角色使用。")
                }
            }
        }
        for role in InferenceRole.allCases {
            guard let binding = roles[role] else { if role == .rewrite { continue }; throw ProviderConfigurationError.invalid("四角色配置缺失。") }
            try binding.validate()
            if role != .translate && binding.contextOutput != nil { throw ProviderConfigurationError.invalid("摘要输出协议仅用于主翻译。") }
            if role != .asr && binding.timestampMode != nil { throw ProviderConfigurationError.invalid("时间定位模式仅用于语音识别。") }
            guard let profile = profile(for: role) else { throw ProviderConfigurationError.invalid("角色引用了不存在的服务。") }
            if profile.dialect == .mlxServe && (role == .tts || binding.modelID == "mlx-serve" || binding.modelID.contains("@") || binding.modelID.hasPrefix("/")) {
                throw ProviderConfigurationError.invalid("MLX-Serve 的识别与文本角色须使用清单中的本机模型 ID。配音请选择独立服务。")
            }
            if profile.dialect == .managedMLXAudio {
                try ManagedAudioConfiguration.validate(binding, for: role)
            } else if profile.dialect == .managedMLXText {
                try BuiltInModels.validateText(binding, role: role)
            } else if binding.localModelPath != nil || binding.localModelSHA256 != nil {
                throw ProviderConfigurationError.invalid("本机模型目录与校验值只能用于 App 内置模型，不能发送给外部服务。")
            }
            guard profile.id != ManagedAlignmentConfiguration.providerID else {
                throw ProviderConfigurationError.invalid("本机字幕对齐配置仅用于 App 内置对齐，不能供识别、翻译或配音角色使用。")
            }
            guard profile.capabilities.state(for: role) != .unsupported else { throw ProviderConfigurationError.invalid("所选服务声明不支持该角色。") }
            if profile.dialect == .lmstudio && [.asr, .tts].contains(role) { throw ProviderConfigurationError.invalid("LM Studio 文本服务不能执行识别或配音。") }
            if role != .asr && binding.prompt != nil { throw ProviderConfigurationError.invalid("术语提示仅用于语音识别。") }
            if role == .asr && profile.dialect == .siliconflow && (binding.language != nil || binding.prompt != nil) {
                throw ProviderConfigurationError.invalid("SiliconFlow 转写方言未声明语言或术语提示参数。")
            }
            if role == .asr && profile.dialect == .siliconflow && binding.timestampMode != nil {
                throw ProviderConfigurationError.invalid("SiliconFlow 转写方言未声明词级或段级时间参数。")
            }
            if role == .tts && [.openai, .openAICompatible, .siliconflow].contains(profile.dialect) && binding.language != nil {
                throw ProviderConfigurationError.invalid("该配音方言没有独立语言参数，请通过输入文字表达语言。")
            }
            if role == .tts && cloneVoice == false && [.openai, .openAICompatible, .siliconflow].contains(profile.dialect) && binding.voice == nil {
                throw ProviderConfigurationError.invalid("普通云端配音需要显式选择预置音色。")
            }
        }
        if cloneVoice == true, let profile = profile(for: .tts) {
            guard [.declared, .verified].contains(profile.capabilities.voiceClone), [.omlx, .siliconflow, .managedMLXAudio].contains(profile.dialect) else {
                throw ProviderConfigurationError.invalid("保留音色需要服务明确支持参考音频克隆。")
            }
            if roles.tts.voice != nil { throw ProviderConfigurationError.invalid("参考克隆与预置音色不能同时选择。") }
        }
        if cloneVoice == false, profile(for: .tts)?.dialect == .managedMLXAudio {
            throw ProviderConfigurationError.invalid("内置 Base 配音需要开启保留音色并提供参考音频；普通配音请选择支持预置音色的外部服务。")
        }
    }
    func canonicalized() throws -> Self {
        var copy = self
        for index in copy.providers.indices {
            let value = copy.providers[index]
            copy.providers[index].baseURL = try ProviderEndpointPolicy.resolve(value.baseURL, deployment: value.deployment, allowInsecureHTTP: value.allowInsecureHTTP)
        }
        try copy.validate()
        return copy
    }
    static let localDual = ProviderServiceConfig(providers: [
        ProviderProfile(id: "audio", name: "oMLX", dialect: .omlx, baseURL: "http://localhost:8000/v1", credentialEnv: "OMLX_API_KEY",
                        maxUploadBytes: 100 * 1024 * 1024,
                        capabilities: ProviderCapabilities(asr: .declared, tts: .declared, voiceClone: .declared)),
        ProviderProfile(id: "text", name: "LM Studio", dialect: .lmstudio, baseURL: "http://localhost:1234/v1", credentialEnv: "LMSTUDIO_API_KEY",
                        capabilities: ProviderCapabilities(chat: .declared))
    ], roles: ProviderRoles(
        asr: ProviderRoleBinding(providerID: "audio", modelID: "Qwen3-ASR-1.7B-8bit"),
        translate: ProviderRoleBinding(providerID: "text", modelID: "index-translate-9b", temperature: 0, quantization: "Q4_K_S", contextOutput: .jsonSchema),
        rewrite: ProviderRoleBinding(providerID: "text", modelID: "index-homura-9b", temperature: 0.3, quantization: "Q4_K_S"),
        tts: ProviderRoleBinding(providerID: "audio", modelID: "Qwen3-TTS-12Hz-1.7B-Base-8bit", language: "zh", temperature: 0.3)
    ))
}

struct ProviderFieldKey: CodingKey {
    var stringValue: String
    var intValue: Int? { nil }
    init?(stringValue: String) { self.stringValue = stringValue }
    init?(intValue: Int) { return nil }
}
private func rejectUnknownProviderFields(_ decoder: Decoder, allowed: Set<String>) throws {
    let fields = try decoder.container(keyedBy: ProviderFieldKey.self).allKeys.map(\.stringValue)
    guard Set(fields).isSubset(of: allowed) else {
        throw DecodingError.dataCorrupted(.init(codingPath: decoder.codingPath, debugDescription: "服务配置包含不支持的字段。"))
    }
}
extension ProviderServiceConfig {
    init(from decoder: Decoder) throws {
        try rejectUnknownProviderFields(decoder, allowed: ["schema_version", "providers", "roles", "alignment"])
        let values = try decoder.container(keyedBy: CodingKeys.self)
        schemaVersion = try values.decode(Int.self, forKey: .schemaVersion)
        providers = try values.decode([ProviderProfile].self, forKey: .providers)
        roles = try values.decode(ProviderRoles.self, forKey: .roles)
        alignment = try values.decodeIfPresent(ProviderAlignmentBinding.self, forKey: .alignment)
        try validate()
    }
}
extension ProviderAlignmentBinding {
    init(from decoder: Decoder) throws {
        try rejectUnknownProviderFields(decoder, allowed: ["provider_id", "model_id", "protocol", "local_model_path", "local_model_sha256", "source_language", "resolution_policy"])
        let values = try decoder.container(keyedBy: CodingKeys.self)
        providerID = try values.decode(String.self, forKey: .providerID)
        modelID = try values.decode(String.self, forKey: .modelID)
        self.protocol = try values.decodeIfPresent(ProviderAlignmentProtocol.self, forKey: .protocol) ?? .mlxAudio
        localModelPath = try values.decodeIfPresent(String.self, forKey: .localModelPath)
        localModelSHA256 = try values.decodeIfPresent(String.self, forKey: .localModelSHA256)
        sourceLanguage = try values.decodeIfPresent(String.self, forKey: .sourceLanguage)
        resolutionPolicy = try values.decodeIfPresent(ProviderAlignmentResolutionPolicy.self, forKey: .resolutionPolicy)
        try validate()
    }
}
extension ProviderRoles {
    init(from decoder: Decoder) throws {
        try rejectUnknownProviderFields(decoder, allowed: ["asr", "translate", "rewrite", "tts"])
        let values = try decoder.container(keyedBy: CodingKeys.self)
        guard values.contains(.rewrite) else { throw ProviderConfigurationError.invalid("服务配置需要显式声明时长改写，关闭时填写 null。") }
        asr = try values.decode(ProviderRoleBinding.self, forKey: .asr)
        translate = try values.decode(ProviderRoleBinding.self, forKey: .translate)
        rewrite = try values.decodeIfPresent(ProviderRoleBinding.self, forKey: .rewrite)
        tts = try values.decode(ProviderRoleBinding.self, forKey: .tts)
    }
}
extension ProviderProfile {
    init(from decoder: Decoder) throws {
        try rejectUnknownProviderFields(decoder, allowed: ["id", "name", "dialect", "base_url", "deployment", "credential_env", "allow_insecure_http", "discovery", "timeout", "connect_timeout", "audio_timeout", "max_upload_bytes", "concurrency", "capabilities"])
        let values = try decoder.container(keyedBy: CodingKeys.self)
        id = try values.decode(String.self, forKey: .id); name = try values.decodeIfPresent(String.self, forKey: .name) ?? ""
        dialect = try values.decode(ProviderDialect.self, forKey: .dialect); baseURL = try values.decode(String.self, forKey: .baseURL)
        deployment = try values.decodeIfPresent(ProviderDeployment.self, forKey: .deployment) ?? .local
        credentialEnv = try values.decodeIfPresent(String.self, forKey: .credentialEnv)
        allowInsecureHTTP = try values.decodeIfPresent(Bool.self, forKey: .allowInsecureHTTP) ?? false
        discovery = try values.decodeIfPresent(ProviderDiscovery.self, forKey: .discovery) ?? .optional
        timeout = try values.decodeIfPresent(Double.self, forKey: .timeout) ?? 300
        connectTimeout = try values.decodeIfPresent(Double.self, forKey: .connectTimeout) ?? 10
        audioTimeout = try values.decodeIfPresent(Double.self, forKey: .audioTimeout) ?? 600
        maxUploadBytes = try values.decodeIfPresent(Int.self, forKey: .maxUploadBytes) ?? 20 * 1024 * 1024
        concurrency = try values.decodeIfPresent(Int.self, forKey: .concurrency) ?? 1
        capabilities = try values.decodeIfPresent(ProviderCapabilities.self, forKey: .capabilities) ?? ProviderCapabilities()
        try validate()
    }
}
extension ProviderRoleBinding {
    init(from decoder: Decoder) throws {
        try rejectUnknownProviderFields(decoder, allowed: ["provider_id", "model_id", "language", "prompt", "voice", "temperature", "max_tokens", "quantization", "context_output", "timestamp_mode", "local_model_path", "local_model_sha256"])
        let values = try decoder.container(keyedBy: CodingKeys.self)
        providerID = try values.decode(String.self, forKey: .providerID); modelID = try values.decode(String.self, forKey: .modelID)
        language = try values.decodeIfPresent(String.self, forKey: .language); prompt = try values.decodeIfPresent(String.self, forKey: .prompt)
        voice = try values.decodeIfPresent(String.self, forKey: .voice); temperature = try values.decodeIfPresent(Double.self, forKey: .temperature)
        maxTokens = try values.decodeIfPresent(Int.self, forKey: .maxTokens) ?? 4096
        quantization = try values.decodeIfPresent(String.self, forKey: .quantization)
        contextOutput = try values.decodeIfPresent(ProviderContextOutput.self, forKey: .contextOutput)
        timestampMode = try values.decodeIfPresent(ProviderTimestampMode.self, forKey: .timestampMode)
        localModelPath = try values.decodeIfPresent(String.self, forKey: .localModelPath)
        localModelSHA256 = try values.decodeIfPresent(String.self, forKey: .localModelSHA256)
        try validate()
    }
}

extension ProviderCapabilities {
    init(from decoder: Decoder) throws {
        try rejectUnknownProviderFields(decoder, allowed: ["chat", "asr", "tts", "voice_clone"])
        let values = try decoder.container(keyedBy: CodingKeys.self)
        chat = try values.decodeIfPresent(ProviderCapabilityState.self, forKey: .chat) ?? .unknown
        asr = try values.decodeIfPresent(ProviderCapabilityState.self, forKey: .asr) ?? .unknown
        tts = try values.decodeIfPresent(ProviderCapabilityState.self, forKey: .tts) ?? .unknown
        voiceClone = try values.decodeIfPresent(ProviderCapabilityState.self, forKey: .voiceClone) ?? .unknown
    }
}
