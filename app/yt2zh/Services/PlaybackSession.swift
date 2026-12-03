import Foundation
@preconcurrency import AVFoundation
import Combine

/// One process-wide audio owner for reference, review and result playback.
/// Media is detached before any lease release or revision-changing mutation.
@MainActor
final class PlaybackSession: ObservableObject {
    static let shared = PlaybackSession()
    let player = AVPlayer()
    @Published private(set) var policy = PlaybackSessionPolicy()
    @Published private(set) var error: String?
    @Published private(set) var isLoading = false
    @Published private(set) var duration: Double = 0
    @Published private(set) var isPlaying = false
    @Published private(set) var transportState = PlaybackTransportState.idle
    @Published private(set) var playRequested = false
    @Published private(set) var presentationAspectRatio: CGFloat?
    @Published private(set) var playbackRate: Float = 1
    var isMuted: Bool { player.isMuted }
    static let supportedRates: [Float] = [0.5, 0.75, 1, 1.25, 1.5, 2]
    private(set) var pendingSeekTarget: Double?
    private var isSeeking = false
    private var finishedAtBoundary = false
    private var hasPlayed = false
    private var intent = UUID()
    private var seekGeneration = UUID()
    private var clockObserver: Any?
    private var boundaryObserver: Any?
    private var endNotification: NSObjectProtocol?
    private var failureNotification: NSObjectProtocol?
    private var itemStatusObservation: NSKeyValueObservation?
    private var controlObservation: NSKeyValueObservation?
    private var sourceTrack: AVCompositionTrack?
    private var dubbedTrack: AVCompositionTrack?
    private struct Resource {
        let owner: UUID
        let requestID: UUID
        let open: @Sendable (UUID) async throws -> MediaManifest
        let release: @Sendable (String) async throws -> Void
        let close: (@Sendable (UUID) async throws -> Void)?
        var task: Task<MediaManifest, Error>
        var manifest: MediaManifest?
    }
    private var resources: [UUID: Resource] = [:]
    private var releaseTasks: [UUID: Task<Bool, Never>] = [:]
    private var releasing = false
    private struct FileReferenceLoad {
        let owner: UUID
        let asset: AVURLAsset
    }
    private var fileReferenceLoads: [UUID: FileReferenceLoad] = [:]
    var pendingFileReferenceLoadCount: Int { fileReferenceLoads.count }

    init() {
        #if DEBUG
        // Synthetic UI tests exercise the real clock and track mix without
        // sending their generated tones to the user's audio output.
        player.isMuted = DevelopmentTestSession.isRequested
        #endif
    }

    private func cancelFileReferenceLoads(owner: UUID? = nil) {
        for load in fileReferenceLoads.values where owner == nil || load.owner == owner { load.asset.cancelLoading() }
    }
    private func hasFileReferenceLoads(owner: UUID? = nil) -> Bool {
        fileReferenceLoads.values.contains { owner == nil || $0.owner == owner }
    }

    func owns(_ owner: UUID) -> Bool { policy.owner == owner }
    var hasResources: Bool { !resources.isEmpty }
    var observerCount: Int {
        (clockObserver == nil ? 0 : 1) + (boundaryObserver == nil ? 0 : 1)
            + (endNotification == nil ? 0 : 1) + (failureNotification == nil ? 0 : 1)
            + (itemStatusObservation == nil ? 0 : 1) + (controlObservation == nil ? 0 : 1)
    }

