import Foundation

struct ReferenceProcessingRecipe: Codable, Sendable, Equatable {
    var version = 1
    var normalizePeak = false
    var trimEdges = false
    enum CodingKeys: String, CodingKey, CaseIterable { case version, normalizePeak = "normalize_peak", trimEdges = "trim_edges" }
    var isSupported: Bool { version == 1 }
    init(version: Int = 1, normalizePeak: Bool = false, trimEdges: Bool = false) {
        self.version = version; self.normalizePeak = normalizePeak; self.trimEdges = trimEdges
    }
    init(from decoder: Decoder) throws {
        struct AnyKey: CodingKey { let stringValue: String; var intValue: Int? { nil }; init?(stringValue: String) { self.stringValue = stringValue }; init?(intValue: Int) { return nil } }
        let all = try decoder.container(keyedBy: AnyKey.self)
        guard Set(all.allKeys.map(\.stringValue)) == Set(CodingKeys.allCases.map(\.rawValue)) else {
            throw DecodingError.dataCorrupted(.init(codingPath: decoder.codingPath, debugDescription: "处理参数字段不完整或未知。"))
        }
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = try c.decode(Int.self, forKey: .version)
        normalizePeak = try c.decode(Bool.self, forKey: .normalizePeak); trimEdges = try c.decode(Bool.self, forKey: .trimEdges)
    }
}

struct ReferenceProcessingRequest: Encodable, Sendable, Equatable {
    let reference: ReferenceSettingsSaveRequest
    let recipe: ReferenceProcessingRecipe
    var previewToken: String? = nil
    enum CodingKeys: String, CodingKey {
        case expectedToken = "expected_token", source, startFrame = "start_frame", endFrame = "end_frame", text
        case selectionToken = "selection_token", recipe, previewToken = "preview_token"
    }
    var isSupported: Bool { reference.isSupported && recipe.isSupported && (previewToken.map(ReviewDocument.validToken) ?? true) }
    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(reference.expectedToken, forKey: .expectedToken); try c.encode(reference.source, forKey: .source)
        try c.encode(reference.startFrame, forKey: .startFrame); try c.encode(reference.endFrame, forKey: .endFrame)
        try c.encode(reference.text, forKey: .text); try c.encode(reference.selectionToken, forKey: .selectionToken)
        try c.encode(recipe, forKey: .recipe); try c.encodeIfPresent(previewToken, forKey: .previewToken)
    }
}
struct ReferenceProcessingUndoRequest: Encodable, Sendable { let expectedToken: String; enum CodingKeys: String, CodingKey { case expectedToken = "expected_token" } }

