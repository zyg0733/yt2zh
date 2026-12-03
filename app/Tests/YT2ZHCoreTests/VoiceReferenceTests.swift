import Foundation
import XCTest
@testable import YT2ZHCore

final class VoiceReferenceTests: XCTestCase {
    func testReferenceIdentityRejectsSameSizeOverwriteWithRestoredModificationDate() throws {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".wav")
        defer { try? FileManager.default.removeItem(at: file) }
        try Data([1, 2, 3, 4]).write(to: file)
        let date = try XCTUnwrap(FileManager.default.attributesOfItem(atPath: file.path)[.modificationDate] as? Date)
        let before = try XCTUnwrap(VoiceReferenceFileIdentity.read(file.path))
        try Data([4, 3, 2, 1]).write(to: file)
        try FileManager.default.setAttributes([.modificationDate: date], ofItemAtPath: file.path)
        XCTAssertNotEqual(before, VoiceReferenceFileIdentity.read(file.path))
        XCTAssertNil(VoiceReferenceFileIdentity.read(file.path + ".missing"))
    }
    private func report(duration: Double = 6, selected: Double = 6, scope: String = "reference_pcm_not_voice_quality", usable: Bool = true) -> VoiceReferenceInspection {
        VoiceReferenceInspection(schemaVersion: 1, scope: scope, durationSeconds: duration, selectedSeconds: selected,
                                 sampleRate: 16000, channels: 1, usable: usable, warnings: [], reason: usable ? nil : "silent",
                                 totalFrames: duration.isFinite && duration > 0 ? Int(duration * 16000) : 96000,
                                 selection: VoiceReferenceSelection(startFrame: 0, endFrame: Int(min(duration.isFinite && duration > 0 ? duration : 6, 8) * 16000), sampleRate: 16000, channels: 1,
                                    pcmSHA256: String(repeating: "a", count: 64), token: String(repeating: "b", count: 64)))
    }
    func testShortInspectionHasBoundedSupportedScope() { XCTAssertTrue(report().isSupported); XCTAssertFalse(report().needsSlice) }
    func testLongReferenceSelectsOnlyEightSeconds() { let r = report(duration: 15, selected: 8); XCTAssertTrue(r.isSupported); XCTAssertTrue(r.needsSlice) }
    func testInvalidDurationCannotBecomeUsable() {
        for value in [0, -1, Double.nan, Double.infinity] { XCTAssertFalse(report(duration: value).isSupported) }
    }
    func testWrongWindowOrQualityClaimIsRejected() {
        XCTAssertFalse(report(duration: 15, selected: 15).isSupported)
        XCTAssertFalse(report(duration: 6, selected: 5).isSupported)
        XCTAssertFalse(report(scope: "voice_quality_pass").isSupported)
    }
    func testSilentReferenceIsSupportedButNotUsable() { XCTAssertTrue(report(usable: false).isSupported); XCTAssertFalse(report(usable: false).usable) }
    func testOldSourceOrConnectionCannotReadNewReport() {
        var state = VoiceReferenceRequestState(); let connection = UUID()
        let key = VoiceReferenceKey(source: "synthetic.wav", connectionIdentity: connection)
        let request = state.begin(key)
        XCTAssertTrue(state.complete(report(), request: request, connection: connection))
        XCTAssertNil(state.report(for: VoiceReferenceKey(source: "different.wav", connectionIdentity: connection)))
        XCTAssertNil(state.report(for: VoiceReferenceKey(source: key.source, connectionIdentity: UUID())))
    }
    func testLateSuccessAndFailureDoNotReplaceCurrentReport() {
        var state = VoiceReferenceRequestState(); let connection = UUID()
        let key = VoiceReferenceKey(source: "synthetic.wav", connectionIdentity: connection)
        let old = state.begin(key); let current = state.begin(key)
        XCTAssertTrue(state.complete(report(), request: current, connection: connection))
        XCTAssertFalse(state.complete(report(usable: false), request: old, connection: connection))
        state.fail("old error", request: old, connection: connection)
        XCTAssertTrue(state.report?.usable == true); XCTAssertNil(state.error)
    }
    func testCloseInvalidatesLateResult() {
        var state = VoiceReferenceRequestState(); let connection = UUID()
        let request = state.begin(VoiceReferenceKey(source: "synthetic.wav", connectionIdentity: connection))
        state.cancel(); XCTAssertFalse(state.complete(report(), request: request, connection: connection)); XCTAssertNil(state.report)
    }
    func testNilConnectionOrFutureReportCannotInstall() {
        var state = VoiceReferenceRequestState()
        let request = state.begin(VoiceReferenceKey(source: "synthetic.wav", connectionIdentity: nil))
        XCTAssertFalse(state.complete(report(), request: request, connection: nil))
    }
    func testSnapshotRequiresOwnedAudioCurrentRevisionAndReceiptToken() {
        let token = String(repeating: "a", count: 64)
        func snapshot(audio: String, revision: String = token) -> TaskVoiceReference {
            TaskVoiceReference(schemaVersion: 1, scope: "task_reference_snapshot_not_voice_quality", state: "current",
                revision: revision, audio: audio, text: "Synthetic reference.", inspection: report(), token: token)
        }
        XCTAssertTrue(snapshot(audio: "05_ref.wav").isSupported)
        XCTAssertFalse(snapshot(audio: "../outside.wav").isSupported)
        XCTAssertFalse(snapshot(audio: "05_ref.wav", revision: "bad").isSupported)
    }
    func testUnavailableSnapshotContainsNoStaleContent() {
        let r = TaskVoiceReference(schemaVersion: 1, scope: "task_reference_snapshot_not_voice_quality", state: "unavailable",
                                  revision: String(repeating: "a", count: 64), audio: nil, text: nil, inspection: nil, token: nil)
        XCTAssertTrue(r.isSupported)
    }
}
