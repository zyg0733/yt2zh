import Foundation

/// Presentation never promotes partial work, a failed stage, or missing media
/// into a completed/quality-passed result. It cannot authorize a job operation.
enum TaskPresentationPolicy {
    static func showsProgressBar(stageStatus: String) -> Bool {
        stageStatus == "running" || stageStatus == "done"
    }

    static func progressValue(stageStatus: String, fraction: Double, indeterminate: Bool) -> Double? {
        guard stageStatus == "running" || stageStatus == "done" else { return nil }
        if stageStatus == "done" { return 1 }
        guard !indeterminate, fraction.isFinite else { return nil }
        return min(max(fraction, 0), 1)
    }

    /// A percentage is evidence about this stage, never an estimate of time
    /// remaining. Unknown, failed and pending work must not acquire a number.
    static func progressPercent(stageStatus: String, fraction: Double, indeterminate: Bool) -> Int? {
        guard let value = progressValue(stageStatus: stageStatus, fraction: fraction, indeterminate: indeterminate) else { return nil }
        return Int((value * 100).rounded(.down))
    }

    static func showsOutputCheck(jobState: String, hasReport: Bool, hasOutput: Bool, muxCompleted: Bool) -> Bool {
        hasReport || hasOutput || muxCompleted || jobState == "done"
    }

    static func failureSummary(code: String?, stageName: String?, authenticationFailure: Bool) -> String {
        if code == "ASR_TIMING_EVIDENCE_INSUFFICIENT" {
            return "转写结果出现异常。先检查异常片段，再决定如何继续。"
        }
        if code == "REQUEST_REPLAY_BLOCKED" || code == "REQUEST_RESULT_UNKNOWN" {
            return "上次推理结果尚未确认，请先核对结果再决定是否重新执行。"
        }
        if code == "REQUEST_STATE_INVALID" {
            return "请求记录不可用。请保留当前文件并导出日志排查。"
        }
        if authenticationFailure {
            return "模型服务拒绝访问，请检查服务地址与访问设置。"
        }
        if let stageName, !stageName.isEmpty { return "\(stageName)未完成，请查看原因并选择继续方式。" }
        return "任务未完成，请查看原因与已保存的产物。"
    }
}

enum ReviewRowFilter: String, CaseIterable, Sendable {
    case all, edited, attention
    var title: String {
        switch self {
        case .all: return "全部"
        case .edited: return "已修改"
        case .attention: return "需处理"
        }
    }
}

enum ReviewRowPresentation {
    /// These describe the shared timing method, not individual synthesis
    /// failures. Keep them visible in quality details without filling the
    /// actionable-issue filter with every sentence of an estimated timeline.
    private static let timingNotices = ReviewProblemPolicy.timingNotices

    static func needsAttention(text: String, hasConflict: Bool, qualityFlags: [String],
                               renderedTextDiffers: Bool) -> Bool {
        hasConflict || text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            || renderedTextDiffers || qualityFlags.contains { !timingNotices.contains($0) }
    }

    static func matches(filter: ReviewRowFilter, isEdited: Bool, needsAttention: Bool) -> Bool {
        switch filter {
        case .all: return true
        case .edited: return isEdited
        case .attention: return needsAttention
        }
    }

    static func matchesSearch(_ query: String, id: Int, source: String, translated: String,
                              savedTranslated: String? = nil, spokenTranslated: String? = nil) -> Bool {
        let query = query.trimmingCharacters(in: .whitespacesAndNewlines)
        if query.isEmpty { return true }
        if query.hasPrefix("#"), let requested = Int(query.dropFirst()) { return id == requested }
        return [source, translated, savedTranslated, spokenTranslated].compactMap { $0 }
            .contains { $0.localizedCaseInsensitiveContains(query) }
    }
}

enum MediaPreviewSize: String, CaseIterable, Sendable {
    case compact, regular, large
    var title: String {
        switch self {
        case .compact: return "紧凑"
        case .regular: return "标准"
        case .large: return "放大"
        }
    }
    var height: Double {
        switch self {
        case .compact: return 180
        case .regular: return 260
        case .large: return 340
        }
    }
}
