import Foundation

enum ReviewCheckpointKind: String, Codable, Sendable { case source, translation }

struct SourceReviewCheckpointState: Codable, Sendable, Equatable {
    let kind: String
    let token: String
    let sourceRevision: String
    let sourceRevisionNumber: Int
    let glossaryToken: String
    let approved: Bool
    enum CodingKeys: String, CodingKey {
        case kind, token, sourceRevision = "source_revision", sourceRevisionNumber = "source_revision_number"
        case glossaryToken = "glossary_token", approved
    }
    var isSupported: Bool {
        kind == "source" && ReviewDocument.validToken(token) && ReviewDocument.validToken(sourceRevision)
            && sourceRevisionNumber >= 0 && ReviewDocument.validToken(glossaryToken)
    }
}

struct SourceReviewCheckpointStatus: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let kind: String
    let state: String
    let enabled: Bool
    let available: Bool
    let token: String?
    let sourceRevision: String?
    let sourceRevisionNumber: Int?
    let glossaryToken: String?
    let approved: Bool
    let canContinue: Bool
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", kind, state, enabled, available, token
        case sourceRevision = "source_revision", sourceRevisionNumber = "source_revision_number"
        case glossaryToken = "glossary_token", approved, canContinue = "can_continue"
    }
    var isSupported: Bool {
        guard schemaVersion == 1, kind == "source",
              token.map(ReviewDocument.validToken) ?? true,
              sourceRevision.map(ReviewDocument.validToken) ?? true,
              glossaryToken.map(ReviewDocument.validToken) ?? true,
              sourceRevisionNumber.map({ $0 >= 0 }) ?? true else { return false }
        if available && (token == nil || sourceRevision == nil || sourceRevisionNumber == nil || glossaryToken == nil) { return false }
        if approved && !available { return false }
        return !canContinue || (enabled && available && state == "awaiting_review")
    }
    func matches(_ document: SourceReviewDocument) -> Bool {
        isSupported && available && document.isSupported && sourceRevision == document.revision
            && sourceRevisionNumber == document.revisionNumber
    }
}

struct SourceReviewCheckpointConfirmation: Encodable, Sendable {
    let baseToken: String
    let confirmed = true
    enum CodingKeys: String, CodingKey { case baseToken = "base_token", confirmed }
}

/// Checkpoint approval belongs to one saved revision, never a draft.
struct ReviewCheckpointState: Codable, Sendable, Equatable {
    let revision: String
    let revisionNumber: Int
    let approved: Bool
    enum CodingKeys: String, CodingKey { case revision, revisionNumber = "revision_number", approved }
    var isSupported: Bool { ReviewDocument.validToken(revision) && revisionNumber >= 1 }
}

struct ReviewCheckpointStatus: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let state: String
    let enabled: Bool
    let available: Bool
    let revision: String?
    let revisionNumber: Int?
    let approved: Bool
    let canContinue: Bool
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", state, enabled, available, revision
        case revisionNumber = "revision_number", approved, canContinue = "can_continue"
    }
    var isSupported: Bool {
        guard schemaVersion == 1 else { return false }
        if let revision {
            guard ReviewDocument.validToken(revision), let revisionNumber, revisionNumber >= 1 else { return false }
        } else if revisionNumber != nil || available || approved || canContinue { return false }
        return !canContinue || (enabled && available && state == "awaiting_review")
    }
}

struct ReviewCheckpointConfirmation: Encodable, Sendable {
    let baseRevision: String
    let confirmed = true
    enum CodingKeys: String, CodingKey { case baseRevision = "base_revision", confirmed }
}

