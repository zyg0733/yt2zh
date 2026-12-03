import Foundation

/// Created only after a leased media open and a fresh, read-only source query.
/// It binds source review, not the translation revision carried by a manifest.
struct SourceReviewPlaybackBinding: Sendable, Equatable {
    fileprivate let document: SourceReviewDocument
    fileprivate let manifestToken: String
    fileprivate let leaseID: String
    fileprivate let sourceAudio: ManifestMediaFile?
    fileprivate let sourceVideo: ManifestMediaFile?
}

struct SourceReviewAuditionPlan: Sendable, Equatable {
    let segmentID: Int
    let range: ReviewPlaybackRange
}

struct SourceReviewAuditionAvailability: Sendable, Equatable {
    let plan: SourceReviewAuditionPlan?
    let reason: String?
    static func unavailable(_ reason: String) -> Self { Self(plan: nil, reason: reason) }
}

enum SourceReviewPlaybackPolicy {
    static func bind(document: SourceReviewDocument, revalidated: SourceReviewDocument,
                     manifest: MediaManifest) -> SourceReviewPlaybackBinding? {
        guard document.isSupported, document == revalidated, manifest.isSupported,
              let leaseID = manifest.leaseID, MediaManifest.validLeaseID(leaseID),
              manifest.sourceAudio?.url != nil || manifest.sourceVideo?.url != nil else { return nil }
        return SourceReviewPlaybackBinding(document: document, manifestToken: manifest.manifestToken,
            leaseID: leaseID, sourceAudio: manifest.sourceAudio, sourceVideo: manifest.sourceVideo)
    }

    static func availability(segmentID: Int, document: SourceReviewDocument?,
                             binding: SourceReviewPlaybackBinding?, manifest: MediaManifest?,
                             duration: Double, hasOriginalAudio: Bool,
                             workspaceUnavailable: Bool = false) -> SourceReviewAuditionAvailability {
        guard !workspaceUnavailable else { return .unavailable("请先完成当前操作或重新载入原文。") }
        guard let document, let binding, document == binding.document,
              let manifest, manifest.isSupported, manifest.manifestToken == binding.manifestToken,
              manifest.leaseID == binding.leaseID, manifest.sourceAudio == binding.sourceAudio,
              manifest.sourceVideo == binding.sourceVideo else {
            return .unavailable("原文或播放会话已变化，请重新打开原声。")
        }
        guard hasOriginalAudio else { return .unavailable("当前媒体没有可试听的原声音轨。") }
        guard duration.isFinite, duration > 0,
              let segment = document.segments.first(where: { $0.id == segmentID }),
              segment.start >= 0, segment.end > segment.start, segment.end <= duration,
              segment.end <= 604_800 else {
            return .unavailable("本句来源区间超出当前媒体，无法安全试听；仍可修订文字。")
        }
        return SourceReviewAuditionAvailability(plan: SourceReviewAuditionPlan(segmentID: segmentID,
            range: ReviewPlaybackRange(start: segment.start, end: segment.end)), reason: nil)
    }
}

enum SourceReviewRowFilter: String, CaseIterable, Sendable {
    case all, changed, conflicts
    var title: String {
        switch self {
        case .all: return "全部"
        case .changed: return "原文有改动"
        case .conflicts: return "草稿冲突"
        }
    }
    func matches(_ row: SourceReviewSegment, hasConflict: Bool) -> Bool {
        switch self {
        case .all: return true
        case .changed: return !SourceReviewSegment.sameText(row.text, row.originalText) || row.layoutChanged == true
        case .conflicts: return hasConflict
        }
    }
}
