import Foundation

/// V8 checks are structural/signal evidence, not a score for speech accuracy.
struct OutputQualityIssue: Codable, Sendable, Equatable {
    let code: String
    let severity: String
    let stage: String
    let segmentID: Int?
    let start: Double?
    let end: Double?
    enum CodingKeys: String, CodingKey { case code, severity, stage, start, end; case segmentID = "segment_id" }
    var title: String { Self.labels[code] ?? "未知质量问题，暂不允许导出最新版" }
    static let labels: [String: String] = [
        "TTS_SILENCE_FALLBACK": "该句合成失败，使用静音占位",
        "TTS_SILENT_AUDIO": "该句音频没有可测非零采样",
        "TTS_CACHE_UNVERIFIED": "缓存缺少可验证的生成来源，需要重新生成",
        "VOICE_REFERENCE_UNAVAILABLE": "克隆参考不可用；请检查参考音频、文本与模型能力",
        "ASR_TIMING_ESTIMATED": "部分字幕时间按音轨或段长估算，需要校对",
        "ALIGNMENT_GROUPED_TOKENS": "部分短词按相邻词组定位，词组内不提供独立词时间",
        "ALIGNMENT_PHRASE_TIMING": "部分文字仅能定位到短语范围；整组高亮，未获得组内独立词时间",
        "ALIGNMENT_TIMESTAMP_PROJECTED": "模型时间网格略超音轨末端，时间已限制到实际音轨边界；音频未裁剪",
        "ASR_CONTEXT_DISAGREEMENT": "同一原声在不同上下文有两种识别，请对照原音",
        "ASR_LOCAL_RECOVERED": "此句来自异常窗口的局部恢复，请对照原声校对",
        "ALIGN_ESTIMATED_REFLOW": "已按实际配音时长重排估算时间，不代表与原声精确同步",
        "ALIGN_WINDOW_REFLOW": "配音已限制在实际源音频窗口内，窗口内句界仍需校对",
        "ALIGN_REWRITE_FAILED": "时长重写或重新合成失败，保留旧文本并变速",
        "ALIGN_REWRITTEN": "为适配时长改写了配音文字，请校对实际配音文本",
        "ALIGN_PITCH_SHIFT": "使用了可能改变音调的变速回退",
        "ALIGN_BORROWED_PAUSE": "配音延伸至下一句前的停顿",
        "ALIGN_TRUNCATED": "配音超出窗口，发生截断",
        "SUBTITLE_INVALID_INTERVAL": "存在无法放入媒体范围的字幕区间",
        "SUBTITLE_EMPTY_TRANSLATION": "句段缺少中文译文",
        "SUBTITLE_INTERVAL_ADJUSTED": "字幕区间已收敛，请检查句段边界",
        "SUBTITLE_INVALID": "字幕格式或时间线检查失败",
        "SUBTITLE_EMBEDDED_MISSING": "MP4 的中文或双语字幕轨缺失，或轨道标记不正确",
        "SUBTITLE_EMBEDDED_UNVERIFIED": "尚未核验 MP4 中的字幕轨",
        "NO_SPEECH_SEGMENTS": "没有可用语音句段",
        "OUTPUT_FORMAT_FALLBACK": "实际输出格式与选择的预设不同",
        "BACKGROUND_OMITTED": "背景伴奏未能混入输出",
        "MEDIA_INVALID": "成品媒体无法解析或文件异常",
        "MEDIA_MISSING_AUDIO": "成品缺少音轨",
        "MEDIA_MISSING_VIDEO": "视频成品缺少视频轨",
        "MEDIA_DURATION_MISMATCH": "成品音视频时长与配音轨不一致",
        "MEDIA_PROBE_UNAVAILABLE": "媒体检测工具不可用，尚未验证",
        "MEDIA_PROBE_TIMEOUT": "媒体检测超时，尚未验证",
        "MEDIA_TIMING_UNKNOWN": "无法取得流时长，尚未验证",
        "MEDIA_START_OFFSET": "成品音视频的起点偏移过大",
        "PCM_INVALID": "配音采样文件无效或不完整",
        "PCM_SILENT": "整条配音轨为静音",
        "PCM_POSSIBLE_CLIPPING": "检测到较多满幅采样，可能削波失真"
    ]
    var expectedSeverity: String {
        if ["TTS_CACHE_UNVERIFIED", "MEDIA_PROBE_UNAVAILABLE", "MEDIA_PROBE_TIMEOUT", "MEDIA_TIMING_UNKNOWN",
            "SUBTITLE_EMBEDDED_UNVERIFIED"].contains(code) { return "unknown" }
        if ["TTS_SILENCE_FALLBACK", "TTS_SILENT_AUDIO", "ALIGN_TRUNCATED", "SUBTITLE_INVALID_INTERVAL",
            "SUBTITLE_EMPTY_TRANSLATION", "SUBTITLE_INVALID", "NO_SPEECH_SEGMENTS", "MEDIA_INVALID",
            "MEDIA_MISSING_AUDIO", "MEDIA_MISSING_VIDEO", "MEDIA_DURATION_MISMATCH", "MEDIA_START_OFFSET",
            "PCM_INVALID", "PCM_SILENT", "SUBTITLE_EMBEDDED_MISSING"].contains(code) { return "blocker" }
        return "warning"
    }
    var isSupported: Bool {
        guard Self.labels[code] != nil, severity == expectedSeverity,
              ["mux", "synthesize", "align"].contains(stage) else { return false }
        if let segmentID, segmentID < 1 { return false }
        if let start, !start.isFinite || start < 0 { return false }
        if let end, !end.isFinite || end < 0 { return false }
        if let start, let end, end < start { return false }
        return true
    }
}