/// V7 contracts. A source revision and an output token are separate identities.
struct ReviewTimingEvidence: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let sourceKind: String
    let sourceWindowStart: Double?
    let sourceWindowEnd: Double?
    let capacitySeconds: Double?
    let originalTTSDuration: Double?
    let alignmentInputDuration: Double?
    let renderedDuration: Double?
    let windowOriginalDuration: Double?
    let windowAlignmentDuration: Double?
    let windowRenderedDuration: Double?
    let tempo: Double?
    let rewriteCount: Int
    let subtitleSource: String
    let subtitleStart: Double?
    let subtitleEnd: Double?
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", sourceKind = "source_kind"
        case sourceWindowStart = "source_window_start", sourceWindowEnd = "source_window_end"
        case capacitySeconds = "capacity_seconds", originalTTSDuration = "original_tts_duration"
        case alignmentInputDuration = "alignment_input_duration", renderedDuration = "rendered_duration"
        case windowOriginalDuration = "window_original_duration", windowAlignmentDuration = "window_alignment_duration"
        case windowRenderedDuration = "window_rendered_duration"
        case tempo, rewriteCount = "rewrite_count", subtitleSource = "subtitle_source"
        case subtitleStart = "subtitle_start", subtitleEnd = "subtitle_end"
    }
    var isSupported: Bool {
        guard schemaVersion == 1, ["service_words", "service_segment", "pcm_window_estimated",
              "audio_duration_estimated", "imported_subtitle", "unknown"].contains(sourceKind),
              ["rendered_pcm", "acoustic_activity", "service_words", "forced_alignment", "source_interval", "unavailable"].contains(subtitleSource),
              (0...32).contains(rewriteCount) else { return false }
        for value in [capacitySeconds, originalTTSDuration, alignmentInputDuration, renderedDuration,
                      windowOriginalDuration, windowAlignmentDuration, windowRenderedDuration, tempo].compactMap({ $0 }) {
            if !value.isFinite || value <= 0 || value > 604_800 { return false }
        }
        func validRange(_ start: Double?, _ end: Double?) -> Bool {
            if start == nil && end == nil { return true }
            guard let start, let end else { return false }
            return start.isFinite && end.isFinite && start >= 0 && end > start && end <= 604_800
        }
        guard validRange(sourceWindowStart, sourceWindowEnd), validRange(subtitleStart, subtitleEnd) else { return false }
        return subtitleSource == "unavailable" ? subtitleStart == nil && subtitleEnd == nil : subtitleStart != nil && subtitleEnd != nil
    }
    var sourceLabel: String {
        switch sourceKind {
        case "service_words": return "来源时间：服务词级定位"
        case "service_segment": return "来源时间：服务段级定位"
        case "imported_subtitle": return "来源时间：导入的 SRT 区间"
        case "pcm_window_estimated": return "来源时间：音轨窗口内估算"
        case "audio_duration_estimated": return "来源时间：按音轨时长估算"
        default: return "来源时间：尚无可靠定位证据"
        }
    }
    var subtitleLabel: String {
        switch subtitleSource {
        case "forced_alignment": return "配音字幕：已知文本强制对齐"
        case "service_words": return "配音字幕：服务词级定位"
        case "acoustic_activity": return "配音字幕：句级声学边界，非逐词对齐"
        case "rendered_pcm": return "配音字幕：完整音频放置边界，非逐词对齐"
        case "source_interval": return "字幕时间：沿用原文句段区间"
        default: return "配音字幕：尚无当前定位结果"
        }
    }
    var sourceOnly: Self {
        Self(schemaVersion: schemaVersion, sourceKind: sourceKind, sourceWindowStart: sourceWindowStart,
            sourceWindowEnd: sourceWindowEnd, capacitySeconds: capacitySeconds, originalTTSDuration: nil,
            alignmentInputDuration: nil, renderedDuration: nil, windowOriginalDuration: nil,
            windowAlignmentDuration: nil, windowRenderedDuration: nil, tempo: nil, rewriteCount: 0,
            subtitleSource: "unavailable", subtitleStart: nil, subtitleEnd: nil)
    }
}

/// Advisory checks of the saved text only. These are never a translation or
/// acoustic quality certificate and do not enter editing/source identity.
struct ReviewTextIssue: Codable, Sendable, Equatable {
    let code: String
    let title: String
    let detail: String
    let sourceEvidence: [String]
    let targetEvidence: [String]
    enum CodingKeys: String, CodingKey {
        case code, title, detail
        case sourceEvidence = "source_evidence", targetEvidence = "target_evidence"
    }
    var isSupported: Bool {
        guard ["NUMBER_DIFFERENCE", "NEGATION_CHECK", "FIXED_TERM_MISSING", "LOGIC_CHECK"].contains(code),
              Self.validText(title, limit: 80), Self.validText(detail, limit: 600),
              sourceEvidence.count <= 8, targetEvidence.count <= 8 else { return false }
        return (sourceEvidence + targetEvidence).allSatisfy { Self.validText($0, limit: 128) }
    }
    private static func validText(_ value: String, limit: Int) -> Bool {
        !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && value.unicodeScalars.count <= limit && !value.contains("\0")
    }
}

