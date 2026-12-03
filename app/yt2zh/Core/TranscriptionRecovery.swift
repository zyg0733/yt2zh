import Foundation

/// A confirmed original-audio opening, bound to one complete source. It is
/// always 0...end; it cannot grant an arbitrary interval or cache authority.
struct SourceAudioHeadConfiguration: Codable, Sendable, Equatable {
    let sourceSHA256: String
    let end: Double
    let kind: String

    enum CodingKeys: String, CodingKey { case sourceSHA256 = "source_sha256", end, kind }

    init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: ProviderFieldKey.self)
        guard Set(fields.allKeys.map(\.stringValue)).isSubset(of: ["source_sha256", "end", "kind"]) else {
            throw DecodingError.dataCorrupted(.init(codingPath: decoder.codingPath,
                debugDescription: "片头原声配置仅接受源校验值、结束时间与人工确认。"))
        }
        let c = try decoder.container(keyedBy: CodingKeys.self)
        sourceSHA256 = try c.decode(String.self, forKey: .sourceSHA256)
        end = try c.decode(Double.self, forKey: .end)
        kind = try c.decode(String.self, forKey: .kind)
        guard TranscriptionDiagnostic.validDigest(sourceSHA256), end.isFinite, end > 0,
              kind == "user_confirmed_non_speech" else {
            throw DecodingError.dataCorruptedError(forKey: .sourceSHA256, in: c,
                debugDescription: "保留片头原声必须绑定有效源文件、正结束时间与人工确认。")
        }
    }
}

/// Explicitly reviewed original-audio tail, bound to one source file. Only the
/// server issues prefixCacheToken; the App never synthesizes cache authority.
struct SourceAudioTailConfiguration: Codable, Sendable, Equatable {
    let sourceSHA256: String
    let start: Double
    let kind: String
    let prefixCacheToken: String?

    enum CodingKeys: String, CodingKey {
        case sourceSHA256 = "source_sha256", start, kind
        case prefixCacheToken = "prefix_cache_token"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        sourceSHA256 = try c.decode(String.self, forKey: .sourceSHA256)
        start = try c.decode(Double.self, forKey: .start)
        kind = try c.decode(String.self, forKey: .kind)
        prefixCacheToken = try c.decodeIfPresent(String.self, forKey: .prefixCacheToken)
        guard TranscriptionDiagnostic.validDigest(sourceSHA256), start.isFinite, start >= 0,
              kind == "user_confirmed_non_speech",
              prefixCacheToken.map(TranscriptionDiagnostic.validDigest) ?? true else {
            throw DecodingError.dataCorruptedError(forKey: .sourceSHA256, in: c,
                debugDescription: "保留原声的尾段必须绑定有效源文件与人工确认。")
        }
    }
}

struct TranscriptionFailureWindow: Codable, Sendable, Equatable {
    let windowIndex: Int
    let start: Double
    let end: Double
    let reason: String
    enum CodingKeys: String, CodingKey {
        case windowIndex = "window_index", start, end, reason
    }
}

/// A read-only, source-bound projection. An ASR anomaly never grants consent
/// to exclude audio; the server revalidates this token at the mutation boundary.
struct TranscriptionDiagnostic: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let available: Bool
    let diagnosticToken: String?
    let sourceSHA256: String?
    let durationSeconds: Double?
    let failure: TranscriptionFailureWindow?
    let recoverableTail: Bool
    let prefixWindowCount: Int
    let sourceAudioTail: SourceAudioTailConfiguration?
    let message: String

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", available
        case diagnosticToken = "diagnostic_token", sourceSHA256 = "source_sha256"
        case durationSeconds = "duration_seconds", failure
        case recoverableTail = "recoverable_tail", prefixWindowCount = "prefix_window_count"
        case sourceAudioTail = "source_audio_tail", message
    }

    static func validDigest(_ value: String) -> Bool {
        value.count == 64 && value.unicodeScalars.allSatisfy {
            (48...57).contains($0.value) || (97...102).contains($0.value)
        }
    }

    var isSupported: Bool {
        guard schemaVersion == 1, prefixWindowCount >= 0, prefixWindowCount <= 100_000,
              message.count <= 8192,
              diagnosticToken.map(Self.validDigest) ?? true,
              sourceSHA256.map(Self.validDigest) ?? true,
              durationSeconds.map({ $0.isFinite && $0 > 0 }) ?? true else { return false }
        if let failure {
            guard let durationSeconds, failure.windowIndex > 0,
                  failure.start.isFinite, failure.end.isFinite,
                  failure.start >= 0, failure.end > failure.start, failure.end <= durationSeconds + 0.001,
                  !failure.reason.isEmpty, failure.reason.count <= 512,
                  prefixWindowCount < failure.windowIndex else { return false }
        }
        if available {
            guard diagnosticToken != nil, sourceSHA256 != nil, durationSeconds != nil, failure != nil else { return false }
        }
        if recoverableTail {
            guard available, let failure, let durationSeconds, failure.start > 0,
                  abs(failure.end - durationSeconds) <= 0.001 else { return false }
        }
        return true
    }

    var canRecoverTail: Bool { isSupported && available && recoverableTail }
}

struct SourceAudioTailConfirmation: Encodable, Sendable {
    let diagnosticToken: String
    let confirmNonSpeech = true
    enum CodingKeys: String, CodingKey {
        case diagnosticToken = "diagnostic_token", confirmNonSpeech = "confirm_non_speech"
    }
}

struct TranscriptionRecoveryIdentity: Equatable, Sendable {
    let jobID: String
    let connectionID: UUID
    let diagnosticToken: String
}

enum TranscriptionRecoveryPolicy {
    static func needsDiagnostic(state: String, errorCode: String?) -> Bool {
        state == "failed" && errorCode == "ASR_TIMING_EVIDENCE_INSUFFICIENT"
    }
}