struct OutputQualitySummary: Codable, Sendable, Equatable {
    let segments: Int?
    let subtitleCues: Int?
    let silenceFallbacks: Int?
    let truncatedSegments: Int?
    enum CodingKeys: String, CodingKey {
        case segments, subtitleCues = "subtitle_cues", silenceFallbacks = "silence_fallbacks", truncatedSegments = "truncated_segments"
    }
}

/// A condition can affect many cues. Grouping changes presentation only; raw
/// records and export eligibility remain unchanged.
struct OutputQualityIssueGroup: Identifiable, Sendable, Equatable {
    let code: String
    let severity: String
    let issues: [OutputQualityIssue]
    var id: String { code + ":" + severity }
    var title: String { issues.first?.title ?? code }
    var segmentIDs: [Int] { Array(Set(issues.compactMap(\.segmentID))).sorted() }
    var recordCount: Int { issues.count }
}

/// A read-only path from one generated result into its saved translation.
struct OutputQualityReviewQueue {
    struct Row: Identifiable {
        let id: Int
        let issues: [OutputQualityIssue]
    }
    let revision: String
    let resultToken: String
    let reportToken: String
    let rows: [Row]
    let isPartial: Bool

    func matches(document: ReviewDocument?, report: OutputQualityReport?) -> Bool {
        guard let document else { return false }
        return document.sourceIsCurrent && document.revision == revision
            && document.result.canExport(currentRevision: revision) && document.result.token == resultToken
            && report?.reportToken == reportToken
    }

    func filtered(to code: String) -> Self? {
        let matches = rows.compactMap { row -> Row? in
            let issues = row.issues.filter { $0.code == code }
            return issues.isEmpty ? nil : Row(id: row.id, issues: issues)
        }
        guard !matches.isEmpty else { return nil }
        return Self(revision: revision, resultToken: resultToken, reportToken: reportToken,
                    rows: matches, isPartial: isPartial)
    }
}