    func open(owner: UUID, client: SidecarClient, jobID: String, reference: Bool = false, expectedRevision: String? = nil, sourceOnly: Bool = false) async -> Bool {
        await open(owner: owner, reference: reference, expectedRevision: expectedRevision, sourceOnly: sourceOnly,
                   opener: { try await client.openMedia(id: jobID, requestID: $0) },
                   releaser: { try await client.releaseMedia(id: jobID, leaseID: $0) },
                   closer: { try await client.closeMediaSession(id: jobID, requestID: $0) })
    }
    func open(owner: UUID, reference: Bool = false, expectedRevision: String? = nil, sourceOnly: Bool = false,
              opener: @escaping @Sendable (UUID) async throws -> MediaManifest,
              releaser: @escaping @Sendable (String) async throws -> Void,
              closer: (@Sendable (UUID) async throws -> Void)? = nil) async -> Bool {
        let opening = UUID(); intent = opening
        cancelFileReferenceLoads()
        detach()
        guard await releaseResources(), intent == opening else { return false }
        let generation = policy.begin(owner: owner, sourceOnly: sourceOnly)
        error = nil; isLoading = true; transportState = .preparing
        let requestID = UUID()
        // Do not cancel this HTTP request on window close: its response contains
        // the lease which must be released, including for late/stale responses.
        let task = Task.detached { try await opener(requestID) }
        resources[requestID] = Resource(owner: owner, requestID: requestID, open: opener, release: releaser, close: closer, task: task)
        defer {
            if policy.accepts(owner: owner, generation: generation) {
                isLoading = false; refreshTransport()
            }
        }
        do {
            let manifest = try await task.value
            resources[requestID]?.manifest = manifest
            guard policy.accepts(owner: owner, generation: generation), intent == opening else {
                _ = await releaseResource(requestID); return false
            }
            guard manifest.isSupported, let leaseID = manifest.leaseID, MediaManifest.validLeaseID(leaseID) else {
                throw SidecarError.underlying("媒体清单不受支持。")
            }
            if let expectedRevision, manifest.revision != expectedRevision {
                throw SidecarError.underlying("译文修订已变化，请重新载入后再试听。")
            }
            let item: AVPlayerItem
            var preparedSourceTrack: AVCompositionTrack?
            var preparedDubbedTrack: AVCompositionTrack?
            var preparedAspectRatio: CGFloat?
            var preparedDuration: Double
            if reference {
                guard let url = manifest.referenceAudio?.verifiedURL else { throw SidecarError.underlying("参考音频当前不可用或文件已变化。") }
                let asset = AVURLAsset(url: url)
                preparedDuration = try await asset.load(.duration).seconds
                item = AVPlayerItem(asset: asset)
            } else {
                let prepared = try await makeComposition(manifest, sourceOnly: sourceOnly)
                item = prepared.item; preparedSourceTrack = prepared.source; preparedDubbedTrack = prepared.dubbed; preparedDuration = prepared.duration
                preparedAspectRatio = prepared.aspectRatio
            }
            guard policy.accepts(owner: owner, generation: generation), intent == opening else {
                _ = await releaseResource(requestID); return false
            }
            let files = reference ? [manifest.referenceAudio] : [manifest.sourceVideo, manifest.sourceAudio, !sourceOnly && manifest.allowsDubbedAfterValidation ? manifest.dubbedAudio : nil]
            guard files.compactMap({ $0 }).allSatisfy({ $0.verifiedURL != nil }) else {
                throw SidecarError.underlying("媒体文件在打开时已变化，请重新载入。")
            }
            guard policy.install(manifest, owner: owner, generation: generation) else { throw SidecarError.underlying("媒体清单已失效。") }
            sourceTrack = preparedSourceTrack; dubbedTrack = preparedDubbedTrack; duration = preparedDuration
            presentationAspectRatio = preparedAspectRatio
            player.replaceCurrentItem(with: item)
            applyMix(); installObservers(owner: owner, generation: generation)
            return true
        } catch {
            if policy.accepts(owner: owner, generation: generation) { self.error = error.localizedDescription }
            _ = await releaseResource(requestID)
            return false
        }
    }

    /// Only user-owned input reference files use this path. Task files always
    /// require the atomic media endpoint and remain protected by its lease.
    func openFileReference(owner: UUID, url: URL,
                           durationLoader: (@MainActor (AVURLAsset) async throws -> Double)? = nil) async -> Bool {
        let opening = UUID(); intent = opening; detach()
        cancelFileReferenceLoads()
        guard await releaseResources(), intent == opening else { return false }
        let generation = policy.begin(owner: owner)
        error = nil; isLoading = true; transportState = .preparing
        defer {
            if policy.accepts(owner: owner, generation: generation) {
                isLoading = false; refreshTransport()
            }
        }
        let identity = VoiceReferenceFileIdentity.read(url.path)
        guard identity != nil else { error = "参考音频不可用。"; return false }
        do {
            let asset = AVURLAsset(url: url)
            let loadID = UUID()
            fileReferenceLoads[loadID] = FileReferenceLoad(owner: owner, asset: asset)
            defer { fileReferenceLoads.removeValue(forKey: loadID) }
            let seconds: Double
            if let durationLoader { seconds = try await durationLoader(asset) }
            else { seconds = try await asset.load(.duration).seconds }
            guard intent == opening, policy.accepts(owner: owner, generation: generation),
                  identity == VoiceReferenceFileIdentity.read(url.path), seconds.isFinite, seconds > 0 else { return false }
            duration = seconds; error = nil; player.replaceCurrentItem(with: AVPlayerItem(asset: asset))
            installObservers(owner: owner, generation: generation); return true
        } catch { if intent == opening { self.error = error.localizedDescription }; return false }
    }

