import Foundation

struct ReviewProblem: Identifiable, Sendable, Equatable {
    let id: String
    let title: String
    let detail: String
    let action: String
    let sourceEvidence: [String]
    let targetEvidence: [String]
    init(id: String, title: String, detail: String, action: String,
         sourceEvidence: [String] = [], targetEvidence: [String] = []) {
        self.id = id; self.title = title; self.detail = detail; self.action = action
        self.sourceEvidence = sourceEvidence; self.targetEvidence = targetEvidence
    }
}

/// These are reasons to review a sentence, not a translation/voice quality
/// score. Draft text and the text that an existing audio actually used differ.
enum ReviewProblemPolicy {
    static let timingNotices: Set<String> = [
        "ASR_TIMING_ESTIMATED", "ALIGN_WINDOW_REFLOW", "ALIGN_ESTIMATED_REFLOW"
    ]

    static func problems(draft: ReviewSegment, saved: ReviewSegment?, evidence: ReviewSegment?,
                         hasConflict: Bool, sourceIsCurrent: Bool = true) -> [ReviewProblem] {
        var values: [ReviewProblem] = []
        if hasConflict {
            values.append(ReviewProblem(id: "conflict", title: "草稿与服务端冲突",
                detail: "先逐句选择保留草稿或服务端版本，再保存；试听不会提交文字。", action: "处理文字冲突"))
        }
        if draft.textZH.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            values.append(ReviewProblem(id: "empty", title: "中文译文为空",
                detail: "补齐本句译文后再保存和重配。", action: "编辑译文"))
        }
        if let saved, draft.hasSameSource(as: saved), draft.textZH == saved.textZH,
           let assessment = saved.textReview {
            if assessment.isSupported {
                if let reason = assessment.unavailableReason {
                    values.append(ReviewProblem(id: "text-review-not-run", title: "文字核对未运行",
                        detail: reason, action: "对照原文人工校对；未分析不代表译文无问题"))
                } else {
                    values += assessment.issues.enumerated().map { index, issue in
                        ReviewProblem(id: "text-review-\(index)-\(issue.code)", title: issue.title,
                            detail: issue.detail, action: "对照原文片段并核对译文；提示不会自动改稿",
                            sourceEvidence: issue.sourceEvidence, targetEvidence: issue.targetEvidence)
                    }
                }
            } else {
                values.append(ReviewProblem(id: "text-review-unavailable", title: "文字核对提示不可用",
                    detail: "当前提示的版本或内容不受支持，不能据此判断译文无问题。",
                    action: "重新载入；如仍不可用，请对照原文人工校对"))
            }
        }
        if sourceIsCurrent, !hasConflict, let saved, draft.hasSameSource(as: saved), draft.textZH == saved.textZH,
           let duration = saved.durationReview, duration.isSupported, ["tight", "over"].contains(duration.risk) {
            values.append(ReviewProblem(id: "duration-risk", title: duration.riskLabel,
                detail: duration.timingSummary, action: duration.suggestion))
        }
        // A local edit alone does not imply that duration rewriting changed the
        // saved text. Compare the current result to its saved revision only.
        let spokenDiffers = evidence?.renderedTextZH.map { $0 != (saved?.textZH ?? draft.textZH) } ?? false
        if spokenDiffers {
            values.append(ReviewProblem(id: "spoken-text", title: "实际配音文字与已保存译文不同",
                detail: "对比下方实际发声文本并试听，重点检查数字、否定词和专名。", action: "对比试听"))
        }
        if saved?.hasSupportedSourceQualityFlags == false {
            values.append(ReviewProblem(id: "source-evidence", title: "来源质量提示不受支持",
                detail: "请重新载入并检查来源信息；未识别的来源提示不会视为通过。", action: "检查来源信息"))
        }
        let sourceFlags = saved?.hasSupportedSourceQualityFlags == true ? (saved?.sourceQualityFlags ?? []) : []
        let flags = Set(evidence?.qualityFlags ?? []).union(sourceFlags)
        for code in flags.sorted() where !timingNotices.contains(code) {
            if code == "ALIGN_REWRITTEN" && spokenDiffers { continue }
            let detail: String
            let action: String
            switch code {
            case "TTS_SILENCE_FALLBACK", "TTS_SILENT_AUDIO", "TTS_CACHE_UNVERIFIED":
                detail = "当前音频不可作为有效配音；检查服务、参考和译文后重配。"
                action = "检查后重配"
            case "ALIGN_REWRITTEN", "ALIGN_REWRITE_FAILED", "ALIGN_TRUNCATED", "ALIGN_PITCH_SHIFT":
                detail = "核对实际配音文本、发声和时长；时长通过不代表内容正确。"
                action = "对比试听"
            case "ASR_CONTEXT_DISAGREEMENT":
                let readings = (saved?.asrReadings ?? []).prefix(8).map {
                    "采用「\($0.selected.prefix(65))」，另一读法「\($0.alternate.prefix(65))」"
                }
                detail = readings.isEmpty ? "两次识别对本句的用词有分歧。" : readings.joined(separator: "。")
                action = "对照原声校对"
            case "ASR_LOCAL_RECOVERED":
                detail = "此句来自异常窗口的局部恢复，请对照原声校对；恢复完成不代表全文识别准确。"
                action = "试听原声并校对"
            case "ALIGNMENT_GROUPED_TOKENS", "ALIGNMENT_PHRASE_TIMING":
                detail = "时间只定位到整个词组或短语，组内不提供独立词时间。请试听核对句界；该提示不代表识别或发声内容有误。"
                action = "试听并核对句界"
            case "ALIGNMENT_TIMESTAMP_PROJECTED":
                detail = "定位末端已收敛到完整音轨边界，未裁剪音频。请试听句末，确认内容完整。"
                action = "试听句末"
            case "SUBTITLE_EMPTY_TRANSLATION":
                detail = "检查本句是否缺少译文；编辑后保存，再重新生成当前结果。"
                action = "编辑译文"
            default:
                detail = "打开问题详情并核对本句；未知问题不会自动视为通过。"
                action = "检查本句"
            }
            values.append(ReviewProblem(id: code, title: OutputQualityIssue.labels[code] ?? "未识别的质量提示：\(code)",
                detail: detail, action: action))
        }
        return values
    }

    static func textReviewNotice(draft: ReviewSegment, saved: ReviewSegment?) -> String? {
        guard let saved else { return "尚无已保存译文的文字核对提示。" }
        guard draft.hasSameSource(as: saved), draft.textZH == saved.textZH else {
            return "草稿尚未分析；保存后会重新核对数字、否定表达和固定译法。"
        }
        return saved.textReview == nil ? "此修订暂无自动文字核对提示，仍需对照原文校对。" : nil
    }

    static func nextProblem(ids: [Int], after selected: Int?, backwards: Bool = false, order: [Int]? = nil) -> Int? {
        let problemIDs = Set(ids.filter { $0 > 0 })
        var seen: Set<Int> = []
        let sequence = (order ?? ids).filter { $0 > 0 && seen.insert($0).inserted }
        let positions = sequence.indices.filter { problemIDs.contains(sequence[$0]) }
        guard !positions.isEmpty else { return nil }
        guard let selected, let selectedIndex = sequence.firstIndex(of: selected) else {
            return sequence[backwards ? positions.last! : positions.first!]
        }
        let index = backwards ? (positions.last(where: { $0 < selectedIndex }) ?? positions.last!)
            : (positions.first(where: { $0 > selectedIndex }) ?? positions.first!)
        return sequence[index]
    }
}

