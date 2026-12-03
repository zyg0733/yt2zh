import Foundation
import XCTest
@testable import YT2ZHCore

final class PlaybackSessionPolicyTests: XCTestCase {
    private func manifest(status: String = "pass", current: Bool = true) throws -> MediaManifest {
        let token = String(repeating: "a", count: 64)
        let file: [String: Any] = ["path": "/tmp/synthetic.wav", "relative_path": "06_dubbed.wav", "identity": ["size_bytes": 2000, "device": 1, "inode": 2, "modified_ns": 3, "changed_ns": 4], "current": true, "playable": true, "scope": "file_identity_not_decode_or_perceptual"]
        let source: [[String: Any]] = [["segment_id": 1, "start_ms": 0, "end_ms": 1000, "original": "one", "translated": "一"], ["segment_id": 2, "start_ms": 1500, "end_ms": 2500, "original": "two", "translated": "二"]]
        let rendered: [[String: Any]] = [["segment_id": 1, "start_ms": 200, "end_ms": 700, "original": "one", "translated": "实际配音一"], ["segment_id": 2, "start_ms": 1500, "end_ms": 2200, "original": "two", "translated": "二"]]
        let data = try JSONSerialization.data(withJSONObject: ["schema_version": 1, "revision": token, "revision_number": 1, "result_token": token, "result_state": "current", "result_current": current, "quality": ["status": status, "report_token": token, "requires_acknowledgement": status == "warning", "scope": "signal_checks_not_perceptual"], "source_audio": file, "dubbed_audio": file, "cues": ["source": source, "rendered": rendered], "manifest_token": token, "lease_id": "test-lease"])
        return try JSONDecoder().decode(MediaManifest.self, from: data)
    }
    func testDecodeAtomicManifest() throws { let value = try manifest(); XCTAssertTrue(value.isSupported); XCTAssertTrue(value.canPlayDubbed); XCTAssertEqual(value.leaseID, "test-lease") }
    func testUnknownQualityBlocksDubbed() throws { XCTAssertFalse(try manifest(status: "unknown").canPlayDubbed) }
    func testBlockedQualityBlocksDubbed() throws { XCTAssertFalse(try manifest(status: "blocked").canPlayDubbed) }
    func testWarningAllowsAuditionButRetainsAcknowledgement() throws { let value = try manifest(status: "warning"); XCTAssertTrue(value.canPlayDubbed); XCTAssertTrue(value.quality.requiresAcknowledgement) }
    func testStaleResultBlocksDubbed() throws { XCTAssertFalse(try manifest(current: false).canPlayDubbed) }
    func testLeaseRejectsPathCharacters() { XCTAssertFalse(MediaManifest.validLeaseID("../escape")); XCTAssertFalse(MediaManifest.validLeaseID("")); XCTAssertTrue(MediaManifest.validLeaseID(UUID().uuidString)) }
    func testStableRequestIDEncoding() throws { let id = UUID().uuidString.lowercased(); let data = try JSONEncoder().encode(MediaOpenRequest(requestID: id)); XCTAssertEqual((try JSONSerialization.jsonObject(with: data) as? [String: String])?["request_id"], id) }
    func testOldOpenResponseDoesNotInstallAfterOwnerSwitch() throws { var state = PlaybackSessionPolicy(); let first = UUID(); let generation = state.begin(owner: first); _ = state.begin(owner: UUID()); XCTAssertFalse(state.install(try manifest(), owner: first, generation: generation)) }
    func testOldOpenResponseDoesNotInstallAfterStop() throws { var state = PlaybackSessionPolicy(); let owner = UUID(); let generation = state.begin(owner: owner); state.stop(); XCTAssertFalse(state.install(try manifest(), owner: owner, generation: generation)) }
    func testHighlightUsesClockAndIndependentSelection() throws { var state = PlaybackSessionPolicy(); let owner = UUID(); let generation = state.begin(owner: owner); XCTAssertTrue(state.install(try manifest(), owner: owner, generation: generation)); state.selectSegment(2); state.updateClock(0.5); XCTAssertEqual(state.activeID, 1); XCTAssertEqual(state.selectedID, 2) }
    func testGapAndExactEndClearHighlight() throws { var state = PlaybackSessionPolicy(); let owner = UUID(); let generation = state.begin(owner: owner); _ = state.install(try manifest(), owner: owner, generation: generation); state.updateClock(1); XCTAssertNil(state.activeID); state.updateClock(1.2); XCTAssertNil(state.activeID); state.updateClock(1.5); XCTAssertEqual(state.activeID, 2); state.updateClock(2.5); XCTAssertNil(state.activeID) }
    func testAudioSwitchPreservesClockUsesRenderedCue() throws { var state = PlaybackSessionPolicy(); let owner = UUID(); let generation = state.begin(owner: owner); _ = state.install(try manifest(), owner: owner, generation: generation); state.updateClock(0.8); XCTAssertEqual(state.activeID, 1); XCTAssertTrue(state.selectAudioTrack(.dubbed)); XCTAssertEqual(state.currentSeconds, 0.8); XCTAssertNil(state.activeID); state.updateClock(0.4); XCTAssertEqual(state.activeCue?.translated, "实际配音一") }
    func testCannotSelectUnverifiedDubbed() throws {
        var state = PlaybackSessionPolicy()
        let owner = UUID()
        let generation = state.begin(owner: owner)
        XCTAssertTrue(state.install(try manifest(), owner: owner, generation: generation))
        XCTAssertTrue(state.selectAudioTrack(.dubbed))
        state.updateClock(0.4)
        XCTAssertEqual(state.activeCue?.translated, "实际配音一")
        XCTAssertTrue(state.install(try manifest(status: "unknown"), owner: owner, generation: generation))
        XCTAssertFalse(state.selectAudioTrack(.dubbed))
        XCTAssertEqual(state.audioTrack, .original)
        XCTAssertEqual(state.activeCue?.original, "one")
        state.stop()
        XCTAssertNil(state.activeCue)
    }
    func testManualScrollPausesFollowing() { var state = PlaybackSessionPolicy(); state.manualScroll(); XCTAssertFalse(state.shouldFollow); state.resumeFollowing(); XCTAssertTrue(state.shouldFollow) }
    func testEditingPausesFollowingUntilExplicitResume() { var state = PlaybackSessionPolicy(); state.setEditing(true); state.resumeFollowing(); XCTAssertFalse(state.shouldFollow); state.setEditing(false); XCTAssertTrue(state.shouldFollow); state.setEditing(true); state.setEditing(false); XCTAssertFalse(state.shouldFollow) }
    func testRealClockBoundaryState() { var state = PlaybackSessionPolicy(); state.updateSegmentEnd(1.5); state.updateClock(1.49); XCTAssertFalse(state.reachedSegmentEnd); state.updateClock(1.5); XCTAssertTrue(state.reachedSegmentEnd); state.stop(); XCTAssertFalse(state.reachedSegmentEnd) }
    func testInvalidClockDoesNotHighlight() throws { var state = PlaybackSessionPolicy(); let owner = UUID(); let generation = state.begin(owner: owner); _ = state.install(try manifest(), owner: owner, generation: generation); state.updateClock(.nan); XCTAssertNil(state.activeID); state.updateClock(-1); XCTAssertNil(state.activeID) }
    func testChangedFileIdentityRejectsOldManifestPath() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("media-identity-" + UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        let path = root.appendingPathComponent("audio.wav")
        try Data([1, 2, 3]).write(to: path)
        let identity = try XCTUnwrap(MediaFileIdentity.read(path.path))
        let media = ManifestMediaFile(path: path.path, relativePath: "audio.wav", identity: identity, current: true, playable: true, scope: "file_identity_not_decode_or_perceptual")
        XCTAssertEqual(media.verifiedURL, path)
        try Data([1, 2, 3, 4]).write(to: path)
        XCTAssertNil(media.verifiedURL)
    }
    func testMediaIdentityRejectsSymbolicLink() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("media-link-" + UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        let path = root.appendingPathComponent("audio.wav"); let link = root.appendingPathComponent("link.wav")
        try Data([1, 2, 3]).write(to: path)
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: path)
        XCTAssertNotNil(MediaFileIdentity.read(path.path)); XCTAssertNil(MediaFileIdentity.read(link.path))
    }
}
