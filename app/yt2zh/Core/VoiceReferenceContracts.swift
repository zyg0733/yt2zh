import Foundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

struct VoiceReferenceFileIdentity: Sendable, Equatable {
    let size: UInt64
    let inode: UInt64
    let device: UInt64
    let modifiedBits: UInt64
    let changedSeconds: Int64
    let changedNanoseconds: Int64
    static func read(_ source: String) -> Self? {
        guard let attributes = try? FileManager.default.attributesOfItem(atPath: source),
              attributes[.type] as? FileAttributeType == .typeRegular,
              let size = attributes[.size] as? NSNumber,
              let inode = attributes[.systemFileNumber] as? NSNumber,
              let device = attributes[.systemNumber] as? NSNumber,
              let modified = attributes[.modificationDate] as? Date else { return nil }
        var info = stat()
        guard source.withCString({ stat($0, &info) }) == 0 else { return nil }
        #if canImport(Darwin)
        let changed = info.st_ctimespec
        #else
        let changed = info.st_ctim
        #endif
        return Self(size: size.uint64Value, inode: inode.uint64Value, device: device.uint64Value,
                    modifiedBits: modified.timeIntervalSince1970.bitPattern,
                    changedSeconds: Int64(changed.tv_sec), changedNanoseconds: Int64(changed.tv_nsec))
    }
}

struct VoiceReferenceFrameRange: Equatable, Sendable {
    let start: Int
    let end: Int
}
enum VoiceReferenceRangePolicy {
    static func validOptionalFrames(start: Int?, end: Int?) -> Bool {
        if start == nil && end == nil { return true }
        guard let start, let end else { return false }
        return start >= 0 && end > start
    }
    static func valid(start: Int, end: Int, sampleRate: Int, totalFrames: Int) -> Bool {
        sampleRate > 0 && sampleRate <= Int(Int32.max) && totalFrames > 0 && totalFrames <= 9_007_199_254_740_991
            && start >= 0 && end > start && end <= totalFrames && end - start <= 8 * sampleRate
    }
    static func frames(startSeconds: Double, endSeconds: Double, sampleRate: Int, totalFrames: Int) -> VoiceReferenceFrameRange? {
        guard sampleRate > 0, sampleRate <= Int(Int32.max), totalFrames > 0, totalFrames <= 9_007_199_254_740_991,
              startSeconds.isFinite, endSeconds.isFinite, startSeconds >= 0, endSeconds > startSeconds else { return nil }
        let start = (startSeconds * Double(sampleRate)).rounded(), end = (endSeconds * Double(sampleRate)).rounded()
        guard start.isFinite, end.isFinite, start >= 0, end <= Double(totalFrames) else { return nil }
        let range = VoiceReferenceFrameRange(start: Int(start), end: Int(end))
        return valid(start: range.start, end: range.end, sampleRate: sampleRate, totalFrames: totalFrames) ? range : nil
    }
}
struct VoiceReferenceSelection: Codable, Sendable, Equatable {
    let startFrame: Int
    let endFrame: Int
    let sampleRate: Int
    let channels: Int
    let pcmSHA256: String
    let token: String
    enum CodingKeys: String, CodingKey {
        case startFrame = "start_frame", endFrame = "end_frame", sampleRate = "sample_rate", channels
        case pcmSHA256 = "pcm_sha256", token
    }
    var startSeconds: Double { Double(startFrame) / Double(sampleRate) }
    var endSeconds: Double { Double(endFrame) / Double(sampleRate) }
    var duration: Double { Double(endFrame - startFrame) / Double(sampleRate) }
    func isSupported(totalFrames: Int) -> Bool {
        VoiceReferenceRangePolicy.valid(start: startFrame, end: endFrame, sampleRate: sampleRate, totalFrames: totalFrames)
            && (1...8).contains(channels) && ReviewDocument.validToken(pcmSHA256) && ReviewDocument.validToken(token)
    }
}
struct VoiceReferenceInspection: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let scope: String
    let durationSeconds: Double
    let selectedSeconds: Double
    let sampleRate: Int
    let channels: Int
    let usable: Bool
    let warnings: [String]
    let reason: String?
    let totalFrames: Int
    let selection: VoiceReferenceSelection
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", scope, durationSeconds = "duration_seconds"
        case selectedSeconds = "selected_seconds", sampleRate = "sample_rate"
        case channels, usable, warnings, reason, totalFrames = "total_frames", selection
    }
    var isSupported: Bool {
        schemaVersion == 1 && scope == "reference_pcm_not_voice_quality"
            && durationSeconds.isFinite && durationSeconds > 0
            && selectedSeconds.isFinite && selectedSeconds > 0 && selectedSeconds <= 8.000001
            && selection.isSupported(totalFrames: totalFrames)
            && selection.sampleRate == sampleRate && selection.channels == channels
            && abs(selectedSeconds - selection.duration) < 0.000001
            && abs(durationSeconds - Double(totalFrames) / Double(sampleRate)) < 0.000001
            && warnings.allSatisfy { ["REFERENCE_WILL_BE_SLICED", "REFERENCE_POSSIBLE_CLIPPING"].contains($0) }
            && (!usable || reason == nil)
    }
    var needsSlice: Bool { selection.startFrame != 0 || selection.endFrame != totalFrames }
}

