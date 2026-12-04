//
//  Contract.swift
//  yt2zh
//
//  Codable 模型，与 docs/API_CONTRACT.md 一一对应。
//  服务端字段为 snake_case，本文件通过 CodingKeys 显式映射，
//  不依赖全局 keyDecodingStrategy，保证编解码双向稳定。
//

import Foundation

// MARK: - 基础枚举

/// 质量档："default | high"
enum Quality: String, Codable, Sendable, CaseIterable, Identifiable {
    case `default` = "default"
    case high = "high"
    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .default: return "标准"
        case .high: return "高质量"
        }
    }
}

/// TTS 后端："qwen3_tts | f5_tts | indextts2 | mock"
enum TTSBackend: String, Codable, Sendable, CaseIterable, Identifiable {
    case qwen3TTS = "qwen3_tts"
    case f5TTS = "f5_tts"
    case indexTTS2 = "indextts2"
    case mock = "mock"
    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .qwen3TTS: return "Qwen3-TTS"
        case .f5TTS: return "F5-TTS"
        case .indexTTS2: return "IndexTTS2"
        case .mock: return "Mock"
        }
    }
}

/// 推理后端："omlx | embedded | mock"（v1.1 新增，默认 omlx）
enum BackendMode: String, Codable, Sendable, CaseIterable, Identifiable {
    case omlx = "omlx"
    case embedded = "embedded"
    case mock = "mock"
    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .omlx: return "oMLX"
        case .embedded: return "内置模型"
        case .mock: return "Mock 演示"
        }
    }
}

/// Text service route. Missing fields in saved tasks retain the original oMLX route.
enum TextBackend: String, Codable, Sendable, CaseIterable, Identifiable {
    case omlx, lmstudio
    var id: String { rawValue }
    var displayName: String { self == .omlx ? "oMLX" : "LM Studio" }
}

/// 输出格式。SRT 任务生成中文和双语字幕。
enum OutputFormat: String, Codable, Sendable, CaseIterable, Identifiable {
    case mp4 = "mp4"
    case m4a = "m4a"
    case wav = "wav"
    case srt = "srt"
    var id: String { rawValue }
}

/// 时长对齐动作："none | atempo | rubberband | rewrite | pad"
enum AlignAction: String, Codable, Sendable {
    case none = "none"
    case atempo = "atempo"
    case rubberband = "rubberband"
    case rewrite = "rewrite"
    case pad = "pad"
}

/// Pipeline 阶段标识
enum Stage: String, Codable, Sendable, CaseIterable, Identifiable {
    case download = "download"
    case separate = "separate"
    case transcribe = "transcribe"
    case translate = "translate"
    case synthesize = "synthesize"
    case align = "align"
    case mux = "mux"
    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .download: return "下载"
        case .separate: return "人声分离"
        case .transcribe: return "转写"
        case .translate: return "翻译"
        case .synthesize: return "配音"
        case .align: return "时长对齐"
        case .mux: return "合成"
        }
    }

    var systemImage: String {
        switch self {
        case .download: return "arrow.down.circle"
        case .separate: return "waveform.badge.minus"
        case .transcribe: return "text.bubble"
        case .translate: return "character.book.closed"
        case .synthesize: return "waveform"
        case .align: return "timeline.selection"
        case .mux: return "film.stack"
        }
    }
}

/// 阶段状态："pending|running|done|failed|skipped"
enum StageStatus: String, Codable, Sendable {
    case pending = "pending"
    case running = "running"
    case done = "done"
    case failed = "failed"
    case skipped = "skipped"
}

/// 任务状态："queued | running | paused | done | failed | canceled"
enum JobState: String, Codable, Sendable {
    case queued = "queued"
    case running = "running"
    case paused = "paused"
    case awaitingReview = "awaiting_review"
    case done = "done"
    case failed = "failed"
    case canceled = "canceled"
    /// 服务端未来新增的状态值宽容降级到此 case（解码不失败，UI 显示「未知状态」）
    case unknown = "unknown"

    /// 宽容解析：未知原始值降级为 .unknown 而不是让整个解码失败
    init(tolerantRawValue raw: String) {
        self = JobState(rawValue: raw) ?? .unknown
    }

    var isTerminal: Bool {
        switch self {
        case .done, .failed, .canceled: return true
        // unknown 视为非终态：保持 SSE 重连轮询，靠后续 GET 拿到已知状态后收敛
        case .queued, .running, .paused, .awaitingReview, .unknown: return false
        }
    }
    /// Durable review checkpoints are idle/editable, not terminal success.
    var isIdle: Bool { isTerminal || self == .awaitingReview }
}

/// 日志级别："info|warn|error"
enum LogLevel: String, Codable, Sendable {
    case info = "info"
    case warn = "warn"
    case error = "error"
}

/// Runtime 资源池（API_CONTRACT_V3）：用于多个本地任务的阶段级调度。
enum RuntimeResource: String, Codable, Sendable, CaseIterable, Identifiable {
    case inference = "inference"
    case mediaCPU = "media_cpu"
    case download = "download"
    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .inference: return "模型推理"
        case .mediaCPU: return "媒体处理"
        case .download: return "下载"
        }
    }
}

// MARK: - Word / Segment

/// {"start": 1.24, "end": 1.68, "text": "agents"}
struct Word: Codable, Sendable, Equatable, Identifiable {
    // 服务端无 id 字段；Identifiable 供 SwiftUI 列表使用
    var id: String { "\(start)-\(end)-\(text)" }
    var start: Double
    var end: Double
    var text: String
}

/// Segment —— 转写/翻译/合成的最小单元。
/// text_zh / tts_* / align_* 在未到达对应阶段时为 null/缺省 → 全部声明为可选。
struct Segment: Codable, Sendable, Equatable, Identifiable {
    var id: Int
    var start: Double
    var end: Double
    var text: String
    var textZh: String?
    var speaker: String?
    var words: [Word]?
    var ttsPath: String?
    var ttsDuration: Double?
    var alignRatio: Double?
    var alignAction: AlignAction?

    enum CodingKeys: String, CodingKey {
        case id
        case start
        case end
        case text
        case textZh = "text_zh"
        case speaker
        case words
        case ttsPath = "tts_path"
        case ttsDuration = "tts_duration"
        case alignRatio = "align_ratio"
        case alignAction = "align_action"
    }

