import Foundation
import XCTest
@testable import YT2ZHCore

final class ReferenceProcessingTests: XCTestCase {
    private let token = String(repeating: "a", count: 64)
    private func wav(frames: Int = 8000, channels: Int = 1, rate: Int = 8000) -> Data {
        var bytes = Data()
        func word(_ n: Int) { bytes.append(UInt8(n & 255)); bytes.append(UInt8((n >> 8) & 255)) }
        func dword(_ n: Int) { word(n); word(n >> 16) }
        bytes.append(contentsOf: "RIFF".utf8); dword(36 + frames * channels * 2); bytes.append(contentsOf: "WAVEfmt ".utf8)
        dword(16); word(1); word(channels); dword(rate); dword(rate * channels * 2); word(channels * 2); word(16)
        bytes.append(contentsOf: "data".utf8); dword(frames * channels * 2)
        bytes.append(Data(repeating: 3, count: frames * channels * 2)); return bytes
    }
    private func audio() throws -> [String: Any] {
        ["wav_base64": wav().base64EncodedString(), "wav_sha256": token, "pcm_sha256": token, "frames": 8000,
         "sample_rate": 8000, "channels": 1, "peak_dbfs": -10, "rms_dbfs": -20, "clipped_samples": 0]
    }
    private func preview() throws -> [String: Any] {
        ["schema_version": 1, "scope": "reference_processing_preview_not_voice_quality", "job_id": "fixture",
         "expected_token": token, "selection_token": token, "token": token,
         "recipe": ["version": 1, "normalize_peak": false, "trim_edges": false], "text": NSNull(),
         "original": try audio(), "processed": try audio(), "removed_start_frames": 0, "removed_end_frames": 0,
         "gain_db": 0, "changes_audio": false, "warnings": []]
    }
    private func decode<T: Decodable>(_ value: Any, _ type: T.Type) throws -> T {
        try JSONDecoder().decode(type, from: JSONSerialization.data(withJSONObject: value))
    }
    func testRecipeHasExplicitDefaultsAndExactFields() throws {
        let value = try JSONSerialization.jsonObject(with: JSONEncoder().encode(ReferenceProcessingRecipe())) as! [String: Any]
        XCTAssertEqual(Set(value.keys), ["version", "normalize_peak", "trim_edges"])
        XCTAssertEqual(value["normalize_peak"] as? Bool, false); XCTAssertEqual(value["trim_edges"] as? Bool, false)
    }
    func testRecipeRejectsNumericBooleanMissingOrUnknownFields() throws {
        for value: [String: Any] in [["version": 1, "normalize_peak": 1, "trim_edges": false],
            ["version": 1, "normalize_peak": false], ["version": 1, "normalize_peak": false, "trim_edges": false, "denoise": true]] {
            XCTAssertThrowsError(try decode(value, ReferenceProcessingRecipe.self))
        }
        XCTAssertFalse(ReferenceProcessingRecipe(version: 2).isSupported)
    }
    func testPreviewRequestFlattensFieldsAndPreservesNullText() throws {
        let request = ReferenceProcessingRequest(reference: .init(expectedToken: token, source: "/tmp/ref.wav", startFrame: 0,
            endFrame: 8000, text: nil, selectionToken: token), recipe: .init())
        let value = try JSONSerialization.jsonObject(with: JSONEncoder().encode(request)) as! [String: Any]
        XCTAssertTrue(request.isSupported); XCTAssertTrue(value["text"] is NSNull)
        XCTAssertNil(value["preview_token"]); XCTAssertNil(value["reference"])
        XCTAssertEqual(Set(value.keys), ["expected_token", "source", "start_frame", "end_frame", "text", "selection_token", "recipe"])
    }
    func testSaveRequestAddsOnlyPreviewToken() throws {
        let request = ReferenceProcessingRequest(reference: .init(expectedToken: token, source: "/tmp/ref.wav", startFrame: 0,
            endFrame: 8000, text: "a", selectionToken: token), recipe: .init(normalizePeak: true), previewToken: token)
        let value = try JSONSerialization.jsonObject(with: JSONEncoder().encode(request)) as! [String: Any]
        XCTAssertTrue(request.isSupported); XCTAssertEqual(value["preview_token"] as? String, token)
        XCTAssertEqual(value.count, 8)
    }
    func testValidBoundedPCM16WAVDecodesWithoutLosingBytes() throws {
        let value = try decode(audio(), ReferenceProcessedAudio.self)
        XCTAssertTrue(value.isSupported); XCTAssertEqual(value.decodedWAV()?.wav, wav()); XCTAssertEqual(value.decodedWAV()?.pcm.count, 16000)
    }
    func testWAVHeaderCannotClaimOtherFramesOrRate() throws {
        for (key, bad) in [("frames", 7999), ("sample_rate", 16000), ("channels", 2)] {
            var value = try audio(); value[key] = bad
            XCTAssertNil(try decode(value, ReferenceProcessedAudio.self).decodedWAV())
        }
    }
    func testTruncatedAndOverlongWAVAreRejected() throws {
        var value = try audio(); value["wav_base64"] = wav().dropLast().base64EncodedString()
        XCTAssertNil(try decode(value, ReferenceProcessedAudio.self).decodedWAV())
        value["wav_base64"] = String(repeating: "A", count: 2_796_208)
        XCTAssertNil(try decode(value, ReferenceProcessedAudio.self).decodedWAV())
    }
    func testProcessingBoundsDoNotExpandExistingReferenceFormatSupport() throws {
        for (key, bad) in [("frames", 64001), ("sample_rate", 96000), ("channels", 8), ("clipped_samples", -1)] {
            var value = try audio(); value[key] = bad
            XCTAssertFalse(try decode(value, ReferenceProcessedAudio.self).isSupported)
        }
    }
    func testPreviewMatchesTaskCASSelectionRecipeAndNullableText() throws {
        let value = try decode(preview(), ReferenceProcessingPreview.self)
        let request = ReferenceProcessingRequest(reference: .init(expectedToken: token, source: "/tmp/ref.wav", startFrame: 0,
            endFrame: 8000, text: nil, selectionToken: token), recipe: .init())
        XCTAssertTrue(value.matches(jobID: "fixture", request: request))
        XCTAssertFalse(value.matches(jobID: "other", request: request))
        var mismatch = request; mismatch = .init(reference: .init(expectedToken: token, source: "/tmp/ref.wav", startFrame: 0,
            endFrame: 8000, text: "", selectionToken: token), recipe: .init())
        XCTAssertFalse(value.matches(jobID: "fixture", request: mismatch))
    }
    func testPreviewRejectsImpossibleTrimAndUnrequestedGain() throws {
        for (key, bad): (String, Any) in [("removed_start_frames", 1), ("removed_end_frames", -1), ("gain_db", 3),
            ("changes_audio", true), ("scope", "voice_quality_pass"), ("expected_token", "invalid")] {
            var value = try preview(); value[key] = bad
            XCTAssertFalse(try decode(value, ReferenceProcessingPreview.self).isSupported, key)
        }
    }
    func testPreviewFramesAndSignalStatisticsAreConsistent() throws {
        var value = try preview(); var second = try audio(); second["rms_dbfs"] = -1; value["processed"] = second
        XCTAssertFalse(try decode(value, ReferenceProcessingPreview.self).isSupported)
        second = try audio(); second["sample_rate"] = 16000; value["processed"] = second
        XCTAssertFalse(try decode(value, ReferenceProcessingPreview.self).isSupported)
    }
    func testSavedProcessingBindsCurrentPathRangeSelectionAndText() throws {
        var a = try audio(); a.removeValue(forKey: "wav_base64"); a["path"] = "/tmp/original.wav"; a["selection_token"] = token
        var b = a; b["path"] = "/tmp/processed.wav"; b["wav_sha256"] = String(repeating: "b", count: 64)
        let saved: [String: Any] = ["schema_version": 1, "token": token, "recipe": ["version": 1, "normalize_peak": false, "trim_edges": false],
            "text": NSNull(), "original": a, "processed": b, "removed_start_frames": 0, "removed_end_frames": 0, "gain_db": 0, "warnings": []]
        var settings: [String: Any] = ["schema_version": 1, "job_id": "fixture", "token": token, "state": "done", "can_edit": true,
            "clone_voice": true, "voice_ref_path": "/tmp/processed.wav", "voice_ref_text": NSNull(), "voice_ref_start_frame": 0,
            "voice_ref_end_frame": 8000, "voice_ref_token": token, "processing": saved]
        XCTAssertTrue(try decode(settings, TaskReferenceSettings.self).isSupported)
        for (key, bad): (String, Any) in [("voice_ref_path", "/tmp/original.wav"), ("voice_ref_text", "invented"),
            ("voice_ref_start_frame", 1), ("voice_ref_end_frame", 7999), ("clone_voice", false)] {
            var invalid = settings; invalid[key] = bad
            XCTAssertFalse(try decode(invalid, TaskReferenceSettings.self).isSupported, key)
        }
        settings["processing"] = NSNull(); XCTAssertTrue(try decode(settings, TaskReferenceSettings.self).isSupported)
    }
    func testUnicodeTextIdentityDoesNotNormalizePreviewConsent() throws {
        var raw = try preview(); raw["text"] = "e\u{301}"
        let value = try decode(raw, ReferenceProcessingPreview.self)
        let request = ReferenceProcessingRequest(reference: .init(expectedToken: token, source: "/tmp/ref.wav", startFrame: 0,
            endFrame: 8000, text: "é", selectionToken: token), recipe: .init())
        XCTAssertFalse(value.matches(jobID: "fixture", request: request))
    }
}
