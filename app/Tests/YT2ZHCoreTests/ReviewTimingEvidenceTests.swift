import Foundation
import XCTest
@testable import YT2ZHCore

final class ReviewTimingEvidenceTests: XCTestCase {
    private func evidence(_ changes: [String: Any] = [:]) throws -> ReviewTimingEvidence {
        var value: [String: Any] = ["schema_version": 1, "source_kind": "pcm_window_estimated",
            "source_window_start": 10, "source_window_end": 19, "capacity_seconds": 9.25,
            "original_tts_duration": 12.0, "alignment_input_duration": 10.0, "rendered_duration": 8.8,
            "window_original_duration": 12.5, "window_alignment_duration": 10.5, "window_rendered_duration": 9.0,
            "tempo": 1.14, "rewrite_count": 1, "subtitle_source": "acoustic_activity",
            "subtitle_start": 10.2, "subtitle_end": 18.5]
        value.merge(changes) { _, new in new }
        return try JSONDecoder().decode(ReviewTimingEvidence.self, from: JSONSerialization.data(withJSONObject: value))
    }
    func testCompleteEvidenceKeepsRawCandidateFinalAndSharedWindowDurationsDistinct() throws {
        let value = try evidence()
        XCTAssertTrue(value.isSupported)
        XCTAssertEqual(value.originalTTSDuration, 12); XCTAssertEqual(value.alignmentInputDuration, 10)
        XCTAssertEqual(value.renderedDuration, 8.8); XCTAssertEqual(value.windowOriginalDuration, 12.5)
        XCTAssertEqual(value.capacitySeconds, 9.25)
        XCTAssertTrue(value.sourceLabel.contains("估算")); XCTAssertTrue(value.subtitleLabel.contains("非逐词"))
    }
    func testKnownTextAlignmentHasDistinctEvidenceLabelFromSecondASRWords() throws {
        let value = try evidence(["subtitle_source": "forced_alignment"])
        XCTAssertTrue(value.isSupported)
        XCTAssertEqual(value.subtitleLabel, "配音字幕：已知文本强制对齐")
        XCTAssertNotEqual(value.subtitleLabel, try evidence(["subtitle_source": "service_words"]).subtitleLabel)
    }
    func testSourceOnlyEvidenceIsAvailableBeforeAnyDubbingWithoutInventedOutputMetrics() throws {
        let data = Data(#"{"schema_version":1,"source_kind":"service_words","rewrite_count":0,"subtitle_source":"unavailable"}"#.utf8)
        let value = try JSONDecoder().decode(ReviewTimingEvidence.self, from: data)
        XCTAssertTrue(value.isSupported); XCTAssertNil(value.originalTTSDuration); XCTAssertNil(value.renderedDuration)
        XCTAssertEqual(value.sourceLabel, "来源时间：服务词级定位")
        XCTAssertTrue(value.subtitleLabel.contains("尚无"))
    }
    func testUnknownSchemaOrTimingKindCannotBePresentedAsVerified() throws {
        XCTAssertFalse(try evidence(["schema_version": 2]).isSupported)
        XCTAssertFalse(try evidence(["source_kind": "future_alignment"]).isSupported)
        XCTAssertFalse(try evidence(["subtitle_source": "future_subtitles"]).isSupported)
    }
    func testNegativeDurationAndPartialRangesAreRejected() throws {
        XCTAssertFalse(try evidence(["original_tts_duration": -1]).isSupported)
        XCTAssertFalse(try evidence(["capacity_seconds": 0]).isSupported)
        XCTAssertFalse(try evidence(["source_window_end": NSNull()]).isSupported)
        XCTAssertFalse(try evidence(["subtitle_end": NSNull()]).isSupported)
        XCTAssertFalse(try evidence(["subtitle_start": 19, "subtitle_end": 10]).isSupported)
    }
    func testUnavailableSubtitleCannotCarryApparentAlignedBounds() throws {
        XCTAssertFalse(try evidence(["subtitle_source": "unavailable"]).isSupported)
        XCTAssertTrue(try evidence(["subtitle_source": "unavailable", "subtitle_start": NSNull(), "subtitle_end": NSNull()]).isSupported)
    }
    func testInvalidAttemptCountsAndZeroTempoAreRejected() throws {
        XCTAssertFalse(try evidence(["rewrite_count": -1]).isSupported)
        XCTAssertFalse(try evidence(["rewrite_count": 1000]).isSupported)
        XCTAssertFalse(try evidence(["tempo": 0]).isSupported)
    }
    func testOutputEvidenceDoesNotChangeDraftSourceIdentity() throws {
        let first = ReviewSegment(id: 1, start: 10, end: 19, text: "source", textZH: "译文", speaker: nil, renderedTextZH: nil)
        let second = ReviewSegment(id: 1, start: 10, end: 19, text: "source", textZH: "译文", speaker: nil,
            renderedTextZH: "缩短译文", timingEvidence: try evidence())
        XCTAssertTrue(first.hasSameSource(as: second)); XCTAssertTrue(second.hasSupportedEvidence)
    }
    func testInvalidTimingEvidenceCannotLeakOtherOutputFieldsAsCurrent() throws {
        let value = ReviewSegment(id: 1, start: 10, end: 19, text: "source", textZH: "译文", speaker: nil,
            renderedTextZH: "缩短译文", ttsDuration: 8, timingEvidence: try evidence(["schema_version": 2]))
        XCTAssertFalse(value.hasSupportedEvidence)
    }
    func testStaleResultOnlyExposesSourceTimingAndNeverOldOutputMetrics() throws {
        let value = ReviewSegment(id: 1, start: 10, end: 19, text: "source", textZH: "译文", speaker: nil,
            renderedTextZH: "旧配音", ttsDuration: 8, timingEvidence: try evidence())
        let revision = String(repeating: "a", count: 64)
        let doc = ReviewDocument(schemaVersion: 1, revision: revision, revisionNumber: 2, segments: [value],
            sourceMedia: nil, result: ReviewResult(state: "stale", latestExportable: false,
                revision: revision, revisionNumber: 1, token: revision, previous: nil, outputs: nil))
        XCTAssertNil(doc.currentEvidence(for: 1))
        let source = try XCTUnwrap(doc.sourceTimingEvidence(for: 1))
        XCTAssertEqual(source.sourceKind, "pcm_window_estimated"); XCTAssertEqual(source.capacitySeconds, 9.25)
        XCTAssertNil(source.originalTTSDuration); XCTAssertNil(source.renderedDuration); XCTAssertNil(source.subtitleStart)
        XCTAssertEqual(source.subtitleSource, "unavailable")
    }
}