    init(id: Int, start: Double, end: Double, text: String,
         textZh: String? = nil, speaker: String? = nil, words: [Word]? = nil,
         ttsPath: String? = nil, ttsDuration: Double? = nil,
         alignRatio: Double? = nil, alignAction: AlignAction? = nil) {
        self.id = id
        self.start = start
        self.end = end
        self.text = text
        self.textZh = textZh
        self.speaker = speaker
        self.words = words
        self.ttsPath = ttsPath
        self.ttsDuration = ttsDuration
        self.alignRatio = alignRatio
        self.alignAction = alignAction
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(Int.self, forKey: .id)
        start = try c.decode(Double.self, forKey: .start)
        end = try c.decode(Double.self, forKey: .end)
        text = try c.decode(String.self, forKey: .text)
        textZh = try c.decodeIfPresent(String.self, forKey: .textZh)
        speaker = try c.decodeIfPresent(String.self, forKey: .speaker)
        words = try c.decodeIfPresent([Word].self, forKey: .words)
        ttsPath = try c.decodeIfPresent(String.self, forKey: .ttsPath)
        ttsDuration = try c.decodeIfPresent(Double.self, forKey: .ttsDuration)
        alignRatio = try c.decodeIfPresent(Double.self, forKey: .alignRatio)
        // 宽容解码：未知的 align_action 字符串降级为 nil 而不是让整个解码失败
        alignAction = try? c.decodeIfPresent(AlignAction.self, forKey: .alignAction)
    }
}

// MARK: - JobOptions

/// 创建任务时的选项（POST /jobs 请求体的 "options" 字段）
struct JobOptions: Codable, Sendable, Equatable {
    var configVersion = 2
    var refreshSource = false
    var reviewBeforeTTS = false
    var reviewBeforeTranslate = false
    var manualGlossary: [GlossaryEntry]? = nil
    var sourceAudioHead: SourceAudioHeadConfiguration? = nil
    var sourceAudioTail: SourceAudioTailConfiguration? = nil
    var services: ProviderServiceConfig = .localDual
    var priority: JobPriority = .normal
    var quality: Quality
    var separateVocals: Bool
    var cloneVoice: Bool
    var voiceRefPath: String?
    var voiceRefText: String?
    var voiceRefStartFrame: Int? = nil
    var voiceRefEndFrame: Int? = nil
    var voiceRefToken: String? = nil
    var voiceRefProcessing: String? = nil
    /// Bind the default preview window as explicit frames too, so its corrected text is never treated as a long-file transcript.
    @discardableResult mutating func bindInspectedReference(_ report: VoiceReferenceInspection) -> Bool {
        guard voiceRefPath.map(TaskReferenceSettings.validPath) == true, report.isSupported, report.usable,
              voiceRefToken == report.selection.token,
              voiceRefStartFrame.map({ $0 == report.selection.startFrame }) ?? (report.selection.startFrame == 0),
              voiceRefEndFrame.map({ $0 == report.selection.endFrame }) ?? true else { return false }
        voiceRefStartFrame = report.selection.startFrame; voiceRefEndFrame = report.selection.endFrame
        return true
    }

    var ttsBackend: TTSBackend
    var ttsModel: String?
    var asrModel: String
    var translateModel: String
    var rewriteModel: String?
    var textBackend: TextBackend
    var lmstudioBaseURL: String?
    var translateQuantization: String?
    var rewriteQuantization: String?
    var maxCharsPerLine: Int
    var asrMaxChars = 160
    var translationMaxChars = 20
    var realignSubtitles: Bool
    var forcedAlignment: ForcedAlignmentMode? = nil
    var output: OutputFormat
    var burnSubtitles: Bool
    var embedSubtitles = false
    var subtitleInputPath: String? = nil
    var mock: Bool
    var backendMode: BackendMode
    /// Historical wire metadata only; services is the authoritative routing snapshot.
    var omlxBaseURL: String?

    enum CodingKeys: String, CodingKey {
        case refreshSource = "refresh_source"
        case reviewBeforeTTS = "review_before_tts"
        case reviewBeforeTranslate = "review_before_translate"
        case manualGlossary = "manual_glossary"
        case sourceAudioHead = "source_audio_head"
        case sourceAudioTail = "source_audio_tail"
        case configVersion = "config_version", services
        case priority
        case quality
        case separateVocals = "separate_vocals"
        case cloneVoice = "clone_voice"
        case voiceRefPath = "voice_ref_path"
        case voiceRefText = "voice_ref_text"
        case voiceRefStartFrame = "voice_ref_start_frame", voiceRefEndFrame = "voice_ref_end_frame", voiceRefToken = "voice_ref_token"
        case voiceRefProcessing = "voice_ref_processing"
        case ttsBackend = "tts_backend"
        case ttsModel = "tts_model"
        case asrModel = "asr_model"
        case translateModel = "translate_model"
        case rewriteModel = "rewrite_model"
        case textBackend = "text_backend"
        case lmstudioBaseURL = "lmstudio_base_url"
        case translateQuantization = "translate_quantization"
        case rewriteQuantization = "rewrite_quantization"
        case maxCharsPerLine = "max_chars_per_line"
        case asrMaxChars = "asr_max_chars", translationMaxChars = "translation_max_chars"
        case realignSubtitles = "realign_subtitles"
        case forcedAlignment = "forced_alignment"
        case output
        case burnSubtitles = "burn_subtitles"
        case embedSubtitles = "embed_subtitles", subtitleInputPath = "subtitle_input_path"
        case mock
        case backendMode = "backend_mode"
        case omlxBaseURL = "omlx_base_url"
    }

    /// Explicit external service preset, also used by the isolated Mock runtime.
    static let externalLocal = JobOptions(
        quality: .default,
        separateVocals: false,
        cloneVoice: true,
        voiceRefPath: nil,
        ttsBackend: .qwen3TTS,
        asrModel: "Qwen3-ASR-1.7B-8bit",
        translateModel: "index-translate-9b",
        maxCharsPerLine: 20,
        realignSubtitles: false,
        output: .mp4,
        burnSubtitles: false,
        mock: false,
        backendMode: .omlx,
        ttsModel: "Qwen3-TTS-12Hz-1.7B-Base-8bit",
        rewriteModel: "index-homura-9b",
        textBackend: .lmstudio,
        translateQuantization: "Q4_K_S",
        rewriteQuantization: "Q4_K_S"
    )

    /// Editable local-first draft; model paths come exclusively from live inspection.
    static var `default`: JobOptions {
        var options = Self.externalLocal
        options.services = BuiltInModels.draft
        options.asrModel = options.services.roles.asr.modelID
        options.ttsModel = options.services.roles.tts.modelID
        options.translateQuantization = nil
        options.rewriteQuantization = nil
        return options
    }

