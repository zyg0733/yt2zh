import XCTest
@testable import YT2ZHCore
import Foundation

final class OutputQualityTests: XCTestCase {
    func testUnverifiedCacheCannotBeAcknowledgedForExport() throws {
        var payload = base(warning: true)
        payload["status"] = "unknown"; payload["export_allowed"] = false
        payload["requires_acknowledgement"] = false
        payload["issues"] = [["code": "TTS_CACHE_UNVERIFIED", "severity": "unknown", "stage": "synthesize", "segment_id": 1]]
        let report = try decode(payload)
        XCTAssertEqual(report.displayStatus(revision: revision), .unknown)
        XCTAssertFalse(report.permitsExport(revision: revision, acknowledgementToken: token))
    }
    func testOldWarningSeverityCannotBypassUnverifiedCache() throws {
        var payload = base(warning: true)
        payload["issues"] = [["code": "TTS_CACHE_UNVERIFIED", "severity": "warning", "stage": "synthesize", "segment_id": 1]]
        let report = try decode(payload)
        XCTAssertEqual(report.displayStatus(revision: revision), .unknown)
        XCTAssertFalse(report.permitsExport(revision: revision, acknowledgementToken: token))
    }
    private let revision = String(repeating: "a", count: 64)
    private let token = String(repeating: "b", count: 64)
    private func base(warning: Bool = false) -> [String: Any] {
        ["schema_version": 1, "status": warning ? "warning" : "pass", "export_allowed": true,
         "requires_acknowledgement": warning, "report_token": token, "revision": revision,
         "issues": warning ? [["code": "ALIGN_REWRITTEN", "severity": "warning", "stage": "align", "segment_id": 1, "start": 0, "end": 1]] : [],
         "issue_count": warning ? 1 : 0, "issues_truncated": false,
         "summary": ["segments": 1, "subtitle_cues": 1, "silence_fallbacks": 0, "truncated_segments": 0],
         "media": ["requested_format": "wav", "actual_format": "wav", "expected_duration": 1.0, "audio_duration": 1.0],
         "scope": "structure_and_signal_not_semantic_or_perceptual"]
    }
    private func decode(_ value: [String: Any]) throws -> OutputQualityReport {
        try JSONDecoder().decode(OutputQualityReport.self, from: JSONSerialization.data(withJSONObject: value))
    }
    func testCheckedCleanResultDoesNotRequireWarningConsent() throws {
        let q = try decode(base())
        XCTAssertTrue(q.canOfferExport(revision: revision))
        XCTAssertTrue(q.permitsExport(revision: revision, acknowledgementToken: nil))
        XCTAssertEqual(q.displayStatus(revision: revision), .pass)
    }
    func testSubtitleOnlyExportRequiresTimelineAndNoMediaDurations() throws {
        var payload = base()
        var media: [String: Any] = ["requested_format": "srt", "actual_format": "srt",
            "expected_duration": 4.5, "subtitle_mode": "subtitle_only"]
        payload["media"] = media
        XCTAssertTrue(try decode(payload).canOfferExport(revision: revision))
        media["audio_duration"] = 4.5
        payload["media"] = media
        XCTAssertFalse(try decode(payload).canOfferExport(revision: revision))
        media.removeValue(forKey: "audio_duration")
        payload["media"] = media
        payload["summary"] = ["segments": 1, "subtitle_cues": 0]
        XCTAssertFalse(try decode(payload).canOfferExport(revision: revision))
    }
    func testUnsupportedReportsCannotDisplayPass() throws {
        for change in [("schema_version", 2 as Any), ("scope", "future" as Any), ("export_allowed", false as Any),
                       ("report_token", "invalid" as Any)] {
            var value = base(); value[change.0] = change.1
            XCTAssertEqual(try decode(value).displayStatus(revision: revision), .unknown)
        }
    }
    func testOldOrAbsentRevisionCannotDisplayPass() throws {
        let report = try decode(base())
        XCTAssertEqual(report.displayStatus(revision: nil), .unknown)
        XCTAssertEqual(report.displayStatus(revision: String(repeating: "c", count: 64)), .unknown)
    }
    func testValidWarningDisplayRequiresExportEvidence() throws {
        XCTAssertEqual(try decode(base(warning: true)).displayStatus(revision: revision), .warning)
        var value = base(warning: true)
        value["issues"] = [["code": "FUTURE_ISSUE", "severity": "warning", "stage": "align"]]
        XCTAssertEqual(try decode(value).displayStatus(revision: revision), .unknown)
    }
    func testEstimatedASRTimingRemainsWarningRequiringConsent() throws {
        var value = base(warning: true)
        value["issues"] = [["code": "ASR_TIMING_ESTIMATED", "severity": "warning", "stage": "align", "segment_id": 1]]
        let report = try decode(value)
        XCTAssertEqual(report.displayStatus(revision: revision), .warning)
        XCTAssertFalse(report.permitsExport(revision: revision, acknowledgementToken: nil))
        XCTAssertTrue(report.permitsExport(revision: revision, acknowledgementToken: token))
        value["status"] = "pass"; value["requires_acknowledgement"] = false
        XCTAssertEqual(try decode(value).displayStatus(revision: revision), .unknown)
    }
    func testSupportedBlockerDisplayCannotBeAcknowledged() throws {
        var value = base()
        value["status"] = "blocked"; value["export_allowed"] = false; value["issue_count"] = 1
        value["issues"] = [["code": "PCM_SILENT", "severity": "blocker", "stage": "mux"]]
        let report = try decode(value)
        XCTAssertEqual(report.displayStatus(revision: revision), .blocked)
        XCTAssertFalse(report.permitsExport(revision: revision, acknowledgementToken: token))
        value["requires_acknowledgement"] = true
        XCTAssertEqual(try decode(value).displayStatus(revision: revision), .unknown)
    }
    func testEstimatedReflowRemainsWarningAndCannotHideTruncation() throws {
        var value = base(warning: true)
        value["issues"] = [["code": "ALIGN_ESTIMATED_REFLOW", "severity": "warning", "stage": "align", "segment_id": 1]]
        let report = try decode(value)
        XCTAssertEqual(report.displayStatus(revision: revision), .warning)
        XCTAssertFalse(report.permitsExport(revision: revision, acknowledgementToken: nil))
        XCTAssertTrue(report.permitsExport(revision: revision, acknowledgementToken: token))
        value["issues"] = [["code": "ALIGN_TRUNCATED", "severity": "blocker", "stage": "align", "segment_id": 1]]
        XCTAssertEqual(try decode(value).displayStatus(revision: revision), .unknown)
        XCTAssertFalse(try decode(value).permitsExport(revision: revision, acknowledgementToken: token))
    }
    func testWindowAnchorsRemainWarningAndRequireCurrentReportConsent() throws {
        var value = base(warning: true)
        value["issues"] = [["code": "ALIGN_WINDOW_REFLOW", "severity": "warning", "stage": "align", "segment_id": 1]]
        let report = try decode(value)
        XCTAssertEqual(report.displayStatus(revision: revision), .warning)
        XCTAssertTrue(report.onlyEstimatedTimingWarnings(revision: revision))
        XCTAssertFalse(report.permitsExport(revision: revision, acknowledgementToken: nil))
        XCTAssertTrue(report.permitsExport(revision: revision, acknowledgementToken: token))
        XCTAssertFalse(report.onlyEstimatedTimingWarnings(revision: String(repeating: "c", count: 64)))
    }
    func testRepeatedTimingWarningsGroupAsTwoConditionsWithoutHidingRawRecords() throws {
        var value = base(warning: true)
        value["issues"] = (1...190).flatMap { id in
            ["ASR_TIMING_ESTIMATED", "ALIGN_ESTIMATED_REFLOW"].map { code in
                ["code": code, "severity": "warning", "stage": "align", "segment_id": id] as [String: Any]
            }
        }
        value["issue_count"] = 380
        let report = try decode(value)
        XCTAssertEqual(report.groupedIssues.map(\.code), ["ASR_TIMING_ESTIMATED", "ALIGN_ESTIMATED_REFLOW"])
        XCTAssertEqual(report.groupedIssues.map(\.recordCount), [190, 190])
        XCTAssertEqual(report.affectedSegmentCount, 190)
        XCTAssertEqual(report.issues.count, 380)
        XCTAssertTrue(report.onlyEstimatedTimingWarnings(revision: revision))
        XCTAssertFalse(report.permitsExport(revision: revision, acknowledgementToken: nil))
    }
    func testGroupingRetainsGlobalIssuesAndDistinctCueCounts() throws {
        var value = base(warning: true)
        value["issues"] = [
            ["code": "PCM_POSSIBLE_CLIPPING", "severity": "warning", "stage": "mux"],
            ["code": "ALIGN_REWRITTEN", "severity": "warning", "stage": "align", "segment_id": 2],
            ["code": "ALIGN_REWRITTEN", "severity": "warning", "stage": "align", "segment_id": 2]
        ] as [[String: Any]]
        value["issue_count"] = 3
        let report = try decode(value)
        XCTAssertEqual(report.groupedIssues.map(\.recordCount), [1, 2])
        XCTAssertEqual(report.groupedIssues.map(\.segmentIDs), [[], [2]])
        XCTAssertEqual(report.affectedSegmentCount, 1)
        XCTAssertFalse(report.onlyEstimatedTimingWarnings(revision: revision))
    }
    func testReviewQueueUsesDocumentOrderAndBindsExactReportAndResult() throws {
        var payload = base(warning: true)
        payload["issues"] = [
            ["code": "PCM_POSSIBLE_CLIPPING", "severity": "warning", "stage": "mux"],
            ["code": "ALIGN_REWRITTEN", "severity": "warning", "stage": "align", "segment_id": 2],
            ["code": "ALIGN_REWRITTEN", "severity": "warning", "stage": "align", "segment_id": 2],
            ["code": "ALIGN_WINDOW_REFLOW", "severity": "warning", "stage": "align", "segment_id": 50],
            ["code": "ALIGN_REWRITTEN", "severity": "warning", "stage": "align", "segment_id": 9]
        ] as [[String: Any]]
        payload["issue_count"] = 16
        payload["issues_truncated"] = true
        let report = try decode(payload)
        func document(resultToken: String) -> ReviewDocument {
            ReviewDocument(schemaVersion: 1, revision: revision, revisionNumber: 2, segments: [50, 2].enumerated().map { position, id in
                ReviewSegment(id: id, start: Double(position), end: Double(position + 1), text: "Hello",
                              textZH: "你好", speaker: nil, renderedTextZH: nil)
            }, sourceMedia: nil, result: ReviewResult(state: "current", latestExportable: true,
                revision: revision, revisionNumber: 2, token: resultToken, previous: nil, outputs: nil))
        }
        var doc = document(resultToken: token)
        let queue = try XCTUnwrap(report.reviewQueue(for: doc))
        XCTAssertEqual(queue.rows.map(\.id), [50, 2])
        XCTAssertEqual(queue.rows.map { $0.issues.count }, [1, 1])
        XCTAssertEqual(queue.filtered(to: "ALIGN_REWRITTEN")?.rows.map(\.id), [2])
        XCTAssertNil(queue.filtered(to: "PCM_POSSIBLE_CLIPPING"))
        XCTAssertTrue(queue.isPartial)
        XCTAssertTrue(queue.matches(document: doc, report: report))
        let changed = String(repeating: "d", count: 64)
        XCTAssertFalse(queue.matches(document: document(resultToken: changed), report: report))
        payload["report_token"] = changed
        XCTAssertFalse(queue.matches(document: doc, report: try decode(payload)))
        payload["revision"] = changed
        XCTAssertNil(try decode(payload).reviewQueue(for: doc))
        doc.sourceCurrent = false
        XCTAssertFalse(queue.matches(document: doc, report: report))
        XCTAssertNil(report.reviewQueue(for: doc))
    }
    func testTimingExplanationCannotDescribeTruncatedOrStaleReportAsComplete() throws {
        var value = base(warning: true)
        value["issues"] = [["code": "ASR_TIMING_ESTIMATED", "severity": "warning", "stage": "align", "segment_id": 1]]
        let report = try decode(value)
        XCTAssertFalse(report.onlyEstimatedTimingWarnings(revision: String(repeating: "c", count: 64)))
        value["issue_count"] = 190; value["issues_truncated"] = true
        XCTAssertFalse(try decode(value).onlyEstimatedTimingWarnings(revision: revision))
    }
    func testGroupingNeverDowngradesBlockerToTimingWarning() throws {
        var value = base(warning: true)
        value["status"] = "blocked"; value["export_allowed"] = false; value["requires_acknowledgement"] = false
        value["issue_count"] = 2
        value["issues"] = [
            ["code": "ASR_TIMING_ESTIMATED", "severity": "warning", "stage": "align", "segment_id": 1],
            ["code": "ALIGN_TRUNCATED", "severity": "blocker", "stage": "align", "segment_id": 1]
        ]
        let report = try decode(value)
        XCTAssertEqual(report.groupedIssues.count, 2)
        XCTAssertEqual(report.displayStatus(revision: revision), .blocked)
        XCTAssertFalse(report.onlyEstimatedTimingWarnings(revision: revision))
        XCTAssertFalse(report.permitsExport(revision: revision, acknowledgementToken: token))
    }
    func testWarningRequiresMatchingReportToken() throws {
        let q = try decode(base(warning: true))
        XCTAssertTrue(q.canOfferExport(revision: revision))
        XCTAssertFalse(q.permitsExport(revision: revision, acknowledgementToken: nil))
        XCTAssertFalse(q.permitsExport(revision: revision, acknowledgementToken: String(repeating: "c", count: 64)))
        XCTAssertTrue(q.permitsExport(revision: revision, acknowledgementToken: token))
    }
    func testNewRevisionInvalidatesAcknowledgement() throws {
        let q = try decode(base(warning: true))
        XCTAssertFalse(q.permitsExport(revision: String(repeating: "c", count: 64), acknowledgementToken: token))
    }
    func testUnknownSchemaDoesNotExport() throws {
        var d = base(); d["schema_version"] = 2
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testUnknownStatusDoesNotExport() throws {
        var d = base(); d["status"] = "excellent"
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testBlockedDoesNotExportEvenWithAcknowledgement() throws {
        var d = base(warning: true); d["status"] = "blocked"
        XCTAssertFalse(try decode(d).permitsExport(revision: revision, acknowledgementToken: token))
    }
    func testUnknownDoesNotExport() throws {
        var d = base(); d["status"] = "unknown"
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testServerExportFalseIsRespected() throws {
        var d = base(); d["export_allowed"] = false
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testMissingReportTokenDoesNotExport() throws {
        var d = base(); d.removeValue(forKey: "report_token")
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testMalformedTokenDoesNotExport() throws {
        var d = base(); d["report_token"] = "bad"
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testWarningFlagCannotBeFalseForWarningStatus() throws {
        var d = base(warning: true); d["requires_acknowledgement"] = false
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testPassWithIssuesDoesNotExport() throws {
        var d = base(warning: true); d["status"] = "pass"; d["requires_acknowledgement"] = false
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testUnknownIssueIsConservative() throws {
        var d = base(warning: true)
        d["issues"] = [["code": "NEW_CODE", "severity": "warning", "stage": "mux"]]
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testBlockerCannotBeDisguisedAsWarning() throws {
        var d = base(warning: true)
        d["issues"] = [["code": "TTS_SILENCE_FALLBACK", "severity": "warning", "stage": "synthesize"]]
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testNegativeTimestampRejected() throws {
        var d = base(warning: true)
        d["issues"] = [["code": "ALIGN_REWRITTEN", "severity": "warning", "stage": "align", "start": -1]]
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testZeroMediaDurationRejected() throws {
        var d = base(); d["media"] = ["expected_duration": 0]
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testMissingMediaMeasurementsCannotClaimPass() throws {
        var d = base(); d["media"] = [:] as [String: Any]
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testIssueCountCannotHideRows() throws {
        var d = base(warning: true); d["issue_count"] = 0
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testWarningWithoutAnyIssueRejected() throws {
        var d = base(); d["status"] = "warning"; d["requires_acknowledgement"] = true
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testMissingSafetyBooleanDoesNotDecode() throws {
        var d = base(); d.removeValue(forKey: "export_allowed")
        XCTAssertThrowsError(try decode(d))
    }
    func testAdditionalServerFieldsDoNotBreakDecoding() throws {
        var d = base(); d["extra"] = ["future": 1]
        XCTAssertTrue(try decode(d).canOfferExport(revision: revision))
    }
    func testScopeMustRemainStructural() throws {
        var d = base(); d["scope"] = "all_speech_is_perfect"
        XCTAssertFalse(try decode(d).canOfferExport(revision: revision))
    }
    func testExportRequestEncodesExactAcknowledgement() throws {
        let request = ReviewExportRequest(revision: revision, resultToken: token, qualityToken: token, acknowledgeWarnings: true)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(request)) as? [String: Any])
        XCTAssertEqual(object["quality_token"] as? String, token)
        XCTAssertEqual(object["acknowledge_warnings"] as? Bool, true)
        XCTAssertEqual(object["result_token"] as? String, token)
    }
    func testWavProfileMakesProcessingLimitsExplicit() {
        XCTAssertEqual(OutputProfile(rawValue: "wav"), .wav)
        XCTAssertTrue(OutputProfile.wav.detail.contains("16 kHz"))
        XCTAssertTrue(OutputProfile.wav.detail.contains("单声道"))
    }
    func testOutputProfilesHaveStableIdentifiers() {
        XCTAssertEqual(OutputProfile.allCases.map(\.rawValue), ["mp4", "m4a", "wav", "srt"])
        XCTAssertEqual(Set(OutputProfile.allCases.map(\.id)).count, 4)
    }
    func testUnknownProfileDoesNotDecode() {
        XCTAssertThrowsError(try JSONDecoder().decode(OutputProfile.self, from: Data("\"avi\"".utf8)))
    }
}