struct ReviewTextAssessment: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let scope: String
    let policyVersion: Int
    let issues: [ReviewTextIssue]
    let unavailableReason: String?
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", scope, policyVersion = "policy_version", issues
        case unavailableReason = "unavailable_reason"
    }
    var isSupported: Bool {
        guard schemaVersion == 1 && scope == "saved_translation" && [1, 2].contains(policyVersion),
              issues.count <= 8 && issues.allSatisfy(\.isSupported) else { return false }
        guard let unavailableReason else { return true }
        return issues.isEmpty && !unavailableReason.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && unavailableReason.unicodeScalars.count <= 600 && !unavailableReason.contains("\0")
    }
}

struct ReviewDurationAssessment: Codable, Sendable, Equatable {
    let schema: Int
    let availableSeconds: Double
    let estimatedSeconds: Double?
    let basis: String
    let risk: String
    let suggestion: String
    enum CodingKeys: String, CodingKey {
        case schema, basis, risk, suggestion
        case availableSeconds = "available_seconds", estimatedSeconds = "estimated_seconds"
    }
    static func validText(_ value: String) -> Bool {
        !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && value.unicodeScalars.count <= 20_000 && !value.contains("\0")
    }
    var isSupported: Bool {
        guard schema == 1, availableSeconds.isFinite, availableSeconds >= 0,
              Self.validText(suggestion) else { return false }
        if risk == "unavailable" { return basis == "estimated" && estimatedSeconds == nil }
        guard let estimatedSeconds else { return false }
        return ["low", "tight", "over"].contains(risk) && ["estimated", "measured"].contains(basis)
            && availableSeconds > 0 && estimatedSeconds.isFinite && estimatedSeconds > 0
    }
    var riskLabel: String {
        switch risk {
        case "low": return "预计有余量"
        case "tight": return "时间偏紧"
        case "over": return "可能超时"
        default: return "暂无法判断"
        }
    }
    var timingSummary: String {
        let budget = String(format: "可用 %.2f 秒", availableSeconds)
        guard let estimatedSeconds else { return budget }
        let label = basis == "measured" ? "实测完整语音" : "预计配音"
        return budget + String(format: " · %@ %.2f 秒", label, estimatedSeconds)
    }
}

struct ReviewDurationRequest: Codable, Sendable {
    let baseRevision: String
    let segmentIDs: [Int]
    enum CodingKeys: String, CodingKey { case baseRevision = "base_revision", segmentIDs = "segment_ids" }
}

struct ReviewDurationCandidate: Codable, Sendable, Equatable {
    let segmentID: Int
    let originalText: String
    let textZH: String
    let assessment: ReviewDurationAssessment
    let issues: [String]
    enum CodingKeys: String, CodingKey {
        case segmentID = "segment_id", originalText = "original_text", textZH = "text_zh", assessment, issues
    }
    var isSupported: Bool {
        segmentID > 0 && ReviewDurationAssessment.validText(originalText) && ReviewDurationAssessment.validText(textZH)
            && assessment.isSupported && issues.allSatisfy(ReviewDurationAssessment.validText)
    }
}

struct ReviewDurationSuggestions: Codable, Sendable {
    let revision: String
    let candidates: [ReviewDurationCandidate]
    func matches(_ request: ReviewDurationRequest) -> Bool {
        revision == request.baseRevision && candidates.count == request.segmentIDs.count
            && Set(candidates.map(\.segmentID)) == Set(request.segmentIDs) && candidates.allSatisfy(\.isSupported)
    }
}

struct ASRReading: Codable, Equatable, Sendable {
    let selected: String
    let alternate: String
}