    init(quality: Quality, separateVocals: Bool, cloneVoice: Bool, voiceRefPath: String?,
         ttsBackend: TTSBackend, asrModel: String, translateModel: String,
         maxCharsPerLine: Int, realignSubtitles: Bool, output: OutputFormat,
         burnSubtitles: Bool, mock: Bool, backendMode: BackendMode = .omlx,
         omlxBaseURL: String? = nil, ttsModel: String? = nil,
         rewriteModel: String? = nil, voiceRefText: String? = nil,
         textBackend: TextBackend = .omlx, lmstudioBaseURL: String? = nil,
         translateQuantization: String? = nil, rewriteQuantization: String? = nil,
         services: ProviderServiceConfig = .localDual,
         asrMaxChars: Int = 160, translationMaxChars: Int = 20) {
        self.services = services
        self.asrMaxChars = asrMaxChars
        self.translationMaxChars = translationMaxChars
        self.quality = quality
        self.separateVocals = separateVocals
        self.cloneVoice = cloneVoice
        self.voiceRefPath = voiceRefPath
        self.voiceRefText = voiceRefText
        self.ttsBackend = ttsBackend
        self.ttsModel = ttsModel
        self.asrModel = asrModel
        self.translateModel = translateModel
        self.rewriteModel = rewriteModel
        self.textBackend = textBackend
        self.lmstudioBaseURL = lmstudioBaseURL
        self.translateQuantization = translateQuantization
        self.rewriteQuantization = rewriteQuantization
        self.maxCharsPerLine = maxCharsPerLine
        self.realignSubtitles = realignSubtitles
        self.output = output
        self.burnSubtitles = burnSubtitles
        self.mock = mock
        self.backendMode = backendMode
        self.omlxBaseURL = omlxBaseURL
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        guard try c.decodeIfPresent(Int.self, forKey: .configVersion) == 2, c.contains(.services) else {
            throw DecodingError.dataCorruptedError(forKey: .configVersion, in: c,
                debugDescription: "不支持旧任务配置；请使用当前四角色服务配置创建任务。")
        }
        let raw = try decoder.container(keyedBy: ProviderFieldKey.self)
        guard raw.allKeys.allSatisfy({ CodingKeys(rawValue: $0.stringValue) != nil }) else {
            throw DecodingError.dataCorruptedError(forKey: .configVersion, in: c, debugDescription: "任务配置包含不支持的字段。")
        }
        configVersion = 2
        refreshSource = try c.decodeIfPresent(Bool.self, forKey: .refreshSource) ?? false
        reviewBeforeTTS = try c.decodeIfPresent(Bool.self, forKey: .reviewBeforeTTS) ?? false
        reviewBeforeTranslate = try c.decodeIfPresent(Bool.self, forKey: .reviewBeforeTranslate) ?? false
        manualGlossary = try c.decodeIfPresent([GlossaryEntry].self, forKey: .manualGlossary)
        guard manualGlossary.map({ GlossaryEntry.validEntries($0) }) != false else {
            throw DecodingError.dataCorruptedError(forKey: .manualGlossary, in: c,
                debugDescription: "固定术语格式或数量无效。")
        }
        sourceAudioHead = try c.decodeIfPresent(SourceAudioHeadConfiguration.self, forKey: .sourceAudioHead)
        sourceAudioTail = try c.decodeIfPresent(SourceAudioTailConfiguration.self, forKey: .sourceAudioTail)
        if let head = sourceAudioHead, let tail = sourceAudioTail {
            guard head.sourceSHA256 == tail.sourceSHA256, head.end < tail.start else {
                throw DecodingError.dataCorruptedError(forKey: .sourceAudioHead, in: c,
                    debugDescription: "片头与尾段必须绑定同一源文件，且保留范围不能重叠。")
            }
        }
        services = try c.decode(ProviderServiceConfig.self, forKey: .services)
        do { try services.validate() } catch {
            throw DecodingError.dataCorruptedError(forKey: .services, in: c, debugDescription: error.localizedDescription)
        }
        priority = (try? c.decodeIfPresent(JobPriority.self, forKey: .priority)) ?? .normal
        quality = try c.decode(Quality.self, forKey: .quality)
        separateVocals = try c.decode(Bool.self, forKey: .separateVocals)
        cloneVoice = try c.decode(Bool.self, forKey: .cloneVoice)
        output = try c.decode(OutputFormat.self, forKey: .output)
        do { try services.validate(cloneVoice: output == .srt ? nil : cloneVoice) } catch {
            throw DecodingError.dataCorruptedError(forKey: .services, in: c, debugDescription: error.localizedDescription)
        }
        voiceRefPath = try c.decodeIfPresent(String.self, forKey: .voiceRefPath)
        voiceRefText = try c.decodeIfPresent(String.self, forKey: .voiceRefText)
        voiceRefStartFrame = try c.decodeIfPresent(Int.self, forKey: .voiceRefStartFrame)
        voiceRefEndFrame = try c.decodeIfPresent(Int.self, forKey: .voiceRefEndFrame)
        voiceRefToken = try c.decodeIfPresent(String.self, forKey: .voiceRefToken)
        voiceRefProcessing = try c.decodeIfPresent(String.self, forKey: .voiceRefProcessing)
        guard voiceRefProcessing.map(ReviewDocument.validToken) ?? true else {
            throw DecodingError.dataCorruptedError(forKey: .voiceRefProcessing, in: c, debugDescription: "参考处理指针必须为SHA256。")
        }
        guard voiceRefProcessing == nil || (cloneVoice && voiceRefStartFrame == 0 && voiceRefToken != nil) else {
            throw DecodingError.dataCorruptedError(forKey: .voiceRefProcessing, in: c, debugDescription: "处理参考必须启用克隆并绑定完整参考区间。")
        }
        guard VoiceReferenceRangePolicy.validOptionalFrames(start: voiceRefStartFrame, end: voiceRefEndFrame),
              voiceRefToken.map(ReviewDocument.validToken) ?? true,
              (voiceRefStartFrame == nil && voiceRefToken == nil) || !(voiceRefPath?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true) else {
            throw DecodingError.dataCorruptedError(forKey: .voiceRefStartFrame, in: c, debugDescription: "参考选段必须提供成对有效帧范围，且绑定参考文件。")
        }
        ttsBackend = try c.decode(TTSBackend.self, forKey: .ttsBackend)
        ttsModel = try c.decodeIfPresent(String.self, forKey: .ttsModel)
        asrModel = try c.decode(String.self, forKey: .asrModel)
        translateModel = try c.decode(String.self, forKey: .translateModel)
        rewriteModel = try c.decodeIfPresent(String.self, forKey: .rewriteModel)
        textBackend = try c.decode(TextBackend.self, forKey: .textBackend)
        lmstudioBaseURL = try c.decodeIfPresent(String.self, forKey: .lmstudioBaseURL)
        translateQuantization = try c.decodeIfPresent(String.self, forKey: .translateQuantization)
        rewriteQuantization = try c.decodeIfPresent(String.self, forKey: .rewriteQuantization)
        maxCharsPerLine = try c.decode(Int.self, forKey: .maxCharsPerLine)
        asrMaxChars = try c.decodeIfPresent(Int.self, forKey: .asrMaxChars) ?? 160
        translationMaxChars = try c.decodeIfPresent(Int.self, forKey: .translationMaxChars) ?? 20
        guard (8...240).contains(asrMaxChars), (8...240).contains(translationMaxChars) else {
            throw DecodingError.dataCorruptedError(forKey: .asrMaxChars, in: c, debugDescription: "断句与译文长度必须在 8–240 范围内。")
        }
        realignSubtitles = try c.decode(Bool.self, forKey: .realignSubtitles)
        forcedAlignment = try c.decodeIfPresent(ForcedAlignmentMode.self, forKey: .forcedAlignment)
        guard forcedAlignment == nil || !realignSubtitles else {
            throw DecodingError.dataCorruptedError(forKey: .forcedAlignment, in: c,
                debugDescription: "已知文本强制对齐与二次识别词时间不能同时选择。")
        }
        burnSubtitles = try c.decode(Bool.self, forKey: .burnSubtitles)
        embedSubtitles = try c.decodeIfPresent(Bool.self, forKey: .embedSubtitles) ?? false
        subtitleInputPath = try c.decodeIfPresent(String.self, forKey: .subtitleInputPath)
        guard !(burnSubtitles && embedSubtitles), output == .mp4 || !(burnSubtitles || embedSubtitles) else {
            throw DecodingError.dataCorruptedError(forKey: .burnSubtitles, in: c,
                debugDescription: "内嵌与烧录互斥，仅适用于 MP4。")
        }
        guard subtitleInputPath.map({ TaskReferenceSettings.validPath($0) && URL(fileURLWithPath: $0).pathExtension.lowercased() == "srt" }) != false else {
            throw DecodingError.dataCorruptedError(forKey: .subtitleInputPath, in: c, debugDescription: "原文字幕必须是本地 SRT 文件。")
        }
        mock = try c.decode(Bool.self, forKey: .mock)
        backendMode = try c.decode(BackendMode.self, forKey: .backendMode)
        omlxBaseURL = try c.decodeIfPresent(String.self, forKey: .omlxBaseURL)
    }
}

