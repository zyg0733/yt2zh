import Foundation
import AVFoundation
import CoreGraphics

actor LeaseProbe {
    var opens: [UUID] = []
    var releases: [String] = []
    var closes: [UUID] = []
    func opened(_ id: UUID) { opens.append(id) }
    func released(_ id: String) { releases.append(id) }
    func closed(_ id: UUID) { closes.append(id) }
}

actor ReferenceReleaseProbe {
    private var permitted = false
    private(set) var attempts = 0
    func allowRelease() { permitted = true }
    func release(_ lease: String) throws {
        attempts += 1
        guard permitted else { throw URLError(.networkConnectionLost) }
    }
}

@MainActor final class ReferenceDurationGate {
    private var continuation: CheckedContinuation<Void, Never>?
    private(set) var entered = false
    func wait() async {
        entered = true
        await withCheckedContinuation { continuation = $0 }
    }
    func finish() { continuation?.resume(); continuation = nil }
}

@main struct PlaybackExperiment {
    static func expect(_ condition: Bool, _ message: String) throws {
        if !condition { throw NSError(domain: "PlaybackExperiment", code: 1, userInfo: [NSLocalizedDescriptionKey: message]) }
    }
    static func manifest(root: URL) throws -> MediaManifest {
        let token = String(repeating: "a", count: 64)
        func file(_ name: String) throws -> [String: Any] {
            let path = root.appendingPathComponent(name).path
            guard let identity = MediaFileIdentity.read(path) else { throw URLError(.fileDoesNotExist) }
            let encoded = try JSONSerialization.jsonObject(with: JSONEncoder().encode(identity))
            return ["path": path, "relative_path": name, "identity": encoded, "current": true, "playable": true, "scope": "file_identity_not_decode_or_perceptual"]
        }
        let source: [[String: Any]] = [["segment_id": 1, "start_ms": 0, "end_ms": 1000, "original": "first", "translated": "第一句"], ["segment_id": 2, "start_ms": 1000, "end_ms": 3000, "original": "second", "translated": "第二句"]]
        let rendered: [[String: Any]] = [["segment_id": 1, "start_ms": 0, "end_ms": 800, "original": "first", "translated": "配音第一句"], ["segment_id": 2, "start_ms": 1000, "end_ms": 2800, "original": "second", "translated": "配音第二句"]]
        let subtitles: [[String: Any]] = [["segment_id": 1, "start_ms": 150, "end_ms": 650, "original": "first", "translated": "配音第一句"], ["segment_id": 2, "start_ms": 1200, "end_ms": 2500, "original": "second", "translated": "配音第二句"]]
        let sourceWords: [[String: Any]] = [["segment_id": 1, "text": "first", "start_ms": 0, "end_ms": 1000, "text_start": 0, "text_end": 5], ["segment_id": 2, "text": "second", "start_ms": 1000, "end_ms": 3000, "text_start": 0, "text_end": 6]]
        let dubbedWords: [[String: Any]] = [["segment_id": 1, "text": "配音", "start_ms": 150, "end_ms": 350, "text_start": 0, "text_end": 2], ["segment_id": 1, "text": "第一句", "start_ms": 350, "end_ms": 650, "text_start": 2, "text_end": 5], ["segment_id": 2, "text": "配音", "start_ms": 1200, "end_ms": 1600, "text_start": 0, "text_end": 2], ["segment_id": 2, "text": "第二句", "start_ms": 1600, "end_ms": 2500, "text_start": 2, "text_end": 5]]
        return try JSONDecoder().decode(MediaManifest.self, from: JSONSerialization.data(withJSONObject: ["schema_version": 1, "revision": token, "revision_number": 1, "result_token": token, "result_state": "current", "result_current": true, "quality": ["status": "pass", "report_token": token, "requires_acknowledgement": false, "scope": "synthetic_signal_only"], "source_video": try file("source.mp4"), "source_audio": try file("source.mp4"), "dubbed_audio": try file("dubbed.wav"), "reference_audio": try file("dubbed.wav"), "cues": ["source": source, "rendered": rendered, "subtitles": subtitles], "word_cues": ["source": sourceWords, "dubbed": dubbedWords], "manifest_token": token, "lease_id": "synthetic-lease"]))
    }
    static func reviewDocument(_ manifest: MediaManifest) throws -> ReviewDocument {
        guard let revision = manifest.revision, let revisionNumber = manifest.revisionNumber else {
            throw URLError(.badServerResponse)
        }
        let rendered = Dictionary(uniqueKeysWithValues: manifest.cues.rendered.map { ($0.segmentID, $0) })
        let segments = manifest.cues.source.map { source in
            let output = rendered[source.segmentID]
            return ReviewSegment(id: source.segmentID, start: Double(source.startMS) / 1000,
                end: Double(source.endMS) / 1000, text: source.original, textZH: source.translated, speaker: nil,
                renderedTextZH: output?.translated,
                renderedStart: output.map { Double($0.startMS) / 1000 },
                renderedEnd: output.map { Double($0.endMS) / 1000 })
        }
        return ReviewDocument(schemaVersion: 1, revision: revision, revisionNumber: revisionNumber,
            segments: segments, sourceMedia: "source.mp4",
            result: ReviewResult(state: "current", latestExportable: true, revision: manifest.revision,
                revisionNumber: manifest.revisionNumber, token: manifest.resultToken, previous: nil,
                outputs: ["video": "07_output.mp4"]))
    }
    @MainActor static func waitFor(_ condition: () -> Bool, _ message: String, limit: Int = 100) async throws {
        for _ in 0..<limit { if condition() { return }; try await Task.sleep(for: .milliseconds(30)) }
        throw NSError(domain: "PlaybackExperiment", code: 2, userInfo: [NSLocalizedDescriptionKey: message])
    }
    static func gain(_ mix: AVAudioMix?, track: CMPersistentTrackID) -> Float? {
        guard let parameter = mix?.inputParameters.first(where: { $0.trackID == track }) else { return nil }
        var start: Float = 0; var end: Float = 0; var range = CMTimeRange.invalid
        guard parameter.getVolumeRamp(for: .zero, startVolume: &start, endVolume: &end, timeRange: &range) else { return nil }
        return start
    }
    /// Decode the composition with the same audioMix that is installed in AVPlayer.
    /// Count positive zero-crossings to prove which synthetic tone is selected.
    /// This offline decoder is independent of the player's muted output.
    @MainActor static func measuredFrequency(item: AVPlayerItem, startSeconds: Double = 0, sampleRate: Double = 44100) async throws -> Double {
        let tracks = try await item.asset.loadTracks(withMediaType: .audio)
        let reader = try AVAssetReader(asset: item.asset)
        reader.timeRange = CMTimeRange(start: CMTime(seconds: startSeconds, preferredTimescale: 600), duration: CMTime(seconds: 1, preferredTimescale: 600))
        let output = AVAssetReaderAudioMixOutput(audioTracks: tracks, audioSettings: [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: sampleRate, AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16, AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false, AVLinearPCMIsNonInterleaved: false])
        output.audioMix = item.audioMix; reader.add(output)
        try expect(reader.startReading(), "Audio mix decoder did not start")
        var crossings = 0; var previous: Int16 = 0; var samples = 0
        while let buffer = output.copyNextSampleBuffer(), let block = CMSampleBufferGetDataBuffer(buffer) {
            let count = CMBlockBufferGetDataLength(block)
            var bytes = [UInt8](repeating: 0, count: count)
            let copied = bytes.withUnsafeMutableBytes { CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: count, destination: $0.baseAddress!) }
            try expect(copied == kCMBlockBufferNoErr, "PCM copy failed")
            for index in stride(from: 0, to: count - 1, by: 2) {
                let value = Int16(bitPattern: UInt16(bytes[index]) | UInt16(bytes[index + 1]) << 8)
                if previous <= 0 && value > 0 { crossings += 1 }
                previous = value; samples += 1
            }
        }
        try expect(reader.status == .completed && samples > 10000, "Mix decode failed")
        return Double(crossings) * sampleRate / Double(samples)
    }
    @MainActor static func referenceSignal(item: AVPlayerItem, rate: Int) async throws -> (frames: Int, rms: Double, peak: Int) {
        let tracks = try await item.asset.loadTracks(withMediaType: .audio)
        try expect(tracks.count == 1, "Reference preview installed more than one audio track")
        let reader = try AVAssetReader(asset: item.asset)
        let output = AVAssetReaderAudioMixOutput(audioTracks: tracks, audioSettings: [AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: rate, AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false, AVLinearPCMIsNonInterleaved: false])
        reader.add(output)
        try expect(reader.startReading(), "Reference PCM decoder did not start")
        var count = 0, peak = 0
        var squares: Double = 0
        while let buffer = output.copyNextSampleBuffer(), let block = CMSampleBufferGetDataBuffer(buffer) {
            let size = CMBlockBufferGetDataLength(block)
            var bytes = [UInt8](repeating: 0, count: size)
            let copied = bytes.withUnsafeMutableBytes { CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: size, destination: $0.baseAddress!) }
            try expect(copied == kCMBlockBufferNoErr && size.isMultiple(of: 2), "Reference PCM decode was incomplete")
            for index in stride(from: 0, to: size, by: 2) {
                let value = Int(Int16(bitPattern: UInt16(bytes[index]) | UInt16(bytes[index + 1]) << 8))
                squares += Double(value * value); peak = max(peak, abs(value)); count += 1
            }
        }
        try expect(reader.status == .completed && count > 0, "Reference WAV did not fully decode")
        return (count, sqrt(squares / Double(count)), peak)
    }
    @MainActor static func referencePreviewChecks(root: URL, session: PlaybackSession, baseManifest: MediaManifest) async throws -> [String: Any] {
        try expect(session.player.isMuted, "Reference checks must not output synthetic tones")
        let fm = FileManager.default
        let data = try Data(contentsOf: root.appendingPathComponent("reference-processing-preview.json"))
        let preview = try JSONDecoder().decode(ReferenceProcessingPreview.self, from: data)
        let request = ReferenceProcessingRequest(reference: ReferenceSettingsSaveRequest(expectedToken: preview.expectedToken,
            source: root.appendingPathComponent("reference-processing-input.wav").path,
            startFrame: 0, endFrame: preview.original.frames, text: preview.text, selectionToken: preview.selectionToken), recipe: preview.recipe)
        try expect(preview.matches(jobID: "reference-preview-owned-task", request: request) && preview.changesAudio,
                   "Python production DSP preview did not satisfy the production Swift contract")
        let ownedRoot = root.appendingPathComponent("reference-playback-owned-temporaries", isDirectory: true)
        try fm.createDirectory(at: ownedRoot, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        var rejectionChecks = 0
        for (side, field) in [("original", "wav_sha256"), ("processed", "pcm_sha256")] {
            var object = try JSONSerialization.jsonObject(with: data) as! [String: Any]
            var audio = object[side] as! [String: Any]
            audio[field] = String(repeating: "0", count: 64); object[side] = audio
            let invalid = try JSONDecoder().decode(ReferenceProcessingPreview.self, from: JSONSerialization.data(withJSONObject: object))
            let before = try fm.contentsOfDirectory(atPath: ownedRoot.path)
            var rejected = false
            do { _ = try ReferencePreviewFiles.create(invalid, root: ownedRoot) } catch { rejected = true }
            try expect(rejected && (try fm.contentsOfDirectory(atPath: ownedRoot.path)) == before,
                       "Bad reference WAV/PCM SHA was accepted or left files behind")
            rejectionChecks += 1
        }
        let files = try ReferencePreviewFiles.create(preview, root: ownedRoot)
        try expect(files.isCurrent && files.directory.deletingLastPathComponent() == ownedRoot
                   && files.original != root.appendingPathComponent("reference-processing-input.wav"),
                   "App preview did not create independent owned copies")
        for (url, expected) in [(files.directory, 0o700), (files.original, 0o600), (files.processed, 0o600)] {
            let attributes = try fm.attributesOfItem(atPath: url.path)
            try expect((attributes[.posixPermissions] as? NSNumber)?.intValue == expected, "Reference temporary permissions are not private")
        }
        let player = session.player
        let originalOwner = UUID()
        let originalOpened = await session.openFileReference(owner: originalOwner, url: files.original)
        try expect(originalOpened, "Original reference did not open through production PlaybackSession")
        guard let originalItem = session.player.currentItem else { throw URLError(.cannotDecodeContentData) }
        try await waitFor({ originalItem.status == .readyToPlay && session.transportState == .ready }, "Original reference did not become ready")
        try expect(abs(session.duration - preview.original.seconds) < 0.00001, "Original reference duration differs from the exact frame count")
        let originalSignal = try await referenceSignal(item: originalItem, rate: preview.original.sampleRate)
        let originalHz = try await measuredFrequency(item: originalItem, startSeconds: 0.8, sampleRate: Double(preview.original.sampleRate))
        try expect(originalSignal.frames == preview.original.frames
                   && abs(originalSignal.rms - pow(10, preview.original.rmsDBFS / 20) * 32768) < 0.01
                   && abs(originalHz - 660) < 8, "Original independent WAV decoded a different signal")
        session.seek(0, owner: originalOwner, play: true)
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds > 0.1 }, "Original A reference did not really play")
        try expect(session.player.isMuted, "Original reference playback lost output muting")
        let originalGeneration = session.policy.generation
        let processedOwner = UUID()
        let processedOpened = await session.openFileReference(owner: processedOwner, url: files.processed)
        try expect(processedOpened && session.player === player && !session.owns(originalOwner), "A/B switch did not keep one player with exclusive ownership")
        guard let processedItem = session.player.currentItem else { throw URLError(.cannotDecodeContentData) }
        try expect(processedItem !== originalItem && session.policy.generation != originalGeneration, "A/B switch retained the old item/generation")
        try await waitFor({ processedItem.status == .readyToPlay && session.transportState == .ready }, "Processed reference did not become ready")
        try expect(abs(session.duration - preview.processed.seconds) < 0.00001
                   && session.player.currentTime().seconds < 0.03, "Processed reference did not start at its own zero or has wrong duration")
        let currentGeneration = session.policy.generation
        session.seek(2, owner: originalOwner, play: true); session.toggle(owner: originalOwner)
        NotificationCenter.default.post(name: .AVPlayerItemFailedToPlayToEndTime, object: originalItem)
        try await Task.sleep(for: .milliseconds(100))
        try expect(session.policy.generation == currentGeneration && session.player.currentItem === processedItem
                   && session.player.currentTime().seconds < 0.03 && session.transportState == .ready,
                   "Old reference owner/item resumed or poisoned the processed audition")
        let processedSignal = try await referenceSignal(item: processedItem, rate: preview.processed.sampleRate)
        let processedHz = try await measuredFrequency(item: processedItem, startSeconds: 0.8, sampleRate: Double(preview.processed.sampleRate))
        try expect(processedSignal.frames == preview.processed.frames
                   && abs(processedSignal.rms - pow(10, preview.processed.rmsDBFS / 20) * 32768) < 0.01
                   && processedSignal.peak > originalSignal.peak && abs(processedHz - 660) < 8,
                   "Processed independent WAV does not match the Python DSP signal")
        session.seek(0, owner: processedOwner, play: true, end: preview.processed.seconds)
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds > 0.1 }, "Processed B reference did not really play")
        try expect(session.player.isMuted, "Processed reference playback lost output muting")
        try await waitFor({ !session.playRequested && session.player.currentTime().seconds >= preview.processed.seconds - 0.06 },
                          "Processed B reference did not stop at its actual end", limit: 160)
        let processedStop = session.player.currentTime().seconds
        let closed = await session.stopAndRelease(owner: processedOwner)
        try expect(closed && session.player.currentItem == nil && session.observerCount == 0 && !session.hasResources,
                   "Reference preview close retained player, observers or resources")
        try files.removeAfterRelease()
        try expect(!fm.fileExists(atPath: files.directory.path), "Released reference temporary directory was not removed")

        // A synthetic lease release failure must retain the independent copies;
        // only an explicitly observed successful release permits their deletion.
        let retained = try ReferencePreviewFiles.create(preview, root: ownedRoot)
        let identity = MediaFileIdentity.read(retained.processed.path)!
        var manifestObject = try JSONSerialization.jsonObject(with: JSONEncoder().encode(baseManifest)) as! [String: Any]
        manifestObject["reference_audio"] = ["path": retained.processed.path, "relative_path": "processed.wav",
            "identity": try JSONSerialization.jsonObject(with: JSONEncoder().encode(identity)), "current": true,
            "playable": true, "scope": "file_identity_not_decode_or_perceptual"]
        manifestObject["lease_id"] = "synthetic-reference-release-lease"
        let releaseManifest = try JSONDecoder().decode(MediaManifest.self, from: JSONSerialization.data(withJSONObject: manifestObject))
        let releaseProbe = ReferenceReleaseProbe(), retainedOwner = UUID()
        let retainedOpened = await session.open(owner: retainedOwner, reference: true,
            opener: { _ in releaseManifest }, releaser: { try await releaseProbe.release($0) })
        try expect(retainedOpened, "Reference release-failure fixture did not open")
        let failedRelease = await session.stopAndRelease(owner: retainedOwner)
        if failedRelease { try retained.removeAfterRelease() }
        try expect(!failedRelease && session.hasResources && session.player.currentItem == nil
                   && session.observerCount == 0 && retained.isCurrent && fm.fileExists(atPath: retained.directory.path),
                   "Unconfirmed release did not retain the preview files and outstanding resource")
        let blockedOpen = await session.openFileReference(owner: UUID(), url: retained.original)
        try expect(!blockedOpen && retained.isCurrent, "A new reference bypassed the unresolved media resource")
        await releaseProbe.allowRelease()
        let recovered = await session.stopAndRelease()
        try expect(recovered && !session.hasResources, "Explicit reference release recovery did not finish")
        try retained.removeAfterRelease()
        try expect(!fm.fileExists(atPath: retained.directory.path)
                   && (try fm.contentsOfDirectory(atPath: ownedRoot.path)).isEmpty,
                   "Owned reference previews survived successful cleanup")

        let pendingFiles = try ReferencePreviewFiles.create(preview, root: ownedRoot)
        let pendingOwner = UUID(), durationGate = ReferenceDurationGate()
        let pendingOpen = Task { @MainActor in
            await session.openFileReference(owner: pendingOwner, url: pendingFiles.original, durationLoader: { asset in
                await durationGate.wait()
                return try await asset.load(.duration).seconds
            })
        }
        try await waitFor({ durationGate.entered && session.pendingFileReferenceLoadCount == 1 }, "Controlled real file-reference load did not remain pending")
        let pendingClosed = await session.stopAndRelease(owner: pendingOwner)
        if pendingClosed { try pendingFiles.removeAfterRelease() }
        try expect(!pendingClosed && session.pendingFileReferenceLoadCount == 1 && pendingFiles.isCurrent
                   && fm.fileExists(atPath: pendingFiles.directory.path), "Pending file load was reported released or its copies were removed")
        let activeFiles = try ReferencePreviewFiles.create(preview, root: ownedRoot)
        let activeOwner = UUID()
        let newOpened = await session.openFileReference(owner: activeOwner, url: activeFiles.processed)
        try expect(newOpened, "New independent reference owner could not open while the old cancelled load settled")
        guard let activeItem = session.player.currentItem else { throw URLError(.cannotDecodeContentData) }
        try await waitFor({ activeItem.status == .readyToPlay && session.transportState == .ready }, "New owner reference did not become ready")
        session.seek(0, owner: activeOwner, play: true)
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds > 0.1 }, "New owner reference did not really play")
        let activeGeneration = session.policy.generation, activeClock = session.player.currentTime().seconds
        let oldOwnerReleasedWhilePending = await session.stopAndRelease(owner: pendingOwner)
        try expect(!oldOwnerReleasedWhilePending && session.owns(activeOwner) && session.player.currentItem === activeItem
                   && session.policy.generation == activeGeneration && session.playRequested,
                   "Releasing an old preview owner stopped or replaced a newer playback owner")
        durationGate.finish()
        let installedPending = await pendingOpen.value
        try expect(!installedPending && session.pendingFileReferenceLoadCount == 0 && session.owns(activeOwner)
                   && session.player.currentItem === activeItem && session.policy.generation == activeGeneration,
                   "Late file duration completion installed stale media or retained its pending registration")
        let oldOwnerReleased = await session.stopAndRelease(owner: pendingOwner)
        try expect(oldOwnerReleased && session.player.currentItem === activeItem && session.owns(activeOwner)
                   && session.player.currentTime().seconds >= activeClock && session.playRequested,
                   "Settled old-owner release changed the new owner's item, clock or playback")
        try pendingFiles.removeAfterRelease()
        try expect(!fm.fileExists(atPath: pendingFiles.directory.path) && activeFiles.isCurrent,
                   "Old preview cleanup affected another owner's independent files")
        let activeClosed = await session.stopAndRelease(owner: activeOwner)
        try expect(activeClosed && session.pendingFileReferenceLoadCount == 0 && session.observerCount == 0
                   && session.player.currentItem == nil && !session.hasResources, "Final independent reference owner did not fully release")
        try activeFiles.removeAfterRelease()
        try expect((try fm.contentsOfDirectory(atPath: ownedRoot.path)).isEmpty, "Pending-load scenario left owned preview directories")
        try expect(session.player.isMuted, "Reference ownership changes lost output muting")
        return ["scope": "actual_production_DSP_to_Swift_SHA_temp_Service_and_AVPlayer_NOT_App_UI_models_or_speech_quality",
            "audio_output_muted": session.player.isMuted,
            "wav_and_pcm_hash_rejections": rejectionChecks, "original_seconds": preview.original.seconds,
            "processed_seconds": preview.processed.seconds, "original_decoded_frames": originalSignal.frames,
            "processed_decoded_frames": processedSignal.frames, "original_rms": originalSignal.rms,
            "processed_rms": processedSignal.rms, "original_hz": originalHz, "processed_hz": processedHz,
            "processed_stop_seconds": processedStop, "same_player_exclusive_AB": session.player === player,
            "old_owner_and_item_rejected": true, "release_failure_preserved_directory": !failedRelease,
            "pending_file_load_stop_returned_false_and_retained_copies": !pendingClosed,
            "late_file_load_was_not_installed": !installedPending,
            "old_owner_release_preserved_new_owner_item_clock_and_playback": oldOwnerReleased,
            "pending_file_loads_after_close": session.pendingFileReferenceLoadCount,
            "release_attempts": await releaseProbe.attempts, "resources_after_close": session.hasResources,
            "observers_after_close": session.observerCount, "temporary_directories_after_close": try fm.contentsOfDirectory(atPath: ownedRoot.path).count]
    }
    @MainActor static func main() async {
        do {
            try expect(CommandLine.arguments.count == 2, "A playback fixture directory is required.")
            try await run()
        } catch {
            FileHandle.standardError.write(Data(("Playback check failed: " + error.localizedDescription + "\n").utf8))
            exit(1)
        }
    }
    @MainActor static func run() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let manifest = try manifest(root: root)
        let session = PlaybackSession(); let owner = UUID(); let lease = LeaseProbe()
        #if DEBUG
        try expect(session.player.isMuted == DevelopmentTestSession.isRequested,
                   "Debug playback did not apply the isolated UI-test mute policy")
        #else
        try expect(!session.player.isMuted, "Normal playback unexpectedly starts muted")
        #endif
        // Mute before installing any media. Keep the audio tracks and real
        // AVPlayer clock; signal validation below uses an offline decoder.
        session.player.isMuted = true
        try expect(session.player.isMuted, "Playback checks must start with muted output")
        let opened = await session.open(owner: owner, opener: { id in await lease.opened(id); return manifest }, releaser: { await lease.released($0) })
        try expect(opened, "Manifest/composition did not open: \(session.error ?? "unknown")")
        guard let item = session.player.currentItem else { throw URLError(.cannotDecodeContentData) }
        let videos = try await item.asset.loadTracks(withMediaType: .video)
        try expect(videos.count == 1, "Source video missing")
        let generator = AVAssetImageGenerator(asset: item.asset)
        let decoded = try await generator.image(at: CMTime(seconds: 0.5, preferredTimescale: 600))
        try expect(decoded.image.width == 320 && decoded.image.height == 180, "Actual video decode dimensions differ")
        try await waitFor({ item.status == .readyToPlay }, "AVPlayer item did not become ready")
        try await waitFor({ session.transportState == .ready && !session.isPlaying }, "Ready media falsely reports playing or preparing")
        let sourceFrequency = try await measuredFrequency(item: item)
        try expect(abs(sourceFrequency - 440) < 8, "Original mix did not isolate 440 Hz: \(sourceFrequency)")
        session.seek(1.25, owner: owner, play: true)
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds >= 1.4 }, "Exact seek/play failed")
        try expect(session.player.isMuted, "Playback start lost output muting")
        try expect(session.transportState == .playing && session.playRequested, "Playback status does not follow the real AVPlayer")
        try expect(session.policy.activeWord?.text == "second", "Source audio did not use its own word axis")
        let before = session.player.currentTime().seconds
        session.selectAudio(.dubbed, owner: owner)
        let after = session.player.currentTime().seconds
        try expect(["配音", "第二句"].contains(session.policy.activeWord?.text ?? ""), "Track switch retained the source-language word")
        try expect(session.player.currentItem === item && abs(after - before) < 0.025 && session.player.rate > 0, "Playing switch replaced item, lost position or paused")
        try expect(gain(item.audioMix, track: 11) == 0 && gain(item.audioMix, track: 12) == 1, "Mix gains are not mutually exclusive")
        try expect(session.player.isMuted, "Track switching lost output muting")
        let dubbedFrequency = try await measuredFrequency(item: item)
        try expect(abs(dubbedFrequency - 880) < 8, "Dubbed mix did not isolate 880 Hz: \(dubbedFrequency)")
        session.seek(0.05, owner: owner)
        try await waitFor({ abs(session.policy.currentSeconds - 0.05) < 0.01 }, "Quiet subtitle boundary seek did not finish")
        try expect(session.policy.activeID == nil, "Dubbed subtitle highlighted before the acoustic cue instead of its own bounds")
        try expect(session.policy.activeWord == nil, "Word highlight survived outside its subtitle/word bounds")
        // The authored boundary can fall between CMTime ticks. Once the real
        // player stops, replay must retain this range rather than restart the film.
        let auditionEnd = 0.650000001
        try expect(CMTime(seconds: auditionEnd, preferredTimescale: 48_000).seconds < auditionEnd,
                   "Fractional endpoint fixture did not round down to the playback tick")
        session.seek(0.1, owner: owner, play: true, end: auditionEnd)
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds < 0.6 }, "Segment seek did not finish and start")
        try await waitFor({ session.player.currentTime().seconds >= 0.3 && session.player.currentTime().seconds < 0.65 }, "Real playback clock did not advance")
        try expect(session.policy.activeID == 1 && session.policy.activeCue?.translated == "配音第一句", "Clock did not highlight rendered cue")
        session.selectSegment(2, owner: owner)
        try expect(session.policy.selectedID == 2 && session.policy.activeID == 1, "Selected row replaced active cue")
        try await waitFor({ session.player.currentTime().seconds >= 0.42 && session.policy.activeWord?.text == "第一句" }, "Real AVPlayer clock did not advance the highlighted word")
        try await waitFor({ session.transportState == .ended && !session.isPlaying && session.player.rate == 0 },
                          "Native boundary did not stop and finish the fractional sentence")
        let nativeStop = item.forwardPlaybackEndTime.seconds
        try expect(nativeStop >= auditionEnd && nativeStop - auditionEnd < 1.0 / 48_000,
                   "The native cutoff truncated the authored endpoint or extended it more than one tick")
        try expect(session.transportState == .ended && !session.playRequested, "Finished audition still reports playing or paused")
        let stopped = session.player.currentTime().seconds
        try await Task.sleep(for: .milliseconds(250))
        try expect(abs(session.player.currentTime().seconds - stopped) < 0.03 && stopped <= 0.72,
                   "Playback continued past sentence end")
        try expect(session.transportState == .ended && !session.playRequested && session.policy.currentSeconds == auditionEnd,
                   "Late clock or control notification overwrote the finished sentence")
        session.toggle(owner: owner)
        try await waitFor({ session.isPlaying && session.policy.segmentStart == 0.1 && session.player.currentTime().seconds < 0.5 }, "Finished sentence replay restarted at video zero or lost its boundary")
        try expect(session.policy.segmentEnd == auditionEnd && abs(item.forwardPlaybackEndTime.seconds - auditionEnd) < 0.002,
                   "Sentence replay did not retain the complete selected range")
        try await waitFor({ !session.isPlaying && session.player.currentTime().seconds >= 0.62 }, "Replayed sentence did not stop again")
        session.seek(1.1, owner: owner, play: true, end: 1.6)
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds >= 1.2 }, "Bounded track-switch fixture did not start")
        let boundedSwitchBefore = session.player.currentTime().seconds
        session.selectAudio(.original, owner: owner)
        let boundedSwitchAfter = session.player.currentTime().seconds
        try expect(abs(boundedSwitchAfter - boundedSwitchBefore) < 0.025 && session.policy.segmentEnd == nil
                   && !item.forwardPlaybackEndTime.isValid, "Global track switch retained the old track's sentence cutoff")
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds >= 1.8 }, "Old sentence cutoff stopped playback after a track switch")
        let document = try reviewDocument(manifest)
        try expect(session.audition(segmentID: 2, track: .dubbed, owner: owner, document: document) == nil,
                   "Production sentence audition did not accept a verified current result")
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds >= 1 && session.player.currentTime().seconds < 1.2 }, "Whole-PCM audition did not start before trimmed subtitle bounds")
        try expect(session.policy.segmentStart == 1 && session.policy.segmentEnd == 2.8,
                   "Audition used trimmed subtitle bounds and cropped the rendered sentence")
        try await waitFor({ session.player.currentTime().seconds >= 1.3 && session.policy.activeID == 2 }, "Independent subtitle did not follow the dubbed audio")
        let unchangedGeneration = session.policy.generation
        try expect(session.audition(segmentID: 2, track: .dubbed, owner: UUID(), document: document) != nil
                   && session.policy.generation == unchangedGeneration, "Another playback owner changed this session")
        try expect(session.audition(segmentID: 2, track: .dubbed, owner: owner, document: document, workspaceUnavailable: true) != nil
                   && session.policy.segmentEnd == 2.8, "Conflict/pending save unexpectedly started an audition")
        let released = await session.stopAndRelease(owner: owner)
        try expect(released && session.player.currentItem == nil && session.observerCount == 0 && !session.hasResources, "Detach/release left player, observers or lease")
        try expect(session.policy.activeWord == nil, "Stopped session retained a stale word highlight")
        try expect(await lease.releases.count == 1, "Lease did not release once")
        try expect(await lease.opens.count == 1, "Audition acquired another lease or submitted a new request")
        try expect(session.transportState == .idle && !session.playRequested, "Closed workspace retained audition state")
        try expect(session.audition(segmentID: 2, track: .dubbed, owner: owner, document: document) != nil
                   && !session.hasResources, "Audition reopened media after the workspace closed")
        // A late response must never reinstall a stopped window's media.
        let lateOwner = UUID(); let lateLease = LeaseProbe()
        let lateOpen = Task { await session.open(owner: lateOwner, opener: { id in await lateLease.opened(id); try await Task.sleep(for: .milliseconds(180)); return manifest }, releaser: { await lateLease.released($0) }) }
        try await Task.sleep(for: .milliseconds(40))
        let lateClosed = await session.stopAndRelease(owner: lateOwner)
        let installedLate = await lateOpen.value
        try expect(lateClosed && !installedLate && session.player.currentItem == nil && session.observerCount == 0 && !session.hasResources, "Late open survived close")
        try expect(session.transportState == .idle, "Late loading completion reinstated transport feedback")
        try expect(await lateLease.releases.count == 1, "Late response lease leaked or released twice")
        let failedLease = LeaseProbe()
        let failedOpen = await session.open(owner: UUID(), opener: { id in await failedLease.opened(id); throw URLError(.networkConnectionLost) }, releaser: { await failedLease.released($0) }, closer: { await failedLease.closed($0) })
        try expect(!failedOpen && !session.hasResources, "Lost open response retained an unknown lease")
        try expect(session.transportState == .failed && !session.isPlaying, "Failed media open has no visible failed state")
        let failedOpens = await failedLease.opens
        let failedCloses = await failedLease.closes
        let failedReleases = await failedLease.releases
        try expect(failedOpens.count == 1 && failedCloses == failedOpens && failedReleases.isEmpty, "Unknown open did not close by stable request ID")
        let wrongRevision = await session.open(owner: UUID(), expectedRevision: String(repeating: "b", count: 64), opener: { _ in manifest }, releaser: { _ in })
        try expect(!wrongRevision && session.player.currentItem == nil && !session.hasResources, "Changed review revision installed media or leaked lease")
        let changedOwner = UUID()
        let openedBeforeChange = await session.open(owner: changedOwner, opener: { _ in manifest }, releaser: { _ in })
        try expect(openedBeforeChange, "Changed-file fixture did not open before modification")
        try await waitFor({ session.transportState == .ready }, "Reopened media retained failed status")
        session.seek(0.1, owner: changedOwner, play: true, end: 0.65)
        session.selectAudio(.dubbed, owner: changedOwner)
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds >= 0.8 }, "Track switch during seek left a permanent waiting state")
        try expect(session.policy.segmentEnd == nil, "Track switch during seek retained the cancelled audition boundary")
        session.seek(1.1, owner: changedOwner, play: true, end: 2.8)
        session.toggle(owner: changedOwner)
        try await waitFor({ session.transportState != .seeking }, "Paused seek never completed")
        try await Task.sleep(for: .milliseconds(180))
        try expect(!session.isPlaying && !session.playRequested && session.player.rate == 0,
                   "Pausing during seek was undone by its asynchronous completion")
        // A notification from the prior playback cannot end a newer range.
        session.seek(1.2, owner: changedOwner, play: true, end: 2.8)
        NotificationCenter.default.post(name: .AVPlayerItemDidPlayToEndTime, object: session.player.currentItem)
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds < 2 }, "Old end notification ended a new audition")
        try expect(session.policy.segmentEnd == 2.8, "Old end notification removed the new range")
        NotificationCenter.default.post(name: .AVPlayerItemFailedToPlayToEndTime, object: session.player.currentItem)
        try await waitFor({ session.transportState == .failed }, "Late AVPlayer failure did not reach visible state")
        try expect(session.error != nil && !session.isPlaying && !session.playRequested && session.player.rate == 0,
                   "Failed playback still claims to play")
        try expect(session.audition(segmentID: 2, track: .dubbed, owner: changedOwner, document: document) != nil,
                   "Failed player accepted an audition without reopening")
        let failedItem = session.player.currentItem
        let failureClosed = await session.stopAndRelease(owner: changedOwner)
        try expect(failureClosed && session.observerCount == 0, "Failed playback leaked observers or lease")
        let reopenedAfterFailure = await session.open(owner: changedOwner, opener: { _ in manifest }, releaser: { _ in })
        try expect(reopenedAfterFailure, "Could not reopen after playback failure")
        NotificationCenter.default.post(name: .AVPlayerItemFailedToPlayToEndTime, object: failedItem)
        try await waitFor({ session.transportState == .ready }, "Stale item failure poisoned the new player session")
        try FileManager.default.setAttributes([.modificationDate: Date().addingTimeInterval(2)],
                                             ofItemAtPath: root.appendingPathComponent("dubbed.wav").path)
        try expect(session.audition(segmentID: 2, track: .dubbed, owner: changedOwner, document: document) != nil
                   && session.policy.segmentEnd == nil, "A changed file bypassed audition identity validation")
        let changedClosed = await session.stopAndRelease(owner: changedOwner)
        try expect(changedClosed && !session.hasResources, "Changed-file fixture retained a media lease")
        // Source correction is a distinct original-only owner. The now-stale
        // dubbed file must not be loaded or required by its composition.
        let sourceOwner = UUID(), sourceLease = LeaseProbe()
        let sourceOpened = await session.open(owner: sourceOwner, sourceOnly: true,
            opener: { id in await sourceLease.opened(id); return manifest }, releaser: { await sourceLease.released($0) })
        try expect(sourceOpened, "Source correction could not open intact original media")
        guard let sourceItem = session.player.currentItem else { throw URLError(.cannotDecodeContentData) }
        try await waitFor({ sourceItem.status == .readyToPlay }, "Source-only player did not become ready")
        let sourceTracks = try await sourceItem.asset.loadTracks(withMediaType: .audio)
        try expect(sourceTracks.count == 1 && !session.canPlayAudio(.dubbed, owner: sourceOwner), "Source correction installed a dubbed track")
        session.selectAudio(.dubbed, owner: sourceOwner)
        try expect(session.policy.sourceOnly && session.policy.audioTrack == .original, "Source-only owner switched to dubbed audio")
        let sourceOnlyFrequency = try await measuredFrequency(item: sourceItem)
        try expect(abs(sourceOnlyFrequency - 440) < 8, "Source correction did not isolate original 440 Hz")
        let sourceDocument = SourceReviewDocument(schemaVersion: 1, revision: String(repeating: "c", count: 64), revisionNumber: 0,
            transcriptSHA256: String(repeating: "d", count: 64), sourceAudioSHA256: String(repeating: "e", count: 64),
            segments: [SourceReviewSegment(id: 1, start: 0, end: 1, originalText: "first", text: "first", speaker: nil, changed: false, timingStatus: "asr_original"),
                       SourceReviewSegment(id: 2, start: 1, end: 3, originalText: "second", text: "second", speaker: nil, changed: false, timingStatus: "asr_original")],
            translationRevision: nil, translationState: "missing", canRetranslate: true)
        guard let sourceBinding = SourceReviewPlaybackPolicy.bind(document: sourceDocument, revalidated: sourceDocument, manifest: manifest) else {
            throw URLError(.badServerResponse)
        }
        try expect(session.auditionSource(segmentID: 2, owner: sourceOwner, document: sourceDocument, binding: sourceBinding) == nil,
                   "Source sentence audition rejected its validated source binding")
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds > 1.1 }, "Original source range did not really play")
        try expect(session.player.isMuted, "Source correction playback lost output muting")
        try await waitFor({ session.player.currentTime().seconds >= 2.95 && !session.playRequested }, "Original source range did not stop at its end")
        let sourceStop = session.player.currentTime().seconds
        try expect(sourceStop <= 3.12, "Source correction played beyond its saved interval")
        let sourceClosed = await session.stopAndRelease(owner: sourceOwner)
        try expect(sourceClosed && session.observerCount == 0 && !session.hasResources, "Source correction leaked player observers or lease")
        let sourceOpens = await sourceLease.opens.count, sourceReleases = await sourceLease.releases.count
        try expect(sourceOpens == 1 && sourceReleases == 1, "Source audition requested another lease")
        let beforeTranslation = MediaManifest(schemaVersion: 1, revision: nil, revisionNumber: nil, resultToken: nil,
            resultState: "missing", resultCurrent: false,
            quality: ManifestQuality(status: "unavailable", reportToken: nil, requiresAcknowledgement: false, scope: "synthetic"),
            sourceVideo: manifest.sourceVideo, sourceAudio: manifest.sourceAudio, dubbedAudio: nil, referenceAudio: nil,
            cues: ManifestCues(source: [], rendered: []), manifestToken: String(repeating: "f", count: 64), leaseID: "before-translation-lease")
        let earlyOwner = UUID(), earlyLease = LeaseProbe()
        let earlyOpened = await session.open(owner: earlyOwner, sourceOnly: true,
            opener: { id in await earlyLease.opened(id); return beforeTranslation }, releaser: { await earlyLease.released($0) })
        try expect(earlyOpened && session.policy.manifest?.revision == nil, "Original correction requires a fabricated translation revision")
        guard let earlyBinding = SourceReviewPlaybackPolicy.bind(document: sourceDocument, revalidated: sourceDocument, manifest: beforeTranslation) else { throw URLError(.badServerResponse) }
        try expect(session.auditionSource(segmentID: 1, owner: earlyOwner, document: sourceDocument, binding: earlyBinding) == nil,
                   "Before-translation source audition failed")
        try await waitFor({ session.isPlaying && session.player.currentTime().seconds > 0.1 }, "Before-translation source playback did not advance")
        let earlyClosed = await session.stopAndRelease(owner: earlyOwner)
        try expect(earlyClosed && session.observerCount == 0 && !session.hasResources, "Before-translation source lease did not release")
        let earlyOpens = await earlyLease.opens.count, earlyReleases = await earlyLease.releases.count
        try expect(earlyOpens == 1 && earlyReleases == 1, "Before-translation source acquired duplicate media leases")
        try expect(session.auditionSource(segmentID: 1, owner: earlyOwner, document: sourceDocument, binding: earlyBinding) != nil,
                   "Closed source editor replayed an old audition binding")
        let result: [String: Any] = ["transport_follows_actual_player": true, "pause_during_seek_does_not_autoplay": true, "completed_audition_clears_playing_status": true, "stale_end_and_failure_notifications_ignored": true, "asynchronous_playback_failure_visible": true, "status": "PASS", "scope": "synthetic_local_avplayer_not_models_or_native_ui", "video_width": decoded.image.width, "video_height": decoded.image.height, "source_hz": sourceFrequency, "dubbed_hz": dubbedFrequency, "switch_before_seconds": before, "switch_after_seconds": after, "sentence_stop_seconds": stopped, "sentence_replay_kept_start_and_end": true, "global_track_switch_cleared_old_boundary": true, "subtitle_bounds_independent_from_whole_pcm_audition": true, "word_highlight_followed_real_clock": true, "word_axis_switched_with_audio": true, "word_highlight_cleared_in_gap_and_on_close": true, "audition_no_extra_lease_or_model_request": true, "changed_file_identity_rejected": true, "observer_count_after_close": session.observerCount, "same_player_item": true, "late_response_released": true]
        var expandedResult = result
        expandedResult["audition_authored_end_s"] = auditionEnd
        expandedResult["audition_native_end_s"] = nativeStop
        expandedResult["source_review_original_only_hz"] = sourceOnlyFrequency
        expandedResult["source_review_stop_seconds"] = sourceStop
        expandedResult["source_review_ignored_stale_dubbed_file"] = true
        expandedResult["source_review_before_translation_without_cues"] = true
        expandedResult["source_review_release_and_closed_binding_rejection"] = true
        expandedResult["reference_processing_AB"] = try await referencePreviewChecks(root: root, session: session, baseManifest: manifest)
        try expect(session.player.isMuted, "Playback checks completed with unmuted output")
        expandedResult["audio_output_muted"] = session.player.isMuted
        let report = try JSONSerialization.data(withJSONObject: expandedResult, options: [.prettyPrinted, .sortedKeys])
        try report.write(to: root.appendingPathComponent("playback-report.json"), options: .atomic)
        print(String(decoding: report, as: UTF8.self))
    }
}