struct OutputQualityMedia: Codable, Sendable, Equatable {
    let requestedFormat: String?
    let actualFormat: String?
    let expectedDuration: Double?
    let audioDuration: Double?
    let videoDuration: Double?
    var subtitleMode: String? = nil
    enum CodingKeys: String, CodingKey {
        case requestedFormat = "requested_format", actualFormat = "actual_format"
        case expectedDuration = "expected_duration", audioDuration = "audio_duration", videoDuration = "video_duration"
        case subtitleMode = "subtitle_mode"
    }
}
struct OutputQualityReport: Codable, Sendable, Equatable {
    let schemaVersion: Int
    let status: String
    let exportAllowed: Bool
    let requiresAcknowledgement: Bool
    let reportToken: String?
    let revision: String?
    let issues: [OutputQualityIssue]
    let summary: OutputQualitySummary
    let media: OutputQualityMedia
    let issueCount: Int
    let issuesTruncated: Bool
    let scope: String
    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version", status, exportAllowed = "export_allowed"
        case requiresAcknowledgement = "requires_acknowledgement", reportToken = "report_token", revision, issues, summary, media
        case issueCount = "issue_count", issuesTruncated = "issues_truncated", scope
    }
    enum DisplayStatus: Equatable {
        case pass, warning, blocked, unknown
        var title: String {
            switch self {
            case .pass: return "结构与信号检查未发现已知问题"
            case .warning: return "已生成，存在需要查看并确认的提示"
            case .blocked: return "输出存在阻断问题，不能导出最新版"
            case .unknown: return "质量证据尚未验证，不能导出最新版"
            }
        }
    }
    var groupedIssues: [OutputQualityIssueGroup] {
        var groups: [OutputQualityIssueGroup] = []
        var keys: [String] = []
        var rows: [String: [OutputQualityIssue]] = [:]
        for issue in issues {
            let key = issue.code + ":" + issue.severity
            if rows[key] == nil { keys.append(key) }
            rows[key, default: []].append(issue)
        }
        for key in keys {
            guard let values = rows[key], let first = values.first else { continue }
            groups.append(OutputQualityIssueGroup(code: first.code, severity: first.severity, issues: values))
        }
        return groups
    }
    var affectedSegmentCount: Int { Set(issues.compactMap(\.segmentID)).count }
    func reviewQueue(for document: ReviewDocument?) -> OutputQualityReviewQueue? {
        guard let document, document.canExportLatest, let resultToken = document.result.token,
              let reportToken else { return nil }
        let state = displayStatus(revision: document.revision)
        guard state == .warning || state == .blocked else { return nil }
        var byID: [Int: [OutputQualityIssue]] = [:]
        for issue in issues {
            guard let id = issue.segmentID, byID[id]?.contains(where: { $0.code == issue.code }) != true else { continue }
            byID[id, default: []].append(issue)
        }
        // Split/merge preserves stable IDs. The document supplies the actual timeline order.
        let rows = document.segments.compactMap { segment in
            byID[segment.id].map { OutputQualityReviewQueue.Row(id: segment.id, issues: $0) }
        }
        guard !rows.isEmpty else { return nil }
        return OutputQualityReviewQueue(revision: document.revision, resultToken: resultToken,
                                        reportToken: reportToken, rows: rows, isPartial: issuesTruncated)
    }
    func onlyEstimatedTimingWarnings(revision current: String?) -> Bool {
        displayStatus(revision: current) == .warning && !issuesTruncated && !issues.isEmpty
            && issues.allSatisfy { ["ASR_TIMING_ESTIMATED", "ALIGN_ESTIMATED_REFLOW", "ALIGN_WINDOW_REFLOW"].contains($0.code) }
    }
    func displayStatus(revision current: String?) -> DisplayStatus {
        guard let current, schemaVersion == 1, scope == "structure_and_signal_not_semantic_or_perceptual",
              ReviewDocument.validToken(current), revision == current,
              ReviewDocument.validToken(reportToken ?? ""), issueCount >= issues.count,
              issues.count <= 1000, issues.allSatisfy({ $0.isSupported }),
              issuesTruncated || issueCount == issues.count else { return .unknown }
        if canOfferExport(revision: current) { return status == "pass" ? .pass : .warning }
        if status == "blocked", !exportAllowed, !requiresAcknowledgement,
           issues.contains(where: { $0.severity == "blocker" }) { return .blocked }
        return .unknown
    }
    func canOfferExport(revision current: String) -> Bool {
        guard schemaVersion == 1, scope == "structure_and_signal_not_semantic_or_perceptual",
              ReviewDocument.validToken(current), revision == current,
              ReviewDocument.validToken(reportToken ?? ""), exportAllowed,
              status == "pass" || status == "warning", issueCount >= issues.count,
              issues.count <= 1000, issues.allSatisfy({ $0.isSupported && $0.severity == "warning" }),
              requiresAcknowledgement == (status == "warning") else { return false }
        if !issuesTruncated && issueCount != issues.count { return false }
        if status == "pass" && (issueCount != 0 || issuesTruncated) { return false }
        if status == "warning" && issueCount == 0 { return false }
        guard let expected = media.expectedDuration, expected.isFinite, expected > 0,
              let actual = media.actualFormat, OutputProfile(rawValue: actual) != nil,
              let requested = media.requestedFormat, OutputProfile(rawValue: requested) != nil else { return false }
        if actual == "srt" {
            return requested == "srt" && media.subtitleMode == "subtitle_only" && media.audioDuration == nil
                && media.videoDuration == nil && (summary.subtitleCues ?? 0) > 0
        }
        guard requested != "srt", media.subtitleMode != "subtitle_only",
              let audio = media.audioDuration, audio.isFinite, audio > 0 else { return false }
        if let mode = media.subtitleMode, mode != "sidecar" {
            guard actual == "mp4", requested == "mp4", ["soft", "burned"].contains(mode) else { return false }
        }
        if actual == "mp4" && media.videoDuration == nil { return false }
        for value in [media.expectedDuration, media.audioDuration, media.videoDuration].compactMap({ $0 }) {
            if !value.isFinite || value <= 0 { return false }
        }
        return true
    }
    func permitsExport(revision: String, acknowledgementToken: String?) -> Bool {
        canOfferExport(revision: revision) && (!requiresAcknowledgement || acknowledgementToken == reportToken)
    }
}

