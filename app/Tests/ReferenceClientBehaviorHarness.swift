import Foundation
import CryptoKit

// All URLSession traffic is intercepted. This harness opens no app, model or network endpoint.
private final class ReferenceWire: @unchecked Sendable {
    private let lock = NSLock()
    private var replies: (Data, Int, URLError?) = (Data(), 200, nil)
    private var requests: [(URLRequest, Data)] = []
    func configure(_ data: Data, status: Int, error: URLError?) {
        lock.lock(); defer { lock.unlock() }
        replies = (data, status, error); requests = []
    }
    func receive(_ request: URLRequest, body: Data) -> (Data, Int, URLError?) {
        lock.lock(); defer { lock.unlock() }
        requests.append((request, body)); return replies
    }
    func captured() -> [(URLRequest, Data)] {
        lock.lock(); defer { lock.unlock() }; return requests
    }
}

private final class ReferenceProtocol: URLProtocol, @unchecked Sendable {
    static let wire = ReferenceWire()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            var body = request.httpBody ?? Data()
            if let stream = request.httpBodyStream {
                stream.open(); defer { stream.close() }
                var buffer = [UInt8](repeating: 0, count: 4096)
                while true {
                    let n = stream.read(&buffer, maxLength: buffer.count)
                    guard n >= 0, body.count + n <= 32_768 else { throw URLError(.badServerResponse) }
                    if n == 0 { break }; body.append(contentsOf: buffer.prefix(n))
                }
            }
            let (data, status, error) = Self.wire.receive(request, body: body)
            if let error { throw error }
            guard let url = request.url else { throw URLError(.badURL) }
            client?.urlProtocol(self, didReceive: HTTPURLResponse(url: url, statusCode: status,
                httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

@main struct ReferenceClientBehaviorHarness {
    enum Failure: Error { case failed(String) }
    static let token = String(repeating: "a", count: 64)
    static let selectionToken = String(repeating: "b", count: 64)
    static let savedToken = String(repeating: "c", count: 64)
    static let source = "/synthetic/source.wav"

    static func require(_ value: Bool, _ message: String) throws {
        if !value { throw Failure.failed(message) }
    }
    static func data(_ value: [String: Any]) throws -> Data { try JSONSerialization.data(withJSONObject: value) }
    static func client(_ response: [String: Any], status: Int = 200, error: URLError? = nil) throws -> SidecarClient {
        ReferenceProtocol.wire.configure(try data(response), status: status, error: error)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ReferenceProtocol.self]
        return SidecarClient(baseURL: URL(string: "http://127.0.0.1:1")!, token: "reference-isolated-test",
                             session: URLSession(configuration: configuration))
    }
    static func inspection(start: Int = 0, end: Int = 32_000) -> [String: Any] {
        ["schema_version": 1, "scope": "reference_pcm_not_voice_quality", "duration_seconds": 3.0,
         "selected_seconds": Double(end - start) / 16_000, "sample_rate": 16_000, "channels": 1,
         "usable": true, "warnings": [], "reason": NSNull(), "total_frames": 48_000,
         "selection": ["start_frame": start, "end_frame": end, "sample_rate": 16_000, "channels": 1,
                       "pcm_sha256": token, "token": selectionToken]]
    }
    static func settings(job: String = "fixture", saved: Bool = false) -> [String: Any] {
        ["schema_version": 1, "job_id": job, "token": saved ? savedToken : token,
         "state": "done", "can_edit": true, "clone_voice": true, "source_audio_path": source,
         "voice_ref_path": saved ? "/synthetic/fixture/.reference-inputs/\(token).wav" as Any : NSNull(),
         "voice_ref_text": saved ? "Selected text." as Any : NSNull(),
         "voice_ref_start_frame": saved ? 0 as Any : NSNull(),
         "voice_ref_end_frame": saved ? 16_001 as Any : NSNull(),
         "voice_ref_token": saved ? savedToken as Any : NSNull()]
    }
    static func processingAudio(sample: Int) -> [String: Any] {
        var pcm = Data()
        for _ in 0..<32000 { pcm.append(UInt8(sample & 255)); pcm.append(UInt8((sample >> 8) & 255)) }
        var wav = Data()
        func word(_ n: Int) { wav.append(UInt8(n & 255)); wav.append(UInt8((n >> 8) & 255)) }
        func dword(_ n: Int) { word(n); word(n >> 16) }
        wav.append(contentsOf: "RIFF".utf8); dword(36 + pcm.count); wav.append(contentsOf: "WAVEfmt ".utf8)
        dword(16); word(1); word(1); dword(16000); dword(32000); word(2); word(16)
        wav.append(contentsOf: "data".utf8); dword(pcm.count); wav.append(pcm)
        func hash(_ bytes: Data) -> String { SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined() }
        return ["wav_base64": wav.base64EncodedString(), "wav_sha256": hash(wav), "pcm_sha256": hash(pcm), "frames": 32000,
            "sample_rate": 16000, "channels": 1, "peak_dbfs": sample == 1000 ? -30.3 : -24.3, "rms_dbfs": sample == 1000 ? -30.3 : -24.3, "clipped_samples": 0]
    }
    static func processingRequest(save: Bool = false) -> ReferenceProcessingRequest {
        .init(reference: saveRequest(start: 0, end: 32000, text: nil), recipe: .init(normalizePeak: true), previewToken: save ? savedToken : nil)
    }
    static func processingPreview() -> [String: Any] {
        ["schema_version": 1, "scope": "reference_processing_preview_not_voice_quality", "job_id": "fixture", "expected_token": token,
            "selection_token": selectionToken, "token": savedToken, "recipe": ["version": 1, "normalize_peak": true, "trim_edges": false],
            "text": NSNull(), "original": processingAudio(sample: 1000), "processed": processingAudio(sample: 2000), "removed_start_frames": 0,
            "removed_end_frames": 0, "gain_db": 6, "changes_audio": true, "warnings": []]
    }
    static func processingSettings(undo: Bool = false) -> [String: Any] {
        var value = settings(saved: true)
        func saved(_ audio: [String: Any], selection: String) -> [String: Any] {
            var value = audio; value.removeValue(forKey: "wav_base64")
            value["path"] = "/synthetic/fixture/.reference-inputs/" + (audio["wav_sha256"] as! String) + ".wav"
            value["selection_token"] = selection; return value
        }
        let original = saved(processingAudio(sample: 1000), selection: selectionToken)
        let processed = saved(processingAudio(sample: 2000), selection: savedToken)
        value["voice_ref_path"] = (undo ? original : processed)["path"]
        value["voice_ref_start_frame"] = 0; value["voice_ref_end_frame"] = 32000
        value["voice_ref_token"] = undo ? selectionToken : savedToken; value["voice_ref_text"] = NSNull()
        if undo { value["processing"] = NSNull() }
        else {
            value["processing"] = ["schema_version": 1, "token": String(repeating: "e", count: 64), "recipe": ["version": 1, "normalize_peak": true, "trim_edges": false],
                "text": NSNull(), "original": original, "processed": processed, "removed_start_frames": 0, "removed_end_frames": 0, "gain_db": 6, "warnings": []]
        }
        return value
    }
    static func saveRequest(expected: String = token, source: String = source, start: Int = 16_001,
                            end: Int = 32_002, text: String? = "Selected text.", selection: String = selectionToken) -> ReferenceSettingsSaveRequest {
        .init(expectedToken: expected, source: source, startFrame: start, endFrame: end, text: text, selectionToken: selection)
    }
    static func captured(method: String, path: String) throws -> [String: Any] {
        let requests = ReferenceProtocol.wire.captured()
        try require(requests.count == 1, "expected exactly one request")
        let (request, bytes) = requests[0]
        try require(request.url?.path == path && request.httpMethod == method, "wrong method or route")
        try require(request.value(forHTTPHeaderField: "X-YT2ZH-Token") == "reference-isolated-test", "missing sidecar authentication")
        try require(request.value(forHTTPHeaderField: "Authorization") == nil, "sent external-service authorization")
        if method == "GET" {
            try require(bytes.isEmpty && request.httpBody == nil, "GET sent a mutation body")
            return [:]
        }
        try require(request.value(forHTTPHeaderField: "Content-Type") == "application/json", "missing JSON content type")
        guard let body = try JSONSerialization.jsonObject(with: bytes) as? [String: Any] else {
            throw Failure.failed("request JSON was not an object")
        }
        return body
    }
    @MainActor static func rejects(_ action: () async throws -> Void) async throws {
        do { try await action() }
        catch is Failure { throw Failure.failed("fixture itself failed") }
        catch { return }
        throw Failure.failed("invalid operation was accepted")
    }

    @MainActor static func main() async throws {
        let tests: [(String, @MainActor () async throws -> Void)] = [
            ("glossary_library_save_binds_revision_and_preserves_dismissed_pairs", {
                let entries = [["en": "cloud", "zh": "云"]]
                let dismissed = [["en": "cloud", "zh": "云朵"]]
                let transport = try client(["version": 1, "revision": savedToken, "entries": entries, "dismissed": dismissed])
                let saved = try await transport.saveGlossaryLibrary(.init(expectedRevision: token,
                    entries: [GlossaryEntry(en: "cloud", zh: "云")],
                    dismissed: [GlossaryEntry(en: "cloud", zh: "云朵")]))
                let body = try captured(method: "PUT", path: "/glossary")
                try require(saved.revision == savedToken && body["expected_revision"] as? String == token
                    && body["entries"] as? [[String: String]] == entries
                    && body["dismissed"] as? [[String: String]] == dismissed, "save dropped a glossary decision")
            }),
            ("task_glossary_applies_against_both_task_token_and_library_revision", {
                let entries = [["en": "cloud", "zh": "云"]]
                let transport = try client(["version": 1, "job_id": "fixture", "token": savedToken,
                    "can_edit": true, "entries": entries, "candidates": []])
                let saved = try await transport.saveTaskGlossary(id: "fixture",
                    request: .init(expectedToken: token, libraryRevision: selectionToken,
                                   entries: [GlossaryEntry(en: "cloud", zh: "云")]))
                let body = try captured(method: "PUT", path: "/jobs/fixture/glossary")
                try require(saved.token == savedToken && body["expected_token"] as? String == token
                    && body["library_revision"] as? String == selectionToken
                    && body["entries"] as? [[String: String]] == entries, "apply dropped a CAS input")
            }),
            ("default_inspection_keeps_default_range_and_read_only_request", {
                let client = try client(inspection())
                let report = try await client.inspectReference(source: source)
                let body = try captured(method: "POST", path: "/media/reference-inspect")
                try require(Set(body.keys) == ["source", "output"] && body["source"] as? String == source
                    && body["output"] as? String == "wav" && report.selection.startFrame == 0, "default inspection sent an invented selection")
            }),
            ("explicit_inspection_preserves_exact_sample_frames", {
                let client = try client(inspection(start: 16_001, end: 32_002))
                let report = try await client.inspectReference(source: source, startFrame: 16_001, endFrame: 32_002)
                let body = try captured(method: "POST", path: "/media/reference-inspect")
                try require(Set(body.keys) == ["source", "output", "start_frame", "end_frame"]
                    && body["start_frame"] as? Int == 16_001 && body["end_frame"] as? Int == 32_002
                    && report.selection.token == selectionToken, "inspection rounded frames or omitted token")
            }),
            ("get_settings_is_authenticated_read_only_and_accepts_unselected_reference", {
                let client = try client(settings())
                let value = try await client.referenceSettings(id: "fixture")
                _ = try captured(method: "GET", path: "/jobs/fixture/reference-settings")
                try require(value.jobID == "fixture" && value.token == token && value.voiceRefPath == nil, "GET lost current saved settings")
            }),
            ("put_sends_both_tokens_exact_range_text_and_accepts_normalized_snapshot", {
                let client = try client(settings(saved: true))
                let value = try await client.saveReferenceSettings(id: "fixture", request: saveRequest())
                let body = try captured(method: "PUT", path: "/jobs/fixture/reference-settings")
                try require(Set(body.keys) == ["expected_token", "source", "start_frame", "end_frame", "text", "selection_token"]
                    && body["expected_token"] as? String == token && body["selection_token"] as? String == selectionToken
                    && body["source"] as? String == source && body["start_frame"] as? Int == 16_001 && body["end_frame"] as? Int == 32_002
                    && body["text"] as? String == "Selected text.", "PUT omitted or transformed selection identity")
                try require(value.voiceRefPath != source && value.voiceRefStartFrame == 0 && value.voiceRefEndFrame == 16_001
                    && value.voiceRefToken == savedToken && value.token == savedToken, "normalized snapshot response was rejected or replaced by draft")
            }),
            ("empty_reference_text_is_not_replaced_by_source_transcript", {
                let client = try client(settings(saved: true))
                _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest(text: nil))
                let body = try captured(method: "PUT", path: "/jobs/fixture/reference-settings")
                try require(body["text"] == nil || body["text"] is NSNull, "nil reference text was invented")
            }),
            ("conflict_is_reported_once_without_automatic_save_retry", {
                let client = try client(["error": ["code": "REFERENCE_CONFLICT", "message": "changed"]], status: 409)
                do {
                    _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest())
                    throw Failure.failed("conflict was accepted")
                } catch SidecarError.api(let status, let code, _, _) {
                    try require(status == 409 && code == "REFERENCE_CONFLICT", "conflict detail lost")
                }
                _ = try captured(method: "PUT", path: "/jobs/fixture/reference-settings")
            }),
            ("lost_save_response_is_not_replayed", {
                let client = try client(settings(saved: true), error: URLError(.networkConnectionLost))
                try await rejects { _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest()) }
                _ = try captured(method: "PUT", path: "/jobs/fixture/reference-settings")
            }),
            ("invalid_local_inspection_ranges_send_zero_requests", {
                let client = try client(inspection())
                for (first, last): (Int?, Int?) in [(nil, 3), (0, nil), (-1, 2), (2, 2), (3, 2)] {
                    try await rejects { _ = try await client.inspectReference(source: source, startFrame: first, endFrame: last) }
                }
                try require(ReferenceProtocol.wire.captured().isEmpty, "invalid preview reached transport")
            }),
            ("invalid_local_save_ranges_send_zero_requests", {
                let client = try client(settings(saved: true))
                for (first, last) in [(-1, 2), (2, 2), (3, 2), (0, Int.max)] {
                    try await rejects { _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest(start: first, end: last)) }
                }
                try require(ReferenceProtocol.wire.captured().isEmpty, "invalid save range reached transport")
            }),
            ("invalid_local_save_tokens_send_zero_requests", {
                let client = try client(settings(saved: true))
                for request in [saveRequest(expected: "bad"), saveRequest(selection: "bad")] {
                    try await rejects { _ = try await client.saveReferenceSettings(id: "fixture", request: request) }
                }
                try require(ReferenceProtocol.wire.captured().isEmpty, "invalid token reached transport")
            }),
            ("invalid_local_paths_and_text_send_zero_requests", {
                let client = try client(settings(saved: true))
                for path in ["relative.wav", "/unsafe\0.wav"] {
                    try await rejects { _ = try await client.inspectReference(source: path) }
                    try await rejects { _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest(source: path)) }
                }
                for text in ["bad\0text", String(repeating: "a", count: 4097)] {
                    try await rejects { _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest(text: text)) }
                }
                try require(ReferenceProtocol.wire.captured().isEmpty, "invalid path or text reached transport")
            }),
            ("get_rejects_another_job_response", {
                let client = try client(settings(job: "other"))
                try await rejects { _ = try await client.referenceSettings(id: "fixture") }
                _ = try captured(method: "GET", path: "/jobs/fixture/reference-settings")
            }),
            ("save_rejects_another_job_response_without_retry", {
                let client = try client(settings(job: "other", saved: true))
                try await rejects { _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest()) }
                _ = try captured(method: "PUT", path: "/jobs/fixture/reference-settings")
            }),
            ("malformed_settings_response_is_not_a_successful_save", {
                var response = settings(saved: true); response["voice_ref_end_frame"] = NSNull()
                let client = try client(response)
                try await rejects { _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest()) }
                _ = try captured(method: "PUT", path: "/jobs/fixture/reference-settings")
            }),
            ("unsupported_settings_version_is_rejected", {
                var response = settings(); response["schema_version"] = 2
                let client = try client(response)
                try await rejects { _ = try await client.referenceSettings(id: "fixture") }
            }),
            ("invalid_snapshot_path_is_rejected", {
                var response = settings(saved: true); response["voice_ref_path"] = "relative.wav"
                let client = try client(response)
                try await rejects { _ = try await client.saveReferenceSettings(id: "fixture", request: saveRequest()) }
            }),
            ("inspection_response_must_match_requested_frames", {
                let client = try client(inspection(start: 16_000, end: 32_001))
                try await rejects { _ = try await client.inspectReference(source: source, startFrame: 16_001, endFrame: 32_002) }
            }),
            ("inspection_duration_and_frame_count_must_agree", {
                var response = inspection(); response["total_frames"] = 64_000
                let client = try client(response)
                try await rejects { _ = try await client.inspectReference(source: source) }
            }),
            ("inspection_rejects_unrecognized_quality_claims", {
                var response = inspection(); response["scope"] = "verified_voice_quality"
                let client = try client(response)
                try await rejects { _ = try await client.inspectReference(source: source) }
            }),
            ("processing_preview_posts_flat_fields_and_null_text_once", {
                let client = try client(processingPreview()); let value = try await client.previewReferenceProcessing(id: "fixture", request: processingRequest())
                let body = try captured(method: "POST", path: "/jobs/fixture/reference-processing/preview")
                try require(value.changesAudio && body["text"] is NSNull && body["preview_token"] == nil && body["reference"] == nil && body.count == 7, "preview body/nullable text wrong")
            }),
            ("processing_preview_rejects_wrong_job_or_recipe", {
                var response = processingPreview(); response["job_id"] = "other"
                let client = try client(response)
                try await rejects { _ = try await client.previewReferenceProcessing(id: "fixture", request: processingRequest()) }
            }),
            ("processing_preview_rejects_commit_token_before_transport", {
                let client = try client(processingPreview())
                try await rejects { _ = try await client.previewReferenceProcessing(id: "fixture", request: processingRequest(save: true)) }
                try require(ReferenceProtocol.wire.captured().isEmpty, "invalid preview request sent")
            }),
            ("processing_preview_rejects_malformed_wav", {
                var response = processingPreview(); var audio = processingAudio(sample: 2000); audio["wav_base64"] = Data([1, 2]).base64EncodedString(); response["processed"] = audio
                let client = try client(response)
                try await rejects { _ = try await client.previewReferenceProcessing(id: "fixture", request: processingRequest()) }
            }),
            ("processing_preview_rejects_unbounded_base64", {
                var response = processingPreview(); var audio = processingAudio(sample: 2000); audio["wav_base64"] = String(repeating: "A", count: 2_796_208); response["processed"] = audio
                let client = try client(response)
                try await rejects { _ = try await client.previewReferenceProcessing(id: "fixture", request: processingRequest()) }
            }),
            ("processing_save_posts_preview_token_and_validates_saved_descriptor", {
                let client = try client(processingSettings()); let value = try await client.saveReferenceProcessing(id: "fixture", request: processingRequest(save: true))
                let body = try captured(method: "POST", path: "/jobs/fixture/reference-processing")
                try require(body.count == 8 && body["preview_token"] as? String == savedToken && value.processing != nil && value.voiceRefText == nil, "save token/text/descriptor lost")
            }),
            ("processing_save_rejects_descriptor_not_bound_to_current_reference", {
                var response = processingSettings(); response["voice_ref_path"] = "/synthetic/wrong.wav"
                let client = try client(response)
                try await rejects { _ = try await client.saveReferenceProcessing(id: "fixture", request: processingRequest(save: true)) }
            }),
            ("processing_lost_save_is_not_automatically_reposted", {
                let client = try client(processingSettings(), error: URLError(.networkConnectionLost))
                try await rejects { _ = try await client.saveReferenceProcessing(id: "fixture", request: processingRequest(save: true)) }
                _ = try captured(method: "POST", path: "/jobs/fixture/reference-processing")
            }),
            ("processing_undo_posts_only_current_cas_and_keeps_null_text", {
                let client = try client(processingSettings(undo: true)); let value = try await client.undoReferenceProcessing(id: "fixture", expectedToken: token)
                let body = try captured(method: "POST", path: "/jobs/fixture/reference-processing/undo")
                try require(Set(body.keys) == ["expected_token"] && body["expected_token"] as? String == token && value.processing == nil && value.voiceRefText == nil, "undo CAS or nullable text lost")
            }),
            ("processing_undo_rejects_still_processed_response", {
                let client = try client(processingSettings())
                try await rejects { _ = try await client.undoReferenceProcessing(id: "fixture", expectedToken: token) }
            }),
            ("inspection_missing_selection_is_rejected", {
                var response = inspection(); response.removeValue(forKey: "selection")
                let client = try client(response)
                try await rejects { _ = try await client.inspectReference(source: source) }
            }),
        ]
        var rows: [[String: String]] = []
        for (name, test) in tests {
            do { try await test(); rows.append(["name": name, "status": "PASS"]) }
            catch { rows.append(["name": name, "status": "FAIL", "reason": String(describing: error)]) }
        }
        let passed = rows.allSatisfy { $0["status"] == "PASS" }
        let output: [String: Any] = ["status": passed ? "PASS" : "FAIL", "tests": rows.count,
            "scope": "production_SidecarClient_URLProtocol_no_network_no_UI", "checks": rows]
        print(String(data: try data(output), encoding: .utf8)!)
        if !passed { throw Failure.failed("reference client behavior failed") }
    }
}