/// POST /jobs 请求体：{"url": "...", "options": JobOptions}
struct CreateJobRequest: Codable, Sendable {
    var url: String
    var options: JobOptions
}

// MARK: - JobStatus

/// 当前任务正在等待的 Runtime 资源；nil 表示未排队。
struct RuntimeWaitInfo: Codable, Sendable, Equatable {
    var resource: RuntimeResource
    var reason: String
    var position: Int
    var queuedAt: String
    var requiredMemoryGB: Double?
    var availableMemoryGB: Double?
    var models: [String]

    enum CodingKeys: String, CodingKey {
        case resource, reason, position, models
        case queuedAt = "queued_at"
        case requiredMemoryGB = "required_memory_gb"
        case availableMemoryGB = "available_memory_gb"
    }

    init(resource: RuntimeResource, reason: String, position: Int, queuedAt: String,
         requiredMemoryGB: Double? = nil, availableMemoryGB: Double? = nil, models: [String] = []) {
        self.resource = resource; self.reason = reason; self.position = position; self.queuedAt = queuedAt
        self.requiredMemoryGB = requiredMemoryGB; self.availableMemoryGB = availableMemoryGB; self.models = models
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        resource = try c.decode(RuntimeResource.self, forKey: .resource)
        reason = try c.decode(String.self, forKey: .reason)
        position = try c.decode(Int.self, forKey: .position)
        queuedAt = try c.decodeIfPresent(String.self, forKey: .queuedAt) ?? ""
        requiredMemoryGB = try c.decodeIfPresent(Double.self, forKey: .requiredMemoryGB)
        availableMemoryGB = try c.decodeIfPresent(Double.self, forKey: .availableMemoryGB)
        models = try c.decodeIfPresent([String].self, forKey: .models) ?? []
    }
}

struct JobSourcePreview: Codable, Sendable, Equatable {
    var title: String?
    var durationSeconds: Double?
    var coverSHA256: String?

    enum CodingKeys: String, CodingKey {
        case title, durationSeconds = "duration_seconds", coverSHA256 = "cover_sha256"
    }

    var durationLabel: String? {
        guard let seconds = durationSeconds, seconds.isFinite, seconds > 0, seconds <= 1_000_000_000 else { return nil }
        let total = Int(seconds)
        if total >= 3600 { return String(format: "%d:%02d:%02d", total / 3600, total / 60 % 60, total % 60) }
        return String(format: "%d:%02d", total / 60, total % 60)
    }
}

/// 任务状态（GET /jobs、POST /jobs 响应等）
struct JobStatus: Codable, Sendable, Equatable, Identifiable {
    var id: String { jobId }
    var jobId: String
    var url: String
    var title: String?
    var state: JobState
    var currentStage: Stage?
    /// 各阶段状态，key 为阶段名（"download" 等）。用 [String: StageStatus] 而非 [Stage: ...]，
    /// 以便宽容地忽略服务端未来新增的阶段 key。
    var stages: [String: StageStatus]
    var jobDir: String
    /// 失败信息：服务端为 {"code","message","stage"} 对象或 null（ErrorInfo = APIErrorBody）
    var error: ErrorInfo?
    /// v3：阶段真正执行前若受 Runtime 限流，此字段描述等待资源/队列位置。
    var runtimeWait: RuntimeWaitInfo?
    var createdAt: String
    var reviewCheckpoint: ReviewCheckpointState? = nil
    var sourceReviewCheckpoint: SourceReviewCheckpointState? = nil
    var reviewCheckpointKind: ReviewCheckpointKind? = nil
    var outputFormat: OutputFormat? = nil
    var subtitleImported: Bool? = nil
    var sourcePreview: JobSourcePreview? = nil

    enum CodingKeys: String, CodingKey {
        case jobId = "job_id"
        case url
        case title
        case state
        case currentStage = "current_stage"
        case stages
        case jobDir = "job_dir"
        case error
        case runtimeWait = "runtime_wait"
        case createdAt = "created_at"
        case reviewCheckpoint = "review_checkpoint"
        case sourceReviewCheckpoint = "source_review_checkpoint", reviewCheckpointKind = "review_checkpoint_kind"
        case sourcePreview = "source_preview"
        case outputFormat = "output_format", subtitleImported = "subtitle_imported"
    }