struct ReviewSegment: Codable, Sendable, Equatable, Identifiable {
    let id: Int
    let start: Double
    let end: Double
    let text: String
    var textZH: String
    let speaker: String?
    let renderedTextZH: String?
    let ttsDuration: Double?
    let alignRatio: Double?
    let qualityFlags: [String]?
    let renderedStart: Double?
    let renderedEnd: Double?
    let timingEvidence: ReviewTimingEvidence?
    let asrReadings: [ASRReading]?
    let sourceQualityFlags: [String]?
    let textReview: ReviewTextAssessment?
    let durationReview: ReviewDurationAssessment?
    enum CodingKeys: String, CodingKey {
        case id, start, end, text, speaker
        case textZH = "text_zh", renderedTextZH = "rendered_text_zh"
        case ttsDuration = "tts_duration", alignRatio = "align_ratio", qualityFlags = "quality_flags"
        case renderedStart = "rendered_start", renderedEnd = "rendered_end"
        case timingEvidence = "timing_evidence"
        case asrReadings = "asr_readings"
        case sourceQualityFlags = "source_quality_flags"
        case textReview = "text_review"
        case durationReview = "duration_review"
    }
    init(id: Int, start: Double, end: Double, text: String, textZH: String,
         speaker: String?, renderedTextZH: String?, ttsDuration: Double? = nil,
         alignRatio: Double? = nil, qualityFlags: [String]? = nil,
         renderedStart: Double? = nil, renderedEnd: Double? = nil,
         timingEvidence: ReviewTimingEvidence? = nil, sourceQualityFlags: [String]? = nil, asrReadings: [ASRReading]? = nil,
         textReview: ReviewTextAssessment? = nil, durationReview: ReviewDurationAssessment? = nil) {
        self.id = id; self.start = start; self.end = end; self.text = text; self.textZH = textZH
        self.speaker = speaker; self.renderedTextZH = renderedTextZH
        self.ttsDuration = ttsDuration; self.alignRatio = alignRatio; self.qualityFlags = qualityFlags
        self.renderedStart = renderedStart; self.renderedEnd = renderedEnd
        self.timingEvidence = timingEvidence
        self.asrReadings = asrReadings
        self.sourceQualityFlags = sourceQualityFlags
        self.textReview = textReview
        self.durationReview = durationReview
    }
    func hasSameSource(as other: Self) -> Bool {
        id == other.id && start == other.start && end == other.end && text == other.text && speaker == other.speaker
    }
    var hasSupportedSourceQualityFlags: Bool {
        guard let sourceQualityFlags else { return true }
        return sourceQualityFlags.count <= 64 && sourceQualityFlags.allSatisfy { code in
            ["ASR_TIMING_ESTIMATED", "ASR_LOCAL_RECOVERED", "ASR_CONTEXT_DISAGREEMENT"].contains(code) && code.utf8.count <= 64
                && code.utf8.allSatisfy { (65...90).contains($0) || (48...57).contains($0) || $0 == 95 }
        }
    }
    /// Read-only output evidence does not participate in source/draft identity.
    var hasSupportedEvidence: Bool {
        if let timingEvidence, !timingEvidence.isSupported { return false }
        for value in [ttsDuration, alignRatio].compactMap({ $0 }) {
            if !value.isFinite || value <= 0 { return false }
        }
        if renderedStart != nil || renderedEnd != nil {
            guard let renderedStart, let renderedEnd, renderedStart.isFinite, renderedEnd.isFinite,
                  renderedStart >= 0, renderedEnd > renderedStart else { return false }
        }
        if let renderedTextZH, renderedTextZH.unicodeScalars.count > 20_000 || renderedTextZH.contains("\0") { return false }
        if let qualityFlags {
            guard qualityFlags.count <= 64, qualityFlags.allSatisfy({ value in
                !value.isEmpty && value.utf8.count <= 64
                    && value.utf8.allSatisfy({ (65...90).contains($0) || (48...57).contains($0) || $0 == 95 })
                    && value.utf8.first.map({ (65...90).contains($0) }) == true
            }) else { return false }
        }
        return renderedTextZH != nil || ttsDuration != nil || alignRatio != nil
            || renderedStart != nil || !(qualityFlags ?? []).isEmpty || timingEvidence != nil
    }
}

struct ReviewPreviousResult: Codable, Sendable, Equatable {
    let revision: String
    let revisionNumber: Int
    let outputs: [String: String?]
    enum CodingKeys: String, CodingKey { case revision, revisionNumber = "revision_number", outputs }
}

