import Foundation

// V5 additions are isolated from frozen V1–V4 payloads. All response structs
// are Sendable; uncertain remote capabilities use Optional, never false defaults.
enum JobPriority: String, Codable, Sendable, CaseIterable, Identifiable {
    case low, normal, high
    var id: String { rawValue }
    var displayName: String {
        switch self { case .low: return "低"; case .normal: return "普通"; case .high: return "高" }
    }
}

struct RuntimeMemoryBudget: Codable, Sendable, Equatable {
    var possible: Bool
    var requiredGB: Double
    var capacityGB: Double?
    var source: String
    enum CodingKeys: String, CodingKey {
        case possible, source
        case requiredGB = "required_gb", capacityGB = "capacity_gb"
    }
}

struct RuntimeCapabilities: Codable, Sendable {
    struct Operation: Codable, Sendable {
        var advertised: Bool?
        var verified: Bool
        var executable: Bool
    }
    struct Residency: Codable, Sendable {
        struct Model: Codable, Sendable { var model: String; var loaded: Bool? }
        var truth: String
        var status: String
        var models: [Model]
    }
    struct Service: Codable, Sendable {
        var schemaStatus: String
        var inventoryStatus: String
        var inventoryCount: Int?
        var inventoryModels: [String]?
        var operations: [String: Operation]
        var residency: Residency
        var message: String
        enum CodingKeys: String, CodingKey {
            case operations, residency, message
            case schemaStatus = "schema_status", inventoryStatus = "inventory_status"
            case inventoryCount = "inventory_count", inventoryModels = "inventory_models"
        }
    }
    var readOnly: Bool
    var schemaStatus: String
    var inventoryStatus: String
    var inventoryCount: Int?
    var operations: [String: Operation]
    var residency: Residency
    var message: String
    var services: [String: Service]? = nil
    enum CodingKeys: String, CodingKey {
        case operations, residency, message, services
        case readOnly = "read_only", schemaStatus = "schema_status"
        case inventoryStatus = "inventory_status", inventoryCount = "inventory_count"
    }
}

struct LocalModelCandidate: Codable, Sendable, Identifiable {
    var name: String
    var origin: String
    var path: String
    var id: String { path }
}

struct JobMetrics: Codable, Sendable {
    struct ETA: Codable, Sendable {
        var status: String
        var queueIncluded: Bool
        var remainingSeconds: Double?
        var lowerSeconds: Double?
        var upperSeconds: Double?
        var uncalibratedStages: [String]
        enum CodingKeys: String, CodingKey {
            case status
            case queueIncluded = "queue_included", remainingSeconds = "remaining_seconds"
            case lowerSeconds = "lower_seconds", upperSeconds = "upper_seconds"
            case uncalibratedStages = "uncalibrated_stages"
        }
    }
    struct NativeModelRun: Codable, Identifiable, Sendable {
        var role: InferenceRole
        var modelID: String
        var weightsSHA256: String
        var requests: Int
        var responses: Int
        var failed: Int
        var unresolved: Int
        var measuredRequests: Int
        var elapsedMS: Double
        var promptTokens: Int
        var generatedTokens: Int
        var cachedTokens: Int
        var workerPeakBytes: UInt64?
        var firstTokenSamples: Int
        var firstTokenTotalMS: Double
        var id: String { role.rawValue + "/" + modelID + "/" + weightsSHA256 }
        enum CodingKeys: String, CodingKey {
            case role, requests, responses, failed, unresolved
            case modelID = "model_id", weightsSHA256 = "weights_sha256", measuredRequests = "measured_requests"
            case elapsedMS = "elapsed_ms", promptTokens = "prompt_tokens", generatedTokens = "generated_tokens"
            case workerPeakBytes = "worker_peak_bytes"
            case cachedTokens = "cached_tokens", firstTokenSamples = "first_token_samples", firstTokenTotalMS = "first_token_total_ms"
        }
    }
    var nativeModels: [NativeModelRun]?
    var queueSeconds: Double
    var executionSeconds: Double
    var mediaSeconds: Double?
    var persistenceStatus: String
    var historyStatus: String
    var eta: ETA
    enum CodingKeys: String, CodingKey {
        case eta, nativeModels = "native_models"
        case queueSeconds = "queue_seconds", executionSeconds = "execution_seconds"
        case mediaSeconds = "media_seconds", persistenceStatus = "persistence_status"
        case historyStatus = "history_status"
    }
}