enum OutputProfile: String, Codable, Sendable, CaseIterable, Identifiable {
    case mp4, m4a, wav, srt
    var id: String { rawValue }
    var title: String {
        switch self {
        case .mp4: return "视频 MP4"
        case .m4a: return "音频 M4A"
        case .wav: return "音频 WAV"
        case .srt: return "仅字幕 SRT"
        }
    }
    var detail: String {
        switch self {
        case .mp4: return "保留原视频编码并替换为 AAC 配音轨；需要源视频与 ffmpeg。播放器兼容性取决于原视频编码。"
        case .m4a: return "AAC 192 kb/s 音频，适合日常收听；需要 ffmpeg。"
        case .wav: return "PCM 音频，不再进行有损编码；当前管线为 16 kHz 单声道，不会恢复源录音已丢失的信息。"
        case .srt: return "生成中文字幕与双语字幕，无需配音。"
        }
    }
}

enum MP4Subtitles: String, CaseIterable, Identifiable {
    case external, soft, burned
    var id: String { rawValue }
    var title: String {
        switch self {
        case .external: return "外挂 SRT"
        case .soft: return "内嵌软字幕"
        case .burned: return "烧录字幕"
        }
    }
    var detail: String {
        switch self {
        case .external: return "保留原视频编码，中文字幕和双语字幕作为单独文件。"
        case .soft: return "中文为默认字幕轨。在支持的播放器中可切换为原文与中文双语字幕，也可关闭字幕。"
        case .burned: return "永久把中文字幕绘制到画面，输出视频需要重新编码。"
        }
    }
}