struct ReviewResult: Codable, Sendable, Equatable {
    let state: String
    let latestExportable: Bool
    let revision: String?
    let revisionNumber: Int?
    let token: String?
    let previous: ReviewPreviousResult?
    let outputs: [String: String?]?
    enum CodingKeys: String, CodingKey {
        case state, revision, token, previous, outputs
        case latestExportable = "latest_exportable", revisionNumber = "revision_number"
    }
    func canExport(currentRevision: String) -> Bool {
        state == "current" && latestExportable && revision == currentRevision
            && ReviewDocument.validToken(currentRevision) && ReviewDocument.validToken(token ?? "")
    }
    var label: String {
        switch state {
        case "current": return "结果对应当前已保存译文"
        case "stale": return "旧结果：译文已修改，需要重新生成"
        case "unverified": return "旧版结果无修订凭据，尚未验证"
        case "invalid": return "结果文件已变化或缺失，需要重新生成"
        case "missing": return "尚无当前结果"
        case "incomplete": return "本次运行未成功完成，不能作为最新版导出"
        default: return "未知结果状态，不允许作为最新版导出"
        }
    }
}

/// Counts refer only to text actually supplied to the summary/terminology call.
struct SummaryContextCoverage: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let totalCharacters: Int
    let suppliedCharacters: Int
    let characterLimit: Int
    let totalSegments: Int
    let completeSegments: Int
    let partialSegmentID: Int?
    let sourceSHA256: String
    let inputSHA256: String
    let chunkCount: Int?
    let mergeCount: Int?
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", totalCharacters = "total_characters"
        case suppliedCharacters = "supplied_characters", characterLimit = "character_limit"
        case totalSegments = "total_segments", completeSegments = "complete_segments"
        case partialSegmentID = "partial_segment_id", sourceSHA256 = "source_sha256", inputSHA256 = "input_sha256"
        case chunkCount = "chunk_count", mergeCount = "merge_count"
    }
    var isSupported: Bool {
        guard totalCharacters >= 0, suppliedCharacters >= 0,
              characterLimit > 0, characterLimit <= 1_000_000,
              (0...50_000).contains(totalSegments), (0...totalSegments).contains(completeSegments),
              ReviewDocument.validToken(sourceSHA256), ReviewDocument.validToken(inputSHA256) else { return false }
        switch schemaVersion {
        case 1:
            return chunkCount == nil && mergeCount == nil && suppliedCharacters == min(totalCharacters, characterLimit)
                && (partialSegmentID.map { $0 > 0 && completeSegments < totalSegments } ?? true)
                && (suppliedCharacters != totalCharacters || (completeSegments == totalSegments && partialSegmentID == nil))
        case 2:
            guard let chunkCount, let mergeCount, chunkCount >= 2, chunkCount <= totalCharacters else { return false }
            return suppliedCharacters == totalCharacters && completeSegments == totalSegments
                && totalSegments > 0 && partialSegmentID == nil && sourceSHA256 == inputSHA256
                && (1..<chunkCount).contains(mergeCount)
        default:
            return false
        }
    }
    var notice: String {
        guard isSupported else { return "摘要输入覆盖记录无效，不能确认覆盖范围。" }
        if let chunkCount, let mergeCount {
            return "全文摘要覆盖全部\(totalCharacters)字符和\(totalSegments)个原文段，分\(chunkCount)块并合并\(mergeCount)次。覆盖范围不代表内容准确性。"
        }
        if suppliedCharacters < totalCharacters {
            return "摘要仅依据前\(suppliedCharacters)/\(totalCharacters)字符，完整包含\(completeSegments)/\(totalSegments)个原文段；不代表全文。逐批翻译仍处理全部句段。"
        }
        return "摘要输入覆盖全部\(totalCharacters)字符；这不代表摘要或译文准确性已认证。"
    }
}

// MARK: - User glossary

struct GlossaryEntry: Codable, Sendable, Hashable {
    var en: String
    var zh: String

