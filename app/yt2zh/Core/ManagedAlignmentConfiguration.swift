import Foundation

/// Stable task configuration. The worker's ephemeral endpoint and token never
/// enter a saved request or its generation identity.
enum ManagedAlignmentConfiguration {
    static let providerID = "local-alignment"
    static let modelID = "qwen3-forcedaligner-0.6b"
    static let logicalBaseURL = "http://127.0.0.1/v1"

    static func validModelPath(_ value: String?) -> Bool {
        guard let value, value.hasPrefix("/"), value != "/", value.count <= 4096,
              !value.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }),
              !value.split(separator: "/").contains(where: { $0 == "." || $0 == ".." }) else { return false }
        return true
    }
    static func validDigest(_ value: String?) -> Bool {
        value?.range(of: "^[a-f0-9]{64}$", options: .regularExpression) != nil
    }
    static var profile: ProviderProfile {
        ProviderProfile(id: providerID, name: "本机字幕对齐", dialect: .openAICompatible,
            baseURL: logicalBaseURL, deployment: .local, discovery: .disabled,
            audioTimeout: 600, maxUploadBytes: 16 * 1024 * 1024, concurrency: 1)
    }
    static func applying(_ report: ManagedAlignmentInspection, to configuration: ProviderServiceConfig) throws -> ProviderServiceConfig {
        let result = try bindingDraft(report, to: configuration)
        try result.validate()
        return result
    }

    static func bindingDraft(_ report: ManagedAlignmentInspection, to configuration: ProviderServiceConfig) throws -> ProviderServiceConfig {
        guard report.usable, let path = report.modelPath, let digest = report.modelSHA256 else {
            throw ProviderConfigurationError.invalid(report.error ?? "本机对齐模型不可用，请检查已下载的模型目录。")
        }
        var result = configuration
        if let index = result.providers.firstIndex(where: { $0.id == providerID }) {
            guard !InferenceRole.allCases.contains(where: { result.roles[$0]?.providerID == providerID }) else {
                throw ProviderConfigurationError.invalid("本机对齐配置已被其他推理角色占用，请先改回对应的服务。")
            }
            result.providers[index] = profile
        } else {
            guard result.providers.count < 16 else {
                throw ProviderConfigurationError.invalid("服务数量已达上限，请先移除一个未使用的服务。")
            }
            result.providers.append(profile)
        }
        let resolutionPolicy: ProviderAlignmentResolutionPolicy?
        if let previous = configuration.alignment { resolutionPolicy = previous.resolutionPolicy }
        else { resolutionPolicy = .wordOrPhrase }
        result.alignment = ProviderAlignmentBinding(providerID: providerID, modelID: modelID,
            protocol: .managedMLX, localModelPath: path, localModelSHA256: digest,
            sourceLanguage: configuration.alignment?.sourceLanguage, resolutionPolicy: resolutionPolicy)
        try result.alignment?.validate()
        return result
    }
}

struct ManagedAlignmentInspectionRequest: Encodable, Sendable {
    var modelPath: String?
    enum CodingKeys: String, CodingKey { case modelPath = "model_path" }
}

/// Read-only file inspection does not load a model or perform inference.
struct ManagedAlignmentInspection: Decodable, Equatable, Sendable {
    let available: Bool
    let modelPath: String?
    let modelID: String?
    let modelSHA256: String?
    let error: String?
    var issue: String? = nil
    var installationSource: String? = nil
    enum CodingKeys: String, CodingKey {
        case issue, installationSource = "installation_source"
        case available, error
        case modelPath = "model_path", modelID = "model_id", modelSHA256 = "model_sha256"
    }
    var usable: Bool {
        available && modelID == ManagedAlignmentConfiguration.modelID
            && ManagedAlignmentConfiguration.validModelPath(modelPath)
            && ManagedAlignmentConfiguration.validDigest(modelSHA256)
            && (error?.isEmpty ?? true)
    }
}
