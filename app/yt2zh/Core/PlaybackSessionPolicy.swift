import Foundation

enum PlaybackAudioTrack: String, CaseIterable, Sendable { case original, dubbed }
enum PlaybackSubtitleMode: String, CaseIterable, Sendable { case original, translated, bilingual, hidden }

/// Transport feedback describes the player, never the correctness of the
/// recognized text, synthesized speech or subtitle timing.
enum PlaybackTransportState: Sendable, Equatable {
    case idle, preparing, ready, seeking, buffering, playing, paused, ended, failed

    var label: String {
        switch self {
        case .idle: return "尚未打开媒体"
        case .preparing: return "正在准备媒体…"
        case .ready: return "媒体已就绪"
        case .seeking: return "正在定位片段…"
        case .buffering: return "正在等待音视频就绪…"
        case .playing: return "正在播放"
        case .paused: return "已暂停"
        case .ended: return "播放结束"
        case .failed: return "播放失败，请重新打开媒体"
        }
    }
    var isWaiting: Bool { [.preparing, .seeking, .buffering].contains(self) }
}

/// Row selection never changes the clock-derived subtitle or playback boundary.
struct PlaybackSessionPolicy: Sendable {
    private(set) var generation = UUID()
    private(set) var owner: UUID?
    private(set) var manifest: MediaManifest?
    private(set) var audioTrack = PlaybackAudioTrack.original
    private(set) var sourceOnly = false
    private(set) var subtitleMode = PlaybackSubtitleMode.bilingual
    private var activeCueIndex: Int?
    private var allowsDubbed = false
    var activeID: Int? { activeCue?.segmentID }
    private(set) var selectedID: Int?
    private(set) var followsPlayback = true
    private(set) var isEditing = false
    private(set) var currentSeconds: Double = 0
    private(set) var segmentStart: Double?
    private(set) var segmentEnd: Double?
    mutating func begin(owner: UUID, sourceOnly: Bool = false) -> UUID {
        generation = UUID(); self.owner = owner; manifest = nil; allowsDubbed = false; audioTrack = .original
        self.sourceOnly = sourceOnly
        activeCueIndex = nil; selectedID = nil; currentSeconds = 0; segmentStart = nil; segmentEnd = nil
        followsPlayback = true; isEditing = false
        return generation
    }
    func accepts(owner: UUID, generation: UUID) -> Bool { self.owner == owner && self.generation == generation }
    @discardableResult mutating func install(_ manifest: MediaManifest, owner: UUID, generation: UUID) -> Bool {
        guard accepts(owner: owner, generation: generation), manifest.isSupported else { return false }
        self.manifest = manifest
        allowsDubbed = manifest.allowsDubbedAfterValidation
        if audioTrack == .dubbed && !allowsDubbed {
            audioTrack = .original; segmentStart = nil; segmentEnd = nil
        }
        updateClock(currentSeconds)
        return true
    }
    @discardableResult mutating func selectAudioTrack(_ track: PlaybackAudioTrack) -> Bool {
        guard !sourceOnly || track == .original else { return false }
        guard track != .dubbed || allowsDubbed else { return false }
        if track != audioTrack { segmentStart = nil; segmentEnd = nil }
        audioTrack = track; updateClock(currentSeconds); return true
    }
    mutating func selectSubtitleMode(_ mode: PlaybackSubtitleMode) { subtitleMode = mode }
    mutating func selectSegment(_ id: Int?) { selectedID = id }
    mutating func updateSegmentEnd(_ end: Double?) { segmentStart = nil; segmentEnd = end }
    mutating func updateSegmentRange(_ range: ReviewPlaybackRange?) {
        guard let range, range.start.isFinite, range.end.isFinite,
              range.start >= 0, range.end > range.start else {
            segmentStart = nil; segmentEnd = nil; return
        }
        segmentStart = range.start; segmentEnd = range.end
    }
    mutating func manualScroll() { followsPlayback = false }
    mutating func setEditing(_ value: Bool) { isEditing = value; if value { followsPlayback = false } }
    mutating func resumeFollowing() { followsPlayback = true }
    var shouldFollow: Bool { followsPlayback && !isEditing }
    var currentCues: [ManifestCue] {
        audioTrack == .dubbed ? (manifest?.cues.subtitles ?? manifest?.cues.rendered ?? []) : (manifest?.cues.source ?? [])
    }
    var activeCue: ManifestCue? { activeCueIndex.map { currentCues[$0] } }
    var currentWords: [ManifestWordCue] {
        guard let manifest else { return [] }
        if audioTrack == .dubbed { return allowsDubbed ? (manifest.wordCues?.dubbed ?? []) : [] }
        return manifest.wordCues?.source ?? []
    }
    var activeWord: ManifestWordCue? {
        PlaybackWordPolicy.activeWord(in: currentWords, at: currentSeconds, segmentID: activeID)
    }
    /// Half-open intervals ensure gaps and exact cue ends do not highlight stale text.
    mutating func updateClock(_ seconds: Double) {
        guard seconds.isFinite, seconds >= 0 else { activeCueIndex = nil; return }
        currentSeconds = seconds
        let milliseconds = seconds * 1000
        let cues = currentCues
        var low = 0; var high = cues.count
        while low < high {
            let middle = (low + high) / 2
            if Double(cues[middle].startMS) <= milliseconds { low = middle + 1 } else { high = middle }
        }
        guard low > 0, milliseconds < Double(cues[low - 1].endMS) else { activeCueIndex = nil; return }
        activeCueIndex = low - 1
    }
    var reachedSegmentEnd: Bool { segmentEnd.map { currentSeconds >= $0 } ?? false }
    mutating func stop() {
        generation = UUID(); owner = nil; manifest = nil; allowsDubbed = false; activeCueIndex = nil; selectedID = nil
        segmentStart = nil; segmentEnd = nil
    }
}