struct ReviewAuditionPlan: Sendable, Equatable {
    let segmentID: Int
    let track: PlaybackAudioTrack
    let range: ReviewPlaybackRange
    let spokenText: String
}

struct ReviewAuditionAvailability: Sendable, Equatable {
    let plan: ReviewAuditionPlan?
    let reason: String?
    static func unavailable(_ reason: String) -> Self { Self(plan: nil, reason: reason) }
}

/// Audition is a read of one already-open, leased media revision. It never
/// requests ASR/TTS, saves a draft, or guesses a dubbed interval from source time.
enum ReviewAuditionPolicy {
    private static func cueText(_ value: String) -> String {
        // Match subtitle serialization only: collapse controls/whitespace,
        // preserving every letter, number, punctuation and negation.
        let scalars = value.unicodeScalars.map { scalar in
            scalar.properties.generalCategory == .control ? UnicodeScalar(32)! : scalar
        }
        let groups = scalars.split(whereSeparator: { $0.properties.isWhitespace })
        return groups.map { String(String.UnicodeScalarView($0)) }.joined(separator: " ")
    }
    static func availability(segmentID: Int, track: PlaybackAudioTrack,
                             document: ReviewDocument?, manifest: MediaManifest?,
                             workspaceUnavailable: Bool = false) -> ReviewAuditionAvailability {
        guard !workspaceUnavailable else { return .unavailable("请先完成当前操作、处理冲突或重新载入。") }
        guard let document, document.isSupported,
              let segment = document.segments.first(where: { $0.id == segmentID }) else {
            return .unavailable("请先载入当前已保存译文。")
        }
        guard let manifest, manifest.isSupported else { return .unavailable("请先打开媒体，再试听本句。") }
        guard manifest.revision == document.revision, manifest.revisionNumber == document.revisionNumber else {
            return .unavailable("试听媒体与当前保存修订不同，请重新打开媒体。")
        }
        let cues: [ManifestCue]
        if track == .dubbed {
            guard document.canExportLatest, manifest.canPlayDubbed,
                  manifest.resultToken == document.result.token else {
                return .unavailable("本句尚无与当前保存修订对应的有效配音，请先重新生成。")
            }
            cues = manifest.cues.rendered
        } else {
            guard manifest.sourceAudio?.url != nil || manifest.sourceVideo?.url != nil else {
                return .unavailable("当前原声媒体不可用。")
            }
            cues = manifest.cues.source
        }
        guard let cue = cues.first(where: { $0.segmentID == segmentID }), cue.isSupported,
              cue.original == cueText(segment.text) else { return .unavailable("本句没有与当前修订绑定的试听区间。") }
        var range = ReviewPlaybackRange(start: Double(cue.startMS) / 1000, end: Double(cue.endMS) / 1000)
        if track == .dubbed {
            guard let evidence = document.currentEvidence(for: segmentID),
                  let start = evidence.renderedStart, let end = evidence.renderedEnd,
                  abs(start - range.start) <= 0.001001, abs(end - range.end) <= 0.001001 else {
                return .unavailable("本句缺少匹配的完整配音片段定位，请重新载入结果。")
            }
            let expected = evidence.renderedTextZH ?? segment.textZH
            guard cue.translated == cueText(expected) else { return .unavailable("配音文字与当前结果证据不同，请重新打开媒体。") }
            // SRT/manifest milliseconds are for subtitle display. Audition
            // retains the verified PCM placement's exact frame boundaries.
            range = ReviewPlaybackRange(start: start, end: end)
        }
        return ReviewAuditionAvailability(plan: ReviewAuditionPlan(segmentID: segmentID, track: track,
            range: range, spokenText: track == .dubbed ? cue.translated : cue.original), reason: nil)
    }
}