    init(jobId: String, url: String, title: String?, state: JobState,
         currentStage: Stage?, stages: [String: StageStatus], jobDir: String,
         error: ErrorInfo?, runtimeWait: RuntimeWaitInfo? = nil, createdAt: String) {
        self.jobId = jobId
        self.url = url
        self.title = title
        self.state = state
        self.currentStage = currentStage
        self.stages = stages
        self.jobDir = jobDir
        self.error = error
        self.runtimeWait = runtimeWait
        self.createdAt = createdAt
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        jobId = try c.decode(String.self, forKey: .jobId)
        url = try c.decode(String.self, forKey: .url)
        title = try c.decodeIfPresent(String.self, forKey: .title)
        sourcePreview = try? c.decodeIfPresent(JobSourcePreview.self, forKey: .sourcePreview)
        // 宽容解码：未知 state 字符串降级为 .unknown 而不是让整个解码失败
        let rawState = try c.decodeIfPresent(String.self, forKey: .state) ?? ""
        state = JobState(tolerantRawValue: rawState)
        // 宽容解码：current_stage 为 null 或未知字符串时降级为 nil
        currentStage = try? c.decodeIfPresent(Stage.self, forKey: .currentStage)
        let rawStages = try c.decodeIfPresent([String: String].self, forKey: .stages) ?? [:]
        var parsed: [String: StageStatus] = [:]
        for (key, value) in rawStages {
            parsed[key] = StageStatus(rawValue: value) ?? .pending
        }
        stages = parsed
        jobDir = try c.decodeIfPresent(String.self, forKey: .jobDir) ?? ""
        // error 契约形态为 {"code","message","stage"} 对象 | null；
        // 宽容兼容历史/异常形态：纯字符串包装为 message，其余不可解析形态降级为 nil
        if let info = try? c.decodeIfPresent(ErrorInfo.self, forKey: .error) {
            error = info
        } else if let legacy = try? c.decodeIfPresent(String.self, forKey: .error) {
            error = ErrorInfo(code: "UNKNOWN", message: legacy, stage: nil)
        } else {
            error = nil
        }
        runtimeWait = try c.decodeIfPresent(RuntimeWaitInfo.self, forKey: .runtimeWait)
        reviewCheckpoint = try c.decodeIfPresent(ReviewCheckpointState.self, forKey: .reviewCheckpoint)
        sourceReviewCheckpoint = try c.decodeIfPresent(SourceReviewCheckpointState.self, forKey: .sourceReviewCheckpoint)
        reviewCheckpointKind = try c.decodeIfPresent(ReviewCheckpointKind.self, forKey: .reviewCheckpointKind)
        guard sourceReviewCheckpoint?.isSupported != false else {
            throw DecodingError.dataCorruptedError(forKey: .sourceReviewCheckpoint, in: c,
                debugDescription: "翻译前原文检查点记录无效。")
        }
        outputFormat = try c.decodeIfPresent(OutputFormat.self, forKey: .outputFormat)
        subtitleImported = try c.decodeIfPresent(Bool.self, forKey: .subtitleImported)
        guard reviewCheckpoint?.isSupported != false else {
            throw DecodingError.dataCorruptedError(forKey: .reviewCheckpoint, in: c,
                debugDescription: "配音前校对修订记录无效。")
        }
        createdAt = try c.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
    }

    func stageStatus(_ stage: Stage) -> StageStatus {
        stages[stage.rawValue] ?? .pending
    }
}

// MARK: - 任务产物（SSE "job" 事件携带）

/// {"video": "...", "audio": "...", "srt_zh": "...", "srt_bilingual": "..."}（均可缺省）
struct JobOutputs: Codable, Sendable, Equatable {
    var video: String?
    var audio: String?
    var srtZh: String?
    var srtBilingual: String?

    enum CodingKeys: String, CodingKey {
        case video
        case audio
        case srtZh = "srt_zh"
        case srtBilingual = "srt_bilingual"
    }

    /// 一个最终产物条目（供 SwiftUI ForEach 使用）
    struct Entry: Identifiable, Sendable {
        var id: String { name }
        let name: String
        let path: String
    }

    /// 返回产物条目列表，保持契约中的固定顺序
    var entries: [Entry] {
        var result: [Entry] = []
        if let video { result.append(Entry(name: "配音视频 (MP4)", path: video)) }
        if let audio { result.append(Entry(name: "配音音频 (M4A)", path: audio)) }
        if let srtZh { result.append(Entry(name: "中文字幕 (SRT)", path: srtZh)) }
        if let srtBilingual { result.append(Entry(name: "双语字幕 (SRT)", path: srtBilingual)) }
        return result
    }
}

// MARK: - SSE 事件（GET /jobs/{id}/events）
// 每行 "data: {...}\n\n"，类型字段 "type"：
//   {"type":"stage",    "stage":"transcribe","status":"running"}
//   {"type":"progress", "stage":"synthesize","done":12,"total":87,"message":"seg_0012"}
//   {"type":"log",      "level":"info|warn|error","message":"..."}
//   {"type":"job",      "state":"done","outputs":{...}}
//   {"type":"queue",    "status":"waiting","resource":"inference","position":1,...}
//   {"type":"heartbeat"}
//   {"type":"engine",   "ok":true,"from":"...","to":"...","message":"..."}（v2 §4：引擎更新终态）

/// v2 §4：SSE "engine" 终态事件负载（引擎更新结果，与具体 job 无关，
/// 经 JobStore 广播给设置页/错误引导）
struct EngineUpdateOutcome: Sendable, Equatable {
    var ok: Bool
    var from: String?
    var to: String?
    var message: String?
}

struct NativeInferenceActivity: Decodable, Sendable {
    enum Phase: String, Decodable, Sendable { case loading, prefill, generate, complete, stopped }
    struct Metrics: Decodable, Sendable {
        let phase: Phase
        let promptTokens, processedTokens, cachedTokens, generatedTokens: Int?
        let tokensPerSecond: Double?
        enum CodingKeys: String, CodingKey {
            case phase, promptTokens = "prompt_tokens", processedTokens = "processed_tokens"
            case cachedTokens = "cached_tokens", generatedTokens = "generated_tokens"
            case tokensPerSecond = "tokens_per_second"
        }
    }
    let stage: Stage
    let role, model, requestID: String
    let activity: Metrics
    enum CodingKeys: String, CodingKey { case stage, role, model, requestID = "request_id", activity }
}

enum JobEvent: Sendable {
    case stage(stage: Stage, status: StageStatus, sourcePreview: JobSourcePreview? = nil)
    case progress(stage: Stage, done: Int, total: Int, message: String?)
    case inference(NativeInferenceActivity)
    case log(level: LogLevel, message: String)
    case job(state: JobState, outputs: JobOutputs?, checkpointKind: ReviewCheckpointKind? = nil,
             sourceCheckpoint: SourceReviewCheckpointState? = nil)
    case queue(status: String, resource: RuntimeResource, reason: String?, position: Int?, requiredMemoryGB: Double?, availableMemoryGB: Double?, models: [String])
    case heartbeat
    case engine(EngineUpdateOutcome)
}

extension JobEvent: Decodable {
    private enum EventType: String, Decodable {
        case stage = "stage"
        case progress = "progress"
        case inference = "inference"
        case log = "log"
        case job = "job"
        case queue = "queue"
        case heartbeat = "heartbeat"
        case engine = "engine"
    }