    var sourceKey: String {
        en.precomposedStringWithCompatibilityMapping
            .split(whereSeparator: \.isWhitespace).joined(separator: " ")
            .folding(options: .caseInsensitive, locale: Locale(identifier: "en_US_POSIX"))
    }
    var pairKey: Self {
        Self(en: sourceKey, zh: zh.precomposedStringWithCanonicalMapping
            .split(whereSeparator: \.isWhitespace).joined(separator: " "))
    }
    var isValid: Bool {
        Self.validText(en, max: 256) && Self.validText(zh, max: 256)
    }
    private static func validText(_ value: String, max: Int) -> Bool {
        !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && value.unicodeScalars.count <= max
            && value.unicodeScalars.allSatisfy { !CharacterSet.controlCharacters.contains($0) }
    }
    static func validEntries(_ entries: [Self], limit: Int = 200) -> Bool {
        entries.count <= limit && entries.allSatisfy(\.isValid)
            && Set(entries.map(\.sourceKey)).count == entries.count
    }
}

struct GlossaryExchange: Codable, Sendable, Equatable {
    var version = 1
    var entries: [GlossaryEntry] = []
    var dismissed: [GlossaryEntry] = []
    var isSupported: Bool {
        version == 1 && GlossaryEntry.validEntries(entries)
            && dismissed.count <= 500 && dismissed.allSatisfy(\.isValid)
            && Set(dismissed.map(\.pairKey)).count == dismissed.count
    }
}

struct GlossaryLibrary: Decodable, Sendable, Equatable {
    let version: Int
    let revision: String
    let entries: [GlossaryEntry]
    let dismissed: [GlossaryEntry]
    var exchange: GlossaryExchange { GlossaryExchange(version: version, entries: entries, dismissed: dismissed) }
    var isSupported: Bool { exchange.isSupported && ReviewDocument.validToken(revision) }
}

struct GlossarySaveRequest: Encodable, Sendable {
    let expectedRevision: String
    let entries: [GlossaryEntry]
    let dismissed: [GlossaryEntry]
    enum CodingKeys: String, CodingKey { case expectedRevision = "expected_revision", entries, dismissed }
}

struct TaskGlossary: Decodable, Sendable, Equatable {
    let version: Int
    let jobID: String
    let token: String
    let canEdit: Bool
    let entries: [GlossaryEntry]
    let candidates: [GlossaryEntry]
    enum CodingKeys: String, CodingKey {
        case version, jobID = "job_id", token, canEdit = "can_edit", entries, candidates
    }
    var isSupported: Bool {
        version == 1 && ReviewDocument.validToken(token) && GlossaryEntry.validEntries(entries)
            && candidates.count <= 200 && candidates.allSatisfy(\.isValid)
    }
}

struct TaskGlossarySaveRequest: Encodable, Sendable {
    let expectedToken: String
    let libraryRevision: String
    let entries: [GlossaryEntry]
    enum CodingKeys: String, CodingKey {
        case expectedToken = "expected_token", libraryRevision = "library_revision", entries
    }
}

struct ReviewDocument: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let revision: String
    let revisionNumber: Int
    let segments: [ReviewSegment]
    let sourceMedia: String?
    let result: ReviewResult
    var contextCoverage: SummaryContextCoverage? = nil
    var sourceRevision: String? = nil
    var translationSourceRevision: String? = nil
    var sourceCurrent: Bool? = nil
    var sourceIsCurrent: Bool { sourceCurrent != false && sourceRevision == translationSourceRevision }
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", revision, revisionNumber = "revision_number"
        case segments, sourceMedia = "source_media", result, contextCoverage = "context_coverage"
        case sourceRevision = "source_revision", translationSourceRevision = "translation_source_revision", sourceCurrent = "source_current"
    }
    static func validToken(_ value: String) -> Bool {
        value.utf8.count == 64 && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }
    var isSupported: Bool {
        guard schemaVersion == 1, Self.validToken(revision), revisionNumber >= 1, segments.count <= 50_000,
              contextCoverage?.isSupported != false,
              sourceRevision.map(Self.validToken) ?? true, translationSourceRevision.map(Self.validToken) ?? true,
              contextCoverage.map({ $0.totalSegments == segments.count }) != false else { return false }
        var ids: Set<Int> = []
        for segment in segments {
            guard segment.id > 0, segment.id <= 2_147_483_647, ids.insert(segment.id).inserted, segment.start.isFinite, segment.end.isFinite,
                  segment.start >= 0, segment.end > segment.start else { return false }
        }
        return true
    }
    var canExportLatest: Bool { isSupported && sourceIsCurrent && result.canExport(currentRevision: revision) }
    func currentEvidence(for segmentID: Int) -> ReviewSegment? {
        guard canExportLatest, let segment = segments.first(where: { $0.id == segmentID }),
              segment.hasSupportedEvidence else { return nil }
        return segment
    }
    func sourceTimingEvidence(for segmentID: Int) -> ReviewTimingEvidence? {
        guard isSupported, sourceIsCurrent, let value = segments.first(where: { $0.id == segmentID })?.timingEvidence,
              value.isSupported else { return nil }
        return value.sourceOnly
    }
    var edits: [ReviewEdit] { segments.map { ReviewEdit(id: $0.id, textZH: $0.textZH) } }
}