    private func makeComposition(_ manifest: MediaManifest, sourceOnly: Bool = false) async throws -> (item: AVPlayerItem, source: AVCompositionTrack?, dubbed: AVCompositionTrack?, duration: Double, aspectRatio: CGFloat?) {
        guard let sourceURL = manifest.sourceVideo?.verifiedURL ?? manifest.sourceAudio?.verifiedURL else {
            throw SidecarError.underlying("原始媒体不可用；仍可校对文字。")
        }
        let asset = AVURLAsset(url: sourceURL)
        let sourceDuration = try await asset.load(.duration)
        guard sourceDuration.seconds.isFinite, sourceDuration.seconds > 0 else { throw SidecarError.underlying("原始媒体时长无效。") }
        let composition = AVMutableComposition()
        var preparedSource: AVCompositionTrack?
        var preparedDubbed: AVCompositionTrack?
        var aspectRatio: CGFloat?
        let videos = try await asset.loadTracks(withMediaType: .video)
        if let video = videos.first, let target = composition.addMutableTrack(withMediaType: .video, preferredTrackID: 1) {
            try target.insertTimeRange(CMTimeRange(start: .zero, duration: sourceDuration), of: video, at: .zero)
            let (transform, naturalSize) = try await video.load(.preferredTransform, .naturalSize)
            target.preferredTransform = transform
            // AVFoundation reports encoded geometry before applying rotation.
            let frame = CGRect(origin: .zero, size: naturalSize).applying(transform).standardized
            if frame.width > 0, frame.height > 0 { aspectRatio = frame.width / frame.height }
            else { aspectRatio = 16.0 / 9.0 }
        }
        let sourceAudioURL = manifest.sourceAudio?.verifiedURL ?? sourceURL
        let audioAsset = sourceAudioURL == sourceURL ? asset : AVURLAsset(url: sourceAudioURL)
        if let audio = try await audioAsset.loadTracks(withMediaType: .audio).first,
           let target = composition.addMutableTrack(withMediaType: .audio, preferredTrackID: 11) {
            let audioDuration = try await audioAsset.load(.duration)
            try target.insertTimeRange(CMTimeRange(start: .zero, duration: CMTimeMinimum(sourceDuration, audioDuration)), of: audio, at: .zero)
            preparedSource = target
        }
        if !sourceOnly, manifest.allowsDubbedAfterValidation, let url = manifest.dubbedAudio?.verifiedURL {
            let dubbedAsset = AVURLAsset(url: url)
            if let audio = try await dubbedAsset.loadTracks(withMediaType: .audio).first,
               let target = composition.addMutableTrack(withMediaType: .audio, preferredTrackID: 12) {
                let dubbedDuration = try await dubbedAsset.load(.duration)
                try target.insertTimeRange(CMTimeRange(start: .zero, duration: CMTimeMinimum(sourceDuration, dubbedDuration)), of: audio, at: .zero)
                preparedDubbed = target
            }
        }
        return (AVPlayerItem(asset: composition), preparedSource, preparedDubbed, sourceDuration.seconds, aspectRatio)
    }
    func canPlayAudio(_ track: PlaybackAudioTrack, owner: UUID) -> Bool {
        owns(owner) && (track == .dubbed ? dubbedTrack != nil : sourceTrack != nil)
    }
    /// Use the already-open leased item only. Playback never performs inference
    /// or saves the review document, and a subtitle boundary cannot crop an
    /// audition of the complete rendered sentence.
    @discardableResult
    func audition(segmentID: Int, track: PlaybackAudioTrack, owner: UUID,
                  document: ReviewDocument?, workspaceUnavailable: Bool = false, play: Bool = true) -> String? {
        guard owns(owner) else { return "请先打开当前工作区的媒体。" }
        guard error == nil, player.currentItem?.status != .failed else {
            return "播放器当前不可用，请重新打开媒体后再试听。"
        }
        let value = ReviewAuditionPolicy.availability(segmentID: segmentID, track: track,
            document: document, manifest: policy.manifest, workspaceUnavailable: workspaceUnavailable)
        guard let plan = value.plan else { return value.reason ?? "当前句段暂不可试听。" }
        let files = [policy.manifest?.sourceVideo, policy.manifest?.sourceAudio,
                     policy.manifest?.canPlayDubbed == true ? policy.manifest?.dubbedAudio : nil].compactMap { $0 }
        guard !files.isEmpty, files.allSatisfy({ $0.verifiedURL != nil }) else {
            return "试听文件已变化，请重新打开媒体。"
        }
        guard canPlayAudio(track, owner: owner) else { return "所选媒体没有可试听的音轨。" }
        selectAudio(plan.track, owner: owner)
        guard policy.audioTrack == plan.track else { return "当前音轨不可用。" }
        selectSegment(plan.segmentID, owner: owner)
        seek(plan.range.start, owner: owner, play: play, end: plan.range.end)
        return nil
    }
    func selectAudio(_ track: PlaybackAudioTrack, owner: UUID) {
        guard canPlayAudio(track, owner: owner) else { return }
        let changed = policy.audioTrack != track
        let resumeAfterPendingSeek = changed && isSeeking && playRequested
        guard policy.selectAudioTrack(track) else { return }
        if changed {
            finishedAtBoundary = false
            // Source and dubbed cues may have different boundaries. A global
            // track switch keeps the clock but must not retain the old cue's
            // cutoff. An explicit sentence audition installs its own new range.
            seekGeneration = UUID(); isSeeking = false; pendingSeekTarget = nil; player.currentItem?.cancelPendingSeeks()
            removeBoundary(); policy.updateSegmentRange(nil)
            player.currentItem?.forwardPlaybackEndTime = .invalid
        }
        // Same player, item and clock; only the two mutually exclusive gains change.
        applyMix()
        if resumeAfterPendingSeek { startAtSelectedRate() }
        refreshTransport()
    }

