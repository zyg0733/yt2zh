import Foundation

/// The task keeps a stable local identity, never a worker's port or token.
enum ManagedAudioConfiguration {
    static let providerID = "local-audio"
    static let logicalBaseURL = "http://127.0.0.1/v1"
    static let capabilities = ProviderCapabilities(chat: .unsupported, asr: .declared,
        tts: .declared, voiceClone: .declared)
    static func supports(_ role: InferenceRole) -> Bool { role == .asr || role == .tts }
    static func modelID(for role: InferenceRole) -> String? {
        switch role { case .asr: "qwen3-asr"; case .tts: "qwen3-tts-base"; default: nil }
    }
    static var profile: ProviderProfile {
        ProviderProfile(id: providerID, name: "本机语音", dialect: .managedMLXAudio,
            baseURL: logicalBaseURL, deployment: .local, discovery: .disabled,
            audioTimeout: 600, maxUploadBytes: 100 * 1024 * 1024, concurrency: 1,
            capabilities: capabilities)
    }
    static func validate(_ binding: ProviderRoleBinding, for role: InferenceRole) throws {
        try binding.validate()
        guard supports(role), binding.providerID == providerID, binding.modelID == modelID(for: role),
              ManagedAlignmentConfiguration.validModelPath(binding.localModelPath),
              ManagedAlignmentConfiguration.validDigest(binding.localModelSHA256), binding.quantization == nil else {
            throw ProviderConfigurationError.invalid("App 内置音频仅用于已检查的语音识别或音色克隆模型。")
        }
        if role == .asr && binding.timestampMode == .word {
            throw ProviderConfigurationError.invalid("内置语音识别不提供独立词时间。请明确清除词级要求，并使用字幕时间定位能力。")
        }
        if binding.voice != nil {
            throw ProviderConfigurationError.invalid("内置音频不接受预置音色；Base 配音需要参考音频克隆，请清除预置音色。")
        }
    }
    static func applying(_ report: ManagedAudioInspection, for role: InferenceRole,
                         to configuration: ProviderServiceConfig) throws -> ProviderServiceConfig {
        guard supports(role), report.role == role, report.usable,
              let path = report.modelPath, let hash = report.modelSHA256,
              let model = modelID(for: role), var binding = configuration.roles[role] else {
            throw ProviderConfigurationError.invalid(report.error ?? "本机音频模型尚未检查，或返回的能力不匹配。")
        }
        var result = configuration
        guard ![InferenceRole.translate, .rewrite].contains(where: { configuration.roles[$0]?.providerID == providerID }),
              configuration.alignment?.providerID != providerID else {
            throw ProviderConfigurationError.invalid("本机音频配置不能供文本或字幕时间定位使用。")
        }
        if let index = result.providers.firstIndex(where: { $0.id == providerID }) {
            result.providers[index] = profile
        } else {
            guard result.providers.count < 16 else {
                throw ProviderConfigurationError.invalid("服务数量已达上限，请先移除一个未使用的服务。")
            }
            result.providers.append(profile)
        }
        let previouslyManaged = configuration.profile(for: role)?.dialect == .managedMLXAudio
        binding.providerID = providerID; binding.modelID = model
        binding.localModelPath = path; binding.localModelSHA256 = hash
        binding.contextOutput = nil; binding.quantization = nil
        if !previouslyManaged {
            binding.maxTokens = role == .asr ? 16384 : 4096
            if role == .tts {
                binding.language = binding.language ?? "zh"
                binding.temperature = binding.temperature ?? 0.3
            }
        }
        // Explicit word-time requirements and preset voices are never erased
        // while changing execution. The UI asks the user to clear them first.
        result.roles[role] = binding
        try profile.validate()
        try validate(binding, for: role)
        return result
    }
}

struct ManagedAudioInspectionRequest: Encodable, Sendable {
    var role: InferenceRole
    var modelPath: String?
    enum CodingKeys: String, CodingKey { case role; case modelPath = "model_path" }
}

struct ManagedAudioInspection: Decodable, Equatable, Sendable {
    let role: InferenceRole
    let available: Bool
    let modelPath: String?
    let modelID: String?
    let modelSHA256: String?
    let capabilities: ProviderCapabilities?
    let error: String?
    var issue: String? = nil
    var installationSource: String? = nil
    enum CodingKeys: String, CodingKey {
        case issue, installationSource = "installation_source"
        case role, available, capabilities, error
        case modelPath = "model_path", modelID = "model_id", modelSHA256 = "model_sha256"
    }
    var usable: Bool {
        guard ManagedAudioConfiguration.supports(role), available,
              modelID == ManagedAudioConfiguration.modelID(for: role),
              ManagedAlignmentConfiguration.validModelPath(modelPath),
              ManagedAlignmentConfiguration.validDigest(modelSHA256),
              error?.isEmpty ?? true, let capabilities else { return false }
        let values = [capabilities.chat, capabilities.asr, capabilities.tts, capabilities.voiceClone]
        guard !values.contains(.verified), capabilities.state(for: role) == .declared else { return false }
        return role != .tts || capabilities.voiceClone == .declared
    }
}

/// A new task starts with explicit, unconfigured built-in choices. Selecting an
/// external service is the only way to stop requiring that role's inspection.
struct ManagedAudioSetupState: Equatable {
    var asrPending = true
    var ttsPending = true
    var isPending: Bool { asrPending || ttsPending }
    mutating func setPending(_ value: Bool, for role: InferenceRole) {
        if role == .asr { asrPending = value }
        else if role == .tts { ttsPending = value }
    }
}