struct ReviewEdit: Codable, Sendable, Equatable {
    let id: Int
    let textZH: String
    enum CodingKeys: String, CodingKey { case id, textZH = "text_zh" }
}
struct ReviewSaveRequest: Codable, Sendable {
    let baseRevision: String
    let edits: [ReviewEdit]
    enum CodingKeys: String, CodingKey { case baseRevision = "base_revision", edits }
}
struct ReviewExportRequest: Encodable, Sendable {
    let revision: String
    let resultToken: String
    var qualityToken: String? = nil
    var acknowledgeWarnings: Bool = false
    var destination: String? = nil
    enum CodingKeys: String, CodingKey {
        case revision, resultToken = "result_token", qualityToken = "quality_token", acknowledgeWarnings = "acknowledge_warnings"
        case destination
    }
}

/// Local player navigation, never arbitrary endpoint URLs or escaping paths.
enum ReviewMediaLocation {
    static func currentDubbingURL(jobDirectory: String, document: ReviewDocument?) -> URL? {
        guard let document, document.canExportLatest, let outputs = document.result.outputs else { return nil }
        for key in ["audio", "video"] {
            if let value = outputs[key], let relative = value,
               ["07_output.wav", "07_output.m4a", "07_output.mp4"].contains(relative),
               let target = url(jobDirectory: jobDirectory, relative: relative) {
                return target
            }
        }
        return nil
    }
    static func url(jobDirectory: String, relative: String?) -> URL? {
        guard !jobDirectory.isEmpty, let relative, !relative.isEmpty,
              !relative.hasPrefix("/"), !relative.split(separator: "/").contains("..") else { return nil }
        let root = URL(fileURLWithPath: jobDirectory, isDirectory: true).standardizedFileURL.resolvingSymlinksInPath()
        let target = root.appendingPathComponent(relative).standardizedFileURL.resolvingSymlinksInPath()
        guard target.path.hasPrefix(root.path + "/") else { return nil }
        return target
    }
    static func seekTime(_ seconds: Double, duration: Double?) -> Double? {
        guard seconds.isFinite, seconds >= 0 else { return nil }
        if let duration, duration.isFinite, duration > 0 { return min(seconds, duration) }
        return seconds
    }
    static func playbackRange(start: Double, end: Double, duration: Double?) -> ReviewPlaybackRange? {
        guard start.isFinite, end.isFinite, start >= 0, end > start else { return nil }
        let boundedEnd = duration.flatMap { $0.isFinite && $0 > 0 ? min(end, $0) : nil } ?? end
        guard boundedEnd > start else { return nil }
        return ReviewPlaybackRange(start: start, end: boundedEnd)
    }
}

struct ReviewPlaybackRange: Sendable, Equatable {
    let start: Double
    let end: Double
}

/// Callback identity for seek completion and segment-end observers. Closing or
/// switching a source invalidates callbacks even if they were already queued.
struct ReviewPlaybackState: Sendable {
    private(set) var requestID = UUID()
    private(set) var range: ReviewPlaybackRange?
    private(set) var isFinished = false
    private(set) var isActive = false
    mutating func begin(range: ReviewPlaybackRange?) -> UUID {
        requestID = UUID(); self.range = range; isFinished = false; isActive = true
        return requestID
    }
    func accepts(_ request: UUID) -> Bool { isActive && request == requestID }
    @discardableResult mutating func finish(_ request: UUID) -> Bool {
        guard accepts(request) else { return false }
        requestID = UUID(); isFinished = true; isActive = false
        return true
    }
    mutating func stop() {
        requestID = UUID(); range = nil; isFinished = false; isActive = false
    }
}