    /// Source editing uses saved source intervals even before translation exists.
    /// The binding is obtained by re-reading source review after acquiring a lease.
    @discardableResult
    func auditionSource(segmentID: Int, owner: UUID, document: SourceReviewDocument?,
                        binding: SourceReviewPlaybackBinding?, workspaceUnavailable: Bool = false) -> String? {
        guard owns(owner), policy.sourceOnly else { return "请先打开当前原文工作区的原声。" }
        guard error == nil, player.currentItem?.status != .failed else { return "播放器不可用，请重新打开原声。" }
        let value = SourceReviewPlaybackPolicy.availability(segmentID: segmentID, document: document,
            binding: binding, manifest: policy.manifest, duration: duration,
            hasOriginalAudio: canPlayAudio(.original, owner: owner), workspaceUnavailable: workspaceUnavailable)
        guard let plan = value.plan else { return value.reason ?? "本句暂不可试听。" }
        let files = [policy.manifest?.sourceVideo, policy.manifest?.sourceAudio].compactMap { $0 }
        guard !files.isEmpty, files.allSatisfy({ $0.verifiedURL != nil }) else { return "原声文件已变化，请重新打开媒体。" }
        selectAudio(.original, owner: owner)
        selectSegment(plan.segmentID, owner: owner)
        seek(plan.range.start, owner: owner, play: true, end: plan.range.end)
        return nil
    }
    private func applyMix() {
        guard sourceTrack != nil || dubbedTrack != nil else { return }
        let mix = AVMutableAudioMix()
        mix.inputParameters = [(sourceTrack, policy.audioTrack == .original), (dubbedTrack, policy.audioTrack == .dubbed)].compactMap { track, enabled in
            guard let track else { return nil }
            let parameters = AVMutableAudioMixInputParameters(track: track)
            parameters.setVolume(enabled ? 1 : 0, at: .zero); return parameters
        }
        player.currentItem?.audioMix = mix
    }
    func selectSubtitles(_ mode: PlaybackSubtitleMode, owner: UUID) { guard owns(owner) else { return }; policy.selectSubtitleMode(mode) }
    func selectSegment(_ id: Int?, owner: UUID) { guard owns(owner) else { return }; policy.selectSegment(id) }
    func setEditing(_ editing: Bool, owner: UUID) { guard owns(owner) else { return }; policy.setEditing(editing) }
    func pauseFollowing(owner: UUID) { guard owns(owner) else { return }; policy.manualScroll() }
    func resumeFollowing(owner: UUID) { guard owns(owner) else { return }; policy.resumeFollowing() }
    func setPlaybackRate(_ rate: Float, owner: UUID) {
        guard owns(owner), Self.supportedRates.contains(rate), playbackRate != rate else { return }
        playbackRate = rate
        if playRequested && !isSeeking { startAtSelectedRate() }
    }
    private func startAtSelectedRate() {
        player.defaultRate = playbackRate
        player.play()
    }
    func toggleMute(owner: UUID) {
        guard owns(owner) else { return }
        #if DEBUG
        if DevelopmentTestSession.isRequested { return }
        #endif
        objectWillChange.send()
        player.isMuted.toggle()
    }
    func seekFromTimeline(_ seconds: Double, owner: UUID) {
        seek(seconds, owner: owner, play: playRequested)
    }
    func nudge(_ delta: Double, owner: UUID) {
        guard owns(owner), delta.isFinite else { return }
        let current = pendingSeekTarget ?? player.currentTime().seconds
        guard current.isFinite else { return }
        seekFromTimeline(min(duration, max(0, current + delta)), owner: owner)
    }
    func seek(_ seconds: Double, owner: UUID, play: Bool = false, end: Double? = nil) {
        guard owns(owner), player.currentItem != nil, error == nil,
              let target = ReviewMediaLocation.seekTime(seconds, duration: duration) else { return }
        finishedAtBoundary = false
        removeBoundary(); player.pause(); isPlaying = false
        isSeeking = true; pendingSeekTarget = target; playRequested = play; transportState = .seeking
        let request = UUID(); seekGeneration = request
        let generation = policy.generation
        let range = end.flatMap { ReviewMediaLocation.playbackRange(start: target, end: $0, duration: duration) }
        policy.updateSegmentRange(range)
        player.currentItem?.cancelPendingSeeks()
        // Round the upper bound outward. The nearest tick could truncate a
        // fraction of the final sample in an authored range from another timebase.
        let stopTime = range.map { range in
            let nearest = CMTime(seconds: range.end, preferredTimescale: 48_000)
            return nearest.seconds < range.end ? nearest + CMTime(value: 1, timescale: 48_000) : nearest
        } ?? .invalid
        player.currentItem?.forwardPlaybackEndTime = stopTime
        player.seek(to: CMTime(seconds: target, preferredTimescale: 48_000), toleranceBefore: .zero, toleranceAfter: .zero) { [weak self] finished in
            Task { @MainActor [weak self] in
                guard let self, self.seekGeneration == request, self.policy.accepts(owner: owner, generation: generation) else { return }
                self.isSeeking = false; self.pendingSeekTarget = nil
                guard finished else {
                    self.failPlayback("未能定位试听片段，请重新打开媒体后重试。")
                    return
                }
                self.policy.updateClock(target)
                if let range {
                    self.boundaryObserver = self.player.addBoundaryTimeObserver(forTimes: [NSValue(time: stopTime)], queue: .main) { [weak self] in
                        Task { @MainActor [weak self] in
                            guard let self, self.seekGeneration == request, self.policy.accepts(owner: owner, generation: generation) else { return }
                            self.finishPlayback(at: range.end)
                        }
                    }
                }
                if self.playRequested { self.startAtSelectedRate() }
                self.refreshTransport()
            }
        }
    }
    func toggle(owner: UUID) {
        guard owns(owner), player.currentItem != nil, error == nil else { return }
        if isSeeking {
            // A second transport command during a seek changes the completion intent.
            playRequested.toggle()
        }
        else if playRequested || player.timeControlStatus != .paused {
            playRequested = false; player.pause(); refreshTransport()
        }
        else if let end = policy.segmentEnd, transportState == .ended || player.currentTime().seconds >= end {
            seek(policy.segmentStart ?? 0, owner: owner, play: true, end: end)
        }
        else if transportState == .ended {
            seek(0, owner: owner, play: true)
        }
        else { playRequested = true; startAtSelectedRate(); refreshTransport() }
    }
    // A native boundary/end event is terminal for this seek. Later periodic
    // or KVO callbacks may carry a differently quantized clock, until the next
    // seek, audio selection or owner explicitly starts a new range.
    private func finishPlayback(at seconds: Double) {
        guard !finishedAtBoundary else { return }
        finishedAtBoundary = true
        player.pause()
        playRequested = false
        isPlaying = false
        policy.updateClock(seconds)
        removeBoundary()
        transportState = .ended
    }
    private func failPlayback(_ message: String) {
        error = message; playRequested = false; isSeeking = false; pendingSeekTarget = nil
        seekGeneration = UUID(); player.currentItem?.cancelPendingSeeks()
        player.pause(); removeBoundary(); isPlaying = false; transportState = .failed
    }
    private func refreshTransport(observedControl: Bool = false) {
        guard policy.owner != nil else { isPlaying = false; transportState = .idle; return }
        if error != nil { isPlaying = false; transportState = .failed; return }
        if isLoading { isPlaying = false; transportState = .preparing; return }
        guard let item = player.currentItem else { isPlaying = false; transportState = .idle; return }
        if item.status == .failed {
            failPlayback("媒体解码或播放失败，请重新打开媒体；若仍失败，请导出诊断日志。")
            return
        }
        if finishedAtBoundary { return }
        if isSeeking { isPlaying = false; transportState = .seeking; return }
        if item.status != .readyToPlay { isPlaying = false; transportState = .preparing; return }
        let control = player.timeControlStatus
        if control == .playing {
            isPlaying = true; playRequested = true; hasPlayed = true; transportState = .playing
        } else {
            isPlaying = false
            if observedControl && control == .paused { playRequested = false }
            let cutoff = item.forwardPlaybackEndTime
            if let end = policy.segmentEnd, cutoff.isNumeric, player.currentTime() >= cutoff {
                finishPlayback(at: end)
            } else if duration > 0 && player.currentTime().seconds >= duration {
                finishPlayback(at: duration)
            } else if control == .waitingToPlayAtSpecifiedRate || playRequested {
                transportState = .buffering
            } else { transportState = hasPlayed ? .paused : .ready }
        }
    }
    private func installObservers(owner: UUID, generation: UUID) {
        itemStatusObservation = player.currentItem?.observe(\.status, options: [.initial, .new]) { [weak self] _, _ in
            Task { @MainActor [weak self] in
                guard let self, self.policy.accepts(owner: owner, generation: generation) else { return }
                self.refreshTransport()
            }
        }
        controlObservation = player.observe(\.timeControlStatus, options: [.initial, .new]) { [weak self] _, _ in
            Task { @MainActor [weak self] in
                guard let self, self.policy.accepts(owner: owner, generation: generation) else { return }
                self.refreshTransport(observedControl: true)
            }
        }
        clockObserver = player.addPeriodicTimeObserver(forInterval: CMTime(seconds: 0.05, preferredTimescale: 600), queue: .main) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, self.policy.accepts(owner: owner, generation: generation) else { return }
                // A queued clock tick can belong to the previous seek. Never
                // compare that old time with the new sentence's stop boundary.
                guard !self.isSeeking, !self.finishedAtBoundary else { return }
                let now = self.player.currentTime()
                if let end = self.policy.segmentEnd, let cutoff = self.player.currentItem?.forwardPlaybackEndTime,
                   cutoff.isNumeric, now.isNumeric, now >= cutoff {
                    self.finishPlayback(at: end)
                } else {
                    self.policy.updateClock(now.seconds)
                }
            }
        }
        endNotification = NotificationCenter.default.addObserver(forName: .AVPlayerItemDidPlayToEndTime, object: player.currentItem, queue: .main) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, self.policy.accepts(owner: owner, generation: generation) else { return }
                guard !self.isSeeking, let item = self.player.currentItem else { return }
                let cutoff = item.forwardPlaybackEndTime.isNumeric ? item.forwardPlaybackEndTime : item.duration
                let now = self.player.currentTime()
                guard cutoff.isNumeric, now.isNumeric, now > .zero, cutoff > .zero else { return }
                // The actual item-end notification can arrive with the stopped
                // clock expressed at a coarser timescale. Only match that last
                // representable tick once AVPlayer has itself stopped.
                let lastTick = CMTimeConvertScale(cutoff, timescale: now.timescale, method: .roundTowardNegativeInfinity)
                guard now >= cutoff || (self.player.timeControlStatus == .paused && now >= lastTick) else { return }
                self.finishPlayback(at: self.policy.segmentEnd ?? self.duration)
            }
        }
        failureNotification = NotificationCenter.default.addObserver(forName: .AVPlayerItemFailedToPlayToEndTime,
            object: player.currentItem, queue: .main) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, self.policy.accepts(owner: owner, generation: generation) else { return }
                self.failPlayback("媒体播放中断，请重新打开媒体后重试。")
            }
        }
    }
    private func removeBoundary() { if let boundaryObserver { player.removeTimeObserver(boundaryObserver); self.boundaryObserver = nil } }
    private func detach() {
        finishedAtBoundary = false
        policy.stop(); seekGeneration = UUID(); removeBoundary()
        if let clockObserver { player.removeTimeObserver(clockObserver); self.clockObserver = nil }
        if let endNotification { NotificationCenter.default.removeObserver(endNotification); self.endNotification = nil }
        if let failureNotification { NotificationCenter.default.removeObserver(failureNotification); self.failureNotification = nil }
        itemStatusObservation?.invalidate(); itemStatusObservation = nil
        controlObservation?.invalidate(); controlObservation = nil
        player.pause(); player.currentItem?.cancelPendingSeeks(); player.replaceCurrentItem(with: nil)
        sourceTrack = nil; dubbedTrack = nil; presentationAspectRatio = nil; pendingSeekTarget = nil
        playbackRate = 1; player.defaultRate = 1; duration = 0; isPlaying = false; isLoading = false
        playRequested = false; isSeeking = false; hasPlayed = false; transportState = .idle
    }
    func stop(owner: UUID) {
        guard owns(owner) else { return }
        intent = UUID(); detach()
        Task { _ = await self.releaseResources() }
    }
    /// A false result prevents CAS save/regenerate: a held or unknown lease is
    /// retained for an explicit retry, never silently forgotten.
    func stopAndRelease(owner: UUID? = nil) async -> Bool {
        cancelFileReferenceLoads(owner: owner)
        if let owner, !owns(owner) {
            let released = await releaseResources(owner: owner)
            return released && !hasFileReferenceLoads(owner: owner)
        }
        intent = UUID(); detach()
        let released = await releaseResources()
        return released && !hasFileReferenceLoads(owner: owner)
    }
    private func releaseResources(owner: UUID? = nil) async -> Bool {
        while releasing { await Task.yield() }
        releasing = true; defer { releasing = false }
        var success = true
        let keys = resources.filter { owner == nil || $0.value.owner == owner }.map(\.key)
        for requestID in keys { if !(await releaseResource(requestID)) { success = false } }
        return success
    }
    private func releaseResource(_ requestID: UUID) async -> Bool {
        if let existing = releaseTasks[requestID] { return await existing.value }
        let task = Task { await performReleaseResource(requestID) }
        releaseTasks[requestID] = task
        let success = await task.value
        releaseTasks.removeValue(forKey: requestID)
        return success
    }
    private func performReleaseResource(_ requestID: UUID) async -> Bool {
        guard var resource = resources[requestID] else { return true }
        do {
            let manifest: MediaManifest
            if let acquired = resource.manifest { manifest = acquired }
            else {
                do { manifest = try await resource.task.value }
                catch {
                    if let close = resource.close {
                        try await close(resource.requestID)
                        resources.removeValue(forKey: requestID); return true
                    }
                    // Local idempotent open only: recover the same lease ID after
                    // a lost response, with the original client-supplied UUID.
                    let retryOpen = resource.open
                    let originalRequestID = resource.requestID
                    resource.task = Task.detached { try await retryOpen(originalRequestID) }
                    resources[requestID] = resource
                    manifest = try await resource.task.value
                }
            }
            resources[requestID]?.manifest = manifest
            guard let leaseID = manifest.leaseID, MediaManifest.validLeaseID(leaseID) else { throw SidecarError.underlying("媒体读取凭据缺失。") }
            try await resource.release(leaseID)
            resources.removeValue(forKey: requestID); return true
        } catch { self.error = "媒体读取凭据未能释放，请重试后再保存或重新生成：\(error.localizedDescription)"; return false }
    }
}