struct ReferenceProcessedAudio: Codable, Sendable, Equatable {
    let wavBase64: String
    let wavSHA256: String
    let pcmSHA256: String
    let frames: Int
    let sampleRate: Int
    let channels: Int
    let peakDBFS: Double
    let rmsDBFS: Double
    let clippedSamples: Int
    enum CodingKeys: String, CodingKey {
        case wavBase64 = "wav_base64", wavSHA256 = "wav_sha256", pcmSHA256 = "pcm_sha256", frames
        case sampleRate = "sample_rate", channels, peakDBFS = "peak_dbfs", rmsDBFS = "rms_dbfs", clippedSamples = "clipped_samples"
    }
    var seconds: Double { Double(frames) / Double(sampleRate) }
    var isSupported: Bool {
        Self.valid(frames: frames, rate: sampleRate, channels: channels, peak: peakDBFS, rms: rmsDBFS, clipped: clippedSamples)
            && ReviewDocument.validToken(wavSHA256) && ReviewDocument.validToken(pcmSHA256)
    }
    static func valid(frames: Int, rate: Int, channels: Int, peak: Double, rms: Double, clipped: Int) -> Bool {
        (8_000...48_000).contains(rate) && (1...2).contains(channels) && frames > 0 && frames <= rate * 8
            && peak.isFinite && rms.isFinite && peak <= 0.000001 && rms <= peak + 0.000001
            && clipped >= 0 && clipped <= frames * channels
    }
    /// Parses only the bounded PCM16 WAV returned by the processing endpoint.
    /// Content hashes are checked by the App before any file is published.
    func decodedWAV() -> (wav: Data, pcm: Data)? {
        guard isSupported, wavBase64.utf8.count <= 2_796_204,
              let bytes = Data(base64Encoded: wavBase64), bytes.count <= 2 * 1024 * 1024, bytes.count >= 44 else { return nil }
        let b = [UInt8](bytes)
        func word(_ at: Int) -> Int { Int(b[at]) | Int(b[at + 1]) << 8 }
        func dword(_ at: Int) -> Int { word(at) | word(at + 2) << 16 }
        func tag(_ at: Int, _ value: String) -> Bool { Array(b[at..<(at + 4)]) == Array(value.utf8) }
        guard tag(0, "RIFF"), tag(8, "WAVE"), dword(4) == b.count - 8 else { return nil }
        var offset = 12, format = false, pcm: Data?
        while offset + 8 <= b.count {
            let length = dword(offset + 4), start = offset + 8
            guard length <= b.count - start else { return nil }
            if tag(offset, "fmt ") {
                guard !format, length >= 16, word(start) == 1, word(start + 2) == channels,
                      dword(start + 4) == sampleRate, dword(start + 8) == sampleRate * channels * 2,
                      word(start + 12) == channels * 2, word(start + 14) == 16 else { return nil }
                format = true
            } else if tag(offset, "data") {
                guard pcm == nil, length == frames * channels * 2 else { return nil }
                pcm = bytes.subdata(in: start..<(start + length))
            }
            offset = start + length + (length & 1)
        }
        guard offset == b.count, format, let pcm else { return nil }
        return (bytes, pcm)
    }
}

struct ReferenceProcessingPreview: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let scope: String
    let jobID: String
    let expectedToken: String
    let selectionToken: String
    let token: String
    let recipe: ReferenceProcessingRecipe
    let text: String?
    let original: ReferenceProcessedAudio
    let processed: ReferenceProcessedAudio
    let removedStartFrames: Int
    let removedEndFrames: Int
    let gainDB: Double
    let changesAudio: Bool
    let warnings: [String]
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", scope, jobID = "job_id", expectedToken = "expected_token", selectionToken = "selection_token", token, recipe, text, original, processed
        case removedStartFrames = "removed_start_frames", removedEndFrames = "removed_end_frames", gainDB = "gain_db", changesAudio = "changes_audio", warnings
    }
    var isSupported: Bool {
        schemaVersion == 1 && scope == "reference_processing_preview_not_voice_quality" && !jobID.isEmpty
            && [expectedToken, selectionToken, token].allSatisfy(ReviewDocument.validToken) && recipe.isSupported
            && (text.map(TaskReferenceSettings.validText) ?? true) && original.isSupported && processed.isSupported
            && original.sampleRate == processed.sampleRate && original.channels == processed.channels
            && removedStartFrames >= 0 && removedEndFrames >= 0
            && removedStartFrames <= original.frames && removedEndFrames <= original.frames - removedStartFrames
            && processed.frames == original.frames - removedStartFrames - removedEndFrames
            && gainDB.isFinite && gainDB <= 12.000001 && gainDB >= -120
            && (recipe.trimEdges || (removedStartFrames == 0 && removedEndFrames == 0))
            && (recipe.normalizePeak || gainDB == 0)
            && changesAudio == (original.pcmSHA256 != processed.pcmSHA256)
            && warnings.count <= 32 && warnings.allSatisfy { !$0.isEmpty && $0.utf8.count <= 512 }
    }
    func matches(jobID: String, request: ReferenceProcessingRequest) -> Bool {
        isSupported && self.jobID == jobID && expectedToken == request.reference.expectedToken
            && selectionToken == request.reference.selectionToken && recipe == request.recipe
            && original.frames == request.reference.endFrame - request.reference.startFrame
            && text.map { Array($0.utf8) } == request.reference.text.map { Array($0.utf8) }
    }
}