    private enum CodingKeys: String, CodingKey {
        case type
        case stage
        case status
        case sourcePreview = "source_preview"
        case done
        case total
        case message
        case reason
        case level
        case state
        case outputs
        case reviewCheckpointKind = "review_checkpoint_kind", sourceReviewCheckpoint = "source_review_checkpoint"
        case resource
        case position
        case requiredMemoryGB = "required_memory_gb"
        case availableMemoryGB = "available_memory_gb"
        case models
        case ok
        case from
        case to
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let type = try c.decode(EventType.self, forKey: .type)
        switch type {
        case .inference:
            self = .inference(try NativeInferenceActivity(from: decoder))
        case .stage:
            let stage = try c.decode(Stage.self, forKey: .stage)
            let status = try c.decode(StageStatus.self, forKey: .status)
            self = .stage(stage: stage, status: status,
                          sourcePreview: try? c.decodeIfPresent(JobSourcePreview.self, forKey: .sourcePreview))
        case .progress:
            let stage = try c.decode(Stage.self, forKey: .stage)
            let done = try c.decode(Int.self, forKey: .done)
            let total = try c.decode(Int.self, forKey: .total)
            let message = try c.decodeIfPresent(String.self, forKey: .message)
            self = .progress(stage: stage, done: done, total: total, message: message)
        case .log:
            let level = (try? c.decode(LogLevel.self, forKey: .level)) ?? .info
            let message = try c.decode(String.self, forKey: .message)
            self = .log(level: level, message: message)
        case .job:
            // 宽容解码：未知 state 字符串降级为 .unknown 而不是丢弃整个 job 事件
            let rawState = try c.decodeIfPresent(String.self, forKey: .state) ?? ""
            let outputs = try c.decodeIfPresent(JobOutputs.self, forKey: .outputs)
            let kind = try c.decodeIfPresent(ReviewCheckpointKind.self, forKey: .reviewCheckpointKind)
            let checkpoint = try c.decodeIfPresent(SourceReviewCheckpointState.self, forKey: .sourceReviewCheckpoint)
            guard checkpoint?.isSupported != false else {
                throw DecodingError.dataCorruptedError(forKey: .sourceReviewCheckpoint, in: c,
                    debugDescription: "翻译前原文检查点事件无效。")
            }
            self = .job(state: JobState(tolerantRawValue: rawState), outputs: outputs, checkpointKind: kind, sourceCheckpoint: checkpoint)
        case .queue:
            let status = try c.decodeIfPresent(String.self, forKey: .status) ?? "waiting"
            let resource = try c.decode(RuntimeResource.self, forKey: .resource)
            let reason = try c.decodeIfPresent(String.self, forKey: .reason)
            let position = try c.decodeIfPresent(Int.self, forKey: .position)
            let requiredMemoryGB = try c.decodeIfPresent(Double.self, forKey: .requiredMemoryGB)
            let availableMemoryGB = try c.decodeIfPresent(Double.self, forKey: .availableMemoryGB)
            let models = try c.decodeIfPresent([String].self, forKey: .models) ?? []
            self = .queue(status: status, resource: resource, reason: reason, position: position, requiredMemoryGB: requiredMemoryGB, availableMemoryGB: availableMemoryGB, models: models)
        case .heartbeat:
            self = .heartbeat
        case .engine:
            // 宽容解码：ok 缺省视为失败事件；from/to/message 均可缺省
            let ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
            let from = try c.decodeIfPresent(String.self, forKey: .from)
            let to = try c.decodeIfPresent(String.self, forKey: .to)
            let message = try c.decodeIfPresent(String.self, forKey: .message)
            self = .engine(EngineUpdateOutcome(ok: ok, from: from, to: to, message: message))
        }
    }
}

// MARK: - REST 辅助模型

/// GET /health 响应：{"ok": true, "version": "0.6.0", "models": {...loaded}}
struct HealthResponse: Codable, Sendable {
    var ok: Bool
    var version: String
    /// 模型加载状态表（key 为模型名，value 为是否已加载；结构未在契约中固定，宽容解析）
    var models: [String: Bool]

    enum CodingKeys: String, CodingKey {
        case ok, version, models
    }

    init(ok: Bool, version: String, models: [String: Bool]) {
        self.ok = ok
        self.version = version
        self.models = models
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        version = try c.decodeIfPresent(String.self, forKey: .version) ?? "unknown"
        models = (try? c.decodeIfPresent([String: Bool].self, forKey: .models)) ?? [:]
    }
}

/// GET /runtime/status（API_CONTRACT_V3）
struct RuntimeResourceStatus: Codable, Sendable, Equatable {
    var limit: Int
    var active: Int
    var waiting: Int
}

struct RuntimeMemoryStatus: Codable, Sendable, Equatable {
    var totalGB: Double
    var availableGB: Double
    var admissibleGB: Double?
    var reservedActiveGB: Double
    var reserveGB: Double
    var maxFraction: Double
    var pressure: String
    var source: String
    enum CodingKeys: String, CodingKey {
        case pressure, source
        case totalGB = "total_gb"; case availableGB = "available_gb"; case admissibleGB = "admissible_gb"
        case reservedActiveGB = "reserved_active_gb"; case reserveGB = "reserve_gb"; case maxFraction = "max_fraction"
    }
}

struct RuntimeModelHint: Codable, Sendable, Equatable, Identifiable {
    var model: String; var uses: Int; var active: Int; var estimatedGB: Double; var lastUsedAt: String?
    var provider: String? = nil
    var origin: String? = nil
    // Optional components preserve old snapshots without inventing a provider,
    // and keep equal model names at separate services/origins distinct.
    var id: [String?] { [provider, origin, model] }
    var serviceName: String {
        switch provider {
        case "omlx": "oMLX"
        case "lmstudio": "LM Studio"
        case "mlx_serve": "MLX-Serve"
        case "embedded": "内置模型"
        case "local": "本地处理"
        case nil, "": "服务未知"
        default: provider ?? "服务未知"
        }
    }
    enum CodingKeys: String, CodingKey {
        case model, uses, active, provider, origin
        case estimatedGB = "estimated_gb"; case lastUsedAt = "last_used_at"
    }
}

struct RuntimeResidencyStatus: Codable, Sendable, Equatable {
    var managedBy: String
    var truth: String
    var recentModels: [RuntimeModelHint]
    enum CodingKeys: String, CodingKey { case truth; case managedBy = "managed_by"; case recentModels = "recent_models" }
}

struct RuntimeStatusResponse: Codable, Sendable, Equatable {
    var resources: [String: RuntimeResourceStatus]
    var memory: RuntimeMemoryStatus?
    var residency: RuntimeResidencyStatus?
}

/// POST /runtime/preflight
struct RuntimePreflightRequest: Codable, Sendable {
    var options: JobOptions
}

