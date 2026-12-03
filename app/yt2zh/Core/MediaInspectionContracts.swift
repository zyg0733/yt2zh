import Foundation

enum MediaDiskStatus: String, Codable, Sendable {
    case sufficient, low, insufficient, unknown
}

struct MediaDiskBudget: Codable, Sendable, Equatable {
    let freeBytes: Int64?
    let minimumBytes: Int64
    let recommendedBytes: Int64
    let status: MediaDiskStatus

    enum CodingKeys: String, CodingKey {
        case freeBytes = "free_bytes", minimumBytes = "minimum_bytes"
        case recommendedBytes = "recommended_bytes", status
    }

    var isSupported: Bool {
        guard minimumBytes >= 0, recommendedBytes >= minimumBytes,
              freeBytes.map({ $0 >= 0 }) ?? true else { return false }
        switch status {
        case .unknown: return freeBytes == nil
        case .sufficient: return freeBytes.map { $0 >= recommendedBytes } ?? false
        case .low: return freeBytes.map { $0 >= minimumBytes && $0 < recommendedBytes } ?? false
        case .insufficient: return freeBytes.map { $0 < minimumBytes } ?? false
        }
    }
}

/// Local-media discovery is separate from model availability and job creation.
/// No Core dependency on App settings or its OutputFormat enum is required.
struct MediaInspectionReport: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let scope: String
    let sourceKind: String
    let durationSeconds: Double
    let hasAudio: Bool
    let hasVideo: Bool
    let sizeBytes: Int64
    let effectiveOutput: String
    let disk: MediaDiskBudget
    let warnings: [String]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", scope
        case sourceKind = "source_kind", durationSeconds = "duration_seconds"
        case hasAudio = "has_audio", hasVideo = "has_video", sizeBytes = "size_bytes"
        case effectiveOutput = "effective_output", disk, warnings
    }

    init(schemaVersion: Int = 1, scope: String = "metadata_not_full_decode_or_quality",
         sourceKind: String, durationSeconds: Double, hasAudio: Bool, hasVideo: Bool,
         sizeBytes: Int64, effectiveOutput: String, disk: MediaDiskBudget, warnings: [String]) {
        self.schemaVersion = schemaVersion; self.scope = scope
        self.sourceKind = sourceKind; self.durationSeconds = durationSeconds
        self.hasAudio = hasAudio; self.hasVideo = hasVideo; self.sizeBytes = sizeBytes
        self.effectiveOutput = effectiveOutput; self.disk = disk; self.warnings = warnings
    }

    var isSupported: Bool {
        guard schemaVersion == 1, scope == "metadata_not_full_decode_or_quality",
              durationSeconds.isFinite, durationSeconds > 0, sizeBytes > 0, disk.isSupported else { return false }
        switch sourceKind {
        case "subtitle": return effectiveOutput == "srt" && !hasAudio && !hasVideo
        case "local": return ["mp4", "m4a", "wav", "srt"].contains(effectiveOutput) && (effectiveOutput != "mp4" || hasVideo)
        default: return false
        }
    }
    var canCreate: Bool { isSupported && (sourceKind == "subtitle" || hasAudio) && disk.status != .insufficient }

    func matchesOutput(_ requested: String) -> Bool {
        effectiveOutput == requested || (requested == "mp4" && !hasVideo && effectiveOutput == "m4a")
    }
}

struct MediaInspectionRequest: Encodable, Sendable {
    let source: String
    let output: String
}