struct ReferenceProcessingSavedAudio: Codable, Sendable, Equatable {
    let path: String
    let wavSHA256: String
    let pcmSHA256: String
    let frames: Int
    let sampleRate: Int
    let channels: Int
    let selectionToken: String
    let peakDBFS: Double
    let rmsDBFS: Double
    let clippedSamples: Int
    enum CodingKeys: String, CodingKey {
        case path, wavSHA256 = "wav_sha256", pcmSHA256 = "pcm_sha256", frames, sampleRate = "sample_rate", channels, selectionToken = "selection_token"
        case peakDBFS = "peak_dbfs", rmsDBFS = "rms_dbfs", clippedSamples = "clipped_samples"
    }
    var isSupported: Bool {
        TaskReferenceSettings.validPath(path) && [wavSHA256, pcmSHA256, selectionToken].allSatisfy(ReviewDocument.validToken)
            && ReferenceProcessedAudio.valid(frames: frames, rate: sampleRate, channels: channels, peak: peakDBFS, rms: rmsDBFS, clipped: clippedSamples)
    }
}
struct ReferenceProcessingSaved: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let token: String
    let recipe: ReferenceProcessingRecipe
    let text: String?
    let original: ReferenceProcessingSavedAudio
    let processed: ReferenceProcessingSavedAudio
    let removedStartFrames: Int
    let removedEndFrames: Int
    let gainDB: Double
    let warnings: [String]
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", token, recipe, text, original, processed
        case removedStartFrames = "removed_start_frames", removedEndFrames = "removed_end_frames", gainDB = "gain_db", warnings
    }
    var isSupported: Bool {
        schemaVersion == 1 && ReviewDocument.validToken(token) && recipe.isSupported
            && (text.map(TaskReferenceSettings.validText) ?? true) && original.isSupported && processed.isSupported
            && original.sampleRate == processed.sampleRate && original.channels == processed.channels
            && removedStartFrames >= 0 && removedEndFrames >= 0 && removedStartFrames <= original.frames
            && removedEndFrames <= original.frames - removedStartFrames
            && processed.frames == original.frames - removedStartFrames - removedEndFrames
            && gainDB.isFinite && gainDB <= 12.000001 && gainDB >= -120
            && (recipe.trimEdges || (removedStartFrames == 0 && removedEndFrames == 0)) && (recipe.normalizePeak || gainDB == 0)
            && warnings.count <= 32 && warnings.allSatisfy { !$0.isEmpty && $0.utf8.count <= 512 }
    }
    func matches(_ preview: ReferenceProcessingPreview) -> Bool {
        isSupported && recipe == preview.recipe && text.map { Array($0.utf8) } == preview.text.map { Array($0.utf8) }
            && original.wavSHA256 == preview.original.wavSHA256 && original.pcmSHA256 == preview.original.pcmSHA256
            && processed.wavSHA256 == preview.processed.wavSHA256 && processed.pcmSHA256 == preview.processed.pcmSHA256
            && original.frames == preview.original.frames && processed.frames == preview.processed.frames
            && original.sampleRate == preview.original.sampleRate && original.channels == preview.original.channels
            && removedStartFrames == preview.removedStartFrames && removedEndFrames == preview.removedEndFrames && gainDB == preview.gainDB
            && original.peakDBFS == preview.original.peakDBFS && original.rmsDBFS == preview.original.rmsDBFS && original.clippedSamples == preview.original.clippedSamples
            && processed.peakDBFS == preview.processed.peakDBFS && processed.rmsDBFS == preview.processed.rmsDBFS && processed.clippedSamples == preview.processed.clippedSamples && warnings == preview.warnings
    }
}
