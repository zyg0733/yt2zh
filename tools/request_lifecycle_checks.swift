import Foundation
import CryptoKit

func sourceLibraryFixture(physical: Int64? = nil, root: String = "/synthetic/sources") -> SourceLibraryOverview {
    SourceLibraryOverview(schemaVersion: 1, root: root, available: true, generation: 1,
        sizeKind: "logical_bytes", totalBytes: 128, reclaimableBytes: 0, physicalReclaimableBytes: physical,
        assets: [SourceLibraryAsset(contentHash: String(repeating: "c", count: 64), title: "原始素材", sourceURL: nil,
            sizeBytes: 128, pinned: true, referenceCount: 1, leaseCount: 0, complete: true,
            protectionReasons: ["pinned", "referenced"], reclaimableBytes: 0, integrity: "not_verified")])
}
func storageRestoreFixture(id: String = "a", token: String = "b", job: String = "fixture") -> StorageRestoreReceipt {
    StorageRestoreReceipt(schemaVersion: 1, recoveryID: String(repeating: id, count: 64), jobID: job,
        requestToken: String(repeating: token, count: 64), restored: true, jobDir: "/synthetic/jobs/\(job)")
}
func storageRecoveryFixture(id: String = "a", token: String = "b", state: String = "available",
                            reason: String? = nil, receipt: StorageRestoreReceipt? = nil) -> StorageRecoveryRecord {
    StorageRecoveryRecord(recoveryID: String(repeating: id, count: 64), jobID: "fixture", title: "保留的任务",
        disposition: "recycled", state: state, token: String(repeating: token, count: 64), canRestore: state == "available",
        reason: reason, recoveryPath: "/synthetic/recycle/fixture", logicalBytes: 128, restoration: receipt)
}
func storageCatalogFixture(_ records: [StorageRecoveryRecord]? = nil) -> StorageRecoveryCatalog {
    StorageRecoveryCatalog(schemaVersion: 1, records: records ?? [storageRecoveryFixture()], sizeKind: "logical_bytes", spaceReleasedBytes: 0)
}

func transcriptionFixture() -> TranscriptionDiagnostic {
    TranscriptionDiagnostic(schemaVersion: 1, available: true,
        diagnosticToken: String(repeating: "a", count: 64), sourceSHA256: String(repeating: "b", count: 64),
        durationSeconds: 12.5, failure: TranscriptionFailureWindow(windowIndex: 2, start: 8, end: 12.5,
        reason: "short_window_contiguous_repetition"), recoverableTail: true, prefixWindowCount: 1,
        sourceAudioTail: nil, message: "synthetic diagnostic")
}

func sourceReviewFixture(_ text: String = "source", revision: String = "a", translation: String? = "b") -> SourceReviewDocument {
    SourceReviewDocument(schemaVersion: 1, revision: String(repeating: revision, count: 64), revisionNumber: 1,
        transcriptSHA256: String(repeating: "c", count: 64), sourceAudioSHA256: String(repeating: "d", count: 64),
        segments: [SourceReviewSegment(id: 1, start: 0, end: 1, originalText: "source", text: text, speaker: nil,
            changed: text != "source", timingStatus: text == "source" ? "asr_original" : "revised_segment_only")],
        translationRevision: translation.map { String(repeating: $0, count: 64) }, translationState: translation == nil ? "missing" : "stale", canRetranslate: true)
}

func sourceCheckpointFixture(token: String = "a", revision: String = "a") -> SourceReviewCheckpointStatus {
    SourceReviewCheckpointStatus(schemaVersion: 1, kind: "source", state: "awaiting_review", enabled: true,
        available: true, token: String(repeating: token, count: 64), sourceRevision: String(repeating: revision, count: 64),
        sourceRevisionNumber: 1, glossaryToken: String(repeating: "c", count: 64), approved: false, canContinue: true)
}

func sourceStructureFixture() -> SourceReviewDocument {
    let window = SourceReviewWindow(index: 0, start: 0, end: 8, method: "pcm_energy_v1")
    let rows = [(1, 0.0, 4.0, "Hello world"), (2, 4.0, 8.0, "Second line")].map { id, start, end, text in
        SourceReviewSegment(id: id, start: start, end: end, originalText: text, text: text, speaker: nil, changed: false,
            timingStatus: "asr_original", position: id, originIDs: [id], parentIDs: [], originalStart: start, originalEnd: end,
            structureKind: "original", timingKind: "original", layoutChanged: false, sourceWindow: window)
    }
    return SourceReviewDocument(schemaVersion: 1, revision: String(repeating: "a", count: 64), revisionNumber: 0,
        transcriptSHA256: String(repeating: "c", count: 64), sourceAudioSHA256: String(repeating: "d", count: 64), segments: rows,
        translationRevision: nil, translationState: "missing", canRetranslate: true, structureVersion: 1, maxSegmentID: 2,
        editStart: 0, editEnd: 8, editBoundKind: "pcm", canEditStructure: true,
        originalSegments: rows.map { .init(id: $0.id, start: $0.start, end: $0.end, text: $0.text, speaker: nil, sourceWindow: window) })
}
func sourceStructureSavedFixture(_ operations: [SourceStructureOperation]) throws -> SourceReviewDocument {
    let base = sourceStructureFixture(), layout = try SourceStructurePolicy.applying(operations, to: sourceStructureFixture())
    return SourceReviewDocument(schemaVersion: 1, revision: String(repeating: "e", count: 64), revisionNumber: 1,
        transcriptSHA256: base.transcriptSHA256, sourceAudioSHA256: base.sourceAudioSHA256, segments: layout.segments,
        translationRevision: nil, translationState: "missing", canRetranslate: true, structureVersion: 1, maxSegmentID: layout.maxSegmentID,
        editStart: base.editStart, editEnd: base.editEnd, editBoundKind: base.editBoundKind, canEditStructure: true, originalSegments: base.originalSegments)
}

func referenceInspectionFixture(start: Int = 24000, end: Int = 72000) -> VoiceReferenceInspection {
    VoiceReferenceInspection(schemaVersion: 1, scope: "reference_pcm_not_voice_quality", durationSeconds: 12,
        selectedSeconds: Double(end-start) / 24000, sampleRate: 24000, channels: 1, usable: true, warnings: [], reason: nil,
        totalFrames: 288000, selection: VoiceReferenceSelection(startFrame: start, endFrame: end, sampleRate: 24000,
            channels: 1, pcmSHA256: processingAudioFixture().pcmSHA256, token: String(repeating: "d", count: 64)))
}
func referenceSettingsFixture(job: String = "fixture", token: String = "a") -> TaskReferenceSettings {
    TaskReferenceSettings(schemaVersion: 1, jobID: job, token: String(repeating: token, count: 64), state: "done", canEdit: true,
        cloneVoice: true, sourceAudioPath: "/tmp/source.wav", voiceRefPath: nil, voiceRefText: nil,
        voiceRefStartFrame: nil, voiceRefEndFrame: nil, voiceRefToken: nil)
}

func processingAudioFixture(sample: Int = 1000, frames: Int = 48000) -> ReferenceProcessedAudio {
    var pcm = Data()
    for _ in 0..<frames { pcm.append(UInt8(sample & 255)); pcm.append(UInt8((sample >> 8) & 255)) }
    var wav = Data()
    func word(_ n: Int) { wav.append(UInt8(n & 255)); wav.append(UInt8((n >> 8) & 255)) }
    func dword(_ n: Int) { word(n); word(n >> 16) }
    wav.append(contentsOf: "RIFF".utf8); dword(36 + pcm.count); wav.append(contentsOf: "WAVEfmt ".utf8)
    dword(16); word(1); word(1); dword(24000); dword(48000); word(2); word(16)
    wav.append(contentsOf: "data".utf8); dword(pcm.count); wav.append(pcm)
    func hash(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
    return ReferenceProcessedAudio(wavBase64: wav.base64EncodedString(), wavSHA256: hash(wav), pcmSHA256: hash(pcm), frames: frames,
        sampleRate: 24000, channels: 1, peakDBFS: sample == 1000 ? -30.3 : -24.3, rmsDBFS: sample == 1000 ? -30.3 : -24.3, clippedSamples: 0)
}
func processingPreviewFixture(_ request: ReferenceProcessingRequest) -> ReferenceProcessingPreview {
    ReferenceProcessingPreview(schemaVersion: 1, scope: "reference_processing_preview_not_voice_quality", jobID: "fixture",
        expectedToken: request.reference.expectedToken, selectionToken: request.reference.selectionToken, token: String(repeating: "f", count: 64),
        recipe: request.recipe, text: request.reference.text, original: processingAudioFixture(), processed: processingAudioFixture(sample: 2000),
        removedStartFrames: 0, removedEndFrames: 0, gainDB: 6, changesAudio: true, warnings: [])
}
func processingSettingsFixture(_ preview: ReferenceProcessingPreview) -> TaskReferenceSettings {
    func audio(_ value: ReferenceProcessedAudio, token: String) -> ReferenceProcessingSavedAudio {
        ReferenceProcessingSavedAudio(path: "/synthetic/fixture/.reference-inputs/" + value.wavSHA256 + ".wav", wavSHA256: value.wavSHA256,
            pcmSHA256: value.pcmSHA256, frames: value.frames, sampleRate: value.sampleRate, channels: value.channels, selectionToken: String(repeating: token, count: 64),
            peakDBFS: value.peakDBFS, rmsDBFS: value.rmsDBFS, clippedSamples: value.clippedSamples)
    }
    let saved = ReferenceProcessingSaved(schemaVersion: 1, token: String(repeating: "e", count: 64), recipe: preview.recipe, text: preview.text,
        original: audio(preview.original, token: "b"), processed: audio(preview.processed, token: "c"), removedStartFrames: 0, removedEndFrames: 0, gainDB: 6, warnings: [])
    return TaskReferenceSettings(schemaVersion: 1, jobID: "fixture", token: String(repeating: "b", count: 64), state: "done", canEdit: true,
        cloneVoice: true, sourceAudioPath: "/tmp/source.wav", voiceRefPath: saved.processed.path, voiceRefText: saved.text,
        voiceRefStartFrame: 0, voiceRefEndFrame: saved.processed.frames, voiceRefToken: saved.processed.selectionToken, processing: saved)
}
func undoneProcessingFixture(_ saved: ReferenceProcessingSaved) -> TaskReferenceSettings {
    TaskReferenceSettings(schemaVersion: 1, jobID: "fixture", token: String(repeating: "c", count: 64), state: "done", canEdit: true,
        cloneVoice: true, sourceAudioPath: "/tmp/source.wav", voiceRefPath: saved.original.path, voiceRefText: saved.text,
        voiceRefStartFrame: 0, voiceRefEndFrame: saved.original.frames, voiceRefToken: saved.original.selectionToken)
}

#if REAL_CLIENT_TESTS

final class CheckpointWireCounts: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [String: Int] = [:]
    func add(_ path: String) { lock.lock(); defer { lock.unlock() }; values[path, default: 0] += 1 }
    func count(_ path: String) -> Int { lock.lock(); defer { lock.unlock() }; return values[path, default: 0] }
}