struct RuntimePreflightResponse: Codable, Sendable, Equatable {
    var ok: Bool
    var backendMode: String
    var requiredModels: [String]
    var missingModels: [String]
    var inventoryComplete: Bool
    var message: String
    var estimatedPeakGB: Double?
    var modelFootprintsGB: [String: Double]?
    var memoryBudget: RuntimeMemoryBudget?
    var services: [String: RuntimePreflightService]? = nil
    var memoryScope: String? = nil
    var estimateBasis: String? = nil
    var clientWorkingSetGB: Double? = nil
    var modelFootprintsBasis: String? = nil

    enum CodingKeys: String, CodingKey {
        case ok, message, services
        case backendMode = "backend_mode"
        case requiredModels = "required_models"
        case missingModels = "missing_models"
        case inventoryComplete = "inventory_complete"
        case estimatedPeakGB = "estimated_peak_gb"
        case modelFootprintsGB = "model_footprints_gb"
        case memoryBudget = "memory_budget"
        case memoryScope = "memory_scope", estimateBasis = "estimate_basis"
        case clientWorkingSetGB = "client_working_set_gb", modelFootprintsBasis = "model_footprints_basis"
    }
}

struct RuntimePreflightService: Codable, Sendable, Equatable {
    var ok: Bool
    var requiredModels: [String]
    var missingModels: [String]
    var inventoryComplete: Bool
    var inventoryModels: [String]?
    var message: String
    enum CodingKeys: String, CodingKey {
        case ok, message
        case requiredModels = "required_models", missingModels = "missing_models"
        case inventoryComplete = "inventory_complete", inventoryModels = "inventory_models"
    }
}

/// GET /models：sidecar 只声明支持清单，真实安装状态由 oMLX 管理。
struct ModelsResponse: Codable, Sendable {
    var downloaded: [String]
    var available: [String]
    var supported: [String]
    var managedBy: String?
    var inventoryComplete: Bool

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        downloaded = try c.decodeIfPresent([String].self, forKey: .downloaded) ?? []
        available = try c.decodeIfPresent([String].self, forKey: .available) ?? []
        supported = try c.decodeIfPresent([String].self, forKey: .supported) ?? available
        managedBy = try c.decodeIfPresent(String.self, forKey: .managedBy)
        inventoryComplete = try c.decodeIfPresent(Bool.self, forKey: .inventoryComplete) ?? true
    }
    private enum CodingKeys: String, CodingKey {
        case downloaded, available, supported
        case managedBy = "managed_by"
        case inventoryComplete = "inventory_complete"
    }
}

// MARK: - 引擎管理（API_CONTRACT_V2 §2）

/// GET /engine/status 响应中单个组件的状态。
/// ytdlp 有 managed 字段（true=App 托管可更新）；ffmpeg 无 managed → 解码回退 false。
struct EngineComponentStatus: Codable, Sendable, Equatable {
    var version: String?
    var path: String?
    var managed: Bool
    var updatePolicy: String? = nil

    init(version: String? = nil, path: String? = nil, managed: Bool = false) {
        self.version = version
        self.path = path
        self.managed = managed
    }

    private enum CodingKeys: String, CodingKey { case version, path, managed; case updatePolicy = "update_policy" }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = try c.decodeIfPresent(String.self, forKey: .version)
        path = try c.decodeIfPresent(String.self, forKey: .path)
        managed = try c.decodeIfPresent(Bool.self, forKey: .managed) ?? false
        updatePolicy = try c.decodeIfPresent(String.self, forKey: .updatePolicy)
    }
}

/// GET /engine/status 响应中的更新检查信息（available/latest 允许为 null：离线/检查失败）
struct EngineUpdateInfo: Codable, Sendable, Equatable {
    var available: Bool?
    var latest: String?
    /// 上次检查时间（iso8601 字符串，原样展示）
    var checkedAt: String?

    enum CodingKeys: String, CodingKey {
        case available
        case latest
        case checkedAt = "checked_at"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        available = try c.decodeIfPresent(Bool.self, forKey: .available)
        latest = try c.decodeIfPresent(String.self, forKey: .latest)
        checkedAt = try c.decodeIfPresent(String.self, forKey: .checkedAt)
    }
}

/// GET /engine/status 响应：
/// {"ytdlp": {...}, "ffmpeg": {...}, "update": {"available","latest","checked_at"}}
struct EngineStatus: Codable, Sendable, Equatable {
    var ytdlp: EngineComponentStatus
    var ffmpeg: EngineComponentStatus
    var update: EngineUpdateInfo?

    private enum CodingKeys: String, CodingKey { case ytdlp, ffmpeg, update }

    init(ytdlp: EngineComponentStatus, ffmpeg: EngineComponentStatus, update: EngineUpdateInfo?) {
        self.ytdlp = ytdlp
        self.ffmpeg = ffmpeg
        self.update = update
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        // 宽容解码：组件缺失/字段漂移时给空壳而不是让整个状态查询失败
        ytdlp = (try? c.decodeIfPresent(EngineComponentStatus.self, forKey: .ytdlp)) ?? EngineComponentStatus()
        ffmpeg = (try? c.decodeIfPresent(EngineComponentStatus.self, forKey: .ffmpeg)) ?? EngineComponentStatus()
        update = try? c.decodeIfPresent(EngineUpdateInfo.self, forKey: .update)
    }
}

/// POST /engine/update 即时响应：{"ok": true, "started": true}。
/// 仅表示"已启动"（from/to 为 null，非终态）；真正的更新终态
/// {"type":"engine","ok","from","to","message"} 只经 GET /engine/events（SSE）下发。
struct EngineUpdateResult: Codable, Sendable {
    var ok: Bool
    /// true=更新已启动；缺省/null 视为未明确（宽容解码）
    var started: Bool?
    var from: String?
    var to: String?

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        started = try c.decodeIfPresent(Bool.self, forKey: .started)
        from = try c.decodeIfPresent(String.self, forKey: .from)
        to = try c.decodeIfPresent(String.self, forKey: .to)
    }
    private enum CodingKeys: String, CodingKey { case ok, started, from, to }
}

/// GET /jobs/{id}/logs?tail=N 响应：{"lines": [...]}（job.log 落盘历史日志）
struct JobLogsResponse: Codable, Sendable {
    var lines: [String]

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        lines = try c.decodeIfPresent([String].self, forKey: .lines) ?? []
    }
    private enum CodingKeys: String, CodingKey { case lines }
}

/// POST /jobs/{id}/rerun 请求体：{"from_stage": "translate"}
struct RerunRequest: Codable, Sendable {
    var fromStage: String
    var retryUnknown: Bool
    enum CodingKeys: String, CodingKey { case fromStage = "from_stage", retryUnknown = "retry_unknown" }
    init(fromStage: Stage, retryUnknown: Bool = false) {
        self.fromStage = fromStage.rawValue
        self.retryUnknown = retryUnknown
    }
}

