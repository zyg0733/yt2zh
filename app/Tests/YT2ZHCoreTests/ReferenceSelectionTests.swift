import Foundation
import XCTest
@testable import YT2ZHCore

final class ReferenceSelectionTests: XCTestCase {
    private let token = String(repeating: "a", count: 64)
    private func inspection(start: Int = 48000, end: Int = 96000) -> VoiceReferenceInspection {
        VoiceReferenceInspection(schemaVersion: 1, scope: "reference_pcm_not_voice_quality", durationSeconds: 12,
            selectedSeconds: Double(end - start) / 24000, sampleRate: 24000, channels: 1, usable: true, warnings: [], reason: nil,
            totalFrames: 288000, selection: VoiceReferenceSelection(startFrame: start, endFrame: end, sampleRate: 24000,
                channels: 1, pcmSHA256: token, token: token))
    }
    private func settingsJSON() -> [String: Any] {
        ["schema_version": 1, "job_id": "fixture", "token": token, "state": "done", "can_edit": true, "clone_voice": true,
         "source_audio_path": "/tmp/job/01_source.wav", "voice_ref_path": "/tmp/job/.reference-inputs/snapshot.wav",
         "voice_ref_text": "reference", "voice_ref_start_frame": 0, "voice_ref_end_frame": 48000, "voice_ref_token": token]
    }
    private func decode(_ json: [String: Any]) throws -> TaskReferenceSettings {
        try JSONDecoder().decode(TaskReferenceSettings.self, from: JSONSerialization.data(withJSONObject: json))
    }
    func testSecondsNormalizeToActualSampleFrames() {
        XCTAssertEqual(VoiceReferenceRangePolicy.frames(startSeconds: 2.00002, endSeconds: 3.50002, sampleRate: 24000, totalFrames: 288000),
            VoiceReferenceFrameRange(start: 48000, end: 84000))
        XCTAssertEqual(VoiceReferenceRangePolicy.frames(startSeconds: 0.1, endSeconds: 8.1, sampleRate: 44100, totalFrames: 441000),
            VoiceReferenceFrameRange(start: 4410, end: 357210))
    }
    func testBadOrOverlongRangesNeverClampSilently() {
        for (start, end) in [(0.0, 8.0001), (-1, 2), (2, 2), (10, 13), (Double.nan, 3), (0, Double.infinity)] {
            XCTAssertNil(VoiceReferenceRangePolicy.frames(startSeconds: start, endSeconds: end, sampleRate: 24000, totalFrames: 288000))
        }
        XCTAssertNil(VoiceReferenceRangePolicy.frames(startSeconds: 1, endSeconds: 2, sampleRate: Int.max, totalFrames: Int.max))
        XCTAssertFalse(VoiceReferenceRangePolicy.validOptionalFrames(start: 0, end: nil))
    }
    func testArbitraryInspectionAcceptsOnlyBoundedSelection() {
        XCTAssertTrue(inspection().isSupported); XCTAssertTrue(inspection().needsSlice)
        XCTAssertFalse(inspection(start: 0, end: 216000).isSupported)
        XCTAssertFalse(inspection(start: 287999, end: 288001).isSupported)
    }
    func testDifferentRequestedWindowCannotInstallResponse() {
        var state = VoiceReferenceRequestState(); let connection = UUID()
        let request = state.begin(VoiceReferenceKey(source: "/tmp/input.wav", connectionIdentity: connection, startFrame: 0, endFrame: 48000))
        XCTAssertFalse(state.complete(inspection(), request: request, connection: connection)); XCTAssertNil(state.report); XCTAssertNotNil(state.error)
    }
    func testDefaultInspectionCannotClaimLaterWindow() {
        var state = VoiceReferenceRequestState(); let connection = UUID()
        let request = state.begin(VoiceReferenceKey(source: "/tmp/input.wav", connectionIdentity: connection))
        XCTAssertFalse(state.complete(inspection(), request: request, connection: connection))
    }
    func testTaskSettingsAcceptSnapshotAndOptionalAutomaticReference() throws {
        XCTAssertTrue(try decode(settingsJSON()).isSupported)
        var value = settingsJSON()
        for field in ["voice_ref_path", "voice_ref_text", "voice_ref_start_frame", "voice_ref_end_frame", "voice_ref_token"] { value[field] = NSNull() }
        XCTAssertTrue(try decode(value).isSupported)
    }
    func testMalformedOrRunningEditableSettingsRejected() throws {
        for (key, bad): (String, Any) in [("token", "bad"), ("voice_ref_path", "relative.wav"), ("voice_ref_text", "a\0b"), ("state", "running"), ("voice_ref_end_frame", 0)] {
            var value = settingsJSON(); value[key] = bad
            XCTAssertFalse(try decode(value).isSupported, key)
        }
        var partial = settingsJSON(); partial["voice_ref_start_frame"] = NSNull(); XCTAssertFalse(try decode(partial).isSupported)
    }
    func testSaveRequestBindsCASAndExactFrames() throws {
        let request = ReferenceSettingsSaveRequest(expectedToken: token, source: "/tmp/source.wav", startFrame: 48000,
            endFrame: 96000, text: "hello", selectionToken: String(repeating: "b", count: 64))
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(request)) as? [String: Any])
        XCTAssertTrue(request.isSupported); XCTAssertEqual(Set(json.keys), ["expected_token", "source", "start_frame", "end_frame", "text", "selection_token"])
        XCTAssertEqual(json["start_frame"] as? Int, 48000); XCTAssertEqual(json["selection_token"] as? String, String(repeating: "b", count: 64))
    }
    func testSourceOnlyManifestHasNoInventedRevisionAndCannotSelectDubbed() throws {
        let manifest = try sourceManifest()
        XCTAssertTrue(manifest.isSupported); XCTAssertNil(manifest.revision); XCTAssertFalse(manifest.canPlayDubbed)
        var state = PlaybackSessionPolicy(); let owner = UUID(); let generation = state.begin(owner: owner)
        XCTAssertTrue(state.install(manifest, owner: owner, generation: generation)); state.updateClock(3)
        XCTAssertNil(state.activeID); XCTAssertFalse(state.selectAudioTrack(.dubbed)); XCTAssertEqual(state.audioTrack, .original)
    }
    func testSourceOnlyManifestRejectsTargetClaimsAndHalfRevision() throws {
        for patch: [String: Any] in [["revision_number": 1], ["result_token": token], ["result_current": true], ["result_state": "current"],
            ["cues": ["source": [["segment_id": 1, "start_ms": 0, "end_ms": 1000, "original": "a", "translated": ""]], "rendered": []]]] {
            XCTAssertFalse(try sourceManifest(patch).isSupported)
        }
    }
    private func sourceManifest(_ patch: [String: Any] = [:]) throws -> MediaManifest {
        var json: [String: Any] = ["schema_version": 1, "revision": NSNull(), "revision_number": NSNull(), "result_token": NSNull(), "result_state": "missing", "result_current": false,
            "quality": ["status": "unavailable", "report_token": NSNull(), "requires_acknowledgement": false, "scope": "signal_checks_not_perceptual"],
            "source_audio": ["path": "/tmp/source.wav", "relative_path": "01_source.wav", "identity": ["size_bytes": 2000, "device": 1, "inode": 2, "modified_ns": 3, "changed_ns": 4], "current": true, "playable": true, "scope": "file_identity_not_decode_or_perceptual"],
            "cues": ["source": [], "rendered": []], "manifest_token": token, "lease_id": "synthetic-lease"]
        json.merge(patch) { _, new in new }
        return try JSONDecoder().decode(MediaManifest.self, from: JSONSerialization.data(withJSONObject: json))
    }
}