struct TaskVoiceReference: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let scope: String
    let state: String
    let revision: String
    let audio: String?
    let text: String?
    let inspection: VoiceReferenceInspection?
    let token: String?
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", scope, state, revision, audio, text, inspection, token
    }
    var isSupported: Bool {
        guard schemaVersion == 1, scope == "task_reference_snapshot_not_voice_quality",
              ReviewDocument.validToken(revision) else { return false }
        if state == "unavailable" { return audio == nil && text == nil && inspection == nil && token == nil }
        return state == "current" && audio == "05_ref.wav"
            && token.map(ReviewDocument.validToken) == true
            && text.map { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && $0.count <= 4096 } == true
            && inspection?.isSupported == true && inspection?.usable == true && inspection?.needsSlice == false
    }
}

struct VoiceReferenceRequest: Encodable, Sendable, Equatable {
    let source: String
    var startFrame: Int? = nil
    var endFrame: Int? = nil
    let output = "wav"
    enum CodingKeys: String, CodingKey { case source, output, startFrame = "start_frame", endFrame = "end_frame" }
}

struct VoiceReferenceKey: Sendable, Equatable {
    let source: String
    let connectionIdentity: UUID?
    var startFrame: Int? = nil
    var endFrame: Int? = nil
}

struct VoiceReferenceRequestState: Sendable {
    private(set) var key: VoiceReferenceKey?
    private(set) var report: VoiceReferenceInspection?
    private(set) var error: String?
    private(set) var isInspecting = false
    private var generation = UUID()
    mutating func begin(_ key: VoiceReferenceKey) -> UUID {
        generation = UUID(); self.key = key; report = nil; error = nil; isInspecting = true
        return generation
    }
    mutating func cancel() { generation = UUID(); key = nil; report = nil; error = nil; isInspecting = false }
    @discardableResult
    mutating func complete(_ report: VoiceReferenceInspection, request: UUID, connection: UUID?) -> Bool {
        guard generation == request, isInspecting, key?.connectionIdentity == connection, connection != nil else { return false }
        isInspecting = false
        guard report.isSupported,
              key?.startFrame.map({ $0 == report.selection.startFrame }) ?? true,
              key?.endFrame.map({ $0 == report.selection.endFrame }) ?? true,
              key?.startFrame != nil || report.selection.startFrame == 0 else { error = "参考音频检查响应与选段不一致，请重试。"; return false }
        self.report = report; return true
    }
    mutating func fail(_ message: String, request: UUID, connection: UUID?) {
        guard generation == request, isInspecting, key?.connectionIdentity == connection else { return }
        isInspecting = false; error = message
    }
    func report(for key: VoiceReferenceKey) -> VoiceReferenceInspection? { self.key == key ? report : nil }
}

/// Reference settings are a saved task configuration, not proof of generated voice quality.
struct TaskReferenceSettings: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let jobID: String
    let token: String
    let state: String
    let canEdit: Bool
    let cloneVoice: Bool
    let sourceAudioPath: String?
    let voiceRefPath: String?
    let voiceRefText: String?
    let voiceRefStartFrame: Int?
    let voiceRefEndFrame: Int?
    let voiceRefToken: String?
    var processing: ReferenceProcessingSaved? = nil
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", jobID = "job_id", token, state, canEdit = "can_edit", cloneVoice = "clone_voice"
        case sourceAudioPath = "source_audio_path", voiceRefPath = "voice_ref_path", voiceRefText = "voice_ref_text"
        case voiceRefStartFrame = "voice_ref_start_frame", voiceRefEndFrame = "voice_ref_end_frame", voiceRefToken = "voice_ref_token", processing
    }
    static func validPath(_ path: String) -> Bool { path.hasPrefix("/") && !path.contains("\0") && path.utf8.count <= 16_384 }
    static func validText(_ text: String) -> Bool { text.count <= 4096 && !text.contains("\0") }
    var isSupported: Bool {
        schemaVersion == 1 && !jobID.isEmpty && jobID.utf8.count <= 128 && !jobID.contains("/") && !jobID.contains("\0")
            && ReviewDocument.validToken(token) && ["queued", "running", "paused", "awaiting_review", "done", "failed", "canceled"].contains(state)
            && (!canEdit || ["awaiting_review", "done", "failed", "canceled"].contains(state))
            && (sourceAudioPath.map(Self.validPath) ?? true) && (voiceRefPath.map(Self.validPath) ?? true)
            && (voiceRefText.map(Self.validText) ?? true)
            && VoiceReferenceRangePolicy.validOptionalFrames(start: voiceRefStartFrame, end: voiceRefEndFrame)
            && (voiceRefToken.map(ReviewDocument.validToken) ?? true)
            && ((voiceRefStartFrame == nil && voiceRefToken == nil) || voiceRefPath != nil)
            && (processing.map { cloneVoice && $0.isSupported && $0.processed.path == voiceRefPath
                && voiceRefStartFrame == 0 && voiceRefEndFrame == $0.processed.frames
                && voiceRefToken == $0.processed.selectionToken
                && $0.text.map { Array($0.utf8) } == voiceRefText.map { Array($0.utf8) } } ?? true)
    }
}
struct ReferenceSettingsSaveRequest: Encodable, Sendable, Equatable {
    let expectedToken: String
    let source: String
    let startFrame: Int
    let endFrame: Int
    let text: String?
    let selectionToken: String
    enum CodingKeys: String, CodingKey {
        case expectedToken = "expected_token", source, startFrame = "start_frame", endFrame = "end_frame", text, selectionToken = "selection_token"
    }
    var isSupported: Bool {
        ReviewDocument.validToken(expectedToken) && TaskReferenceSettings.validPath(source)
            && VoiceReferenceRangePolicy.validOptionalFrames(start: startFrame, end: endFrame)
            && endFrame <= 9_007_199_254_740_991 && (text.map(TaskReferenceSettings.validText) ?? true)
            && ReviewDocument.validToken(selectionToken)
    }
}