/// PUT /jobs/{id}/artifacts/translate 请求体：{"segments": [Segment]}
struct SaveTranslationRequest: Codable, Sendable {
    var segments: [Segment]
}

/// PUT /jobs/{id}/artifacts/translate 响应：{"ok": true}
struct OkResponse: Codable, Sendable {
    var ok: Bool
}

/// 翻译阶段产物（GET /jobs/{id}/artifacts/translate → 04_translation.json）。
/// 契约未固定包装形态：ARCHITECTURE §4 描述为 "segments 增加 text_zh、terms[]"，
/// 因此解码时同时兼容 {"segments": [...], "terms": ...} 与裸数组 [Segment] 两种形态。
struct TranslationArtifact: Sendable {
    var segments: [Segment]
    /// 术语表（结构未固定，保留原始 JSON 供将来展示）
    var termsJSON: String?
}

extension TranslationArtifact: Decodable {
    private enum CodingKeys: String, CodingKey { case segments, terms }

    init(from decoder: Decoder) throws {
        // 先尝试裸数组形态
        if let container = try? decoder.singleValueContainer(),
           let bare = try? container.decode([Segment].self) {
            segments = bare
            termsJSON = nil
            return
        }
        let c = try decoder.container(keyedBy: CodingKeys.self)
        segments = try c.decode([Segment].self, forKey: .segments)
        // terms 保留为原始 JSON 字符串（不假设其内部结构）
        if let anyValue = try? c.decode(AnyCodable.self, forKey: .terms),
           let data = try? JSONEncoder().encode(anyValue),
           let str = String(data: data, encoding: .utf8) {
            termsJSON = str
        } else {
            termsJSON = nil
        }
    }
}

/// 最小 AnyCodable，仅用于把未知结构的 terms 字段无损转回 JSON 字符串
enum AnyCodable: Codable, Sendable {
    case string(String)
    case int(Int)
    case double(Double)
    case bool(Bool)
    case array([AnyCodable])
    case object([String: AnyCodable])
    case null

    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null; return }
        if let v = try? c.decode(Bool.self) { self = .bool(v); return }
        if let v = try? c.decode(Int.self) { self = .int(v); return }
        if let v = try? c.decode(Double.self) { self = .double(v); return }
        if let v = try? c.decode(String.self) { self = .string(v); return }
        if let v = try? c.decode([AnyCodable].self) { self = .array(v); return }
        if let v = try? c.decode([String: AnyCodable].self) { self = .object(v); return }
        throw DecodingError.dataCorruptedError(in: c, debugDescription: "Unsupported JSON value")
    }

    func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .string(let v): try c.encode(v)
        case .int(let v): try c.encode(v)
        case .double(let v): try c.encode(v)
        case .bool(let v): try c.encode(v)
        case .array(let v): try c.encode(v)
        case .object(let v): try c.encode(v)
        case .null: try c.encodeNil()
        }
    }
}

// MARK: - 错误约定（API_CONTRACT §4）
// REST 错误：{"error": {"code": "...", "message": "...", "stage": "..."}}，HTTP 4xx/5xx

/// 契约错误码常量（v2 §3 新增引擎相关错误引导码）
enum ErrorCodes {
    /// download 阶段 yt-dlp 报 extractor/sign/HTTP 403 类错误 → UI 提供「更新 yt-dlp」按钮
    static let ytdlpOutdated = "YTDLP_OUTDATED"
    /// POST /engine/update 409：yt-dlp 为用户自装（PATH），App 不托管更新
    static let engineUnmanaged = "ENGINE_UNMANAGED"
    /// POST /engine/update 409：已有更新在进行中
    static let engineUpdateBusy = "ENGINE_UPDATE_BUSY"
}

struct APIErrorBody: Codable, Sendable, Equatable {
    var code: String
    var message: String
    var stage: String?
}

/// JobStatus.error 的契约形态与 REST 错误体同为 {"code","message","stage"}，
/// 直接复用同一模型（Python 侧 pydantic 也叫 ErrorInfo，保持三方命名一致）
typealias ErrorInfo = APIErrorBody

struct APIErrorEnvelope: Codable, Sendable {
    var error: APIErrorBody
}

/// SidecarClient 抛出的统一错误类型
enum SidecarError: Error, Sendable, CustomStringConvertible, LocalizedError {
    var errorDescription: String? { description }
    /// HTTP 层错误（含服务端返回的结构化 error body）
    case api(statusCode: Int, code: String, message: String, stage: String?)
    /// HTTP 层错误（响应体无法按契约解析）
    case http(statusCode: Int, body: String)
    /// 网络/编解码等底层错误
    case underlying(String)
    /// sidecar 未就绪（未启动或重启中）
    case notReady

    var description: String {
        switch self {
        case .api(let statusCode, let code, let message, let stage):
            if let stage { return "[\(statusCode)] \(code) @\(stage): \(message)" }
            return "[\(statusCode)] \(code): \(message)"
        case .http(let statusCode, let body):
            return "HTTP \(statusCode): \(body.prefix(300))"
        case .underlying(let message):
            return message
        case .notReady:
            return "Sidecar 尚未就绪"
        }
    }
}

// MARK: - UI 辅助：七阶段 → 五段进度映射
// R3 §5 UI 范式：下载/转写/翻译/配音/合成 五段进度条。

/// 五段进度组（UI 层概念，不属于通信契约）
enum StageGroup: String, CaseIterable, Identifiable, Sendable {
    case download = "下载"
    case transcribe = "转写"
    case translate = "翻译"
    case synthesize = "配音"
    case mux = "合成"

    var id: String { rawValue }

    var systemImage: String {
        switch self {
        case .download: return "arrow.down.circle"
        case .transcribe: return "text.bubble"
        case .translate: return "character.book.closed"
        case .synthesize: return "waveform"
        case .mux: return "film.stack"
        }
    }

    /// 该组包含的 pipeline 阶段（顺序即执行顺序）
    var stages: [Stage] {
        switch self {
        case .download: return [.download]
        case .transcribe: return [.separate, .transcribe]
        case .translate: return [.translate]
        case .synthesize: return [.synthesize]
        case .mux: return [.align, .mux]
        }
    }

    /// 组内聚合状态：failed > running > done(全部 done/skipped) > pending
    func aggregateStatus(_ stages: [String: StageStatus]) -> StageStatus {
        var sawDoneOrSkipped = false
        var sawPending = false
        for stage in self.stages {
            switch stages[stage.rawValue] ?? .pending {
            case .failed: return .failed
            case .running: return .running
            case .done, .skipped: sawDoneOrSkipped = true
            case .pending: sawPending = true
            }
        }
        if sawPending { return .pending }
        return sawDoneOrSkipped ? .done : .pending
    }
}
