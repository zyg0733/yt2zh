import Foundation
import XCTest
@testable import YT2ZHCore

final class PlaybackWordPolicyTests: XCTestCase {
    private func manifest(status: String = "pass", original: String = "Hello 👩‍💻 world!", changedWords: ((inout [String: Any]) -> Void)? = nil) throws -> MediaManifest {
        let token = String(repeating: "a", count: 64)
        let file: [String: Any] = ["path": "/tmp/synthetic.wav", "relative_path": "06_dubbed.wav",
            "identity": ["size_bytes": 2000, "device": 1, "inode": 2, "modified_ns": 3, "changed_ns": 4],
            "current": true, "playable": true, "scope": "file_identity_not_decode_or_perceptual"]
        let translated = "你好，世界！"
        let source: [[String: Any]] = [["segment_id": 1, "start_ms": 0, "end_ms": 1000,
            "original": original, "translated": "旧保存译文"]]
        let rendered: [[String: Any]] = [["segment_id": 1, "start_ms": 200, "end_ms": 1400,
            "original": original, "translated": translated]]
        let subtitles: [[String: Any]] = [["segment_id": 1, "start_ms": 300, "end_ms": 1100,
            "original": original, "translated": translated]]
        var words: [String: Any] = ["source": [
            word("Hello", start: 100, end: 300, textStart: 0, textEnd: 5),
            word("world", start: 500, end: 900, textStart: 10, textEnd: 15)], "dubbed": [
            word("你好", start: 300, end: 600, textStart: 0, textEnd: 2),
            word("世界", start: 700, end: 1100, textStart: 3, textEnd: 5)]]
        changedWords?(&words)
        let raw: [String: Any] = ["schema_version": 1, "revision": token, "revision_number": 1,
            "result_token": token, "result_state": "current", "result_current": true,
            "quality": ["status": status, "report_token": token, "requires_acknowledgement": status == "warning", "scope": "signal_checks_not_perceptual"],
            "source_audio": file, "dubbed_audio": file, "cues": ["source": source, "rendered": rendered, "subtitles": subtitles],
            "word_cues": words, "manifest_token": token, "lease_id": "test-lease"]
        return try JSONDecoder().decode(MediaManifest.self, from: JSONSerialization.data(withJSONObject: raw))
    }
    private func word(_ text: String, start: Int64, end: Int64, textStart: Int, textEnd: Int) -> [String: Any] {
        ["segment_id": 1, "text": text, "start_ms": start, "end_ms": end, "text_start": textStart, "text_end": textEnd]
    }
    private func policy(_ manifest: MediaManifest) throws -> PlaybackSessionPolicy {
        var state = PlaybackSessionPolicy()
        let owner = UUID(), generation = state.begin(owner: owner)
        XCTAssertTrue(state.install(manifest, owner: owner, generation: generation))
        return state
    }
    func testSourceAndActualDubbedWordsValidateWithDifferentSavedTranslation() throws {
        XCTAssertTrue(try manifest().isSupported)
    }
    func testOriginalTrackHighlightsOriginalWordOnly() throws {
        var state = try policy(manifest())
        state.updateClock(0.55)
        XCTAssertEqual(state.activeWord?.text, "world")
        XCTAssertEqual(state.currentWords, state.manifest?.wordCues?.source)
    }
    func testTrackSwitchPreservesClockAndUsesActualDubbedText() throws {
        var state = try policy(manifest())
        state.updateClock(0.55)
        XCTAssertEqual(state.activeWord?.text, "world")
        XCTAssertTrue(state.selectAudioTrack(.dubbed))
        XCTAssertEqual(state.currentSeconds, 0.55)
        XCTAssertEqual(state.activeWord?.text, "你好")
        XCTAssertEqual(state.activeCue?.translated, "你好，世界！")
    }
    func testWordGapAndExactEndClearPreviousWord() throws {
        var state = try policy(manifest())
        state.updateClock(0.299); XCTAssertEqual(state.activeWord?.text, "Hello")
        state.updateClock(0.3); XCTAssertNil(state.activeWord)
        state.updateClock(0.45); XCTAssertNil(state.activeWord)
        state.updateClock(0.5); XCTAssertEqual(state.activeWord?.text, "world")
        state.updateClock(0.9); XCTAssertNil(state.activeWord)
    }
    func testInvalidClockDoesNotKeepStaleWord() throws {
        var state = try policy(manifest())
        state.updateClock(0.55); XCTAssertNotNil(state.activeWord)
        state.updateClock(.nan); XCTAssertNil(state.activeWord)
        state.updateClock(-1); XCTAssertNil(state.activeWord)
    }
    func testQualityUnavailableStillPreservesOriginalWordAxis() throws {
        for status in ["unknown", "blocked"] {
            var state = try policy(manifest(status: status))
            state.updateClock(0.55)
            XCTAssertEqual(state.activeWord?.text, "world")
            XCTAssertFalse(state.selectAudioTrack(.dubbed))
        }
    }
    func testEmptyWordAxesRetainCueHighlightAndFullAuditionRange() throws {
        var state = try policy(manifest(changedWords: { $0 = ["source": [], "dubbed": []] }))
        state.updateClock(0.55)
        XCTAssertEqual(state.activeID, 1); XCTAssertNil(state.activeWord)
        XCTAssertTrue(state.selectAudioTrack(.dubbed))
        XCTAssertEqual(state.activeID, 1); XCTAssertNil(state.activeWord)
        XCTAssertEqual(state.manifest?.cues.rendered.first?.startMS, 200)
        XCTAssertEqual(state.manifest?.cues.rendered.first?.endMS, 1400)
        XCTAssertEqual(state.currentCues.first?.startMS, 300)
        XCTAssertEqual(state.currentCues.first?.endMS, 1100)
    }
    func testUnicodeScalarOffsetsPreserveEmojiPrefix() throws {
        let word = try XCTUnwrap(manifest().wordCues?.source.last)
        let fragments = try XCTUnwrap(PlaybackWordPolicy.fragments("Hello 👩‍💻 world!", word: word))
        XCTAssertEqual(fragments.prefix, "Hello 👩‍💻 ")
        XCTAssertEqual(fragments.active, "world")
        XCTAssertEqual(fragments.suffix, "!")
    }
    func testChinesePunctuationIsPreservedOutsideActiveWord() throws {
        let word = try XCTUnwrap(manifest().wordCues?.dubbed.last)
        XCTAssertEqual(PlaybackWordPolicy.fragments("你好，世界！", word: word),
            .init(prefix: "你好，", active: "世界", suffix: "！"))
        XCTAssertNil(PlaybackWordPolicy.fragments("旧保存译文", word: word))
    }
    func testUTF16OrWrongTextOffsetsInvalidateManifest() throws {
        let value = try manifest(changedWords: { $0["source"] = [self.word("world", start: 500, end: 900, textStart: 12, textEnd: 17)] })
        XCTAssertFalse(value.isSupported)
    }
    func testPartialWordAxisCannotClaimCompleteSentenceEvidence() throws {
        let value = try manifest(changedWords: { $0["source"] = [self.word("Hello", start: 100, end: 300, textStart: 0, textEnd: 5)] })
        XCTAssertFalse(value.isSupported)
    }
    func testEmojiVariationSelectorDoesNotRequireInventedWordTiming() throws {
        let value = try manifest(original: "Hello ❤️ world!", changedWords: { $0["source"] = [
            self.word("Hello", start: 100, end: 300, textStart: 0, textEnd: 5),
            self.word("world", start: 500, end: 900, textStart: 9, textEnd: 14)] })
        XCTAssertTrue(value.isSupported)
        XCTAssertFalse(PlaybackWordPolicy.requiresWordCoverage("\u{FE0F}"))
        let word = try XCTUnwrap(value.wordCues?.source.last)
        XCTAssertEqual(PlaybackWordPolicy.fragments("Hello ❤️ world!", word: word)?.prefix, "Hello ❤️ ")
    }
    func testKeycapMarksDoNotRequireInventedTimingButItsNumberDoes() throws {
        let value = try manifest(original: "1️⃣你好", changedWords: { $0["source"] = [
            self.word("1", start: 100, end: 300, textStart: 0, textEnd: 1),
            self.word("你好", start: 500, end: 900, textStart: 3, textEnd: 5)] })
        XCTAssertTrue(value.isSupported)
        XCTAssertFalse(PlaybackWordPolicy.requiresWordCoverage("\u{20E3}"))
        XCTAssertTrue(PlaybackWordPolicy.requiresWordCoverage("1"))
    }
    func testCompatibilityLetterStillRequiresCoverageAfterNormalization() throws {
        let value = try manifest(original: "Ⓐ好", changedWords: { $0["source"] = [self.word("好", start: 500, end: 900, textStart: 1, textEnd: 2)] })
        XCTAssertFalse(value.isSupported)
        XCTAssertTrue(PlaybackWordPolicy.requiresWordCoverage("Ⓐ"))
    }
    func testWordOutsideCompleteCueOrUnknownSegmentIsRejected() throws {
        for item in [word("Hello", start: 100, end: 1100, textStart: 0, textEnd: 5),
                     word("Hello", start: -1, end: 300, textStart: 0, textEnd: 5),
                     word("Hello", start: 100, end: 100, textStart: 0, textEnd: 5)] {
            XCTAssertFalse(try manifest(changedWords: { $0["source"] = [item] }).isSupported)
        }
        var item = word("Hello", start: 100, end: 300, textStart: 0, textEnd: 5); item["segment_id"] = 9
        XCTAssertFalse(try manifest(changedWords: { $0["source"] = [item] }).isSupported)
    }
    func testOverlappingOrReorderedWordsAreRejected() throws {
        XCTAssertFalse(try manifest(changedWords: { $0["source"] = [
            self.word("Hello", start: 100, end: 600, textStart: 0, textEnd: 5),
            self.word("world", start: 500, end: 900, textStart: 10, textEnd: 15)] }).isSupported)
        XCTAssertFalse(try manifest(changedWords: { $0["source"] = [
            self.word("world", start: 100, end: 300, textStart: 10, textEnd: 15),
            self.word("Hello", start: 500, end: 900, textStart: 0, textEnd: 5)] }).isSupported)
    }
    func testInvalidScalarRangeDoesNotProduceHighlightFragments() {
        XCTAssertNil(PlaybackWordPolicy.scalarSubstring("好👩‍💻", start: -1, end: 2))
        XCTAssertNil(PlaybackWordPolicy.scalarSubstring("好👩‍💻", start: 0, end: Int.max))
        XCTAssertNil(PlaybackWordPolicy.scalarSubstring("好👩‍💻", start: 3, end: 2))
    }
    func testReplacingOwnerDropsOldWordAxis() throws {
        var state = try policy(manifest())
        state.updateClock(0.55); XCTAssertNotNil(state.activeWord)
        _ = state.begin(owner: UUID())
        XCTAssertTrue(state.currentWords.isEmpty); XCTAssertNil(state.activeWord)
        state.stop(); XCTAssertTrue(state.currentWords.isEmpty)
    }
}