final class StorageLibraryProtocol: URLProtocol, @unchecked Sendable {
    static let counts = CheckpointWireCounts()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "isolated-test" else { throw URLError(.badServerResponse) }
            Self.counts.add(url.path)
            let data: Data
            var contentType = "application/json"
            if request.httpMethod == "GET" {
                guard request.httpBody == nil && request.httpBodyStream == nil else { throw URLError(.badServerResponse) }
                if url.path.contains("/jobs/fixture/cover/") {
                    guard request.value(forHTTPHeaderField: "Accept") == "image/jpeg" else { throw URLError(.badServerResponse) }
                    data = Data("test-cover".utf8)
                    contentType = "image/jpeg"
                } else if url.path.hasSuffix("/storage/sources") {
                    data = try JSONEncoder().encode(sourceLibraryFixture(physical: url.path.hasPrefix("/invalid/") ? 128 : nil))
                } else if url.path.hasSuffix("/storage/recovery") {
                    let record = storageRecoveryFixture(state: url.path.hasPrefix("/invalid/") ? "restored" : "available")
                    data = try JSONEncoder().encode(storageCatalogFixture([record]))
                } else {
                    guard let id = url.path.split(separator: "/").last, StorageLibraryPolicy.isSHA(String(id)) else { throw URLError(.badServerResponse) }
                    data = try JSONEncoder().encode(storageRecoveryFixture(id: id.first == "f" ? "a" : String(id.prefix(1))))
                }
            } else if url.path.hasSuffix("/jobs/fixture/source-preview/fill") {
                guard request.httpMethod == "POST", request.httpBody == nil, request.httpBodyStream == nil else { throw URLError(.badServerResponse) }
                data = Data(#"{"job_id":"fixture","source_preview":{"title":"Restored title"}}"#.utf8)
            } else {
                guard request.httpMethod == "POST", url.path.hasSuffix("/restore"),
                      request.value(forHTTPHeaderField: "Content-Type") == "application/json" else { throw URLError(.badServerResponse) }
                var bytes = request.httpBody ?? Data()
                if let stream = request.httpBodyStream {
                    stream.open(); defer { stream.close() }; var buffer = [UInt8](repeating: 0, count: 512)
                    while true {
                        let count = stream.read(&buffer, maxLength: buffer.count)
                        guard count >= 0, bytes.count + count <= 1024 else { throw URLError(.badServerResponse) }
                        if count == 0 { break }; bytes.append(contentsOf: buffer.prefix(count))
                    }
                }
                guard let body = try JSONSerialization.jsonObject(with: bytes) as? [String: String],
                      body == ["expected_token": String(repeating: "b", count: 64)] else { throw URLError(.badServerResponse) }
                let id = String(url.path.split(separator: "/").dropLast().last!)
                if id.first == "d" { throw URLError(.networkConnectionLost) }
                data = try JSONEncoder().encode(storageRestoreFixture(id: String(id.prefix(1)), token: id.first == "e" ? "e" : "b"))
            }
            let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": contentType])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

final class SourceReviewProtocol: URLProtocol, @unchecked Sendable {
    static let counts = CheckpointWireCounts()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "isolated-test" else { throw URLError(.badServerResponse) }
            Self.counts.add(url.path)
            var status = 200
            let data: Data
            if request.httpMethod == "GET" {
                guard url.path.hasSuffix("/source-review"), request.httpBody == nil, request.httpBodyStream == nil else { throw URLError(.badServerResponse) }
                data = try JSONEncoder().encode(sourceReviewFixture(translation: nil))
            } else {
                guard request.value(forHTTPHeaderField: "Content-Type") == "application/json" else { throw URLError(.badServerResponse) }
                var bytes = request.httpBody ?? Data()
                if let stream = request.httpBodyStream {
                    stream.open(); defer { stream.close() }; var buffer = [UInt8](repeating: 0, count: 1024)
                    while true {
                        let n = stream.read(&buffer, maxLength: buffer.count)
                        guard n >= 0, bytes.count + n <= 8192 else { throw URLError(.badServerResponse) }
                        if n == 0 { break }; bytes.append(contentsOf: buffer.prefix(n))
                    }
                }
                if url.path.hasSuffix("/review/duration-suggestions") {
                    guard request.httpMethod == "POST",
                          let body = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                          Set(body.keys) == ["base_revision", "segment_ids"],
                          body["base_revision"] as? String == String(repeating: "a", count: 64),
                          body["segment_ids"] as? [Int] == [1] else { throw URLError(.badServerResponse) }
                    if url.path.contains("/lost/") { throw URLError(.networkConnectionLost) }
                    let assessment = ReviewDurationAssessment(schema: 1, availableSeconds: 1, estimatedSeconds: 0.8,
                        basis: "estimated", risk: "low", suggestion: "核对专名。")
                    let candidate = ReviewDurationCandidate(segmentID: 1, originalText: "这是一句", textZH: "一句",
                        assessment: assessment, issues: ["核对含义。"])
                    data = try JSONEncoder().encode(ReviewDurationSuggestions(
                        revision: String(repeating: url.path.contains("/stale/") ? "b" : "a", count: 64), candidates: [candidate]))
                } else {
                    guard let body = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                          body["base_revision"] as? String == String(repeating: "a", count: 64),
                          url.path.contains("hash") ? body["base_translation_revision"] as? String == String(repeating: "b", count: 64) : body["base_translation_revision"] is NSNull
                        else { throw URLError(.badServerResponse) }
                    if request.httpMethod == "PUT" {
                        guard url.path.hasSuffix("/source-review"), Set(body.keys) == ["base_revision", "base_translation_revision", "edits"],
                              let edits = body["edits"] as? [[String: Any]], edits.count == 1, edits[0]["id"] as? Int == 1,
                              edits[0]["text"] as? String == "corrected" else { throw URLError(.badServerResponse) }
                        data = try JSONEncoder().encode(sourceReviewFixture("corrected", revision: "e", translation: url.path.contains("hash") ? "b" : nil))
                    } else {
                        guard request.httpMethod == "POST", url.path.hasSuffix("/source-review/retranslate"), Set(body.keys) == ["base_revision", "base_translation_revision"] else { throw URLError(.badServerResponse) }
                        if url.path.contains("lost") { throw URLError(.networkConnectionLost) }
                        if url.path.contains("stale") {
                            status = 409; data = Data(#"{"error":{"code":"SOURCE_REVIEW_CONFLICT","message":"source changed"}}"#.utf8)
                        } else {
                            data = Data(#"{"job_id":"fixture","url":"source.wav","state":"running","current_stage":"translate","stages":{"transcribe":"done","translate":"running"},"job_dir":"/synthetic/fixture","created_at":"2026-11-08"}"#.utf8)
                        }
                    }
                }
            }
            client?.urlProtocol(self, didReceive: HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: ["Content-Type":"application/json"])!, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

final class ReviewCheckpointProtocol: URLProtocol, @unchecked Sendable {
    static let counts = CheckpointWireCounts()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, url.path.hasSuffix("/review-checkpoint"),
                  request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "isolated-test" else { throw URLError(.badServerResponse) }
            Self.counts.add(url.path)
            var status = 200
            let data: Data
            if request.httpMethod == "GET" {
                guard request.httpBody == nil, request.httpBodyStream == nil else { throw URLError(.badServerResponse) }
                let version = url.path.contains("unsupported") ? 2 : 1
                data = Data("{\"schema_version\":\(version),\"state\":\"awaiting_review\",\"enabled\":true,\"available\":true,\"revision\":\"\(String(repeating: "a", count: 64))\",\"revision_number\":2,\"approved\":false,\"can_continue\":true}".utf8)
            } else {
                guard request.httpMethod == "POST", request.value(forHTTPHeaderField: "Content-Type") == "application/json" else { throw URLError(.badServerResponse) }
                var bytes = request.httpBody ?? Data()
                if let stream = request.httpBodyStream {
                    stream.open(); defer { stream.close() }; var buffer = [UInt8](repeating: 0, count: 1024)
                    while true {
                        let n = stream.read(&buffer, maxLength: buffer.count)
                        guard n >= 0, bytes.count + n <= 4096 else { throw URLError(.badServerResponse) }
                        if n == 0 { break }; bytes.append(contentsOf: buffer.prefix(n))
                    }
                }
                guard let body = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                      Set(body.keys) == ["base_revision", "confirmed"],
                      body["base_revision"] as? String == String(repeating: "a", count: 64),
                      body["confirmed"] as? Bool == true else { throw URLError(.badServerResponse) }
                if url.path.contains("lost") { throw URLError(.networkConnectionLost) }
                if url.path.contains("stale") {
                    status = 409
                    data = Data(#"{"error":{"code":"REVIEW_CONFLICT","message":"saved revision changed"}}"#.utf8)
                } else {
                    data = Data("{\"job_id\":\"fixture\",\"url\":\"source.wav\",\"state\":\"running\",\"current_stage\":\"synthesize\",\"stages\":{\"translate\":\"done\",\"synthesize\":\"running\"},\"job_dir\":\"/synthetic/fixture\",\"created_at\":\"2026-10-31\",\"review_checkpoint\":{\"revision\":\"\(String(repeating: "a", count: 64))\",\"revision_number\":2,\"approved\":true}}".utf8)
                }
            }
            let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

final class SourceCheckpointProtocol: URLProtocol, @unchecked Sendable {
    static let counts = CheckpointWireCounts()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, url.path.hasSuffix("/source-review-checkpoint"),
                  request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "isolated-test" else { throw URLError(.badServerResponse) }
            Self.counts.add(url.path)
            var code = 200
            let data: Data
            if request.httpMethod == "GET" {
                guard request.httpBody == nil && request.httpBodyStream == nil else { throw URLError(.badServerResponse) }
                let value = sourceCheckpointFixture()
                var json = try JSONSerialization.jsonObject(with: JSONEncoder().encode(value)) as! [String: Any]
                if url.path.contains("unsupported") { json["kind"] = "translation" }
                data = try JSONSerialization.data(withJSONObject: json)
            } else {
                guard request.httpMethod == "POST", request.value(forHTTPHeaderField: "Content-Type") == "application/json" else { throw URLError(.badServerResponse) }
                var bytes = request.httpBody ?? Data()
                if let stream = request.httpBodyStream {
                    stream.open(); defer { stream.close() }; var buffer = [UInt8](repeating: 0, count: 1024)
                    while true {
                        let n = stream.read(&buffer, maxLength: buffer.count)
                        guard n >= 0 && bytes.count + n <= 4096 else { throw URLError(.badServerResponse) }
                        if n == 0 { break }; bytes.append(contentsOf: buffer.prefix(n))
                    }
                }
                guard let body = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                      Set(body.keys) == ["base_token", "confirmed"], body["confirmed"] as? Bool == true,
                      body["base_token"] as? String == String(repeating: "a", count: 64) else { throw URLError(.badServerResponse) }
                if url.path.contains("lost") { throw URLError(.networkConnectionLost) }
                if url.path.contains("stale") {
                    code = 409; data = Data(#"{"error":{"code":"SOURCE_REVIEW_CONFLICT","message":"source approval changed"}}"#.utf8)
                } else {
                    data = Data(#"{"job_id":"fixture","url":"source.wav","state":"running","current_stage":"translate","stages":{"transcribe":"done","translate":"running"},"job_dir":"/synthetic/fixture","created_at":"2026-11-28","review_checkpoint_kind":null}"#.utf8)
                }
            }
            let response = HTTPURLResponse(url: url, statusCode: code, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

final class SourceStructureProtocol: URLProtocol, @unchecked Sendable {
    static let counts = CheckpointWireCounts()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, url.path.hasSuffix("/source-review/structure"), request.httpMethod == "POST",
                  request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "isolated-test",
                  request.value(forHTTPHeaderField: "Content-Type") == "application/json" else { throw URLError(.badServerResponse) }
            Self.counts.add(url.path)
            var bytes = request.httpBody ?? Data()
            if let stream = request.httpBodyStream {
                stream.open(); defer { stream.close() }; var buffer = [UInt8](repeating: 0, count: 1024)
                while true {
                    let n = stream.read(&buffer, maxLength: buffer.count)
                    guard n >= 0 && bytes.count + n <= 8192 else { throw URLError(.badServerResponse) }
                    if n == 0 { break }; bytes.append(contentsOf: buffer.prefix(n))
                }
            }
            guard let body = try JSONSerialization.jsonObject(with: bytes) as? [String: Any],
                  Set(body.keys) == ["base_revision", "base_translation_revision", "base_max_segment_id", "operations"],
                  body["base_revision"] as? String == String(repeating: "a", count: 64), body["base_translation_revision"] is NSNull,
                  body["base_max_segment_id"] as? Int == 2,
                  let operations = body["operations"] as? [[String: Any]], operations.count == 1,
                  operations[0]["kind"] as? String == "split", operations[0]["id"] as? Int == 1,
                  operations[0]["split_at"] as? Int == 5, operations[0]["at"] as? Double == 2 else { throw URLError(.badServerResponse) }
            if url.path.contains("lost") { throw URLError(.networkConnectionLost) }
            let code: Int, data: Data
            if url.path.contains("stale") {
                code = 409; data = Data(#"{"error":{"code":"SOURCE_REVIEW_CONFLICT","message":"structure changed"}}"#.utf8)
            } else {
                code = 200
                var document = try sourceStructureSavedFixture([.split(id: 1, splitAt: 5, at: 2)])
                if url.path.contains("unsupported") { document.structureVersion = 2 }
                data = try JSONEncoder().encode(document)
            }
            client?.urlProtocol(self, didReceive: HTTPURLResponse(url: url, statusCode: code, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

final class TranscriptionRecoveryProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url,
                  request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "isolated-test" else { throw URLError(.badServerResponse) }
            let data: Data
            var status = 200
            if url.path.hasSuffix("/transcription-diagnostic") {
                guard request.httpMethod == "GET", request.httpBody == nil, request.httpBodyStream == nil else { throw URLError(.badServerResponse) }
                var value = try JSONSerialization.jsonObject(with: JSONEncoder().encode(transcriptionFixture())) as! [String: Any]
                if url.path.contains("unsupported") { value["schema_version"] = 2 }
                data = try JSONSerialization.data(withJSONObject: value)
            } else if url.path.hasSuffix("/source-audio-tail") {
                guard request.httpMethod == "POST", request.value(forHTTPHeaderField: "Content-Type") == "application/json" else { throw URLError(.badServerResponse) }
                var bytes = request.httpBody ?? Data()
                if let stream = request.httpBodyStream {
                    stream.open(); defer { stream.close() }; var buffer = [UInt8](repeating: 0, count: 1024)
                    while true {
                        let count = stream.read(&buffer, maxLength: buffer.count)
                        guard count >= 0, bytes.count + count <= 4096 else { throw URLError(.badServerResponse) }
                        if count == 0 { break }; bytes.append(contentsOf: buffer.prefix(count))
                    }
                }
                let body = try JSONSerialization.jsonObject(with: bytes) as? [String: Any]
                guard let body, Set(body.keys) == ["diagnostic_token", "confirm_non_speech"],
                      body["diagnostic_token"] as? String == String(repeating: "a", count: 64),
                      body["confirm_non_speech"] as? Bool == true else { throw URLError(.badServerResponse) }
                if url.path.contains("changed") {
                    status = 409
                    data = Data(#"{"error":{"code":"TRANSCRIPTION_DIAGNOSTIC_CHANGED","message":"source changed"}}"#.utf8)
                } else {
                    data = Data(#"{"job_id":"fixture","url":"source.wav","state":"running","current_stage":"transcribe","stages":{"transcribe":"running"},"job_dir":"/synthetic/fixture","created_at":"2026-10-31"}"#.utf8)
                }
            } else { throw URLError(.badServerResponse) }
            let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

final class TaskActionsProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, request.httpMethod == "POST",
                  request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "isolated-test" else { throw URLError(.badServerResponse) }
            var data = request.httpBody ?? Data()
            if let stream = request.httpBodyStream {
                stream.open(); defer { stream.close() }
                var buffer = [UInt8](repeating: 0, count: 4096)
                while true {
                    let count = stream.read(&buffer, maxLength: buffer.count)
                    guard count >= 0 && data.count + count <= 8192 else { throw URLError(.badServerResponse) }
                    if count == 0 { break }
                    data.append(contentsOf: buffer.prefix(count))
                }
            }
            guard let body = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw URLError(.badServerResponse) }
            let responseText: String
            switch url.path {
            case "/jobs/fixture/rerun":
                guard Set(body.keys) == ["from_stage", "retry_unknown"],
                      let flag = body["retry_unknown"] as? Bool,
                      (body["from_stage"] as? String == "synthesize" && !flag
                       || body["from_stage"] as? String == "download" && flag) else { throw URLError(.badServerResponse) }
                responseText = #"{"job_id":"fixture","url":"source.wav","title":"Fixture","state":"running","current_stage":"translate","stages":{"translate":"running"},"job_dir":"/synthetic/fixture","error":null,"created_at":"2026-10-24"}"#
            case "/jobs/fixture/storage/delete-record":
                guard Set(body.keys) == ["keep_files"], let keep = body["keep_files"] as? Bool else { throw URLError(.badServerResponse) }
                responseText = keep
                    ? #"{"ok":true,"record_deleted":true,"files_retained":true,"disposition":"retained","recovery_path":null}"#
                    : #"{"ok":true,"record_deleted":true,"files_retained":false,"disposition":"recycled","recovery_path":"/synthetic/recycle/fixture"}"#
            default: throw URLError(.badServerResponse)
            }
            let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(responseText.utf8))
            client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() { }
}

final class ExportDestinationProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, url.path == "/jobs/fixture/review/export-lease", request.httpMethod == "POST" else { throw URLError(.badServerResponse) }
            var body = request.httpBody ?? Data()
            if let stream = request.httpBodyStream {
                stream.open(); defer { stream.close() }; var bytes = [UInt8](repeating: 0, count: 4096)
                while true { let count = stream.read(&bytes, maxLength: bytes.count); if count == 0 { break }; guard count > 0 && body.count + count < 8192 else { throw URLError(.badServerResponse) }; body.append(contentsOf: bytes.prefix(count)) }
            }
            let object = try JSONSerialization.jsonObject(with: body) as? [String: Any]
            guard let destination = object?["destination"] as? String,
                  object?["revision"] as? String == String(repeating: "a", count: 64),
                  object?["result_token"] as? String == String(repeating: "f", count: 64) else { throw URLError(.badServerResponse) }
            let status: Int; let data: Data
            if destination == "/synthetic/exports/中文 result.wav" {
                status = 200; data = Data(#"{"lease_id":"isolated-export-lease"}"#.utf8)
            } else if destination == "/synthetic/shared-source/source.wav" {
                status = 409; data = Data(#"{"error":{"code":"PROTECTED_EXPORT_DESTINATION","message":"synthetic protected source"}}"#.utf8)
            } else { throw URLError(.badServerResponse) }
            let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

final class CancelProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() { client?.urlProtocol(self,didFailWithError:URLError(.cancelled)) }
    override func stopLoading() {}
}

final class InspectionProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, url.path == "/media/inspect", request.httpMethod == "POST",
                  request.value(forHTTPHeaderField:"X-YT2ZH-Token") == "isolated-test",
                  request.value(forHTTPHeaderField:"Content-Type") == "application/json" else {
                throw URLError(.badServerResponse)
            }
            let body: Data
            if let data = request.httpBody { body = data }
            else if let stream = request.httpBodyStream {
                stream.open(); defer { stream.close() }
                var data = Data(); var buffer = [UInt8](repeating:0,count:1024)
                while true {
                    let count = stream.read(&buffer,maxLength:buffer.count)
                    guard count >= 0, data.count + count <= 4096 else { throw URLError(.badServerResponse) }
                    if count == 0 { break }
                    data.append(contentsOf:buffer.prefix(count))
                }
                body = data
            } else { throw URLError(.badServerResponse) }
            guard let object = try JSONSerialization.jsonObject(with:body) as? [String:String],
                  object == ["source":"/synthetic/音频.wav","output":"wav"] else {
                throw URLError(.badServerResponse)
            }
            let data = Data(#"{"schema_version":1,"scope":"metadata_not_full_decode_or_quality","source_kind":"local","duration_seconds":1.25,"has_audio":true,"has_video":false,"size_bytes":2048,"effective_output":"wav","disk":{"free_bytes":1000000,"minimum_bytes":2000,"recommended_bytes":4000,"status":"sufficient"},"warnings":["synthetic warning"]}"#.utf8)
            guard let response = HTTPURLResponse(url:url,statusCode:200,httpVersion:"HTTP/1.1",
                                                 headerFields:["Content-Type":"application/json"]) else {
                throw URLError(.badServerResponse)
            }
            client?.urlProtocol(self,didReceive:response,cacheStoragePolicy:.notAllowed)
            client?.urlProtocol(self,didLoad:data)
            client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self,didFailWithError:error) }
    }
    override func stopLoading() {}
}

final class AudioInspectionProtocol: URLProtocol, @unchecked Sendable {
    static let counts = CheckpointWireCounts()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let url = request.url, ["/audio/inspect", "/text/inspect"].contains(url.path), request.httpMethod == "POST",
                  request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "isolated-test",
                  request.value(forHTTPHeaderField: "Content-Type") == "application/json",
                  request.value(forHTTPHeaderField: "Authorization") == nil,
                  request.timeoutInterval == 300 else { throw URLError(.badServerResponse) }
            var bytes = request.httpBody ?? Data()
            if let stream = request.httpBodyStream {
                stream.open(); defer { stream.close() }; var buffer = [UInt8](repeating: 0, count: 1024)
                while true {
                    let n = stream.read(&buffer, maxLength: buffer.count)
                    guard n >= 0, bytes.count + n <= 4096 else { throw URLError(.badServerResponse) }
                    if n == 0 { break }; bytes.append(contentsOf: buffer.prefix(n))
                }
            }
            guard let body = try JSONSerialization.jsonObject(with: bytes) as? [String: String],
                  Set(body.keys).isSubset(of: ["role", "model_path"]), let role = body["role"],
                  let kind = InferenceRole(rawValue: role),
                  url.path == (ManagedAudioConfiguration.supports(kind) ? "/audio/inspect" : "/text/inspect") else { throw URLError(.badServerResponse) }
            let sample = body["model_path"] ?? "automatic"
            Self.counts.add(sample)
            var response: [String: Any] = ["role": role, "available": true,
                "model_path": "/synthetic/\(role)", "model_id": role == "asr" ? "qwen3-asr" : "qwen3-tts-base",
                "model_sha256": String(repeating: "a", count: 64),
                "capabilities": ["chat": "unsupported", "asr": "declared", "tts": "declared", "voice_clone": "declared"]]
            if url.path == "/text/inspect" {
                response["model_id"] = kind == .translate ? "index-translate-9b" : "index-homura-9b"
                response["capabilities"] = ["chat": "declared", "asr": "unsupported", "tts": "unsupported", "voice_clone": "unsupported"]
            }
            if sample == "missing" { response = ["role": role, "available": false, "error": "未找到模型"] }
            if sample == "wrong-role" { response["role"] = role == "asr" ? "tts" : "asr"; response["available"] = false }
            if sample == "bad-hash" { response["model_sha256"] = "bad" }
            if sample == "verified" { response["capabilities"] = ["asr": "verified"] }
            let data = try JSONSerialization.data(withJSONObject: response)
            let http = HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: http, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

#if !SIDECAR_REDIRECT_TESTS
@main
#endif
struct ClientRegression {
    @MainActor static func expectCancellation(_ request: () async throws -> Void) async throws {
        do { try await request(); throw URLError(.badServerResponse) }
        catch is CancellationError { }
    }
    static func main() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [CancelProtocol.self]
        let session = URLSession(configuration:configuration)
        let client = SidecarClient(baseURL:URL(string:"http://127.0.0.1:1")!,token:"isolated-test",session:session)
        try await expectCancellation { _ = try await client.health() }
        try await expectCancellation { _ = try await client.jobLogs(jobID:"fixture") }
        try await expectCancellation { _ = try await client.diagnostics() }
        try await expectCancellation { _ = try await client.inspectAudio(role: .asr) }
        let copy = client
        let replacement = SidecarClient(baseURL:client.baseURL,token:client.token,session:session)
        guard copy.connectionID == client.connectionID && replacement.connectionID != client.connectionID else {
            throw URLError(.badServerResponse)
        }
        session.invalidateAndCancel()
        let inspectionConfiguration = URLSessionConfiguration.ephemeral
        inspectionConfiguration.protocolClasses = [InspectionProtocol.self]
        let inspectionSession = URLSession(configuration:inspectionConfiguration)
        defer { inspectionSession.invalidateAndCancel() }
        let inspectionClient = SidecarClient(baseURL:client.baseURL,token:client.token,session:inspectionSession)
        let report = try await inspectionClient.inspectMedia(source:"/synthetic/音频.wav",output:.wav)
        guard report.schemaVersion == 1, report.scope == "metadata_not_full_decode_or_quality",
              report.sourceKind == "local", report.durationSeconds == 1.25, report.hasAudio, !report.hasVideo,
              report.sizeBytes == 2048, report.effectiveOutput == "wav", report.isSupported, report.canCreate,
              report.disk.freeBytes == 1000000, report.disk.minimumBytes == 2000,
              report.disk.recommendedBytes == 4000, report.disk.status == .sufficient,
              report.warnings == ["synthetic warning"] else { throw URLError(.badServerResponse) }
        let exportConfiguration = URLSessionConfiguration.ephemeral
        exportConfiguration.protocolClasses = [ExportDestinationProtocol.self]
        let exportSession = URLSession(configuration: exportConfiguration)
        defer { exportSession.invalidateAndCancel() }
        let exportClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: exportSession)
        let revision = String(repeating: "a", count: 64); let outputToken = String(repeating: "f", count: 64)
        let document = ReviewDocument(schemaVersion: 1, revision: revision, revisionNumber: 1,
            segments: [], sourceMedia: nil, result: ReviewResult(state: "current", latestExportable: true,
                revision: revision, revisionNumber: 1, token: outputToken, previous: nil, outputs: nil))
        let quality = OutputQualityReport(schemaVersion: 1, status: "pass", exportAllowed: true,
            requiresAcknowledgement: false, reportToken: outputToken, revision: revision, issues: [],
            summary: OutputQualitySummary(segments: 1, subtitleCues: 1, silenceFallbacks: 0, truncatedSegments: 0),
            media: OutputQualityMedia(requestedFormat: "wav", actualFormat: "wav", expectedDuration: 1, audioDuration: 1, videoDuration: nil),
            issueCount: 0, issuesTruncated: false, scope: "structure_and_signal_not_semantic_or_perceptual")
        let lease = try await exportClient.acquireReviewExportLease(id: "fixture", document: document, quality: quality,
            acknowledgementToken: nil, destination: URL(fileURLWithPath: "/synthetic/exports/中文 result.wav"))
        guard lease.leaseID == "isolated-export-lease" else { throw URLError(.badServerResponse) }
        do {
            _ = try await exportClient.acquireReviewExportLease(id: "fixture", document: document, quality: quality,
                acknowledgementToken: nil, destination: URL(fileURLWithPath: "/synthetic/shared-source/source.wav"))
            throw URLError(.badServerResponse)
        } catch SidecarError.api(409, "PROTECTED_EXPORT_DESTINATION", _, _) { }
        let actionsConfiguration = URLSessionConfiguration.ephemeral
        actionsConfiguration.protocolClasses = [TaskActionsProtocol.self]
        let actionsSession = URLSession(configuration: actionsConfiguration)
        defer { actionsSession.invalidateAndCancel() }
        let actionsClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: actionsSession)
        let ordinary = try await actionsClient.rerunJob(id: "fixture", fromStage: .synthesize)
        guard ordinary.state == .running else { throw URLError(.badServerResponse) }
        let explicit = try await actionsClient.rerunJob(id: "fixture", fromStage: .download, retryUnknown: true)
        guard explicit.state == .running else { throw URLError(.badServerResponse) }
        let recycled = try await actionsClient.deleteJobRecord(id: "fixture", keepFiles: false)
        guard recycled.isConfirmed && recycled.disposition == "recycled" else { throw URLError(.badServerResponse) }
        let retained = try await actionsClient.deleteJobRecord(id: "fixture", keepFiles: true)
        guard retained.isConfirmed && retained.filesRetained else { throw URLError(.badServerResponse) }
        let recoveryConfiguration = URLSessionConfiguration.ephemeral
        recoveryConfiguration.protocolClasses = [TranscriptionRecoveryProtocol.self]
        let recoverySession = URLSession(configuration: recoveryConfiguration)
        defer { recoverySession.invalidateAndCancel() }
        let recoveryClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: recoverySession)
        let diagnostic = try await recoveryClient.transcriptionDiagnostic(id: "fixture")
        guard diagnostic == transcriptionFixture(), diagnostic.canRecoverTail else { throw URLError(.badServerResponse) }
        let recovered = try await recoveryClient.confirmSourceAudioTail(id: "fixture", diagnosticToken: diagnostic.diagnosticToken!)
        guard recovered.jobId == "fixture", recovered.state == .running, recovered.currentStage == .transcribe else { throw URLError(.badServerResponse) }
        do {
            _ = try await recoveryClient.confirmSourceAudioTail(id: "changed", diagnosticToken: diagnostic.diagnosticToken!)
            throw URLError(.badServerResponse)
        } catch SidecarError.api(409, "TRANSCRIPTION_DIAGNOSTIC_CHANGED", _, _) {}
        do {
            _ = try await recoveryClient.transcriptionDiagnostic(id: "unsupported")
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let message) {
            guard message.contains("转写诊断内容无效") else { throw URLError(.badServerResponse) }
        }
        do {
            _ = try await recoveryClient.confirmSourceAudioTail(id: "never-post-invalid-token", diagnosticToken: "invalid")
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let message) {
            guard message.contains("转写诊断已失效") else { throw URLError(.badServerResponse) }
        }
        let checkpointConfiguration = URLSessionConfiguration.ephemeral
        checkpointConfiguration.protocolClasses = [ReviewCheckpointProtocol.self]
        let checkpointSession = URLSession(configuration: checkpointConfiguration)
        defer { checkpointSession.invalidateAndCancel() }
        let checkpointClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: checkpointSession)
        let checkpoint = try await checkpointClient.reviewCheckpoint(id: "fixture")
        guard checkpoint.isSupported, checkpoint.canContinue, !checkpoint.approved,
              checkpoint.revisionNumber == 2 else { throw URLError(.badServerResponse) }
        let approved = try await checkpointClient.confirmReviewCheckpoint(id: "fixture", baseRevision: checkpoint.revision!)
        guard approved.state == .running, approved.currentStage == .synthesize,
              approved.reviewCheckpoint?.approved == true else { throw URLError(.badServerResponse) }
        do {
            _ = try await checkpointClient.confirmReviewCheckpoint(id: "stale", baseRevision: checkpoint.revision!)
            throw URLError(.badServerResponse)
        } catch SidecarError.api(409, "REVIEW_CONFLICT", _, _) {}
        do {
            _ = try await checkpointClient.reviewCheckpoint(id: "unsupported")
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let message) {
            guard message.contains("校对状态无效") else { throw URLError(.badServerResponse) }
        }
        do {
            _ = try await checkpointClient.confirmReviewCheckpoint(id: "never-post-invalid", baseRevision: "bad")
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let message) {
            guard message.contains("修订无效"), ReviewCheckpointProtocol.counts.count("/jobs/never-post-invalid/review-checkpoint") == 0 else { throw URLError(.badServerResponse) }
        }
        do {
            _ = try await checkpointClient.confirmReviewCheckpoint(id: "lost", baseRevision: checkpoint.revision!)
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying {
            guard ReviewCheckpointProtocol.counts.count("/jobs/lost/review-checkpoint") == 1 else { throw URLError(.badServerResponse) }
        }
        let audioConfiguration = URLSessionConfiguration.ephemeral
        audioConfiguration.protocolClasses = [AudioInspectionProtocol.self]
        let audioSession = URLSession(configuration: audioConfiguration)
        defer { audioSession.invalidateAndCancel() }
        let audioClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: audioSession)
        let audioASR = try await audioClient.inspectAudio(role: .asr)
        guard audioASR.usable, audioASR.role == .asr, audioASR.modelID == "qwen3-asr" else { throw URLError(.badServerResponse) }
        let audioTTS = try await audioClient.inspectAudio(role: .tts, modelPath: "/synthetic/local-tts")
        guard audioTTS.usable, audioTTS.role == .tts, audioTTS.modelID == "qwen3-tts-base" else { throw URLError(.badServerResponse) }
        for role in [InferenceRole.translate, .rewrite] {
            let text = try await audioClient.inspectModel(role: role)
            guard text.usable, text.role == role, text.modelID == BuiltInModels.binding(for: role).modelID else { throw URLError(.badServerResponse) }
        }
        let missingAudio = try await audioClient.inspectAudio(role: .asr, modelPath: "missing")
        guard !missingAudio.available, !missingAudio.usable, missingAudio.error == "未找到模型" else { throw URLError(.badServerResponse) }
        for sample in ["wrong-role", "bad-hash", "verified"] {
            do {
                _ = try await audioClient.inspectAudio(role: .asr, modelPath: sample)
                throw URLError(.badServerResponse)
            } catch SidecarError.underlying { }
        }
        do {
            _ = try await audioClient.inspectAudio(role: .translate, modelPath: "never-post")
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying {
            guard AudioInspectionProtocol.counts.count("never-post") == 0 else { throw URLError(.badServerResponse) }
        }
        let sourceConfiguration = URLSessionConfiguration.ephemeral
        sourceConfiguration.protocolClasses = [SourceReviewProtocol.self]
        let sourceSession = URLSession(configuration: sourceConfiguration)
        defer { sourceSession.invalidateAndCancel() }
        let sourceClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: sourceSession)
        let sourceDoc = try await sourceClient.sourceReview(id: "source-get")
        guard sourceDoc.isSupported, sourceDoc.translationRevision == nil else { throw URLError(.badServerResponse) }
        for id in ["save-null", "save-hash"] {
            let value = try await sourceClient.saveSourceReview(id: id, request: SourceReviewSaveRequest(baseRevision: sourceDoc.revision,
                baseTranslationRevision: id.contains("hash") ? String(repeating: "b", count: 64) : nil,
                edits: [SourceReviewEdit(id: 1, text: "corrected")]))
            guard value.segments[0].originalText == "source", value.segments[0].text == "corrected" else { throw URLError(.badServerResponse) }
        }
        let started = try await sourceClient.retranslateSource(id: "start", request: SourceReviewBase(baseRevision: sourceDoc.revision, baseTranslationRevision: nil))
        guard started.currentStage == .translate, started.state == .running else { throw URLError(.badServerResponse) }
        do {
            _ = try await sourceClient.retranslateSource(id: "stale", request: SourceReviewBase(baseRevision: sourceDoc.revision, baseTranslationRevision: nil))
            throw URLError(.badServerResponse)
        } catch SidecarError.api(_, let code, _, _) { guard code == "SOURCE_REVIEW_CONFLICT" else { throw URLError(.badServerResponse) } }
        do {
            _ = try await sourceClient.retranslateSource(id: "lost", request: SourceReviewBase(baseRevision: sourceDoc.revision, baseTranslationRevision: nil))
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying { guard SourceReviewProtocol.counts.count("/jobs/lost/source-review/retranslate") == 1 else { throw URLError(.badServerResponse) } }
        do {
            _ = try await sourceClient.retranslateSource(id: "invalid", request: SourceReviewBase(baseRevision: "bad", baseTranslationRevision: nil))
            throw URLError(.badServerResponse)
        } catch ReviewEditingError.unsupportedDocument { guard SourceReviewProtocol.counts.count("/jobs/invalid/source-review/retranslate") == 0 else { throw URLError(.badServerResponse) } }
        let durationRequest = ReviewDurationRequest(baseRevision: sourceDoc.revision, segmentIDs: [1])
        let suggestions = try await sourceClient.suggestDuration(id: "duration", request: durationRequest)
        guard suggestions.candidates.first?.textZH == "一句", suggestions.candidates.first?.issues == ["核对含义。"] else { throw URLError(.badServerResponse) }
        do {
            _ = try await sourceClient.suggestDuration(id: "stale", request: durationRequest)
            throw URLError(.badServerResponse)
        } catch ReviewEditingError.unsupportedDocument { }
        do {
            _ = try await sourceClient.suggestDuration(id: "lost", request: durationRequest)
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying {
            guard SourceReviewProtocol.counts.count("/jobs/lost/review/duration-suggestions") == 1 else { throw URLError(.badServerResponse) }
        }
        do {
            _ = try await sourceClient.suggestDuration(id: "invalid", request: .init(baseRevision: sourceDoc.revision, segmentIDs: [1, 1]))
            throw URLError(.badServerResponse)
        } catch ReviewEditingError.unsupportedDocument {
            guard SourceReviewProtocol.counts.count("/jobs/invalid/review/duration-suggestions") == 0 else { throw URLError(.badServerResponse) }
        }
        let sourceCheckpointConfig = URLSessionConfiguration.ephemeral
        sourceCheckpointConfig.protocolClasses = [SourceCheckpointProtocol.self]
        let sourceCheckpointSession = URLSession(configuration: sourceCheckpointConfig)
        defer { sourceCheckpointSession.invalidateAndCancel() }
        let sourceCheckpointClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: sourceCheckpointSession)
        let sourceCheckpoint = try await sourceCheckpointClient.sourceReviewCheckpoint(id: "fixture")
        guard sourceCheckpoint.isSupported && sourceCheckpoint.canContinue && sourceCheckpoint.kind == "source" else { throw URLError(.badServerResponse) }
        let sourceApproved = try await sourceCheckpointClient.confirmSourceReviewCheckpoint(id: "fixture", baseToken: sourceCheckpoint.token!)
        guard sourceApproved.state == .running && sourceApproved.currentStage == .translate else { throw URLError(.badServerResponse) }
        do {
            _ = try await sourceCheckpointClient.confirmSourceReviewCheckpoint(id: "stale", baseToken: sourceCheckpoint.token!)
            throw URLError(.badServerResponse)
        } catch SidecarError.api(409, "SOURCE_REVIEW_CONFLICT", _, _) { }
        do {
            _ = try await sourceCheckpointClient.confirmSourceReviewCheckpoint(id: "invalid", baseToken: "bad")
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying { guard SourceCheckpointProtocol.counts.count("/jobs/invalid/source-review-checkpoint") == 0 else { throw URLError(.badServerResponse) } }
        do {
            _ = try await sourceCheckpointClient.confirmSourceReviewCheckpoint(id: "lost", baseToken: sourceCheckpoint.token!)
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying { guard SourceCheckpointProtocol.counts.count("/jobs/lost/source-review-checkpoint") == 1 else { throw URLError(.badServerResponse) } }
        do {
            _ = try await sourceCheckpointClient.sourceReviewCheckpoint(id: "unsupported")
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying { }
        let structureConfig = URLSessionConfiguration.ephemeral; structureConfig.protocolClasses = [SourceStructureProtocol.self]
        let structureSession = URLSession(configuration: structureConfig); defer { structureSession.invalidateAndCancel() }
        let structureClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: structureSession)
        let structureRequest = SourceStructureSaveRequest(baseRevision: String(repeating: "a", count: 64), baseTranslationRevision: nil,
            baseMaxSegmentID: 2, operations: [.split(id: 1, splitAt: 5, at: 2)])
        let structureResult = try await structureClient.saveSourceStructure(id: "fixture", request: structureRequest)
        guard structureResult.segments.map(\.id) == [3, 4, 2] && structureResult.maxSegmentID == 4 else { throw URLError(.badServerResponse) }
        do {
            _ = try await structureClient.saveSourceStructure(id: "stale", request: structureRequest); throw URLError(.badServerResponse)
        } catch SidecarError.api(409, "SOURCE_REVIEW_CONFLICT", _, _) { }
        do {
            _ = try await structureClient.saveSourceStructure(id: "lost", request: structureRequest); throw URLError(.badServerResponse)
        } catch SidecarError.underlying { guard SourceStructureProtocol.counts.count("/jobs/lost/source-review/structure") == 1 else { throw URLError(.badServerResponse) } }
        do {
            _ = try await structureClient.saveSourceStructure(id: "unsupported", request: structureRequest); throw URLError(.badServerResponse)
        } catch ReviewEditingError.unsupportedDocument { }
        do {
            _ = try await structureClient.saveSourceStructure(id: "invalid", request: .init(baseRevision: structureRequest.baseRevision,
                baseTranslationRevision: nil, baseMaxSegmentID: 2, operations: [.merge(ids: [1, 1])]))
            throw URLError(.badServerResponse)
        } catch ReviewEditingError.unsupportedDocument { guard SourceStructureProtocol.counts.count("/jobs/invalid/source-review/structure") == 0 else { throw URLError(.badServerResponse) } }
        let libraryConfiguration = URLSessionConfiguration.ephemeral
        libraryConfiguration.protocolClasses = [StorageLibraryProtocol.self]
        let librarySession = URLSession(configuration: libraryConfiguration)
        defer { librarySession.invalidateAndCancel() }
        let libraryClient = SidecarClient(baseURL: client.baseURL, token: "isolated-test", session: librarySession)
        let filledPreview = try await libraryClient.fillSourcePreview(id: "fixture")
        guard filledPreview.title == "Restored title" else { throw URLError(.badServerResponse) }
        let image = try await libraryClient.jobCover(id: "fixture", digest: "51d539c0bdaf972e589d340e995d07c44ba71c0cdef8d2a5c44e2684666a81db")
        guard image == Data("test-cover".utf8) else { throw URLError(.badServerResponse) }
        do {
            _ = try await libraryClient.jobCover(id: "fixture", digest: String(repeating: "b", count: 64))
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let reason) {
            guard reason == "封面格式无效" else { throw URLError(.badServerResponse) }
        }
        let library = try await libraryClient.sourceLibrary()
        guard library.isSupported, library.assets.count == 1, library.assets[0].pinned,
              library.assets[0].referenceCount == 1, library.physicalReclaimableBytes == nil else { throw URLError(.badServerResponse) }
        let catalog = try await libraryClient.storageRecovery()
        guard catalog.isSupported, catalog.records.count == 1, catalog.spaceReleasedBytes == 0 else { throw URLError(.badServerResponse) }
        let recoveryID = String(repeating: "a", count: 64), recoveryToken = String(repeating: "b", count: 64)
        let recoveryRecord = try await libraryClient.storageRecoveryRecord(id: recoveryID)
        guard recoveryRecord.recoveryID == recoveryID, recoveryRecord.canRestore else { throw URLError(.badServerResponse) }
        let restore = try await libraryClient.restoreStorageRecord(id: recoveryID, jobID: "fixture", expectedToken: recoveryToken)
        guard restore.matches(recoveryID: recoveryID, jobID: "fixture", requestToken: recoveryToken),
              StorageLibraryProtocol.counts.count("/storage/recovery/\(recoveryID)/restore") == 1 else { throw URLError(.badServerResponse) }
        for invalid in ["../escape", String(repeating: "A", count: 64), ""] {
            do {
                _ = try await libraryClient.storageRecoveryRecord(id: invalid)
                throw URLError(.badServerResponse)
            } catch SidecarError.underlying(let message) {
                guard message == "回收记录标识无效。" else { throw URLError(.badServerResponse) }
            }
            do {
                _ = try await libraryClient.restoreStorageRecord(id: recoveryID, jobID: "fixture", expectedToken: invalid)
                throw URLError(.badServerResponse)
            } catch SidecarError.underlying(let message) {
                guard message.contains("确认凭据无效") else { throw URLError(.badServerResponse) }
            }
        }
        let lostID = String(repeating: "d", count: 64)
        do {
            _ = try await libraryClient.restoreStorageRecord(id: lostID, jobID: "fixture", expectedToken: recoveryToken)
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying {
            guard StorageLibraryProtocol.counts.count("/storage/recovery/\(lostID)/restore") == 1 else { throw URLError(.badServerResponse) }
        }
        do {
            _ = try await libraryClient.restoreStorageRecord(id: String(repeating: "e", count: 64), jobID: "fixture", expectedToken: recoveryToken)
            throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let message) {
            guard message.contains("恢复回执与请求不符") else { throw URLError(.badServerResponse) }
        }
        let invalidLibraryClient = SidecarClient(baseURL: client.baseURL.appendingPathComponent("invalid"), token: "isolated-test", session: librarySession)
        do {
            _ = try await invalidLibraryClient.sourceLibrary(); throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let message) {
            guard message.contains("素材总览内容无效") else { throw URLError(.badServerResponse) }
        }
        do {
            _ = try await invalidLibraryClient.storageRecovery(); throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let message) {
            guard message.contains("回收记录内容无效") else { throw URLError(.badServerResponse) }
        }
        do {
            _ = try await libraryClient.storageRecoveryRecord(id: String(repeating: "f", count: 64)); throw URLError(.badServerResponse)
        } catch SidecarError.underlying(let message) {
            guard message.contains("回收记录与请求不符") else { throw URLError(.badServerResponse) }
        }
        print("PASS_CLIENT_REQUEST_LIFECYCLE cases=64; storage inventory/restoration and previous lifecycle contracts")
    }
}

#else

/// Controllable playback boundary; the production review model must await it
/// before sending CAS or regeneration. No AVPlayer or real file is opened.
@MainActor final class ReviewPlayerModel: ObservableObject {
    var error: String?
    var releaseCalls = 0
    var release: @MainActor () async -> Bool = { true }
    func stopAndRelease() async -> Bool { releaseCalls += 1; return await release() }
}

@MainActor final class MockRequests {
    var jobCalls = 0
    var rerunCalls = 0
    var rerunUnknownFlags: [Bool] = []
    var rerunStages: [Stage] = []
    var deleteCalls = 0
    var sourceLibraryReads = 0
    var storageCatalogReads = 0
    var storageRecordReads = 0
    var storageRestorePosts = 0
    var storageRestoreTokens: [String] = []
    var sourceLibraryHandler: @MainActor () async throws -> SourceLibraryOverview = { sourceLibraryFixture() }
    var storageCatalogHandler: @MainActor () async throws -> StorageRecoveryCatalog = { storageCatalogFixture() }
    var storageRecordHandler: @MainActor () async throws -> StorageRecoveryRecord = { storageRecoveryFixture() }
    var storageRestoreHandler: @MainActor () async throws -> StorageRestoreReceipt = { storageRestoreFixture() }
    var transcriptionDiagnosticCalls = 0
    var tailConfirmationCalls = 0
    var tailConfirmationTokens: [String] = []
    var checkpointReads = 0
    var checkpointPosts = 0
    var checkpointRevisions: [String] = []
    var checkpointHandler: @MainActor () async throws -> ReviewCheckpointStatus = {
        ReviewCheckpointStatus(schemaVersion: 1, state: "awaiting_review", enabled: true, available: true,
            revision: String(repeating: "a", count: 64), revisionNumber: 1, approved: false, canContinue: true)
    }
    var checkpointConfirmHandler: @MainActor () async throws -> JobStatus = { throw CancellationError() }
    var sourceCheckpointReads = 0
    var sourceCheckpointPosts = 0
    var sourceCheckpointTokens: [String] = []
    var sourceCheckpointHandler: @MainActor () async throws -> SourceReviewCheckpointStatus = { sourceCheckpointFixture() }
    var sourceCheckpointConfirmHandler: @MainActor () async throws -> JobStatus = { throw CancellationError() }
    var transcriptionDiagnosticHandler: @MainActor () async throws -> TranscriptionDiagnostic = { transcriptionFixture() }
    var tailConfirmationHandler: @MainActor () async throws -> JobStatus = { throw CancellationError() }
    var deleteKeepFilesFlags: [Bool] = []
    var deleteHandler: @MainActor () async throws -> StorageDeleteResult = {
        StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: true,
            disposition: "retained", recoveryPath: nil)
    }
    var referenceReads = 0
    var referenceSaves = 0
    var referenceInspects = 0
    var processingPreviews = 0
    var processingSaves = 0
    var processingUndos = 0
    var processingPreviewHandler: @MainActor (ReferenceProcessingRequest) async throws -> ReferenceProcessingPreview = { processingPreviewFixture($0) }
    var processingSaveHandler: @MainActor (ReferenceProcessingRequest) async throws -> TaskReferenceSettings = { processingSettingsFixture(processingPreviewFixture($0)) }
    var processingUndoHandler: @MainActor (String) async throws -> TaskReferenceSettings = { _ in throw CancellationError() }
    var referenceReadHandler: @MainActor () async throws -> TaskReferenceSettings = { referenceSettingsFixture() }
    var referenceSaveHandler: @MainActor (ReferenceSettingsSaveRequest) async throws -> TaskReferenceSettings = { _ in referenceSettingsFixture(token: "b") }
    var referenceInspectHandler: @MainActor (String, Int?, Int?) async throws -> VoiceReferenceInspection = { _, _, _ in referenceInspectionFixture() }
    var sourceReads = 0
    var sourceSaves = 0
    var sourcePosts = 0
    var sourceReadHandler: @MainActor () async throws -> SourceReviewDocument = { sourceReviewFixture() }
    var sourceSaveHandler: @MainActor (SourceReviewSaveRequest) async throws -> SourceReviewDocument = { _ in sourceReviewFixture() }
    var sourcePostHandler: @MainActor (SourceReviewBase) async throws -> JobStatus = { _ in throw CancellationError() }
    var sourceStructurePosts = 0
    var sourceStructureHandler: @MainActor (SourceStructureSaveRequest) async throws -> SourceReviewDocument = { request in try sourceStructureSavedFixture(request.operations) }
    var reviewCalls = 0
    var saveCalls = 0
    var durationRequests: [ReviewDurationRequest] = []
    var durationHandler: @MainActor (ReviewDurationRequest) async throws -> ReviewDurationSuggestions = { _ in throw CancellationError() }
    var qualityCalls = 0
    var events: [JobEvent] = []
    var fillPreviewHandler: @MainActor () async throws -> JobSourcePreview = { throw CancellationError() }
    var jobHandler: @MainActor () async throws -> JobStatus
    var rerunHandler: @MainActor () async throws -> JobStatus
    var reviewHandler: @MainActor () async throws -> ReviewDocument
    var saveHandler: @MainActor (ReviewSaveRequest) async throws -> ReviewDocument
    var qualityHandler: @MainActor () async throws -> OutputQualityReport = { throw CancellationError() }
    init(status: JobStatus, document: ReviewDocument) {
        jobHandler = { status }; rerunHandler = { status }
        reviewHandler = { document }; saveHandler = { _ in document }
    }
}

// Only the transport is replaced. The compiler consumes the production
// JobViewModel, ReviewWorkspaceModel, contracts and local draft actor unchanged.
struct SidecarClient: Sendable {
    let connectionID = UUID()
    let requests: MockRequests
    func sourceReviewCheckpoint(id: String) async throws -> SourceReviewCheckpointStatus {
        await MainActor.run { requests.sourceCheckpointReads += 1 }
        return try await requests.sourceCheckpointHandler()
    }
    func confirmSourceReviewCheckpoint(id: String, baseToken: String) async throws -> JobStatus {
        await MainActor.run { requests.sourceCheckpointPosts += 1; requests.sourceCheckpointTokens.append(baseToken) }
        return try await requests.sourceCheckpointConfirmHandler()
    }
    func reviewCheckpoint(id: String) async throws -> ReviewCheckpointStatus {
        await MainActor.run { requests.checkpointReads += 1 }
        return try await requests.checkpointHandler()
    }
    func confirmReviewCheckpoint(id: String, baseRevision: String) async throws -> JobStatus {
        await MainActor.run { requests.checkpointPosts += 1; requests.checkpointRevisions.append(baseRevision) }
        return try await requests.checkpointConfirmHandler()
    }
    func transcriptionDiagnostic(id: String) async throws -> TranscriptionDiagnostic {
        await MainActor.run { requests.transcriptionDiagnosticCalls += 1 }
        return try await requests.transcriptionDiagnosticHandler()
    }
    func confirmSourceAudioTail(id: String, diagnosticToken: String) async throws -> JobStatus {
        await MainActor.run { requests.tailConfirmationCalls += 1; requests.tailConfirmationTokens.append(diagnosticToken) }
        return try await requests.tailConfirmationHandler()
    }
    func jobCover(id: String, digest: String) async throws -> Data { Data() }
    func fillSourcePreview(id: String) async throws -> JobSourcePreview { try await requests.fillPreviewHandler() }
    func job(id: String) async throws -> JobStatus {
        await MainActor.run { requests.jobCalls += 1 }
        return try await requests.jobHandler()
    }
    func cancelJob(id: String) async throws -> JobStatus { try await requests.jobHandler() }
    func rerunJob(id: String, fromStage: Stage, retryUnknown: Bool = false) async throws -> JobStatus {
        await MainActor.run {
            requests.rerunCalls += 1; requests.rerunUnknownFlags.append(retryUnknown)
            requests.rerunStages.append(fromStage)
        }
        return try await requests.rerunHandler()
    }
    func deleteJobRecord(id: String, keepFiles: Bool) async throws -> StorageDeleteResult {
        await MainActor.run { requests.deleteCalls += 1; requests.deleteKeepFilesFlags.append(keepFiles) }
        return try await requests.deleteHandler()
    }
    func sourceLibrary() async throws -> SourceLibraryOverview {
        await MainActor.run { requests.sourceLibraryReads += 1 }
        return try await requests.sourceLibraryHandler()
    }
    func storageRecovery() async throws -> StorageRecoveryCatalog {
        await MainActor.run { requests.storageCatalogReads += 1 }
        return try await requests.storageCatalogHandler()
    }
    func storageRecoveryRecord(id: String) async throws -> StorageRecoveryRecord {
        await MainActor.run { requests.storageRecordReads += 1 }
        return try await requests.storageRecordHandler()
    }
    func restoreStorageRecord(id: String, jobID: String, expectedToken: String) async throws -> StorageRestoreReceipt {
        await MainActor.run { requests.storageRestorePosts += 1; requests.storageRestoreTokens.append(expectedToken) }
        return try await requests.storageRestoreHandler()
    }
    func taskGlossary(id: String) async throws -> TaskGlossary { throw SidecarError.notReady }
    func saveTaskGlossary(id: String, request: TaskGlossarySaveRequest) async throws -> TaskGlossary { throw SidecarError.notReady }
    func previewReferenceProcessing(id: String, request: ReferenceProcessingRequest) async throws -> ReferenceProcessingPreview {
        await MainActor.run { requests.processingPreviews += 1 }; return try await requests.processingPreviewHandler(request)
    }
    func saveReferenceProcessing(id: String, request: ReferenceProcessingRequest) async throws -> TaskReferenceSettings {
        await MainActor.run { requests.processingSaves += 1 }; return try await requests.processingSaveHandler(request)
    }
    func undoReferenceProcessing(id: String, expectedToken: String) async throws -> TaskReferenceSettings {
        await MainActor.run { requests.processingUndos += 1 }; return try await requests.processingUndoHandler(expectedToken)
    }
    func voiceReference(id: String) async throws -> TaskVoiceReference { throw SidecarError.notReady }
    func referenceSettings(id: String) async throws -> TaskReferenceSettings {
        await MainActor.run { requests.referenceReads += 1 }; return try await requests.referenceReadHandler()
    }
    func saveReferenceSettings(id: String, request: ReferenceSettingsSaveRequest) async throws -> TaskReferenceSettings {
        await MainActor.run { requests.referenceSaves += 1 }; return try await requests.referenceSaveHandler(request)
    }
    func inspectReference(source: String, startFrame: Int? = nil, endFrame: Int? = nil) async throws -> VoiceReferenceInspection {
        await MainActor.run { requests.referenceInspects += 1 }; return try await requests.referenceInspectHandler(source, startFrame, endFrame)
    }
    func sourceReview(id: String) async throws -> SourceReviewDocument {
        await MainActor.run { requests.sourceReads += 1 }; return try await requests.sourceReadHandler()
    }
    func saveSourceReview(id: String, request: SourceReviewSaveRequest) async throws -> SourceReviewDocument {
        await MainActor.run { requests.sourceSaves += 1 }; return try await requests.sourceSaveHandler(request)
    }
    func retranslateSource(id: String, request: SourceReviewBase) async throws -> JobStatus {
        await MainActor.run { requests.sourcePosts += 1 }; return try await requests.sourcePostHandler(request)
    }
    func saveSourceStructure(id: String, request: SourceStructureSaveRequest) async throws -> SourceReviewDocument {
        await MainActor.run { requests.sourceStructurePosts += 1 }
        return try await requests.sourceStructureHandler(request)
    }
    func reviewDocument(id: String) async throws -> ReviewDocument {
        await MainActor.run { requests.reviewCalls += 1 }
        return try await requests.reviewHandler()
    }
    func saveReview(id: String, request: ReviewSaveRequest) async throws -> ReviewDocument {
        await MainActor.run { requests.saveCalls += 1 }
        return try await requests.saveHandler(request)
    }
    func suggestDuration(id: String, request: ReviewDurationRequest) async throws -> ReviewDurationSuggestions {
        await MainActor.run { requests.durationRequests.append(request) }
        return try await requests.durationHandler(request)
    }
    func jobOutputs(id: String) async throws -> JobOutputs { JobOutputs(video:nil,audio:"audio.wav",srtZh:nil,srtBilingual:nil) }
    func jobLogs(jobID: String, tail: Int) async throws -> [String] { [] }
    func events(jobID: String) -> AsyncThrowingStream<JobEvent, Error> {
        AsyncThrowingStream { continuation in
            let task = Task { @MainActor in
                for event in requests.events { continuation.yield(event) }
                continuation.finish()
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }
    func translationArtifact(id: String) async throws -> TranslationArtifact { throw CancellationError() }
    func saveTranslation(id: String, segments: [Segment]) async throws -> OkResponse { OkResponse(ok:true) }
    func outputQuality(id: String) async throws -> OutputQualityReport {
        await MainActor.run { requests.qualityCalls += 1 }
        return try await requests.qualityHandler()
    }
}

actor ResponseGate<Value: Sendable> {
    private var continuation: CheckedContinuation<Value, Error>?
    private var pending: Result<Value, Error>?
    func wait() async throws -> Value {
        if let pending { self.pending = nil; return try pending.get() }
        return try await withCheckedThrowingContinuation { continuation = $0 }
    }
    func release(_ result: Result<Value, Error>) {
        if let continuation { continuation.resume(with:result); self.continuation = nil }
        else { pending = result }
    }
}

@MainActor final class ClientBox { var client: SidecarClient?; init(_ client: SidecarClient) { self.client = client } }
@MainActor final class StorageLibraryProbe {
    var releaseCalls = 0
    var receipts: [StorageRestoreReceipt] = []
    var activity: [Bool] = []
    var mayMutate = true
    var releaseHandler: @MainActor () async -> Bool = { true }
}
enum RegressionFailure: Error { case failed(String) }

// MediaInspectionModel is compiled unchanged. Its store dependency only routes
// synthetic responses here; this harness never constructs the real JobStore.
@MainActor final class JobStore {
    var connectionIdentity: UUID? = UUID()
    var inspectionCalls = 0
    var capabilityCalls = 0
    var capabilityHandler: @MainActor (JobOptions) async throws -> RuntimeCapabilities = { _ in throw CancellationError() }
    var inspectionHandler: @MainActor (String, OutputFormat) async throws -> MediaInspectionReport = { _, _ in
        VMRegression.mediaReport()
    }
    func inspectMedia(source: String, output: OutputFormat) async throws -> MediaInspectionReport {
        inspectionCalls += 1
        return try await inspectionHandler(source, output)
    }
    func runtimeCapabilities(options: JobOptions) async throws -> RuntimeCapabilities {
        capabilityCalls += 1
        return try await capabilityHandler(options)
    }
}

#if !SERVICE_STATE_TESTS
@main
#endif
struct VMRegression {
    @MainActor static func check(_ value: Bool, _ message: String) throws {
        if !value { throw RegressionFailure.failed(message) }
    }
    @MainActor static func waitUntil(_ predicate: () -> Bool) async throws {
        for _ in 0..<20_000 { if predicate() { return }; await Task.yield() }
        throw RegressionFailure.failed("async checkpoint did not arrive")
    }
    static func status(_ state: JobState) -> JobStatus {
        JobStatus(jobId:"fixture",url:"source.wav",title:"Fixture",state:state,currentStage:nil,
            stages:["translate":.done],jobDir:(ProcessInfo.processInfo.environment["YT2ZH_REQUEST_TEST_ROOT"] ?? "/private/tmp/missing-request-test-root")+"/synthetic-job",error:nil,createdAt:"2026-10-04")
    }
    static func document(_ text: String = "已保存", revision: String = "a") -> ReviewDocument {
        let token = String(repeating:revision,count:64)
        return ReviewDocument(schemaVersion:1,revision:token,revisionNumber:1,
            segments:[ReviewSegment(id:1,start:0,end:1,text:"source",textZH:text,speaker:nil,renderedTextZH:nil)],
            sourceMedia:nil,result:ReviewResult(state:"current",latestExportable:true,revision:token,
                revisionNumber:1,token:String(repeating:"f",count:64),previous:nil,outputs:nil))
    }
    static func mediaReport() -> MediaInspectionReport {
        MediaInspectionReport(sourceKind:"local",durationSeconds:2,hasAudio:true,hasVideo:false,
            sizeBytes:1024,effectiveOutput:"m4a",
            disk:MediaDiskBudget(freeBytes:100,minimumBytes:20,recommendedBytes:80,status:.sufficient),warnings:[])
    }
    @MainActor static func makeVM(_ requests: MockRequests, state: JobState = .done) -> (JobViewModel, ClientBox) {
        let box = ClientBox(SidecarClient(requests:requests))
        return (JobViewModel(status:status(state),clientProvider:{ box.client }),box)
    }
    @MainActor static func testLate404CannotRemoveReconnectedJob() async throws {
        let gate = ResponseGate<JobStatus>()
        let old = MockRequests(status:status(.running),document:document())
        old.jobHandler = { try await gate.wait() }
        let (vm,box) = makeVM(old,state:.running)
        var removed = false
        vm.onJobMissing = { _ in removed = true }
        vm.startStreaming()
        try await waitUntil { old.jobCalls == 1 }
        vm.stopStreaming()
        box.client = SidecarClient(requests:MockRequests(status:status(.done),document:document()))
        vm.startStreaming()
        try await waitUntil { vm.status.state == .done && vm.outputs != nil }
        await gate.release(.failure(SidecarError.http(statusCode:404,body:"gone")))
        for _ in 0..<100 { await Task.yield() }
        try check(!removed && vm.status.state == .done && vm.lastError == nil,"late 404 removed or corrupted reconnected job")
        vm.stopStreaming()
    }
    @MainActor static func testLateTerminalRefreshCannotOverwriteRerun() async throws {
        let gate = ResponseGate<JobStatus>()
        let requests = MockRequests(status:status(.failed),document:document())
        var calls = 0
        requests.jobHandler = { calls += 1; if calls == 2 { return try await gate.wait() }; return status(calls == 1 ? .failed : .running) }
        requests.rerunHandler = { status(.running) }
        let (vm,_) = makeVM(requests,state:.failed)
        vm.startStreaming()
        try await waitUntil { requests.jobCalls == 2 }
        let success = await vm.rerun(from:.synthesize)
        try check(success,"rerun was not started")
        await gate.release(.success(status(.failed)))
        for _ in 0..<100 { await Task.yield() }
        try check(vm.status.state == .running,"late terminal refresh overwrote rerun")
        vm.stopStreaming()
    }
    @MainActor static func testDuplicateRerunDoesNotSendSecondMutation() async throws {
        let gate = ResponseGate<JobStatus>()
        let requests = MockRequests(status:status(.running),document:document())
        requests.rerunHandler = { try await gate.wait() }
        let (vm,_) = makeVM(requests)
        let first = Task { await vm.rerun(from:.synthesize) }
        try await waitUntil { requests.rerunCalls == 1 }
        let second = await vm.rerun(from:.download)
        try check(!second && requests.rerunCalls == 1,"duplicate rerun posted another mutation")
        await gate.release(.success(status(.running)))
        let accepted = await first.value
        try check(accepted,"initial rerun failed")
        vm.stopStreaming()
    }
    @MainActor static func testRejectedRerunPreservesReviewBaseline() async throws {
        let requests = MockRequests(status:status(.done),document:document())
        requests.rerunHandler = { throw SidecarError.http(statusCode:409,body:"busy") }
        let (vm,_) = makeVM(requests)
        _ = try await vm.loadReview()
        let accepted = await vm.rerun(from:.synthesize)
        try check(!accepted && vm.reviewDocument == document(),"rejected rerun erased review baseline")
        vm.stopStreaming()
    }
    @MainActor static func loadCompletedResults(_ vm: JobViewModel) async throws {
        vm.startStreaming()
        try await waitUntil { vm.outputs != nil }
        vm.stopStreaming()
        _ = try await vm.loadReview()
    }
    @MainActor static func testRerunReleaseFailurePreservesResults() async throws {
        let requests = MockRequests(status:status(.done),document:document())
        let (vm,_) = makeVM(requests)
        try await loadCompletedResults(vm)
        let originalStatus = vm.status
        let originalOutputs = vm.outputs
        let originalReview = vm.reviewDocument
        let originalRevision = vm.statusRevision
        var releaseCalls = 0
        let accepted = await vm.rerun(from:.download, releasingPlayback:{ releaseCalls += 1; return false })
        try check(!accepted && releaseCalls == 1 && requests.rerunCalls == 0,
                  "Failed media release posted rerun or did not execute the release boundary")
        try check(vm.status == originalStatus && vm.outputs == originalOutputs &&
                  vm.reviewDocument == originalReview && vm.statusRevision == originalRevision,
                  "Failed media release erased status, results or the review baseline")
        try check(!vm.isActionInProgress && vm.lastError?.contains("无法释放播放资源") == true,
                  "Failed media release did not finish the action or explain why rerun was blocked")
    }
    @MainActor static func testRerunReleaseSuspensionBlocksDuplicate() async throws {
        let gate = ResponseGate<Bool>()
        let requests = MockRequests(status:status(.running),document:document())
        let (vm,_) = makeVM(requests)
        var releaseCalls = 0
        let first = Task {
            await vm.rerun(from:.download, releasingPlayback:{
                releaseCalls += 1
                return (try? await gate.wait()) ?? false
            })
        }
        try await waitUntil { releaseCalls == 1 }
        try check(vm.isActionInProgress && requests.rerunCalls == 0,
                  "Rerun was posted before the media lease release completed")
        let second = await vm.rerun(from:.download, releasingPlayback:{ releaseCalls += 1; return true })
        try check(!second && releaseCalls == 1 && requests.rerunCalls == 0,
                  "Second click bypassed a pending media release")
        await gate.release(.success(true))
        let accepted = await first.value
        try check(accepted && requests.rerunCalls == 1 && !vm.isActionInProgress,
                  "Successful release did not produce exactly one rerun request")
        vm.stopStreaming()
    }
    @MainActor static func testRerunReleaseReconnectCannotPostLateRequest() async throws {
        let gate = ResponseGate<Bool>()
        let requests = MockRequests(status:status(.done),document:document())
        let (vm,box) = makeVM(requests)
        try await loadCompletedResults(vm)
        let originalStatus = vm.status
        let originalOutputs = vm.outputs
        let originalReview = vm.reviewDocument
        let originalRevision = vm.statusRevision
        var releasing = false
        let first = Task {
            await vm.rerun(from:.download, releasingPlayback:{
                releasing = true
                return (try? await gate.wait()) ?? false
            })
        }
        try await waitUntil { releasing }
        let replacement = MockRequests(status:status(.running),document:document("replacement"))
        box.client = SidecarClient(requests:replacement)
        await gate.release(.success(true))
        let accepted = await first.value
        try check(!accepted && requests.rerunCalls == 0 && replacement.rerunCalls == 0,
                  "Late media release posted to an old or replacement connection")
        try check(vm.status == originalStatus && vm.outputs == originalOutputs &&
                  vm.reviewDocument == originalReview && vm.statusRevision == originalRevision &&
                  !vm.isActionInProgress,
                  "Late media release after reconnect erased existing status, results or review")
    }
    @MainActor static func testDraftFailureBlocksNetworkSave(_ root: URL) async throws {
        let requests = MockRequests(status:status(.done),document:document())
        let (vm,_) = makeVM(requests)
        let directory = root.appendingPathComponent("blocked-drafts")
        let model = ReviewWorkspaceModel(job:vm,drafts:ReviewDraftStore(directory:directory))
        await model.activate()
        try Data("ordinary file".utf8).write(to:directory)
        model.update(id:1,text:"不能丢失的编辑")
        let saved = await model.save()
        try check(!saved && requests.saveCalls == 0 && model.state.isDirty && !model.state.isSaving && model.draftError != nil,
            "draft failure still submitted or discarded edits")
        await model.deactivate()
    }
    @MainActor static func testLeaseReleasePrecedesCAS(_ root: URL) async throws {
        let gate = ResponseGate<Bool>()
        let requests = MockRequests(status:status(.done),document:document())
        requests.saveHandler = { _ in document("新译文", revision:"b") }
        let (vm,_) = makeVM(requests)
        let model = ReviewWorkspaceModel(job:vm,drafts:ReviewDraftStore(directory:root.appendingPathComponent("lease-cas")))
        await model.activate(); model.update(id:1,text:"新译文")
        model.mediaPlayer.release = { try! await gate.wait() }
        let saving = Task { await model.save() }
        try await waitUntil { model.mediaPlayer.releaseCalls == 1 }
        try check(requests.saveCalls == 0, "CAS sent before player lease release completed")
        await gate.release(.success(true))
        let saved = await saving.value
        try check(saved && requests.saveCalls == 1, "CAS did not follow successful media release")
        model.mediaPlayer.release = { true }; await model.deactivate()
    }
    @MainActor static func testReleaseFailureBlocksCASAndRegeneration(_ root: URL) async throws {
        let requests = MockRequests(status:status(.done),document:document())
        let (vm,_) = makeVM(requests)
        let model = ReviewWorkspaceModel(job:vm,drafts:ReviewDraftStore(directory:root.appendingPathComponent("lease-failure")))
        await model.activate(); model.update(id:1,text:"必须保留的草稿")
        model.mediaPlayer.error = "synthetic release failure"; model.mediaPlayer.release = { false }
        let saved = await model.save()
        try check(!saved && requests.saveCalls == 0 && model.state.isDirty, "Failed media release submitted CAS or lost draft")
        let regenerated = await model.regenerate(saveFirst:true)
        try check(!regenerated && requests.rerunCalls == 0, "Failed media release started regeneration")
        model.mediaPlayer.release = { true }; await model.deactivate()
    }
    @MainActor static func testCloseWhileReleasingPreventsLateCAS(_ root: URL) async throws {
        let gate = ResponseGate<Bool>()
        let requests = MockRequests(status:status(.done),document:document())
        let (vm,_) = makeVM(requests)
        let model = ReviewWorkspaceModel(job:vm,drafts:ReviewDraftStore(directory:root.appendingPathComponent("lease-close")))
        await model.activate(); model.update(id:1,text:"晚到不能提交")
        model.mediaPlayer.release = { try! await gate.wait() }
        let saving = Task { await model.save() }
        try await waitUntil { model.mediaPlayer.releaseCalls == 1 }
        model.mediaPlayer.release = { true }; await model.deactivate()
        await gate.release(.success(true)); _ = await saving.value
        try check(requests.saveCalls == 0 && model.state.isDirty, "Closed workspace sent CAS after late lease release")
    }
    @MainActor static func testClosedLoadCannotInstallItsResponse(_ root: URL) async throws {
        let gate = ResponseGate<ReviewDocument>()
        let requests = MockRequests(status:status(.done),document:document())
        requests.reviewHandler = { try await gate.wait() }
        let (vm,_) = makeVM(requests)
        let model = ReviewWorkspaceModel(job:vm,drafts:ReviewDraftStore(directory:root.appendingPathComponent("closed-load")))
        let opening = Task { await model.activate() }
        try await waitUntil { requests.reviewCalls == 1 }
        await model.deactivate()
        await gate.release(.success(document()))
        await opening.value
        try check(model.state.document == nil && !model.isLoading && vm.fileOperation == nil,"closed load installed a late response")
    }
    @MainActor static func testClosedSaveRetainsUnconfirmedDraft(_ root: URL) async throws {
        let gate = ResponseGate<ReviewDocument>()
        let requests = MockRequests(status:status(.done),document:document())
        requests.saveHandler = { _ in try await gate.wait() }
        let (vm,_) = makeVM(requests)
        let drafts = ReviewDraftStore(directory:root.appendingPathComponent("closed-save"))
        let model = ReviewWorkspaceModel(job:vm,drafts:drafts)
        await model.activate(); model.update(id:1,text:"尚待核对")
        let saving = Task { await model.save() }
        try await waitUntil { requests.saveCalls == 1 }
        await model.deactivate()
        await gate.release(.success(document("尚待核对",revision:"b")))
        let accepted = await saving.value
        let draft = try await drafts.load(identity:model.identity)
        try check(!accepted && model.state.isDirty && !model.state.isSaving && draft?.edits.first?.textZH == "尚待核对",
            "closed save accepted late response or erased its recovery draft")
    }
    @MainActor static func testMediaReadyIsKeyedBeforeReplacementTaskStarts() async throws {
        let store = JobStore(); let model = MediaInspectionModel()
        await model.inspect(source:"first.wav",output:.m4a,store:store)
        try check(model.report(source:"first.wav",output:.m4a,connectionIdentity:store.connectionIdentity) != nil,
            "current media report missing")
        try check(model.report(source:"second.wav",output:.m4a,connectionIdentity:store.connectionIdentity) == nil &&
            model.report(source:"first.wav",output:.wav,connectionIdentity:store.connectionIdentity) == nil &&
            model.report(source:"first.wav",output:.m4a,connectionIdentity:UUID()) == nil,
            "old report enabled a changed source, output or connection before replacement task")
        model.cancel()
    }
    @MainActor static func testLateMediaSourceResponseCannotReplaceNewReady() async throws {
        let gate = ResponseGate<MediaInspectionReport>()
        let store = JobStore(); let model = MediaInspectionModel()
        store.inspectionHandler = { source, _ in
            if source == "first.wav" { return try await gate.wait() }
            return mediaReport()
        }
        let first = Task { await model.inspect(source:"first.wav",output:.m4a,store:store) }
        try await waitUntil { store.inspectionCalls == 1 }
        await model.inspect(source:"second.wav",output:.m4a,store:store)
        await gate.release(.success(mediaReport())); await first.value
        try check(model.report(source:"second.wav",output:.m4a,connectionIdentity:store.connectionIdentity) != nil &&
            model.report(source:"first.wav",output:.m4a,connectionIdentity:store.connectionIdentity) == nil,
            "late source report replaced current media state")
        model.cancel()
    }
    @MainActor static func testLateMediaRetryErrorCannotReplaceReady() async throws {
        let gate = ResponseGate<MediaInspectionReport>()
        let store = JobStore(); let model = MediaInspectionModel()
        store.inspectionHandler = { _, _ in try await gate.wait() }
        let first = Task { await model.inspect(source:"retry.wav",output:.m4a,store:store) }
        try await waitUntil { store.inspectionCalls == 1 }
        store.inspectionHandler = { _, _ in mediaReport() }
        await model.inspect(source:"retry.wav",output:.m4a,store:store)
        await gate.release(.failure(SidecarError.http(statusCode:500,body:"old error"))); await first.value
        try check(model.report(source:"retry.wav",output:.m4a,connectionIdentity:store.connectionIdentity) != nil &&
            model.failure(source:"retry.wav",output:.m4a,connectionIdentity:store.connectionIdentity) == nil,
            "late retry error replaced successful media inspection")
        model.cancel()
    }
    @MainActor static func testClosingMediaInspectionCancelsItsCompletion() async throws {
        let gate = ResponseGate<MediaInspectionReport>()
        let store = JobStore(); let model = MediaInspectionModel()
        store.inspectionHandler = { _, _ in try await gate.wait() }
        let inspecting = Task { await model.inspect(source:"closing.wav",output:.m4a,store:store) }
        try await waitUntil { store.inspectionCalls == 1 }
        model.cancel()
        await gate.release(.success(mediaReport())); await inspecting.value
        try check(model.state == .idle &&
            model.report(source:"closing.wav",output:.m4a,connectionIdentity:store.connectionIdentity) == nil,
            "closed media inspection installed a late response")
    }
    @MainActor static func testMediaReconnectRejectsPendingResponse() async throws {
        let gate = ResponseGate<MediaInspectionReport>()
        let store = JobStore(); let model = MediaInspectionModel()
        store.inspectionHandler = { _, _ in try await gate.wait() }
        let inspecting = Task { await model.inspect(source:"reconnect.wav",output:.m4a,store:store) }
        try await waitUntil { store.inspectionCalls == 1 }
        store.connectionIdentity = UUID()
        await gate.release(.success(mediaReport())); await inspecting.value
        try check(model.report(source:"reconnect.wav",output:.m4a,connectionIdentity:store.connectionIdentity) == nil &&
            !model.isInspecting(source:"reconnect.wav",output:.m4a,connectionIdentity:store.connectionIdentity),
            "old connection response enabled creation on replacement connection")
        model.cancel()
    }
    @MainActor static func testAlreadyCancelledMediaCallerCannotClearCurrentReady() async throws {
        let gate = ResponseGate<Bool>()
        let store = JobStore(); let model = MediaInspectionModel()
        await model.inspect(source:"current.wav",output:.m4a,store:store)
        let late = Task {
            _ = try? await gate.wait()
            await model.inspect(source:"obsolete.wav",output:.m4a,store:store)
        }
        late.cancel()
        await gate.release(.success(true)); await late.value
        try check(model.report(source:"current.wav",output:.m4a,connectionIdentity:store.connectionIdentity) != nil &&
            store.inspectionCalls == 1,"already cancelled old caller cleared current ready media report")
        model.cancel()
    }
    @MainActor static func testReconciledFailureAppearsOnceInExportedLogs() throws {
        let requests = MockRequests(status: status(.running), document: document())
        let (vm, _) = makeVM(requests, state: .running)
        var failed = status(.failed)
        failed.error = ErrorInfo(code: "TRANSLATE_FAILED", message: "synthetic cue 25 failure", stage: "translate")
        vm.reconcile(failed)
        vm.reconcile(failed)
        try check(vm.logs.filter { $0.level == .error && $0.message == failed.error!.message }.count == 1,
                  "GET-only failure disappeared from exported log or repeated on unchanged snapshot")
        failed.error = ErrorInfo(code: "TRANSLATE_FAILED", message: "synthetic new failure", stage: "translate")
        vm.reconcile(failed)
        try check(vm.logs.last?.message == "synthetic new failure", "Changed terminal failure kept the stale log reason")
    }
    @MainActor static func testRunningDownloadWithoutMeasurementsIsUnknown() throws {
        var current = status(.running)
        current.currentStage = .download
        current.stages = ["download": .running]
        let requests = MockRequests(status: current, document: document())
        let box = ClientBox(SidecarClient(requests: requests))
        let vm = JobViewModel(status: current, clientProvider: { box.client })
        try check(vm.groupIsIndeterminate(.download) && vm.overallIsIndeterminate,
                  "Unmeasured download must have indeterminate progress")
        try check(vm.groupFraction(.download) == 0 && vm.overallFraction == 0,
                  "Unmeasured running stage fabricated a percentage")
        try check(vm.currentProgressText == "正在下载…" && vm.completedGroupCount == 0,
                  "Running download appeared as preparation or a completed stage")
    }
    @MainActor static func progressVM(_ stage: Stage, stages: [String: StageStatus], events: [JobEvent]) -> JobViewModel {
        var current = status(.running)
        current.currentStage = stage; current.stages = stages
        let requests = MockRequests(status: current, document: document())
        requests.events = events
        let box = ClientBox(SidecarClient(requests: requests))
        let vm = JobViewModel(status: current, clientProvider: { box.client })
        vm.startStreaming()
        return vm
    }
    @MainActor static func testMeasuredDownloadDoesNotCompleteStage() async throws {
        let message = "正在下载视频轨 · 100 B / 200 B · 10 B/s · 剩余10秒"
        let vm = progressVM(.download, stages: ["download": .running], events: [
            .progress(stage: .download, done: 100, total: 200, message: message)
        ])
        defer { vm.stopStreaming() }
        try await waitUntil { vm.progress[.download]?.done == 100 }
        try check(!vm.groupIsIndeterminate(.download) && vm.groupFraction(.download) == 0.5,
                  "Actual byte progress was not consumed")
        try check(vm.currentProgressText == message && vm.groupProgressText(.download) == message,
                  "Download phase, speed and ETA disappeared or bytes appeared as sentence counts")
        try check(vm.completedGroupCount == 0 && vm.status.state == .running,
                  "Transfer progress prematurely completed the stage")
    }
    @MainActor static func testInferenceActivityTracksRequestWithoutChangingStageProgress() async throws {
        let message = #"{"type":"inference","stage":"align","model":"index-translate-9b","role":"rewrite","request_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","activity":{"phase":"generate","prompt_tokens":256,"cached_tokens":32,"generated_tokens":6,"tokens_per_second":55.5}}"#
        let event = try JSONDecoder().decode(JobEvent.self, from: Data(message.utf8))
        let vm = progressVM(.align, stages: ["align": .running], events: [event])
        defer { vm.stopStreaming() }
        try await waitUntil { vm.inferenceActivity?.activity.generatedTokens == 6 }
        try check(vm.inferenceActivity?.model == "index-translate-9b" && vm.inferenceActivity?.role == "rewrite"
                  && vm.inferenceActivity?.activity.cachedTokens == 32 && vm.inferenceActivity?.activity.tokensPerSecond == 55.5,
                  "Missing actual inference model, counters or operation")
        try check(vm.progress[.align] == nil, "Token generation overrode the job's stage progress")
        var next = vm.status
        next.currentStage = .mux
        vm.reconcile(next)
        try check(vm.inferenceActivity == nil, "Stale inference sample survived a stage change")
    }
    @MainActor static func testDownloadedSourcePreviewIsUpdatedFromEvent() async throws {
        let message = #"{"type":"stage","stage":"download","status":"done","source_preview":{"title":"A talk","duration_seconds":3661.2}}"#
        let event = try JSONDecoder().decode(JobEvent.self, from: Data(message.utf8))
        let vm = progressVM(.download, stages: ["download": .running], events: [event])
        defer { vm.stopStreaming() }
        try await waitUntil { vm.status.sourcePreview?.title == "A talk" }
        try check(vm.status.sourcePreview?.durationLabel == "1:01:01", "Long video timecode mismatch")
    }
    @MainActor static func testExplicitSourcePreviewRejectsPreviousConnection() async throws {
        var snapshot = status(.done)
        snapshot.url = "https://youtu.be/DemoVideo01"
        let mock = MockRequests(status: snapshot, document: document())
        let box = ClientBox(SidecarClient(requests: mock))
        let vm = JobViewModel(status: snapshot, clientProvider: { box.client })
        let gate = ResponseGate<JobSourcePreview>()
        var called = false
        mock.fillPreviewHandler = { called = true; return try await gate.wait() }
        let pending = Task { try await vm.fillSourcePreview() }
        try await waitUntil { called }
        box.client = SidecarClient(requests: mock)
        let incoming = JobSourcePreview(title: "Filled", durationSeconds: 65, coverSHA256: nil)
        await gate.release(.success(incoming))
        do { try await pending.value; throw URLError(.badServerResponse) } catch is CancellationError {}
        try check(vm.status.sourcePreview == nil, "Old connection installed a stale title")
        mock.fillPreviewHandler = { incoming }
        try await vm.fillSourcePreview()
        try check(vm.status.sourcePreview?.title == "Filled", "Explicit refresh omitted current title")
    }
    @MainActor static func testPostprocessingReplacesCompletedTrackProgress() async throws {
        let message = "下载完成，正在合并音视频"
        let vm = progressVM(.download, stages: ["download": .running], events: [
            .progress(stage: .download, done: 200, total: 200, message: "视频轨传输完成"),
            .progress(stage: .download, done: 0, total: 0, message: message)
        ])
        defer { vm.stopStreaming() }
        try await waitUntil { vm.progress[.download]?.message == message }
        try check(vm.groupIsIndeterminate(.download) && vm.overallIsIndeterminate,
                  "Merge reused the previous track's completed byte percentage")
        try check(vm.currentProgressText == message && vm.completedGroupCount == 0,
                  "Merge state was hidden or marked complete")
    }
    @MainActor static func testGroupedProgressRetainsCompletedMember() async throws {
        let vm = progressVM(.mux, stages: ["align": .done, "mux": .running], events: [
            .progress(stage: .mux, done: 1, total: 2, message: "写入媒体")
        ])
        defer { vm.stopStreaming() }
        try await waitUntil { vm.progress[.mux]?.done == 1 }
        try check(vm.groupFraction(.mux) == 0.75 && !vm.groupIsIndeterminate(.mux),
                  "Known multi-stage progress discarded a completed member")
        try check(vm.currentProgressText == "合成 1/2 · 写入媒体", "Measured non-download work lost its count")
    }
    @MainActor static func testUnknownRerunNeedsExplicitAuthorization() async throws {
        let requests = MockRequests(status: status(.running), document: document())
        let (vm, _) = makeVM(requests, state: .failed)
        var failed = status(.failed)
        failed.error = ErrorInfo(code: "REQUEST_RESULT_UNKNOWN", message: "unconfirmed", stage: "translate")
        vm.reconcile(failed)
        let ordinary = await vm.rerun(from: .translate)
        try check(!ordinary && requests.rerunCalls == 0, "Ordinary rerun replayed an unconfirmed request")
        let explicit = await vm.rerun(from: .translate, retryUnknown: true)
        try check(explicit && requests.rerunUnknownFlags == [true], "Explicit unknown authorization was not forwarded exactly once")
        vm.stopStreaming()
    }
    @MainActor static func testDeleteReleasesPlaybackBeforePostingExplicitFileIntent() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (vm, _) = makeVM(requests)
        var released = false
        requests.deleteHandler = {
            try check(released, "Deletion raced the playback lease release")
            return StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: false,
                disposition: "recycled", recoveryPath: "/synthetic/recycle/fixture")
        }
        let result = try await vm.deleteStorage(mode: .taskAndFiles, releasingPlayback: { released = true; return true })
        try check(result.isConfirmed && requests.deleteKeepFilesFlags == [false]
                  && !vm.isActionInProgress && vm.fileOperation == nil,
                  "Recycled deletion lost explicit intent or did not finish the file operation")
    }
    @MainActor static func testRecordOnlyDeletionKeepsExplicitIntentAndMissingDirectoryIsAccepted() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (vm, _) = makeVM(requests)
        requests.deleteHandler = { StorageDeleteResult(ok: true, recordDeleted: true, filesRetained: false,
            disposition: "already_missing", recoveryPath: nil) }
        let result = try await vm.deleteStorage(mode: .recordOnly, releasingPlayback: { true })
        try check(result.disposition == "already_missing" && requests.deleteKeepFilesFlags == [true],
                  "Missing directory prevented authoritative record removal or lost keep-files intent")
    }
    @MainActor static func testDeletionCannotRunWhileJobOrFileOperationIsActive() async throws {
        let requests = MockRequests(status: status(.running), document: document())
        let (running, _) = makeVM(requests, state: .running)
        do { _ = try await running.deleteStorage(mode: .taskAndFiles, releasingPlayback: { true }); throw RegressionFailure.failed("Running deletion accepted") }
        catch SidecarError.underlying { }
        let (busy, _) = makeVM(requests)
        busy.fileOperation = .exporting
        do { _ = try await busy.deleteStorage(mode: .taskAndFiles, releasingPlayback: { true }); throw RegressionFailure.failed("Busy deletion accepted") }
        catch SidecarError.underlying { }
        try check(requests.deleteCalls == 0, "Deletion bypassed running/export protection")
    }
    @MainActor static func testDeletionReleaseFailureDoesNotPostOrEraseState() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (vm, _) = makeVM(requests)
        let before = vm.status
        do { _ = try await vm.deleteStorage(mode: .taskAndFiles, releasingPlayback: { false }); throw RegressionFailure.failed("Failed release accepted deletion") }
        catch SidecarError.underlying { }
        try check(requests.deleteCalls == 0 && vm.status == before && vm.fileOperation == nil
                  && !vm.isActionInProgress, "Failed release altered task or leaked storage busy state")
    }
    @MainActor static func testDeletionReleaseReconnectCannotPostToOldClient() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let replacement = MockRequests(status: status(.done), document: document())
        let (vm, box) = makeVM(requests)
        do {
            _ = try await vm.deleteStorage(mode: .taskAndFiles, releasingPlayback: {
                box.client = SidecarClient(requests: replacement)
                return true
            })
            throw RegressionFailure.failed("Late release posted deletion after reconnect")
        } catch is CancellationError { }
        try check(requests.deleteCalls == 0 && replacement.deleteCalls == 0 && vm.fileOperation == nil,
                  "Deletion crossed connection identity or leaked storage operation")
    }
    @MainActor static func testUnconfirmedDeletionResponseDoesNotChangeJobState() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (vm, _) = makeVM(requests)
        let before = vm.status
        requests.deleteHandler = { StorageDeleteResult(ok: true, recordDeleted: false, filesRetained: false,
            disposition: "recycled", recoveryPath: nil) }
        do { _ = try await vm.deleteStorage(mode: .taskAndFiles, releasingPlayback: { true }); throw RegressionFailure.failed("Unconfirmed deletion accepted") }
        catch SidecarError.underlying { }
        try check(requests.deleteCalls == 1 && vm.status == before && vm.fileOperation == nil,
                  "Unconfirmed deletion erased state or remained busy")
    }
    @MainActor static func testInvalidJournalCannotBeOverridden() async throws {
        let requests = MockRequests(status: status(.running), document: document())
        let (vm, _) = makeVM(requests, state: .failed)
        var failed = status(.failed)
        failed.error = ErrorInfo(code: "REQUEST_STATE_INVALID", message: "invalid journal", stage: "translate")
        vm.reconcile(failed)
        let accepted = await vm.rerun(from: .download, retryUnknown: true)
        try check(!accepted && requests.rerunCalls == 0, "Explicit unknown consent bypassed invalid request history")
    }
    @MainActor static func testUnknownResultArrivingDuringReleaseBlocksOrdinaryRerun() async throws {
        let requests = MockRequests(status: status(.running), document: document())
        let gate = ResponseGate<JobStatus>()
        requests.jobHandler = { try await gate.wait() }
        let (vm, _) = makeVM(requests, state: .failed)
        vm.startStreaming()
        try await waitUntil { requests.jobCalls == 1 }
        let accepted = await vm.rerun(from: .download, releasingPlayback: {
            var failed = status(.failed)
            failed.error = ErrorInfo(code: "REQUEST_RESULT_UNKNOWN", message: "late unknown", stage: "translate")
            await gate.release(.success(failed))
            try? await waitUntil { vm.status.error?.code == "REQUEST_RESULT_UNKNOWN" }
            return true
        })
        try check(!accepted && requests.rerunCalls == 0, "Late unknown status was implicitly authorized while releasing playback")
        vm.stopStreaming()
    }
    @MainActor static func testOrdinaryRerunNeverSetsUnknownAuthorization() async throws {
        let requests = MockRequests(status: status(.running), document: document())
        let (vm, _) = makeVM(requests, state: .failed)
        let accepted = await vm.rerun(from: .synthesize)
        try check(accepted && requests.rerunUnknownFlags == [false], "Ordinary retry silently opted into unknown replay")
        vm.stopStreaming()
    }
    static func failedTranscriptionStatus() -> JobStatus {
        var value = status(.failed)
        value.stages = ["download": .done, "separate": .skipped, "transcribe": .failed]
        value.error = ErrorInfo(code: "ASR_TIMING_EVIDENCE_INSUFFICIENT", message: "synthetic ASR repetition", stage: "transcribe")
        return value
    }
    @MainActor static func makeTranscriptionVM() -> (JobViewModel, ClientBox, MockRequests) {
        let requests = MockRequests(status: failedTranscriptionStatus(), document: document())
        let box = ClientBox(SidecarClient(requests: requests))
        let vm = JobViewModel(status: failedTranscriptionStatus(), clientProvider: { box.client })
        return (vm, box, requests)
    }
    @MainActor static func testTranscriptionDiagnosticLoadsWithoutMutation() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        try check(vm.transcriptionDiagnostic == transcriptionFixture() && requests.transcriptionDiagnosticCalls == 1
            && requests.tailConfirmationCalls == 0 && requests.rerunCalls == 0 && !vm.isActionInProgress,
            "Diagnostic read mutated/retried the task or failed to decode")
    }
    @MainActor static func testTranscriptionDiagnosticReconnectRejectsLateRead() async throws {
        let (vm, box, requests) = makeTranscriptionVM()
        let gate = ResponseGate<TranscriptionDiagnostic>()
        requests.transcriptionDiagnosticHandler = { try await gate.wait() }
        let pending = Task { await vm.loadTranscriptionDiagnostic() }
        try await waitUntil { requests.transcriptionDiagnosticCalls == 1 }
        box.client = SidecarClient(requests: requests)
        await gate.release(.success(transcriptionFixture())); await pending.value
        try check(vm.transcriptionDiagnostic == nil && vm.transcriptionRecoveryError == nil, "Late diagnostic crossed service connection")
    }
    @MainActor static func testClosedTranscriptionDiagnosticRejectsLateRead() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        let gate = ResponseGate<TranscriptionDiagnostic>()
        requests.transcriptionDiagnosticHandler = { try await gate.wait() }
        let pending = Task { await vm.loadTranscriptionDiagnostic() }
        try await waitUntil { requests.transcriptionDiagnosticCalls == 1 }
        vm.invalidateTranscriptionDiagnostic()
        await gate.release(.success(transcriptionFixture())); await pending.value
        try check(vm.transcriptionDiagnostic == nil, "Closed recovery installed a late diagnostic")
    }
    @MainActor static func testTranscriptionDiagnosticRejectsChangedTaskState() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        let gate = ResponseGate<TranscriptionDiagnostic>()
        requests.transcriptionDiagnosticHandler = { try await gate.wait() }
        let pending = Task { await vm.loadTranscriptionDiagnostic() }
        try await waitUntil { requests.transcriptionDiagnosticCalls == 1 }
        requests.jobHandler = { status(.running) }
        vm.startStreaming()
        try await waitUntil { vm.status.state == .running }
        await gate.release(.success(transcriptionFixture())); await pending.value
        try check(vm.transcriptionDiagnostic == nil, "Running task accepted stale failed-task diagnostic")
        vm.stopStreaming()
    }
    @MainActor static func testTailRecoveryRequiresConsentTokenAndIdleFiles() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        var releases = 0
        let token = transcriptionFixture().diagnosticToken!
        let withoutConsent = await vm.confirmSourceAudioTail(diagnosticToken: token, confirmedNonSpeech: false,
            releasingPlayback: { releases += 1; return true })
        let wrongToken = await vm.confirmSourceAudioTail(diagnosticToken: String(repeating: "c", count: 64), confirmedNonSpeech: true,
            releasingPlayback: { releases += 1; return true })
        vm.fileOperation = .exporting
        let busy = await vm.confirmSourceAudioTail(diagnosticToken: token, confirmedNonSpeech: true,
            releasingPlayback: { releases += 1; return true })
        try check(!withoutConsent && !wrongToken && !busy && releases == 0 && requests.tailConfirmationCalls == 0,
                  "Missing consent, stale token or file operation permitted tail mutation")
    }
    @MainActor static func testTailRecoveryReleaseFailureDoesNotPost() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        let accepted = await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { false })
        try check(!accepted && requests.tailConfirmationCalls == 0 && vm.transcriptionRecoveryError != nil,
                  "Lease release failure posted mutation or lost its error")
    }
    @MainActor static func testTailRecoveryPendingReleaseBlocksDuplicates() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        let gate = ResponseGate<Bool>(); var releasing = false
        let pending = Task { await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { releasing = true; return (try? await gate.wait()) ?? false }) }
        try await waitUntil { releasing }
        let duplicate = await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { true })
        await vm.loadTranscriptionDiagnostic()
        try check(!duplicate && requests.tailConfirmationCalls == 0 && requests.transcriptionDiagnosticCalls == 1,
                  "Suspended release permitted duplicate mutation/read")
        await gate.release(.success(false)); _ = await pending.value
    }
    @MainActor static func testTailRecoveryReleaseReconnectCannotPost() async throws {
        let (vm, box, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        let accepted = await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { box.client = SidecarClient(requests: requests); return true })
        try check(!accepted && requests.tailConfirmationCalls == 0, "Connection changed while release but stale confirmation posted")
    }
    @MainActor static func testTailRecoveryClosedDuringReleaseCannotPost() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        let accepted = await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { vm.invalidateTranscriptionDiagnostic(); return true })
        try check(!accepted && requests.tailConfirmationCalls == 0, "Invalidated diagnostic posted after release")
    }
    @MainActor static func testTailRecoverySuccessReleasesAndRestartsReadStream() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        var released = false
        requests.tailConfirmationHandler = {
            try check(released, "Tail POST preceded playback release")
            requests.jobHandler = { status(.running) }
            return status(.running)
        }
        let accepted = await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { released = true; return true })
        try await waitUntil { requests.jobCalls > 0 }
        try check(accepted && vm.status.state == .running && vm.transcriptionDiagnostic == nil
            && requests.tailConfirmationTokens == [String(repeating: "a", count: 64)] && requests.rerunCalls == 0,
            "Tail success did not resume observation or used destructive rerun")
        vm.stopStreaming()
    }
    @MainActor static func testTailRecoveryServerFailureVisibleWithoutAutomaticReplay() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        requests.tailConfirmationHandler = { throw SidecarError.api(statusCode: 409, code: "TRANSCRIPTION_DIAGNOSTIC_CHANGED", message: "source changed", stage: nil) }
        let accepted = await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { true })
        try await waitUntil { requests.jobCalls > 0 }
        try check(!accepted && requests.tailConfirmationCalls == 1 && requests.rerunCalls == 0
            && vm.transcriptionRecoveryError?.contains("source changed") == true,
            "Rejected tail update was replayed or lost its visible error")
        vm.stopStreaming()
    }
    @MainActor static func testTailRecoveryRejectsAnotherJobResponse() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        requests.tailConfirmationHandler = {
            var changed = status(.running); changed.jobId = "different-job"; return changed
        }
        let accepted = await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { true })
        try check(!accepted && vm.status.jobId == "fixture" && vm.transcriptionRecoveryError?.contains("任务标识不匹配") == true,
                  "Tail response replaced a different task")
        vm.stopStreaming()
    }
    @MainActor static func testTailRecoveryOldConnectionCannotInstallMutationResponse() async throws {
        let (vm, box, requests) = makeTranscriptionVM()
        await vm.loadTranscriptionDiagnostic()
        let gate = ResponseGate<JobStatus>()
        requests.tailConfirmationHandler = { try await gate.wait() }
        let pending = Task { await vm.confirmSourceAudioTail(diagnosticToken: transcriptionFixture().diagnosticToken!,
            confirmedNonSpeech: true, releasingPlayback: { true }) }
        try await waitUntil { requests.tailConfirmationCalls == 1 }
        box.client = SidecarClient(requests: requests)
        await gate.release(.success(status(.running)))
        let accepted = await pending.value
        try check(!accepted && vm.status.state == .failed && requests.tailConfirmationCalls == 1,
                  "Late confirmation crossed connection or resubmitted")
    }
    @MainActor static func testASRAnomalyCannotUseOrdinaryRerun() async throws {
        let (vm, _, requests) = makeTranscriptionVM()
        let accepted = await vm.rerun(from: .transcribe)
        try check(!accepted && requests.rerunCalls == 0, "ASR anomaly allowed destructive ordinary retry")
    }
    static func checkpointReport(_ revision: String = "a") -> ReviewCheckpointStatus {
        ReviewCheckpointStatus(schemaVersion: 1, state: "awaiting_review", enabled: true, available: true,
            revision: String(repeating: revision, count: 64), revisionNumber: 1, approved: false, canContinue: true)
    }

    static func sourceWaitingStatus() -> JobStatus {
        var value = status(.awaitingReview)
        value.reviewCheckpointKind = .source
        value.stages["translate"] = .pending
        return value
    }
    @MainActor static func sourceCheckpointVM(_ requests: MockRequests, root: URL) -> (JobViewModel, ClientBox, SourceReviewDraftStore) {
        let box = ClientBox(SidecarClient(requests: requests))
        let drafts = SourceReviewDraftStore(directory: root)
        let vm = JobViewModel(status: sourceWaitingStatus(), sourceCheckpointDrafts: drafts, clientProvider: { box.client })
        return (vm, box, drafts)
    }
    @MainActor static func testSourceCheckpointReadNeverLoadsTranslation(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let (vm, _, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-read"))
        await vm.refreshReview(); await vm.loadSourceReviewCheckpoint()
        try check(vm.canConfirmSourceReviewCheckpoint && requests.sourceCheckpointReads == 1 && requests.sourceReads == 1
            && requests.reviewCalls == 0 && requests.sourceCheckpointPosts == 0 && !vm.canConfirmReviewCheckpoint,
            "Source pause loaded target text or submitted without consent")
    }
    @MainActor static func testSourceCheckpointRequiresConsentAndMatchingToken(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let (vm, _, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-intent"))
        await vm.loadSourceReviewCheckpoint()
        let token = sourceCheckpointFixture().token!
        try check(!(await vm.confirmSourceReviewCheckpoint(baseToken: token, confirmed: false, releasingPlayback: { true })), "Missing source consent accepted")
        try check(!(await vm.confirmSourceReviewCheckpoint(baseToken: String(repeating: "b", count: 64), confirmed: true, releasingPlayback: { true })), "Different source token accepted")
        vm.fileOperation = .sourceReviewing
        try check(!(await vm.confirmSourceReviewCheckpoint(baseToken: token, confirmed: true, releasingPlayback: { true })) && requests.sourceCheckpointPosts == 0,
            "Open source editor was bypassed")
    }
    @MainActor static func testSourceCheckpointDirtyDraftBlocksPOST(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let (vm, _, drafts) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-draft"))
        await vm.loadSourceReviewCheckpoint()
        var editor = SourceReviewEditorState(); try editor.install(sourceReviewFixture()); editor.update(id: 1, text: "unsubmitted")
        let draft = editor.draft(identity: vm.status.jobDir + "\u{1f}" + vm.id + "\u{1f}source")!
        try await drafts.save(draft)
        var released = false
        let accepted = await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { released = true; return true })
        try check(!accepted && !released && requests.sourceCheckpointPosts == 0 && vm.sourceCheckpointError?.contains("未提交") == true,
            "Unsubmitted source draft started translation")
    }
    @MainActor static func testSourceCheckpointReleaseFailureBlocksPOST(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let (vm, _, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-release"))
        await vm.loadSourceReviewCheckpoint()
        let accepted = await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { false })
        try check(!accepted && requests.sourceCheckpointPosts == 0 && vm.sourceCheckpointError?.contains("无法释放") == true, "Source confirmation ignored playback release failure")
    }
    @MainActor static func testSourceCheckpointRechecksSavedSource(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let (vm, _, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-changed-source"))
        await vm.loadSourceReviewCheckpoint()
        requests.sourceReadHandler = { sourceReviewFixture("corrected", revision: "b") }
        let accepted = await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { true })
        try check(!accepted && requests.sourceCheckpointPosts == 0 && !vm.canConfirmSourceReviewCheckpoint, "Changed saved source used stale consent")
    }
    @MainActor static func testSourceCheckpointRechecksGlossaryConfigToken(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let (vm, _, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-changed-token"))
        await vm.loadSourceReviewCheckpoint()
        requests.sourceCheckpointHandler = { sourceCheckpointFixture(token: "b") }
        let accepted = await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { true })
        try check(!accepted && requests.sourceCheckpointPosts == 0 && vm.sourceCheckpointError?.contains("术语") == true, "Changed glossary/config token started translation")
    }
    @MainActor static func testSourceCheckpointPendingReleaseBlocksDuplicate(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        requests.sourceCheckpointConfirmHandler = { status(.running) }; requests.jobHandler = { status(.running) }
        let (vm, _, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-duplicate"))
        await vm.loadSourceReviewCheckpoint()
        let gate = ResponseGate<Bool>()
        let action = Task { await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { try! await gate.wait() }) }
        try await waitUntil { vm.isActionInProgress && requests.sourceReads == 2 }
        try check(!(await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { true })) && requests.sourceCheckpointPosts == 0,
            "Concurrent source confirmation submitted")
        await gate.release(.success(true))
        try check(await action.value, "Explicit source confirmation did not submit")
        vm.stopStreaming()
        try check(requests.sourceCheckpointPosts == 1 && requests.sourceCheckpointTokens == [sourceCheckpointFixture().token!], "Source confirmation replayed or used different token")
    }
    @MainActor static func testSourceCheckpointReconnectBeforeReleaseCannotPOST(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let (vm, box, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-reconnect"))
        await vm.loadSourceReviewCheckpoint()
        let gate = ResponseGate<Bool>()
        let action = Task { await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { try! await gate.wait() }) }
        try await waitUntil { vm.isActionInProgress && requests.sourceReads == 2 }
        box.client = SidecarClient(requests: requests)
        await gate.release(.success(true))
        try check(!(await action.value) && requests.sourceCheckpointPosts == 0, "Old connection submitted source confirmation")
    }
    @MainActor static func testSourceCheckpointLostResponseOnlyReconciles(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        requests.sourceCheckpointConfirmHandler = { throw URLError(.networkConnectionLost) }
        let (vm, _, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-lost"))
        await vm.loadSourceReviewCheckpoint()
        let accepted = await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { true })
        try await waitUntil { requests.sourceCheckpointReads >= 3 }
        vm.stopStreaming()
        try check(!accepted && requests.sourceCheckpointPosts == 1 && requests.jobCalls > 0 && requests.reviewCalls == 0, "Lost source confirmation was replayed or loaded translation")
    }
    @MainActor static func testSourceCheckpointOldResponseCannotInstall(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let gate = ResponseGate<JobStatus>(); requests.sourceCheckpointConfirmHandler = { try await gate.wait() }
        let (vm, box, _) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-old-response"))
        await vm.loadSourceReviewCheckpoint()
        let action = Task { await vm.confirmSourceReviewCheckpoint(baseToken: sourceCheckpointFixture().token!, confirmed: true, releasingPlayback: { true }) }
        try await waitUntil { requests.sourceCheckpointPosts == 1 }
        box.client = SidecarClient(requests: requests)
        await gate.release(.success(status(.running)))
        try check(!(await action.value) && vm.isAwaitingSourceReview && !vm.canConfirmSourceReviewCheckpoint, "Old source confirmation response installed")
    }
    @MainActor static func testSourceCheckpointEditorCannotBypassConfirmation(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document())
        let (vm, _, drafts) = sourceCheckpointVM(requests, root: root.appendingPathComponent("source-checkpoint-editor"))
        let workspace = SourceReviewWorkspaceModel(job: vm, drafts: drafts, releasePlayback: { true })
        await workspace.activate()
        try check(!(await workspace.retranslate()) && requests.sourcePosts == 0 && requests.sourceCheckpointPosts == 0, "Source editor bypassed confirmation")
        await workspace.deactivate()
    }
    @MainActor static func testTranslationCheckpointCannotUseSourceConfirmation(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        let box = ClientBox(SidecarClient(requests: requests))
        let vm = JobViewModel(status: status(.awaitingReview), sourceCheckpointDrafts: SourceReviewDraftStore(directory: root.appendingPathComponent("source-checkpoint-target")), clientProvider: { box.client })
        await vm.loadSourceReviewCheckpoint()
        try check(!vm.canConfirmSourceReviewCheckpoint && requests.sourceCheckpointReads == 0 && requests.sourceReads == 0, "Target checkpoint exposed source approval")
    }
    @MainActor static func checkpointVM(_ requests: MockRequests, root: URL) -> (JobViewModel, ClientBox, ReviewDraftStore) {
        let box = ClientBox(SidecarClient(requests: requests))
        let drafts = ReviewDraftStore(directory: root)
        let vm = JobViewModel(status: status(.awaitingReview), checkpointDrafts: drafts, clientProvider: { box.client })
        return (vm, box, drafts)
    }
    @MainActor static func testCheckpointReadDoesNotConfirm(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        let (vm, _, _) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-read"))
        _ = try await vm.loadReview(); await vm.loadReviewCheckpoint()
        try check(requests.checkpointReads == 1 && requests.checkpointPosts == 0 && vm.canConfirmReviewCheckpoint,
                  "Reading checkpoint must not submit a confirmation")
    }
    @MainActor static func testCheckpointRequiresConsentRevisionAndIdleFiles(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        let (vm, _, _) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-intent"))
        _ = try await vm.loadReview(); await vm.loadReviewCheckpoint()
        var released = 0
        let release: @MainActor () async -> Bool = { released += 1; return true }
        try check(!(await vm.confirmReviewCheckpoint(baseRevision: String(repeating: "a", count: 64), confirmed: false, releasingPlayback: release)), "Missing consent accepted")
        try check(!(await vm.confirmReviewCheckpoint(baseRevision: String(repeating: "b", count: 64), confirmed: true, releasingPlayback: release)), "Wrong saved revision accepted")
        vm.fileOperation = .reviewing
        try check(!(await vm.confirmReviewCheckpoint(baseRevision: String(repeating: "a", count: 64), confirmed: true, releasingPlayback: release)), "An open editor was bypassed")
        try check(requests.checkpointPosts == 0 && released == 0, "Rejected intent reached a mutation boundary")
    }
    @MainActor static func testCheckpointUnsavedDraftBlocksConfirmation(_ root: URL) async throws {
        let doc = document()
        let requests = MockRequests(status: status(.awaitingReview), document: doc)
        let (vm, _, drafts) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-draft"))
        _ = try await vm.loadReview(); await vm.loadReviewCheckpoint()
        var editing = ReviewEditorState(); try editing.install(doc); editing.update(id: 1, text: "未提交")
        guard let draft = editing.draft(identity: vm.status.jobDir + "\u{1f}" + vm.id) else {
            throw RegressionFailure.failed("Synthetic pending draft was not created")
        }
        try await drafts.save(draft)
        let accepted = await vm.confirmReviewCheckpoint(baseRevision: doc.revision, confirmed: true, releasingPlayback: { true })
        try check(!accepted && requests.checkpointPosts == 0 && vm.reviewCheckpointError?.contains("未提交") == true,
                  "Unsubmitted draft started dubbing")
    }
    @MainActor static func testCheckpointReleaseFailureBlocksConfirmation(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        let (vm, _, _) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-release"))
        _ = try await vm.loadReview(); await vm.loadReviewCheckpoint()
        let accepted = await vm.confirmReviewCheckpoint(baseRevision: document().revision, confirmed: true, releasingPlayback: { false })
        try check(!accepted && requests.checkpointPosts == 0 && vm.reviewCheckpointError?.contains("无法释放") == true,
                  "Failed media release started dubbing")
    }
    @MainActor static func testCheckpointPendingReleaseBlocksDuplicate(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        requests.checkpointConfirmHandler = { status(.running) }
        requests.jobHandler = { status(.running) }
        let (vm, _, _) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-duplicate"))
        _ = try await vm.loadReview(); await vm.loadReviewCheckpoint()
        let gate = ResponseGate<Bool>()
        let action = Task { await vm.confirmReviewCheckpoint(baseRevision: document().revision, confirmed: true, releasingPlayback: { try! await gate.wait() }) }
        try await waitUntil { vm.isActionInProgress }
        let duplicate = await vm.confirmReviewCheckpoint(baseRevision: document().revision, confirmed: true, releasingPlayback: { true })
        try check(!duplicate && requests.checkpointPosts == 0, "Concurrent confirmation reached the server")
        await gate.release(.success(true)); let accepted = await action.value
        vm.stopStreaming()
        try check(accepted && requests.checkpointPosts == 1 && requests.checkpointRevisions == [document().revision], "Explicit confirmation did not submit exactly one saved revision")
    }
    @MainActor static func testCheckpointReleaseReconnectCannotPost(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        let (vm, box, _) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-reconnect"))
        _ = try await vm.loadReview(); await vm.loadReviewCheckpoint()
        let gate = ResponseGate<Bool>()
        let action = Task { await vm.confirmReviewCheckpoint(baseRevision: document().revision, confirmed: true, releasingPlayback: { try! await gate.wait() }) }
        try await waitUntil { vm.isActionInProgress }
        box.client = SidecarClient(requests: MockRequests(status: status(.awaitingReview), document: document()))
        await gate.release(.success(true))
        try check(!(await action.value) && requests.checkpointPosts == 0, "Old connection posted after suspended playback release")
    }
    @MainActor static func testCheckpointLostResponseOnlyReconciles(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        requests.checkpointConfirmHandler = { throw URLError(.networkConnectionLost) }
        let (vm, _, _) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-lost"))
        _ = try await vm.loadReview(); await vm.loadReviewCheckpoint()
        let accepted = await vm.confirmReviewCheckpoint(baseRevision: document().revision, confirmed: true, releasingPlayback: { true })
        try await waitUntil { requests.checkpointReads >= 2 }
        vm.stopStreaming()
        try check(!accepted && requests.checkpointPosts == 1 && requests.jobCalls > 0,
                  "Lost confirmation response was automatically replayed")
    }
    @MainActor static func testCheckpointReadStreamIsIdleWithoutDoneNotification(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        let (vm, _, _) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-stream"))
        vm.reconcile(status(.running))
        vm.stopStreaming()
        requests.events = [.job(state: .awaitingReview, outputs: nil)]
        requests.jobHandler = { requests.jobCalls < 3 ? status(.running) : status(.awaitingReview) }
        var terminalCalls = 0; vm.onTerminalState = { _ in terminalCalls += 1 }
        vm.startStreaming()
        try await waitUntil { requests.checkpointReads == 1 }
        vm.stopStreaming()
        try check(vm.status.state == .awaitingReview && vm.reviewDocument != nil && terminalCalls == 0
                  && requests.checkpointPosts == 0, "Idle review checkpoint became a completed job or started TTS")
    }
    @MainActor static func testCheckpointOldConnectionCannotInstallMutationResponse(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        let gate = ResponseGate<JobStatus>()
        requests.checkpointConfirmHandler = { try await gate.wait() }
        let (vm, box, _) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-response-reconnect"))
        _ = try await vm.loadReview(); await vm.loadReviewCheckpoint()
        let action = Task { await vm.confirmReviewCheckpoint(baseRevision: document().revision, confirmed: true, releasingPlayback: { true }) }
        try await waitUntil { requests.checkpointPosts == 1 }
        box.client = SidecarClient(requests: MockRequests(status: status(.awaitingReview), document: document()))
        await gate.release(.success(status(.running)))
        try check(!(await action.value) && vm.status.state == .awaitingReview && !vm.canConfirmReviewCheckpoint,
                  "Old connection response overwrote the waiting task or re-enabled stale approval")
    }
    @MainActor static func testCheckpointSaveAndEditorCannotImplicitlyGenerate(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: document())
        requests.saveHandler = { _ in document("已校订", revision: "b") }
        requests.checkpointHandler = { checkpointReport("b") }
        let (vm, _, drafts) = checkpointVM(requests, root: root.appendingPathComponent("checkpoint-editor"))
        let workspace = ReviewWorkspaceModel(job: vm, drafts: drafts)
        await workspace.activate(); workspace.update(id: 1, text: "已校订")
        try check(await workspace.save(), "Waiting checkpoint could not save a normal CAS revision")
        let generated = await workspace.regenerate(saveFirst: false)
        try check(!generated && requests.rerunCalls == 0 && requests.checkpointPosts == 0
                  && vm.reviewCheckpointStatus?.revision == String(repeating: "b", count: 64),
                  "Saving/editor action silently started checkpoint dubbing")
        await workspace.deactivate()
    }
    static let durationAssessment = ReviewDurationAssessment(schema: 1, availableSeconds: 1, estimatedSeconds: 1.6,
        basis: "estimated", risk: "over", suggestion: "精简重复表达。")
    static func durationResponse(original: String = "已保存") -> ReviewDurationSuggestions {
        .init(revision: String(repeating: "a", count: 64), candidates: [.init(segmentID: 1, originalText: original,
            textZH: "短译", assessment: durationAssessment, issues: ["请核对原意。"])])
    }
    @MainActor static func durationWorkspace(_ root: URL, _ name: String) async -> (ReviewWorkspaceModel, MockRequests, ClientBox) {
        let baseline = document()
        let row = ReviewSegment(id: 1, start: 0, end: 1, text: "source", textZH: "已保存", speaker: nil,
            renderedTextZH: nil, durationReview: durationAssessment)
        let doc = ReviewDocument(schemaVersion: 1, revision: baseline.revision, revisionNumber: 1, segments: [row],
            sourceMedia: nil, result: baseline.result)
        let requests = MockRequests(status: status(.awaitingReview), document: doc)
        requests.durationHandler = { _ in durationResponse() }
        let (vm, box) = makeVM(requests, state: .awaitingReview)
        let workspace = ReviewWorkspaceModel(job: vm, drafts: ReviewDraftStore(directory: root.appendingPathComponent(name)))
        await workspace.activate()
        return (workspace, requests, box)
    }
    @MainActor static func testDurationCandidateRequiresExplicitAdoptionAndSave(_ root: URL) async throws {
        let (workspace, requests, _) = await durationWorkspace(root, "duration-adopt")
        let gate = ResponseGate<Bool>()
        workspace.mediaPlayer.release = { try! await gate.wait() }
        let fetching = Task { await workspace.suggestDuration(id: 1) }
        try await waitUntil { workspace.mediaPlayer.releaseCalls == 1 }
        await workspace.suggestDuration(id: 1)
        try check(requests.durationRequests.isEmpty, "posted twice or before releasing playback")
        await gate.release(.success(true)); await fetching.value
        try check(requests.durationRequests.count == 1 && workspace.candidate(for: 1)?.originalText == "已保存"
            && !workspace.state.isDirty, "suggestion overwrote saved text or failed to preview")
        workspace.adoptDurationCandidate(id: 1)
        try check(workspace.candidate(for: 1) == nil && workspace.state.dirtySegmentIDs == [1]
            && workspace.state.document?.segments.first?.textZH == "已保存" && requests.saveCalls == 0
            && requests.rerunCalls == 0 && requests.checkpointPosts == 0, "adoption bypassed draft or checkpoint")
        requests.saveHandler = { request in
            try check(request.baseRevision == String(repeating: "a", count: 64) && request.edits == [.init(id: 1, textZH: "短译")],
                      "adopted draft did not use normal revision CAS")
            return document("短译", revision: "b")
        }
        workspace.mediaPlayer.release = { true }
        let saved = await workspace.save()
        try check(saved && !workspace.state.isDirty && requests.saveCalls == 1 && requests.checkpointPosts == 0, "explicit save failed")
        await workspace.deactivate()
    }
    @MainActor static func testDurationEditRejectsLateCandidate(_ root: URL) async throws {
        let (workspace, requests, _) = await durationWorkspace(root, "duration-edited")
        let gate = ResponseGate<ReviewDurationSuggestions>()
        requests.durationHandler = { _ in try await gate.wait() }
        let fetching = Task { await workspace.suggestDuration(id: 1) }
        try await waitUntil { requests.durationRequests.count == 1 }
        workspace.update(id: 1, text: "先改再撤销")
        workspace.update(id: 1, text: "已保存")
        await gate.release(.success(durationResponse())); await fetching.value
        try check(workspace.candidate(for: 1) == nil && requests.saveCalls == 0, "late candidate survived a draft edit")
        await workspace.deactivate()
    }
    @MainActor static func testDurationReconnectRejectsCandidate(_ root: URL) async throws {
        let (workspace, requests, box) = await durationWorkspace(root, "duration-reconnect")
        await workspace.suggestDuration(id: 1)
        box.client = SidecarClient(requests: requests)
        workspace.adoptDurationCandidate(id: 1)
        try check(workspace.candidate(for: 1) == nil && !workspace.state.isDirty && !workspace.canSuggestDuration(id: 1),
                  "an old connection's candidate was adopted")
        await workspace.deactivate()
    }
    @MainActor static func testDurationClosedWorkspaceRejectsLateResponse(_ root: URL) async throws {
        let (workspace, requests, _) = await durationWorkspace(root, "duration-closed")
        let gate = ResponseGate<ReviewDurationSuggestions>()
        requests.durationHandler = { _ in try await gate.wait() }
        let fetching = Task { await workspace.suggestDuration(id: 1) }
        try await waitUntil { requests.durationRequests.count == 1 }
        await workspace.deactivate(); await workspace.activate()
        await gate.release(.success(durationResponse())); await fetching.value
        try check(workspace.candidate(for: 1) == nil && !workspace.state.isDirty && requests.durationRequests.count == 1,
                  "late response from a closed review session was shown")
        await workspace.deactivate()
    }
    @MainActor static func testDurationRejectsDifferentSavedChinese(_ root: URL) async throws {
        let (workspace, requests, _) = await durationWorkspace(root, "duration-original")
        requests.durationHandler = { _ in durationResponse(original: "另一版") }
        await workspace.suggestDuration(id: 1)
        try check(workspace.candidate(for: 1) == nil && workspace.notice != nil && !workspace.state.isDirty,
                  "candidate for different baseline text accepted")
        await workspace.deactivate()
    }
    static func twoSegmentDocument(first: String = "第一句", second: String = "第二句", revision: String = "a") -> ReviewDocument {
        let original = document(first, revision: revision)
        return ReviewDocument(schemaVersion: 1, revision: original.revision, revisionNumber: 1,
            segments: [original.segments[0], ReviewSegment(id: 2, start: 1, end: 2,
                text: "second source", textZH: second, speaker: nil, renderedTextZH: nil)],
            sourceMedia: nil, result: original.result)
    }
    @MainActor static func testSingleSegmentSavesOnlyItsChangedTextThenUsesIncrementalRerun(_ root: URL) async throws {
        let original = twoSegmentDocument()
        let requests = MockRequests(status: status(.done), document: original)
        requests.saveHandler = { request in
            try check(request.baseRevision == original.revision
                      && request.edits == [ReviewEdit(id: 1, textZH: "第一句已校订"), ReviewEdit(id: 2, textZH: "第二句")],
                      "Single-sentence CAS silently submitted another sentence's draft")
            return twoSegmentDocument(first: "第一句已校订", revision: "b")
        }
        requests.rerunHandler = { status(.running) }; requests.jobHandler = { status(.running) }
        let (vm, _) = makeVM(requests)
        let workspace = ReviewWorkspaceModel(job: vm, drafts: ReviewDraftStore(directory: root.appendingPathComponent("single-only-edit")))
        await workspace.activate(); workspace.update(id: 1, text: "第一句已校订")
        try check(workspace.singleSegmentBlockReason(id: 1) == nil && workspace.state.dirtySegmentIDs == [1],
                  "An isolated target edit was not available for incremental regeneration")
        let accepted = await workspace.regenerateSegment(id: 1)
        vm.stopStreaming()
        try check(accepted && requests.saveCalls == 1 && requests.rerunStages == [.synthesize]
                  && requests.rerunUnknownFlags == [false] && requests.checkpointPosts == 0,
                  "Single-sentence entry did not use ordinary CAS/incremental synthesis rerun")
        await workspace.deactivate()
    }
    @MainActor static func testSingleSegmentRejectsMixedUnsavedDrafts(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: twoSegmentDocument())
        let (vm, _) = makeVM(requests)
        let workspace = ReviewWorkspaceModel(job: vm, drafts: ReviewDraftStore(directory: root.appendingPathComponent("single-mixed-edits")))
        await workspace.activate(); workspace.update(id: 1, text: "第一处未保存"); workspace.update(id: 2, text: "第二处未保存")
        let accepted = await workspace.regenerateSegment(id: 1)
        try check(!accepted && requests.saveCalls == 0 && requests.rerunCalls == 0
                  && workspace.state.dirtySegmentIDs == [1, 2]
                  && workspace.notice?.contains("其他句还有未保存") == true,
                  "Single-sentence entry committed unrelated unsaved drafts")
        await workspace.deactivate()
    }
    @MainActor static func testSingleSegmentRejectsConflictsElsewhere(_ root: URL) async throws {
        let original = twoSegmentDocument()
        let requests = MockRequests(status: status(.done), document: original)
        let (vm, _) = makeVM(requests)
        let drafts = ReviewDraftStore(directory: root.appendingPathComponent("single-other-conflict"))
        let identity = vm.status.jobDir + "\u{1f}" + vm.id
        try await drafts.save(ReviewDraft(schemaVersion: 1, identity: identity, baseRevision: original.revision,
            baseline: original.segments, edits: original.edits, unresolvedIDs: [2], savedAt: Date()))
        let workspace = ReviewWorkspaceModel(job: vm, drafts: drafts)
        await workspace.activate(); workspace.update(id: 1, text: "仅改第一句")
        let accepted = await workspace.regenerateSegment(id: 1)
        try check(!accepted && workspace.state.conflicts == [2] && requests.saveCalls == 0
                  && requests.rerunCalls == 0 && workspace.notice?.contains("冲突") == true,
                  "Single-sentence entry bypassed another sentence's unresolved conflict")
        await workspace.deactivate()
    }
    @MainActor static func testSingleSegmentAwaitingReviewCannotSaveOrBypassConfirmation(_ root: URL) async throws {
        let requests = MockRequests(status: status(.awaitingReview), document: twoSegmentDocument())
        let (vm, _, drafts) = checkpointVM(requests, root: root.appendingPathComponent("single-awaiting-review"))
        let workspace = ReviewWorkspaceModel(job: vm, drafts: drafts)
        await workspace.activate(); workspace.update(id: 1, text: "等待确认的第一句")
        let accepted = await workspace.regenerateSegment(id: 1)
        try check(!accepted && requests.saveCalls == 0 && requests.rerunCalls == 0 && requests.checkpointPosts == 0
                  && workspace.state.isDirty && workspace.notice?.contains("任务详情确认") == true,
                  "Single-sentence entry implicitly saved or bypassed awaiting-review confirmation")
        await workspace.deactivate()
    }
    @MainActor static func testSingleSegmentUnchangedUsesNormalRerunWithoutSaveOrForcedInference(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: twoSegmentDocument())
        requests.rerunHandler = { status(.running) }; requests.jobHandler = { status(.running) }
        let (vm, _) = makeVM(requests)
        let workspace = ReviewWorkspaceModel(job: vm, drafts: ReviewDraftStore(directory: root.appendingPathComponent("single-saved-text")))
        await workspace.activate()
        let accepted = await workspace.regenerateSegment(id: 2)
        vm.stopStreaming()
        try check(accepted && requests.saveCalls == 0 && requests.rerunStages == [.synthesize]
                  && requests.rerunUnknownFlags == [false] && requests.checkpointPosts == 0,
                  "Saved sentence action rewrote the document or introduced a forced inference path")
        await workspace.deactivate()
    }
    @MainActor static func referenceWorkspace(_ root: URL, _ name: String, release: @escaping @MainActor () async -> Bool = { true }, releasePreview: (@MainActor () async -> Bool)? = nil) async throws -> (ReferenceSettingsModel, MockRequests, JobViewModel, ClientBox) {
        let requests = MockRequests(status: status(.done), document: document())
        let (vm, box) = makeVM(requests)
        let model = ReferenceSettingsModel(job: vm, releasePlayback: release, previewRoot: root, releasePreviewPlayback: releasePreview)
        let input = root.appendingPathComponent(name + ".wav"); try Data([1, 2, 3, 4]).write(to: input)
        await model.activate(); model.path = input.path; model.startFrame = 24000; model.endFrame = 72000; model.text = "selected words"
        await model.inspection.inspect(source: input.path, startFrame: 24000, endFrame: 72000, client: box.client,
            connectionIdentity: { box.client?.connectionID })
        model.selectionToken = model.inspection.state.report?.selection.token
        return (model, requests, vm, box)
    }
    @MainActor static func processingWorkspace(_ root: URL, _ name: String, release: @escaping @MainActor () async -> Bool = { true }, releasePreview: (@MainActor () async -> Bool)? = nil) async throws -> (ReferenceSettingsModel, MockRequests, JobViewModel, ClientBox) {
        let result = try await referenceWorkspace(root, name, release: release, releasePreview: releasePreview)
        result.0.recipe = ReferenceProcessingRecipe(normalizePeak: true)
        return result
    }
    @MainActor static func testProcessingPreviewIsIndependentAndCancelDoesNotCommit(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-cancel")
        let ready = await model.generatePreview()
        guard let files = model.previewFiles else { throw RegressionFailure.failed("no independent preview files") }
        try check(ready && files.isCurrent && files.directory.deletingLastPathComponent() == root && model.canSaveProcessing, "preview not verified or isolated")
        await model.discardProcessingPreview()
        try check(!FileManager.default.fileExists(atPath: files.directory.path) && requests.processingPreviews == 1
            && requests.processingSaves == 0 && requests.referenceSaves == 0 && requests.rerunCalls == 0, "preview cancel mutated task or leaked released copies")
        model.deactivate()
    }
    @MainActor static func testProcessingCorruptSHAIsNeverPublished(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-sha")
        requests.processingPreviewHandler = { request in
            let good = processingPreviewFixture(request)
            var json = try JSONSerialization.jsonObject(with: JSONEncoder().encode(good)) as! [String: Any]
            var audio = json["processed"] as! [String: Any]; audio["wav_sha256"] = String(repeating: "0", count: 64); json["processed"] = audio
            return try JSONDecoder().decode(ReferenceProcessingPreview.self, from: JSONSerialization.data(withJSONObject: json))
        }
        let ready = await model.generatePreview()
        try check(!ready && model.previewFiles == nil && model.preview == nil && requests.processingSaves == 0, "corrupt audio SHA published")
        model.deactivate()
    }
    @MainActor static func testProcessingChangedRecipeRejectsLatePreview(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-late-recipe")
        let gate = ResponseGate<ReferenceProcessingPreview>(); var sent: ReferenceProcessingRequest?
        requests.processingPreviewHandler = { sent = $0; return try await gate.wait() }
        let work = Task { await model.generatePreview() }; try await waitUntil { requests.processingPreviews == 1 && sent != nil }
        model.recipe.trimEdges = true
        await gate.release(.success(processingPreviewFixture(sent!))); let ready = await work.value
        try check(!ready && model.preview == nil && model.previewFiles == nil && requests.processingSaves == 0, "late recipe response installed")
        model.deactivate()
    }
    @MainActor static func testProcessingCloseRejectsLatePreview(_ root: URL) async throws {
        let (model, requests, vm, _) = try await processingWorkspace(root, "processing-late-close")
        let gate = ResponseGate<ReferenceProcessingPreview>(); var sent: ReferenceProcessingRequest?
        requests.processingPreviewHandler = { sent = $0; return try await gate.wait() }
        let work = Task { await model.generatePreview() }; try await waitUntil { requests.processingPreviews == 1 && sent != nil }
        model.deactivate(); await gate.release(.success(processingPreviewFixture(sent!))); let ready = await work.value
        try check(!ready && model.previewFiles == nil && vm.fileOperation == nil && requests.processingSaves == 0, "closed preview revived")
    }
    @MainActor static func testProcessingReconnectRejectsLatePreview(_ root: URL) async throws {
        let (model, requests, _, box) = try await processingWorkspace(root, "processing-late-connect")
        let gate = ResponseGate<ReferenceProcessingPreview>(); var sent: ReferenceProcessingRequest?
        requests.processingPreviewHandler = { sent = $0; return try await gate.wait() }
        let work = Task { await model.generatePreview() }; try await waitUntil { requests.processingPreviews == 1 && sent != nil }
        box.client = SidecarClient(requests: requests); model.connectionChanged()
        await gate.release(.success(processingPreviewFixture(sent!))); let ready = await work.value
        try check(!ready && model.previewFiles == nil && model.needsRefresh && requests.processingSaves == 0, "reconnected preview installed")
        model.deactivate()
    }
    @MainActor static func testProcessingSaveWaitsForReleaseAndPostsOnce(_ root: URL) async throws {
        let gate = ResponseGate<Bool>(); var releases = 0
        let (model, requests, vm, _) = try await processingWorkspace(root, "processing-save", release: { releases += 1; return releases == 1 ? (try? await gate.wait()) ?? false : true })
        let ready = await model.generatePreview(); try check(ready, "preview missing")
        let files = model.previewFiles!
        requests.processingSaveHandler = { request in
            try check(request.previewToken == String(repeating: "f", count: 64) && request.recipe.normalizePeak
                && !FileManager.default.fileExists(atPath: files.directory.path), "posted before release/cleanup or lost candidate token")
            return processingSettingsFixture(processingPreviewFixture(request))
        }
        let work = Task { await model.saveProcessing() }; try await waitUntil { releases == 1 }
        let duplicate = await model.saveProcessing()
        try check(!duplicate && requests.processingSaves == 0, "duplicate save or post before release")
        await gate.release(.success(true)); let saved = await work.value
        try check(saved && requests.processingSaves == 1 && requests.referenceSaves == 0 && requests.rerunCalls == 0
            && model.settings?.processing != nil && vm.referenceSettingsEpoch == 1, "processing save inferred or failed")
        model.deactivate()
    }
    @MainActor static func testProcessingReleaseFailurePreservesCopies(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-release-fail", release: { false })
        let ready = await model.generatePreview(); try check(ready, "preview missing")
        let files = model.previewFiles!; let saved = await model.saveProcessing()
        try check(!saved && requests.processingSaves == 0 && files.isCurrent && model.needsRefresh, "release failure posted or removed copies")
        await model.discardProcessingPreview()
        try check(FileManager.default.fileExists(atPath: files.directory.path), "failed release cleanup deleted owned directory")
        model.deactivate()
    }
    @MainActor static func testProcessingLostSaveOnlyReadsAndReconciles(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-lost-save")
        let ready = await model.generatePreview(); try check(ready, "preview missing")
        let savedSettings = processingSettingsFixture(model.preview!)
        requests.processingSaveHandler = { _ in throw URLError(.networkConnectionLost) }
        let first = await model.saveProcessing(); let duplicate = await model.saveProcessing()
        try check(!first && !duplicate && model.needsRefresh && requests.processingSaves == 1, "lost save replayed")
        requests.referenceReadHandler = { savedSettings }; await model.reload()
        try check(requests.processingSaves == 1 && requests.referenceReads == 2 && model.canUndoProcessing && !model.needsRefresh
            && model.error?.contains("已只读核对") == true, "lost save was not readonly reconciled")
        model.deactivate()
    }
    @MainActor static func testProcessingUndoIsExplicitAndRestoresPreservedOriginal(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-undo")
        let request = ReferenceProcessingRequest(reference: .init(expectedToken: referenceSettingsFixture().token, source: model.path!, startFrame: 24000,
            endFrame: 72000, text: nil, selectionToken: referenceInspectionFixture().selection.token), recipe: model.recipe)
        let saved = processingSettingsFixture(processingPreviewFixture(request)); requests.referenceReadHandler = { saved }; await model.reload()
        requests.processingUndoHandler = { token in try check(token == saved.token, "undo CAS omitted"); return undoneProcessingFixture(saved.processing!) }
        try check(requests.processingUndos == 0, "reload implicitly undid processing")
        let undone = await model.undoProcessing()
        try check(undone && requests.processingUndos == 1 && requests.rerunCalls == 0 && model.settings?.processing == nil
            && model.settings?.voiceRefText == nil && model.settings?.voiceRefPath == saved.processing?.original.path, "undo lost original or nullable text")
        model.deactivate()
    }
    @MainActor static func testProcessingLostUndoOnlyReadsAndReconciles(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-lost-undo")
        let ready = await model.generatePreview(); try check(ready, "preview missing")
        let saved = processingSettingsFixture(model.preview!); requests.referenceReadHandler = { saved }; await model.reload()
        requests.processingUndoHandler = { _ in throw URLError(.networkConnectionLost) }
        let first = await model.undoProcessing(); let second = await model.undoProcessing()
        try check(!first && !second && requests.processingUndos == 1 && model.needsRefresh, "lost undo reposted")
        requests.referenceReadHandler = { undoneProcessingFixture(saved.processing!) }; await model.reload()
        try check(requests.processingUndos == 1 && model.settings?.processing == nil && model.error?.contains("已只读核对") == true, "undo not readonly reconciled")
        model.deactivate()
    }
    @MainActor static func testProcessingChangedPreviewFileCannotSaveOrBlindDelete(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-temp-changed")
        let ready = await model.generatePreview(); try check(ready, "preview missing")
        let files = model.previewFiles!; try Data([9]).write(to: files.processed)
        let saved = await model.saveProcessing()
        try check(!saved && requests.processingSaves == 0, "modified preview saved")
        await model.discardProcessingPreview()
        try check(FileManager.default.fileExists(atPath: files.directory.path), "changed directory blindly removed")
        model.deactivate()
    }
    @MainActor static func testProcessingTextChangeInvalidatesConsentAndCopies(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-text-change")
        let ready = await model.generatePreview(); try check(ready, "preview missing")
        let files = model.previewFiles!; model.text = "changed words"
        try check(model.preview == nil && !model.canSaveProcessing, "changed reference text retained consent")
        await model.discardProcessingPreview()
        try check(!FileManager.default.fileExists(atPath: files.directory.path) && requests.processingSaves == 0, "stale text submitted or released copies leaked")
        model.deactivate()
    }
    @MainActor static func testProcessingReconnectDuringSaveReleaseCannotPost(_ root: URL) async throws {
        let gate = ResponseGate<Bool>(); var releasing = false
        let (model, requests, _, box) = try await processingWorkspace(root, "processing-save-reconnect", release: { releasing = true; return (try? await gate.wait()) ?? false })
        let ready = await model.generatePreview(); try check(ready, "preview missing")
        let work = Task { await model.saveProcessing() }; try await waitUntil { releasing }
        box.client = SidecarClient(requests: requests)
        await gate.release(.success(true)); let saved = await work.value
        try check(!saved && requests.processingSaves == 0 && model.needsRefresh, "reconnected save posted stale candidate")
        // Preserve the files while this synthetic releaser deliberately cannot confirm another release.
        model.deactivate(); await gate.release(.success(false))
    }
    @MainActor static func testProcessingUnsupportedFormatKeepsOrdinaryReferenceSave(_ root: URL) async throws {
        let (model, requests, _, box) = try await processingWorkspace(root, "processing-existing-format")
        requests.referenceInspectHandler = { _, _, _ in
            var json = try JSONSerialization.jsonObject(with: JSONEncoder().encode(referenceInspectionFixture())) as! [String: Any]
            json["channels"] = 8; var selection = json["selection"] as! [String: Any]; selection["channels"] = 8; json["selection"] = selection
            return try JSONDecoder().decode(VoiceReferenceInspection.self, from: JSONSerialization.data(withJSONObject: json))
        }
        await model.inspection.inspect(source: model.path!, startFrame: 24000, endFrame: 72000, client: box.client,
            connectionIdentity: { box.client?.connectionID })
        model.selectionToken = model.inspection.state.report?.selection.token
        let ready = await model.generatePreview()
        try check(model.canSave && !model.canPreview && !ready && requests.processingPreviews == 0, "S4 narrowed existing reference selection support")
        model.deactivate()
    }
    @MainActor static func testProcessingCleanupOnlyReleasesPreviewOwners(_ root: URL) async throws {
        var globalReleases = 0, previewReleases = 0
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-owner-cleanup",
            release: { globalReleases += 1; return true }, releasePreview: { previewReleases += 1; return true })
        let first = await model.generatePreview(); try check(first, "preview missing")
        await model.discardProcessingPreview()
        try check(globalReleases == 0 && previewReleases == 1, "candidate cleanup stopped unrelated playback")
        let second = await model.generatePreview(); try check(second, "second preview missing")
        let directory = model.previewFiles!.directory
        model.deactivate(); try await waitUntil { previewReleases == 2 }
        try check(globalReleases == 0 && !FileManager.default.fileExists(atPath: directory.path) && requests.processingSaves == 0,
            "window cleanup invoked global release or mutated task")
    }
    @MainActor static func testProcessingReprocessUsesOriginalAndNullTextStaysNull(_ root: URL) async throws {
        let (model, requests, _, _) = try await processingWorkspace(root, "processing-original")
        model.text = nil
        let ready = await model.generatePreview(); try check(ready && model.preview?.text == nil, "null reference text invented")
        let saved = processingSettingsFixture(model.preview!); requests.referenceReadHandler = { saved }; await model.reload()
        await model.useCurrentReference()
        try check(model.path == saved.processing?.original.path && model.path != saved.processing?.processed.path
            && model.startFrame == 0 && model.endFrame == saved.processing?.original.frames && model.text == nil
            && requests.processingSaves == 0 && requests.processingUndos == 0, "reprocessing compounded processed audio or inferred text")
        model.deactivate()
    }
    @MainActor static func testReferencePreviewCancelDoesNotMutateTask(_ root: URL) async throws {
        let (model, requests, vm, _) = try await referenceWorkspace(root, "reference-cancel")
        try check(model.canSave && requests.referenceReads == 1 && requests.referenceInspects == 1, "reference preparation was not ready")
        model.deactivate()
        try check(requests.referenceSaves == 0 && requests.rerunCalls == 0 && requests.sourceSaves == 0 && requests.saveCalls == 0 && vm.fileOperation == nil,
            "preview or close mutated task")
    }
    @MainActor static func testReferenceSaveWaitsForReleaseAndDoesNotInfer(_ root: URL) async throws {
        let gate = ResponseGate<Bool>(); var releasing = false
        let (model, requests, vm, _) = try await referenceWorkspace(root, "reference-save", release: { releasing = true; return (try? await gate.wait()) ?? false })
        requests.referenceSaveHandler = { body in
            try check(body.expectedToken == referenceSettingsFixture().token && body.startFrame == 24000 && body.endFrame == 72000
                && body.selectionToken == referenceInspectionFixture().selection.token && body.text == "selected words", "CAS or selection identity lost")
            return referenceSettingsFixture(token: "b")
        }
        let saving = Task { await model.save() }; try await waitUntil { releasing }
        let duplicate = await model.save()
        try check(requests.referenceSaves == 0 && !duplicate, "save was sent before release or duplicate accepted")
        await gate.release(.success(true)); let saved = await saving.value
        try check(saved && requests.referenceSaves == 1 && requests.rerunCalls == 0 && requests.sourceSaves == 0 && requests.saveCalls == 0
            && vm.referenceSettingsEpoch == 1 && vm.outputs == nil && model.settings?.token == referenceSettingsFixture(token: "b").token,
            "reference save changed unrelated content, inferred, or rejected normalized snapshot")
        model.deactivate()
    }
    @MainActor static func testReferenceReconnectDuringReleaseDoesNotPost(_ root: URL) async throws {
        let gate = ResponseGate<Bool>(); var releasing = false
        let (model, requests, _, box) = try await referenceWorkspace(root, "reference-reconnect", release: { releasing = true; return (try? await gate.wait()) ?? false })
        let saving = Task { await model.save() }; try await waitUntil { releasing }
        box.client = SidecarClient(requests: requests); await gate.release(.success(true))
        let saved = await saving.value
        try check(!saved && requests.referenceSaves == 0 && model.needsRefresh, "reconnected save posted stale candidate")
        model.deactivate()
    }
    @MainActor static func testReferenceLostSaveNeedsReadBeforeExplicitRetry(_ root: URL) async throws {
        let (model, requests, _, _) = try await referenceWorkspace(root, "reference-lost")
        requests.referenceSaveHandler = { _ in throw URLError(.networkConnectionLost) }
        let first = await model.save(); let duplicate = await model.save()
        try check(!first && !duplicate && model.needsRefresh && requests.referenceSaves == 1 && model.text == "selected words", "lost save was replayed or candidate erased")
        requests.referenceReadHandler = { referenceSettingsFixture(token: "e") }
        await model.reload()
        try check(requests.referenceSaves == 1 && requests.referenceReads == 2 && model.settings?.token == referenceSettingsFixture(token: "e").token && model.canSave,
            "read reconciliation changed candidate or resubmitted PUT")
        model.deactivate()
    }
    @MainActor static func testReferenceFileChangedDuringReleaseDoesNotPost(_ root: URL) async throws {
        let gate = ResponseGate<Bool>(); var releasing = false
        let (model, requests, _, _) = try await referenceWorkspace(root, "reference-changed", release: { releasing = true; return (try? await gate.wait()) ?? false })
        let saving = Task { await model.save() }; try await waitUntil { releasing }
        try Data([4, 3, 2, 1]).write(to: URL(fileURLWithPath: model.path!))
        await gate.release(.success(true)); let saved = await saving.value
        try check(!saved && requests.referenceSaves == 0, "file change passed delayed save")
        model.deactivate()
    }
    @MainActor static func testReferenceCloseDuringReleaseDoesNotPost(_ root: URL) async throws {
        let gate = ResponseGate<Bool>(); var releasing = false
        let (model, requests, vm, _) = try await referenceWorkspace(root, "reference-close", release: { releasing = true; return (try? await gate.wait()) ?? false })
        let saving = Task { await model.save() }; try await waitUntil { releasing }
        model.deactivate(); await gate.release(.success(true)); let saved = await saving.value
        try check(!saved && requests.referenceSaves == 0 && vm.fileOperation == nil, "closed reference window posted late save")
    }
    @MainActor static func testReferenceClosedLoadCannotInstall(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); let gate = ResponseGate<TaskReferenceSettings>()
        requests.referenceReadHandler = { try await gate.wait() }
        let (vm, _) = makeVM(requests); let model = ReferenceSettingsModel(job: vm, releasePlayback: { true })
        let load = Task { await model.activate() }; try await waitUntil { requests.referenceReads == 1 }
        model.deactivate(); await gate.release(.success(referenceSettingsFixture())); await load.value
        try check(model.settings == nil && vm.fileOperation == nil && requests.referenceSaves == 0, "closed reference load installed settings")
    }
    @MainActor static func testReferenceWrongJobSaveRequiresRefresh(_ root: URL) async throws {
        let (model, requests, _, _) = try await referenceWorkspace(root, "reference-wrong-job")
        requests.referenceSaveHandler = { _ in referenceSettingsFixture(job: "other") }
        let saved = await model.save()
        try check(!saved && model.needsRefresh && requests.referenceSaves == 1 && requests.rerunCalls == 0, "wrong-job reference save accepted")
        model.deactivate()
    }
    @MainActor static func testReferenceNewRangeRejectsLateInspection(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); let gate = ResponseGate<VoiceReferenceInspection>()
        let (_, box) = makeVM(requests); let model = VoiceReferenceModel()
        let input = root.appendingPathComponent("reference-range.wav"); try Data([1, 2]).write(to: input)
        requests.referenceInspectHandler = { _, start, _ in start == 24000 ? try await gate.wait() : referenceInspectionFixture(start: 96000, end: 144000) }
        let first = Task { await model.inspect(source: input.path, startFrame: 24000, endFrame: 72000, client: box.client, connectionIdentity: { box.client?.connectionID }) }
        try await waitUntil { requests.referenceInspects == 1 }
        await model.inspect(source: input.path, startFrame: 96000, endFrame: 144000, client: box.client, connectionIdentity: { box.client?.connectionID })
        await gate.release(.success(referenceInspectionFixture())); await first.value
        try check(model.state.report?.selection.startFrame == 96000 && model.canUse(source: input.path, connectionIdentity: box.client?.connectionID, startFrame: 96000, endFrame: 144000)
            && !model.canUse(source: input.path, connectionIdentity: box.client?.connectionID, startFrame: 24000, endFrame: 72000), "late inspection replaced newer selection")
        model.cancel()
    }
    @MainActor static func sourceWorkspace(_ requests: MockRequests, root: URL, name: String,
        state: JobState = .done, release: @escaping @MainActor () async -> Bool = { true }) -> (SourceReviewWorkspaceModel, JobViewModel, ClientBox) {
        let (vm, box) = makeVM(requests, state: state)
        return (SourceReviewWorkspaceModel(job: vm, drafts: SourceReviewDraftStore(directory: root.appendingPathComponent(name)), releasePlayback: release), vm, box)
    }
    @MainActor static func testSourceSaveWaitsForReleaseAndKeepsASR(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let gate = ResponseGate<Bool>()
        var releasing = false
        requests.sourceSaveHandler = { request in
            try check(request.baseRevision == sourceReviewFixture().revision && request.baseTranslationRevision == sourceReviewFixture().translationRevision,
                      "source save did not use both observed versions")
            return sourceReviewFixture(request.edits[0].text, revision: "e")
        }
        let (model, vm, _) = sourceWorkspace(requests, root: root, name: "source-release", release: { releasing = true; return try! await gate.wait() })
        await model.activate(); model.update(id: 1, text: "correction")
        let task = Task { await model.save() }
        try await waitUntil { releasing }
        try check(requests.sourceSaves == 0 && vm.fileOperation == .sourceReviewing, "source save sent before release")
        await gate.release(.success(true)); let accepted = await task.value
        try check(accepted && requests.sourceSaves == 1 && requests.sourcePosts == 0 && requests.rerunCalls == 0
                  && model.state.segments[0].originalText == "source" && !model.state.isDirty, "source save regenerated or lost original")
        await model.deactivate()
    }
    @MainActor static func testStructureSaveWaitsForReleaseAndDisablesStaleAudition(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); requests.sourceReadHandler = { sourceStructureFixture() }
        let gate = ResponseGate<Bool>(); var releasing = false
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "structure-release", release: { releasing = true; return try! await gate.wait() })
        await model.activate()
        try check(model.applyStructure(.split(id: 1, splitAt: 5, at: 2)) && model.state.isDirty && !model.canPrepareSourcePlayback,
            "Structure draft retained saved-range audition")
        let action = Task { await model.save() }
        try await waitUntil { releasing }
        try check(requests.sourceStructurePosts == 0 && requests.sourceSaves == 0, "Structure POST preceded playback release")
        await gate.release(.success(true))
        try check(await action.value, "Structure save failed")
        try check(requests.sourceStructurePosts == 1 && requests.sourceSaves == 0 && !model.state.isDirty
            && model.state.segments.map(\.id) == [3, 4, 2], "Structure save used old text endpoint or reordered IDs")
        await model.deactivate()
    }
    @MainActor static func testStructureReleaseFailureKeepsDraftAndDoesNotPost(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); requests.sourceReadHandler = { sourceStructureFixture() }
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "structure-release-fail", release: { false })
        await model.activate(); _ = model.applyStructure(.retime(id: 1, start: 0.5, end: 3.5))
        try check(!(await model.save()) && requests.sourceStructurePosts == 0 && model.state.hasPendingStructure, "Failed release lost structure draft or posted")
        await model.deactivate()
    }
    @MainActor static func testStructureReconnectDuringReleaseDoesNotPost(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); requests.sourceReadHandler = { sourceStructureFixture() }
        let gate = ResponseGate<Bool>(); var releasing = false
        let (model, _, box) = sourceWorkspace(requests, root: root, name: "structure-release-reconnect", release: { releasing = true; return try! await gate.wait() })
        await model.activate(); _ = model.applyStructure(.split(id: 1, splitAt: 5, at: 2))
        let action = Task { await model.save() }; try await waitUntil { releasing }
        box.client = SidecarClient(requests: requests); await gate.release(.success(true))
        try check(!(await action.value) && requests.sourceStructurePosts == 0 && model.state.hasPendingStructure, "Old connection submitted structure")
        await model.deactivate()
    }
    @MainActor static func testStructureLostResponseReconcilesFullLayoutOnce(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); requests.sourceReadHandler = { sourceStructureFixture() }
        requests.sourceStructureHandler = { request in
            let saved = try sourceStructureSavedFixture(request.operations)
            requests.sourceReadHandler = { saved }
            throw URLError(.networkConnectionLost)
        }
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "structure-lost")
        await model.activate(); _ = model.applyStructure(.split(id: 1, splitAt: 5, at: 2))
        try check(!(await model.save()) && requests.sourceStructurePosts == 1 && model.state.needsRefresh, "Lost save was treated as success")
        await model.reload()
        try check(requests.sourceStructurePosts == 1 && !model.state.isDirty && model.state.segments.map(\.id) == [3, 4, 2], "Lost structure save was replayed or not reconciled")
        await model.deactivate()
    }
    @MainActor static func testStructureWrongLayoutResponseRequiresRead(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); requests.sourceReadHandler = { sourceStructureFixture() }
        requests.sourceStructureHandler = { _ in sourceStructureFixture() }
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "structure-wrong-layout")
        await model.activate(); _ = model.applyStructure(.retime(id: 1, start: 0.5, end: 3.5))
        try check(!(await model.save()) && requests.sourceStructurePosts == 1 && model.state.needsRefresh && model.state.hasPendingStructure,
            "Text-identical but wrong-time save response installed")
        await model.deactivate()
    }
    @MainActor static func testStructureClosedResponsePreservesDraft(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); requests.sourceReadHandler = { sourceStructureFixture() }
        let gate = ResponseGate<SourceReviewDocument>(); requests.sourceStructureHandler = { _ in try await gate.wait() }
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "structure-closed")
        await model.activate(); _ = model.applyStructure(.split(id: 1, splitAt: 5, at: 2))
        let action = Task { await model.save() }; try await waitUntil { requests.sourceStructurePosts == 1 }
        await model.deactivate(); await gate.release(.success(try sourceStructureSavedFixture([.split(id: 1, splitAt: 5, at: 2)])))
        try check(!(await action.value) && model.state.hasPendingStructure && requests.sourceStructurePosts == 1, "Closed workspace accepted late structure result")
    }
    @MainActor static func testSourceCheckpointBlocksTimeOnlyDraft(_ root: URL) async throws {
        let requests = MockRequests(status: sourceWaitingStatus(), document: document()); requests.sourceReadHandler = { sourceStructureFixture() }
        requests.sourceCheckpointHandler = {
            SourceReviewCheckpointStatus(schemaVersion: 1, kind: "source", state: "awaiting_review", enabled: true, available: true,
                token: String(repeating: "a", count: 64), sourceRevision: String(repeating: "a", count: 64), sourceRevisionNumber: 0,
                glossaryToken: String(repeating: "c", count: 64), approved: false, canContinue: true)
        }
        let (vm, _, drafts) = sourceCheckpointVM(requests, root: root.appendingPathComponent("structure-checkpoint-draft"))
        await vm.loadSourceReviewCheckpoint()
        var editor = SourceReviewEditorState(); try editor.install(sourceStructureFixture()); try editor.applyStructure(.retime(id: 1, start: 0.5, end: 3.5))
        try await drafts.save(editor.draft(identity: vm.status.jobDir + "\u{1f}" + vm.id + "\u{1f}source")!)
        try check(!(await vm.confirmSourceReviewCheckpoint(baseToken: String(repeating: "a", count: 64), confirmed: true, releasingPlayback: { true }))
            && requests.sourceCheckpointPosts == 0 && vm.sourceCheckpointError?.contains("未提交") == true, "Time-only draft bypassed source confirmation")
    }
    @MainActor static func testStructureOldConnectionResponseCannotInstall(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document()); requests.sourceReadHandler = { sourceStructureFixture() }
        let gate = ResponseGate<SourceReviewDocument>(); requests.sourceStructureHandler = { _ in try await gate.wait() }
        let (model, _, box) = sourceWorkspace(requests, root: root, name: "structure-old-response")
        await model.activate(); _ = model.applyStructure(.split(id: 1, splitAt: 5, at: 2))
        let action = Task { await model.save() }; try await waitUntil { requests.sourceStructurePosts == 1 }
        box.client = SidecarClient(requests: requests)
        await gate.release(.success(try sourceStructureSavedFixture([.split(id: 1, splitAt: 5, at: 2)])))
        try check(!(await action.value) && model.state.hasPendingStructure && requests.sourceStructurePosts == 1, "Old connection installed structure response")
        await model.deactivate()
    }
    @MainActor static func testSourcePlaybackReadKeepsDraftAndNeverMutates(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "source-playback-read")
        await model.activate(); model.update(id: 1, text: "Unsubmitted correction")
        let expected = model.state.document!
        let verified = await model.verifySourcePlaybackDocument(expected)
        try check(verified == expected && model.state.isDirty && model.state.segments[0].text == "Unsubmitted correction"
            && requests.sourceReads == 2 && requests.sourceSaves == 0 && requests.sourcePosts == 0 && requests.rerunCalls == 0,
            "source playback read changed draft or submitted work")
        await model.deactivate()
    }
    @MainActor static func testSourcePlaybackReadRejectsChangedBasis(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "source-playback-stale")
        await model.activate(); let expected = model.state.document!
        requests.sourceReadHandler = { sourceReviewFixture("Changed", revision: "e") }
        let verified = await model.verifySourcePlaybackDocument(expected)
        try check(verified == nil && model.state.needsRefresh && model.state.document == expected
            && requests.sourceSaves == 0 && requests.sourcePosts == 0, "changed source media basis qualified for playback")
        await model.deactivate()
    }
    @MainActor static func testSourcePlaybackReadRejectsReconnect(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, box) = sourceWorkspace(requests, root: root, name: "source-playback-reconnect")
        await model.activate(); let expected = model.state.document!, gate = ResponseGate<SourceReviewDocument>()
        requests.sourceReadHandler = { try await gate.wait() }
        let task = Task { await model.verifySourcePlaybackDocument(expected) }
        try await waitUntil { requests.sourceReads == 2 }
        box.client = SidecarClient(requests: MockRequests(status: status(.done), document: document()))
        await gate.release(.success(expected))
        try check(await task.value == nil && !model.canPrepareSourcePlayback && requests.sourceSaves == 0,
            "old connection qualified a source playback binding")
        await model.deactivate()
    }
    @MainActor static func testSourcePlaybackReadRejectsClose(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, vm, _) = sourceWorkspace(requests, root: root, name: "source-playback-close")
        await model.activate(); let expected = model.state.document!, gate = ResponseGate<SourceReviewDocument>()
        requests.sourceReadHandler = { try await gate.wait() }
        let task = Task { await model.verifySourcePlaybackDocument(expected) }
        try await waitUntil { requests.sourceReads == 2 }
        await model.deactivate(); await gate.release(.success(expected))
        try check(await task.value == nil && vm.fileOperation == nil && !model.isPreparingPlayback && requests.sourceSaves == 0,
            "closed source editor accepted a late playback read")
    }
    @MainActor static func testPendingSourcePlaybackReadBlocksSaveAndDuplicateRead(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "source-playback-pending")
        await model.activate(); model.update(id: 1, text: "Unsubmitted correction")
        let expected = model.state.document!, gate = ResponseGate<SourceReviewDocument>()
        requests.sourceReadHandler = { try await gate.wait() }
        let task = Task { await model.verifySourcePlaybackDocument(expected) }
        try await waitUntil { requests.sourceReads == 2 }
        let duplicate = await model.verifySourcePlaybackDocument(expected), saved = await model.save()
        try check(duplicate == nil && !saved && model.isPreparingPlayback && requests.sourceReads == 2 && requests.sourceSaves == 0,
            "pending playback verification raced a save or duplicate query")
        await gate.release(.success(expected)); let verified = await task.value
        try check(verified == expected && model.state.isDirty && !model.isPreparingPlayback, "playback read did not release its work state")
        await model.deactivate()
    }
    @MainActor static func testSourcePlaybackReadRejectsAnotherFileOperation(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, vm, _) = sourceWorkspace(requests, root: root, name: "source-playback-operation")
        await model.activate(); let expected = model.state.document!, gate = ResponseGate<SourceReviewDocument>()
        requests.sourceReadHandler = { try await gate.wait() }
        let task = Task { await model.verifySourcePlaybackDocument(expected) }
        try await waitUntil { requests.sourceReads == 2 }
        vm.fileOperation = .exporting
        await gate.release(.success(expected)); let verified = await task.value
        let second = await model.verifySourcePlaybackDocument(expected)
        try check(verified == nil && second == nil && requests.sourceReads == 2 && !model.canPrepareSourcePlayback,
            "another file operation accepted a late source playback read")
        await model.deactivate()
        try check(vm.fileOperation == .exporting, "source close cleared another file operation")
    }
    @MainActor static func testSourceReconnectDuringReleaseDoesNotPost(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let gate = ResponseGate<Bool>(); var releasing = false
        let (model, _, box) = sourceWorkspace(requests, root: root, name: "source-reconnect", release: { releasing = true; return try! await gate.wait() })
        await model.activate(); model.update(id: 1, text: "correction")
        let task = Task { await model.save() }; try await waitUntil { releasing }
        let replacement = MockRequests(status: status(.done), document: document()); box.client = SidecarClient(requests: replacement)
        await gate.release(.success(true)); let accepted = await task.value
        try check(!accepted && requests.sourceSaves == 0 && replacement.sourceSaves == 0 && model.state.needsRefresh && model.state.isDirty,
                  "source save crossed service generation or lost draft")
        await model.deactivate()
    }
    @MainActor static func testSourceLostSaveReconcilesWithoutReplay(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        requests.sourceSaveHandler = { _ in throw URLError(.networkConnectionLost) }
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "source-lost-save")
        await model.activate(); model.update(id: 1, text: "correction")
        let saved = await model.save(); let second = await model.save()
        try check(!saved && !second && requests.sourceSaves == 1 && model.state.needsRefresh && model.state.isDirty, "uncertain source PUT replayed")
        requests.sourceReadHandler = { sourceReviewFixture("correction", revision: "e") }
        await model.reload()
        try check(!model.state.isDirty && model.state.canRetranslate && requests.sourceSaves == 1, "source GET did not reconcile completed lost PUT")
        await model.deactivate()
    }
    @MainActor static func testSourceClosedSaveRetainsDraft(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let gate = ResponseGate<SourceReviewDocument>()
        requests.sourceSaveHandler = { _ in try await gate.wait() }
        let (model, vm, _) = sourceWorkspace(requests, root: root, name: "source-closed-save")
        await model.activate(); model.update(id: 1, text: "correction")
        let task = Task { await model.save() }; try await waitUntil { requests.sourceSaves == 1 }
        await model.deactivate(); await gate.release(.success(sourceReviewFixture("correction", revision: "e")))
        let accepted = await task.value
        try check(!accepted && model.state.isDirty && model.state.needsRefresh && vm.fileOperation == nil,
                  "late source PUT erased recovery draft or reopened window")
    }
    @MainActor static func testSourceRetranslatesAwaitingReviewWithoutASRAndBlocksDuplicates(_ root: URL) async throws {
        let requests = MockRequests(status: status(.running), document: document())
        let gate = ResponseGate<JobStatus>()
        requests.sourcePostHandler = { body in
            try check(body.baseRevision == sourceReviewFixture().revision && body.baseTranslationRevision == sourceReviewFixture().translationRevision,
                      "source retranslate lost CAS")
            return try await gate.wait()
        }
        let (model, vm, _) = sourceWorkspace(requests, root: root, name: "source-awaiting", state: .awaitingReview)
        await model.activate()
        let task = Task { await model.retranslate() }; try await waitUntil { requests.sourcePosts == 1 }
        let second = await model.retranslate()
        await gate.release(.success(status(.running))); let accepted = await task.value
        vm.stopStreaming()
        try check(accepted && !second && requests.sourcePosts == 1 && requests.rerunCalls == 0 && requests.checkpointPosts == 0
                  && requests.sourceSaves == 0, "source explicit retranslation used ASR/rerun/checkpoint or duplicate mutation")
        await model.deactivate()
    }
    @MainActor static func testSourceLostRetranslateOnlyReadsStatus(_ root: URL) async throws {
        let requests = MockRequests(status: status(.running), document: document())
        requests.sourcePostHandler = { _ in throw URLError(.networkConnectionLost) }
        let (model, vm, _) = sourceWorkspace(requests, root: root, name: "source-lost-post")
        await model.activate()
        let accepted = await model.retranslate(); let second = await model.retranslate()
        vm.stopStreaming()
        try check(!accepted && !second && requests.sourcePosts == 1 && requests.jobCalls >= 1 && vm.status.state == .running
                  && model.state.needsRefresh, "source uncertain retranslation was replayed or not reconciled")
        await model.deactivate()
    }
    @MainActor static func testClosedSourceLoadCannotInstall(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let gate = ResponseGate<SourceReviewDocument>()
        requests.sourceReadHandler = { try await gate.wait() }
        let (model, vm, _) = sourceWorkspace(requests, root: root, name: "source-closed-load")
        let task = Task { await model.activate() }; try await waitUntil { requests.sourceReads == 1 }
        await model.deactivate(); await gate.release(.success(sourceReviewFixture()))
        await task.value
        try check(model.state.document == nil && vm.fileOperation == nil, "late source GET installed into a closed editor")
    }
    @MainActor static func testSourceRetranslateRejectsWrongJob(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        requests.sourcePostHandler = { _ in
            JobStatus(jobId: "another", url: "source.wav", title: nil, state: .running, currentStage: .translate,
                      stages: ["translate": .running], jobDir: "/synthetic/another", error: nil, createdAt: "2026-11-08")
        }
        let (model, vm, _) = sourceWorkspace(requests, root: root, name: "source-wrong-job")
        await model.activate(); let accepted = await model.retranslate(); vm.stopStreaming()
        try check(!accepted && requests.sourcePosts == 1 && vm.status.jobId == "fixture" && model.state.needsRefresh,
                  "wrong-job mutation response was installed")
        await model.deactivate()
    }
    @MainActor static func testSourceDraftFailureBlocksNetwork(_ root: URL) async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let target = root.appendingPathComponent("source-draft-fail")
        let (model, _, _) = sourceWorkspace(requests, root: root, name: "source-draft-fail")
        await model.activate(); model.update(id: 1, text: "correction")
        try Data("not a directory".utf8).write(to: target)
        let accepted = await model.save()
        try check(!accepted && requests.sourceSaves == 0 && model.state.isDirty && model.draftError != nil,
                  "source save ignored unavailable recovery draft")
        await model.deactivate()
    }
    @MainActor static func storageLibraryWorkspace(_ requests: MockRequests) -> (StorageLibraryModel, ClientBox, StorageLibraryProbe) {
        let box = ClientBox(SidecarClient(requests: requests)), probe = StorageLibraryProbe()
        let model = StorageLibraryModel(clientProvider: { box.client }, releasePlayback: {
            probe.releaseCalls += 1
            return await probe.releaseHandler()
        }, mutationAllowed: { probe.mayMutate }, activityChanged: { probe.activity.append($0) }, didRestore: { probe.receipts.append($0) })
        return (model, box, probe)
    }
    @MainActor static func testStorageLibraryLoadOnlyReadsInventories() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        try check(model.overview?.isSupported == true && model.recovery?.isSupported == true
            && requests.sourceLibraryReads == 1 && requests.storageCatalogReads == 1 && requests.storageRecordReads == 0
            && requests.storageRestorePosts == 0 && probe.releaseCalls == 0 && probe.receipts.isEmpty,
            "Global storage load mutated, released playback, or fabricated inventories")
    }
    @MainActor static func testStorageLibraryClosedLoadCannotInstall() async throws {
        let requests = MockRequests(status: status(.done), document: document()), gate = ResponseGate<SourceLibraryOverview>()
        requests.sourceLibraryHandler = { try await gate.wait() }
        let (model, _, _) = storageLibraryWorkspace(requests)
        let work = Task { await model.activate() }
        try await waitUntil { requests.sourceLibraryReads == 1 }
        model.deactivate()
        await gate.release(.success(sourceLibraryFixture()))
        await work.value
        try check(model.overview == nil && model.recovery == nil && !model.isLoading && requests.storageCatalogReads == 0,
            "Closed library accepted a late inventory or continued its GET chain")
    }
    @MainActor static func testStorageLibraryReconnectRejectsLateRead() async throws {
        let requests = MockRequests(status: status(.done), document: document()), gate = ResponseGate<SourceLibraryOverview>()
        requests.sourceLibraryHandler = { try await gate.wait() }
        let (model, box, _) = storageLibraryWorkspace(requests)
        let work = Task { await model.activate() }
        try await waitUntil { requests.sourceLibraryReads == 1 }
        box.client = SidecarClient(requests: MockRequests(status: status(.done), document: document()))
        model.connectionDidChange()
        await gate.release(.success(sourceLibraryFixture()))
        await work.value
        try check(model.overview == nil && model.recovery == nil && model.needsRefresh && requests.storageCatalogReads == 0,
            "Old sidecar inventory installed after reconnect")
    }
    @MainActor static func testStorageLibraryNewerRefreshWins() async throws {
        let requests = MockRequests(status: status(.done), document: document()), gate = ResponseGate<SourceLibraryOverview>()
        requests.sourceLibraryHandler = {
            if requests.sourceLibraryReads == 1 { return try await gate.wait() }
            return sourceLibraryFixture(root: "/synthetic/new")
        }
        let (model, _, _) = storageLibraryWorkspace(requests)
        let first = Task { await model.activate() }
        try await waitUntil { requests.sourceLibraryReads == 1 }
        await model.refresh()
        await gate.release(.success(sourceLibraryFixture(root: "/synthetic/old")))
        await first.value
        try check(model.overview?.root == "/synthetic/new" && !model.isLoading && requests.storageCatalogReads == 1,
            "Earlier library refresh replaced the newer snapshot")
    }
    @MainActor static func testStorageRestoreWaitsForReleaseAndRejectsDuplicate() async throws {
        let requests = MockRequests(status: status(.done), document: document()), gate = ResponseGate<Bool>()
        let (model, _, probe) = storageLibraryWorkspace(requests)
        probe.releaseHandler = { (try? await gate.wait()) ?? false }
        await model.activate()
        let record = storageRecoveryFixture()
        let first = Task { await model.restore(record) }
        try await waitUntil { probe.releaseCalls == 1 }
        let duplicate = await model.restore(record)
        try check(!duplicate && model.isRestoring && requests.storageRestorePosts == 0 && requests.storageRecordReads == 0,
            "Storage restore posted before lease release or accepted a duplicate")
        await gate.release(.success(true))
        let accepted = await first.value
        try check(accepted && requests.storageRestorePosts == 1 && requests.storageRestoreTokens == [record.token]
            && probe.receipts == [storageRestoreFixture()] && probe.activity == [true, false] && !model.isRestoring,
            "Restoration lost explicit token, confirmed receipt, or operation owner")
    }
    @MainActor static func testStorageRestoreReleaseFailureNeverPosts() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, probe) = storageLibraryWorkspace(requests)
        probe.releaseHandler = { false }
        await model.activate()
        let accepted = await model.restore(storageRecoveryFixture())
        try check(!accepted && requests.storageRecordReads == 0 && requests.storageRestorePosts == 0 && probe.receipts.isEmpty
            && model.pendingRestore == nil && model.needsRefresh && probe.activity == [true, false],
            "Failed playback release sent restoration or leaked a file operation")
    }
    @MainActor static func testStorageRestoreReconnectDuringReleaseNeverPosts() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let replacement = MockRequests(status: status(.done), document: document())
        let (model, box, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        probe.releaseHandler = { box.client = SidecarClient(requests: replacement); model.connectionDidChange(); return true }
        let accepted = await model.restore(storageRecoveryFixture())
        try check(!accepted && requests.storageRestorePosts == 0 && replacement.storageRestorePosts == 0
            && requests.storageRecordReads == 0 && probe.receipts.isEmpty && !model.isRestoring,
            "Restoration crossed a connection change during release")
    }
    @MainActor static func testStorageRestoreChangedTokenStopsBeforePOST() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        requests.storageRecordHandler = { storageRecoveryFixture(token: "c") }
        let accepted = await model.restore(storageRecoveryFixture())
        try check(!accepted && requests.storageRecordReads == 1 && requests.storageRestorePosts == 0 && probe.receipts.isEmpty
            && model.pendingRestore == nil && model.needsRefresh, "Changed recovery token was silently replaced or posted")
    }
    @MainActor static func testStorageLostRestoreOnlyReadsMatchingReceipt() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        requests.storageRestoreHandler = { throw SidecarError.underlying("lost response") }
        requests.storageRecordHandler = {
            requests.storageRestorePosts == 0 ? storageRecoveryFixture()
                : storageRecoveryFixture(state: "restored", receipt: storageRestoreFixture())
        }
        let accepted = await model.restore(storageRecoveryFixture())
        try check(accepted && requests.storageRestorePosts == 1 && requests.storageRecordReads == 2
            && probe.receipts == [storageRestoreFixture()] && model.pendingRestore == nil && model.needsRefresh,
            "Lost restoration retried POST or failed to reconcile the exact durable receipt")
    }
    @MainActor static func testStorageRestoreBusyDuringPreflightNeverPosts() async throws {
        let requests = MockRequests(status: status(.done), document: document()), gate = ResponseGate<StorageRecoveryRecord>()
        let (model, _, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        requests.storageRecordHandler = { try await gate.wait() }
        let work = Task { await model.restore(storageRecoveryFixture()) }
        try await waitUntil { requests.storageRecordReads == 1 }
        probe.mayMutate = false
        await gate.release(.success(storageRecoveryFixture()))
        let accepted = await work.value
        try check(!accepted && requests.storageRestorePosts == 0 && probe.receipts.isEmpty && model.pendingRestore == nil,
            "A file operation arriving during the preflight GET did not block restoration")
    }
    @MainActor static func testStorageWrongReceiptNeedsExplicitReadAndNeverReposts() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        requests.storageRestoreHandler = { throw SidecarError.underlying("lost response") }
        requests.storageRecordHandler = {
            requests.storageRestorePosts == 0 ? storageRecoveryFixture()
                : storageRecoveryFixture(state: "restored", receipt: storageRestoreFixture(token: "c"))
        }
        let accepted = await model.restore(storageRecoveryFixture())
        let repeated = await model.restore(storageRecoveryFixture())
        try check(!accepted && !repeated && probe.receipts.isEmpty && model.pendingRestore != nil && requests.storageRestorePosts == 1,
            "Wrong request-token receipt authorized a restore or another POST")
        requests.storageRecordHandler = { storageRecoveryFixture(state: "restored", receipt: storageRestoreFixture()) }
        let reconciled = await model.reconcilePendingRestore()
        try check(reconciled && requests.storageRestorePosts == 1 && probe.receipts == [storageRestoreFixture()] && model.pendingRestore == nil,
            "Explicit result check retried mutation or did not bind the original request")
    }
    @MainActor static func testStorageRegistrationPendingNeedsAnotherExplicitAction() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        requests.storageRestoreHandler = { throw SidecarError.underlying("registration incomplete") }
        requests.storageRecordHandler = {
            storageRecoveryFixture(reason: requests.storageRestorePosts == 0 ? nil : "RESTORE_REGISTRATION_PENDING")
        }
        let accepted = await model.restore(storageRecoveryFixture())
        let pending = storageRecoveryFixture(reason: "RESTORE_REGISTRATION_PENDING")
        try check(!accepted && requests.storageRestorePosts == 1 && model.pendingRestore == nil && probe.receipts.isEmpty
            && model.message?.contains("只完成登记") == true, "Partial registration was called success or automatically retried")
        requests.storageCatalogHandler = { storageCatalogFixture([pending]) }
        await model.refresh()
        try check(model.canRestore(pending), "Explicit completion of preserved pending registration is unavailable")
        requests.storageRestoreHandler = { storageRestoreFixture() }
        let finished = await model.restore(pending)
        try check(finished && requests.storageRestorePosts == 2 && probe.receipts.count == 1,
            "Registration completion did not require and honor the second explicit action")
    }
    @MainActor static func testStorageBusyRejectionRequiresRefreshAndAnotherExplicitAction() async throws {
        let requests = MockRequests(status: status(.done), document: document())
        let (model, _, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        requests.storageRestoreHandler = {
            throw SidecarError.api(statusCode: 409, code: "JOB_BUSY", message: "busy", stage: nil)
        }
        let rejected = await model.restore(storageRecoveryFixture())
        let duplicate = await model.restore(storageRecoveryFixture())
        try check(!rejected && !duplicate && requests.storageRestorePosts == 1 && requests.storageRecordReads == 1
            && model.pendingRestore == nil && model.needsRefresh && probe.receipts.isEmpty
            && model.recoveryError?.contains("重新检查") == true,
            "Definite busy rejection became unknown, retried, or allowed a stale explicit action")
        await model.refresh()
        requests.storageRestoreHandler = { storageRestoreFixture() }
        let accepted = await model.restore(storageRecoveryFixture())
        try check(accepted && requests.storageRestorePosts == 2 && requests.storageRecordReads == 2
            && probe.receipts == [storageRestoreFixture()],
            "Refreshed explicit restoration remained blocked after a definite busy rejection")
    }
    @MainActor static func testStorageClosedRestoreCannotInstallLateReceipt() async throws {
        let requests = MockRequests(status: status(.done), document: document()), gate = ResponseGate<StorageRestoreReceipt>()
        requests.storageRestoreHandler = { try await gate.wait() }
        let (model, _, probe) = storageLibraryWorkspace(requests)
        await model.activate()
        let work = Task { await model.restore(storageRecoveryFixture()) }
        try await waitUntil { requests.storageRestorePosts == 1 }
        model.deactivate()
        await gate.release(.success(storageRestoreFixture()))
        let accepted = await work.value
        try check(!accepted && probe.receipts.isEmpty && requests.storageRestorePosts == 1 && model.pendingRestore != nil
            && !model.isRestoring && probe.activity == [true, false], "Closed global workspace installed a late restoration")
    }

    @MainActor static func main() async throws {
        guard let testRoot = ProcessInfo.processInfo.environment["YT2ZH_REQUEST_TEST_ROOT"], testRoot.hasPrefix("/") else {
            throw RegressionFailure.failed("explicit isolated test root required")
        }
        let root = URL(fileURLWithPath:testRoot,isDirectory:true)
        try FileManager.default.createDirectory(at:root,withIntermediateDirectories:false)
        print("running late404")
        try await testLate404CannotRemoveReconnectedJob()
        print("running terminal refresh")
        try await testLateTerminalRefreshCannotOverwriteRerun()
        print("running duplicate rerun")
        try await testDuplicateRerunDoesNotSendSecondMutation()
        print("running rejected rerun")
        try await testRejectedRerunPreservesReviewBaseline()
        print("running rerun media release failure")
        try await testRerunReleaseFailurePreservesResults()
        print("running rerun pending media release")
        try await testRerunReleaseSuspensionBlocksDuplicate()
        print("running rerun media release reconnect")
        try await testRerunReleaseReconnectCannotPostLateRequest()
        print("running draft failure")
        try await testDraftFailureBlocksNetworkSave(root)
        print("running closed load")
        try await testClosedLoadCannotInstallItsResponse(root)
        print("running closed save")
        try await testClosedSaveRetainsUnconfirmedDraft(root)
        print("running media request lifecycle")
        try await testMediaReadyIsKeyedBeforeReplacementTaskStarts()
        try await testLateMediaSourceResponseCannotReplaceNewReady()
        try await testLateMediaRetryErrorCannotReplaceReady()
        try await testClosingMediaInspectionCancelsItsCompletion()
        try await testMediaReconnectRejectsPendingResponse()
        try await testAlreadyCancelledMediaCallerCannotClearCurrentReady()
        try await testLeaseReleasePrecedesCAS(root)
        try await testReleaseFailureBlocksCASAndRegeneration(root)
        try await testCloseWhileReleasingPreventsLateCAS(root)
        try testRunningDownloadWithoutMeasurementsIsUnknown()
        try await testDownloadedSourcePreviewIsUpdatedFromEvent()
        try await testExplicitSourcePreviewRejectsPreviousConnection()
        try await testMeasuredDownloadDoesNotCompleteStage()
        try await testInferenceActivityTracksRequestWithoutChangingStageProgress()
        try await testPostprocessingReplacesCompletedTrackProgress()
        try await testGroupedProgressRetainsCompletedMember()
        try testReconciledFailureAppearsOnceInExportedLogs()
        try await testUnknownRerunNeedsExplicitAuthorization()
        try await testInvalidJournalCannotBeOverridden()
        try await testUnknownResultArrivingDuringReleaseBlocksOrdinaryRerun()
        try await testOrdinaryRerunNeverSetsUnknownAuthorization()
        try await testDeleteReleasesPlaybackBeforePostingExplicitFileIntent()
        try await testRecordOnlyDeletionKeepsExplicitIntentAndMissingDirectoryIsAccepted()
        try await testDeletionCannotRunWhileJobOrFileOperationIsActive()
        try await testDeletionReleaseFailureDoesNotPostOrEraseState()
        try await testDeletionReleaseReconnectCannotPostToOldClient()
        try await testUnconfirmedDeletionResponseDoesNotChangeJobState()
        try await testTranscriptionDiagnosticLoadsWithoutMutation()
        try await testTranscriptionDiagnosticReconnectRejectsLateRead()
        try await testClosedTranscriptionDiagnosticRejectsLateRead()
        try await testTranscriptionDiagnosticRejectsChangedTaskState()
        try await testTailRecoveryRequiresConsentTokenAndIdleFiles()
        try await testTailRecoveryReleaseFailureDoesNotPost()
        try await testTailRecoveryPendingReleaseBlocksDuplicates()
        try await testTailRecoveryReleaseReconnectCannotPost()
        try await testTailRecoveryClosedDuringReleaseCannotPost()
        try await testTailRecoverySuccessReleasesAndRestartsReadStream()
        try await testTailRecoveryServerFailureVisibleWithoutAutomaticReplay()
        try await testTailRecoveryRejectsAnotherJobResponse()
        try await testTailRecoveryOldConnectionCannotInstallMutationResponse()
        try await testASRAnomalyCannotUseOrdinaryRerun()
        try await testCheckpointReadDoesNotConfirm(root)
        try await testCheckpointRequiresConsentRevisionAndIdleFiles(root)
        try await testCheckpointUnsavedDraftBlocksConfirmation(root)
        try await testCheckpointReleaseFailureBlocksConfirmation(root)
        try await testCheckpointPendingReleaseBlocksDuplicate(root)
        try await testCheckpointReleaseReconnectCannotPost(root)
        try await testCheckpointLostResponseOnlyReconciles(root)
        try await testCheckpointReadStreamIsIdleWithoutDoneNotification(root)
        try await testCheckpointOldConnectionCannotInstallMutationResponse(root)
        try await testCheckpointSaveAndEditorCannotImplicitlyGenerate(root)
        try await testDurationCandidateRequiresExplicitAdoptionAndSave(root)
        try await testDurationEditRejectsLateCandidate(root)
        try await testDurationReconnectRejectsCandidate(root)
        try await testDurationClosedWorkspaceRejectsLateResponse(root)
        try await testDurationRejectsDifferentSavedChinese(root)
        try await testSingleSegmentSavesOnlyItsChangedTextThenUsesIncrementalRerun(root)
        try await testSingleSegmentRejectsMixedUnsavedDrafts(root)
        try await testSingleSegmentRejectsConflictsElsewhere(root)
        try await testSingleSegmentAwaitingReviewCannotSaveOrBypassConfirmation(root)
        try await testSingleSegmentUnchangedUsesNormalRerunWithoutSaveOrForcedInference(root)
        try await testSourceSaveWaitsForReleaseAndKeepsASR(root)
        try await testSourcePlaybackReadKeepsDraftAndNeverMutates(root)
        try await testSourcePlaybackReadRejectsChangedBasis(root)
        try await testSourcePlaybackReadRejectsReconnect(root)
        try await testSourcePlaybackReadRejectsClose(root)
        try await testPendingSourcePlaybackReadBlocksSaveAndDuplicateRead(root)
        try await testSourcePlaybackReadRejectsAnotherFileOperation(root)
        try await testSourceReconnectDuringReleaseDoesNotPost(root)
        try await testSourceLostSaveReconcilesWithoutReplay(root)
        try await testSourceClosedSaveRetainsDraft(root)
        try await testSourceRetranslatesAwaitingReviewWithoutASRAndBlocksDuplicates(root)
        try await testSourceLostRetranslateOnlyReadsStatus(root)
        try await testSourceDraftFailureBlocksNetwork(root)
        try await testClosedSourceLoadCannotInstall(root)
        try await testSourceRetranslateRejectsWrongJob(root)
        try await testReferencePreviewCancelDoesNotMutateTask(root)
        try await testReferenceSaveWaitsForReleaseAndDoesNotInfer(root)
        try await testReferenceReconnectDuringReleaseDoesNotPost(root)
        try await testReferenceLostSaveNeedsReadBeforeExplicitRetry(root)
        try await testReferenceFileChangedDuringReleaseDoesNotPost(root)
        try await testReferenceCloseDuringReleaseDoesNotPost(root)
        try await testReferenceClosedLoadCannotInstall(root)
        try await testReferenceWrongJobSaveRequiresRefresh(root)
        try await testReferenceNewRangeRejectsLateInspection(root)
        try await testSourceCheckpointReadNeverLoadsTranslation(root)
        try await testSourceCheckpointRequiresConsentAndMatchingToken(root)
        try await testSourceCheckpointDirtyDraftBlocksPOST(root)
        try await testSourceCheckpointReleaseFailureBlocksPOST(root)
        try await testSourceCheckpointRechecksSavedSource(root)
        try await testSourceCheckpointRechecksGlossaryConfigToken(root)
        try await testSourceCheckpointPendingReleaseBlocksDuplicate(root)
        try await testSourceCheckpointReconnectBeforeReleaseCannotPOST(root)
        try await testSourceCheckpointLostResponseOnlyReconciles(root)
        try await testSourceCheckpointOldResponseCannotInstall(root)
        try await testSourceCheckpointEditorCannotBypassConfirmation(root)
        try await testTranslationCheckpointCannotUseSourceConfirmation(root)
        try await testStructureSaveWaitsForReleaseAndDisablesStaleAudition(root)
        try await testStructureReleaseFailureKeepsDraftAndDoesNotPost(root)
        try await testStructureReconnectDuringReleaseDoesNotPost(root)
        try await testStructureLostResponseReconcilesFullLayoutOnce(root)
        try await testStructureWrongLayoutResponseRequiresRead(root)
        try await testStructureClosedResponsePreservesDraft(root)
        try await testSourceCheckpointBlocksTimeOnlyDraft(root)
        try await testStructureOldConnectionResponseCannotInstall(root)
        try await testProcessingPreviewIsIndependentAndCancelDoesNotCommit(root)
        try await testProcessingCorruptSHAIsNeverPublished(root)
        try await testProcessingChangedRecipeRejectsLatePreview(root)
        try await testProcessingCloseRejectsLatePreview(root)
        try await testProcessingReconnectRejectsLatePreview(root)
        try await testProcessingSaveWaitsForReleaseAndPostsOnce(root)
        try await testProcessingReleaseFailurePreservesCopies(root)
        try await testProcessingLostSaveOnlyReadsAndReconciles(root)
        try await testProcessingUndoIsExplicitAndRestoresPreservedOriginal(root)
        try await testProcessingLostUndoOnlyReadsAndReconciles(root)
        try await testProcessingChangedPreviewFileCannotSaveOrBlindDelete(root)
        try await testProcessingReprocessUsesOriginalAndNullTextStaysNull(root)
        try await testProcessingCleanupOnlyReleasesPreviewOwners(root)
        try await testProcessingUnsupportedFormatKeepsOrdinaryReferenceSave(root)
        try await testProcessingTextChangeInvalidatesConsentAndCopies(root)
        try await testProcessingReconnectDuringSaveReleaseCannotPost(root)
        try await testStorageLibraryLoadOnlyReadsInventories()
        try await testStorageLibraryClosedLoadCannotInstall()
        try await testStorageLibraryReconnectRejectsLateRead()
        try await testStorageLibraryNewerRefreshWins()
        try await testStorageRestoreWaitsForReleaseAndRejectsDuplicate()
        try await testStorageRestoreReleaseFailureNeverPosts()
        try await testStorageRestoreReconnectDuringReleaseNeverPosts()
        try await testStorageRestoreChangedTokenStopsBeforePOST()
        try await testStorageLostRestoreOnlyReadsMatchingReceipt()
        try await testStorageRestoreBusyDuringPreflightNeverPosts()
        try await testStorageWrongReceiptNeedsExplicitReadAndNeverReposts()
        try await testStorageRegistrationPendingNeedsAnotherExplicitAction()
        try await testStorageBusyRejectionRequiresRefreshAndAnotherExplicitAction()
        try await testStorageClosedRestoreCannotInstallLateReceipt()
        print("PASS_VM_REQUEST_LIFECYCLE cases=145; isolated drafts retained at \(root.path)")
    }
}

#endif
