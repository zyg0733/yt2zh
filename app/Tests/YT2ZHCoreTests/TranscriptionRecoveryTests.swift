import XCTest
@testable import YT2ZHCore

final class TranscriptionRecoveryTests: XCTestCase {
    private let digest = String(repeating: "a", count: 64)
    private func payload() -> [String: Any] {
        ["schema_version": 1, "available": true, "diagnostic_token": digest,
         "source_sha256": String(repeating: "b", count: 64), "duration_seconds": 12.5,
         "failure": ["window_index": 2, "start": 8.0, "end": 12.5, "reason": "short_window_contiguous_repetition"],
         "recoverable_tail": true, "prefix_window_count": 1, "source_audio_tail": NSNull(), "message": "请试听"]
    }
    private func decode(_ value: [String: Any]) throws -> TranscriptionDiagnostic {
        try JSONDecoder().decode(TranscriptionDiagnostic.self, from: JSONSerialization.data(withJSONObject: value))
    }

    func testBoundedTailDiagnosticAllowsExplicitRecovery() throws {
        let report = try decode(payload())
        XCTAssertTrue(report.isSupported); XCTAssertTrue(report.canRecoverTail)
        XCTAssertEqual(report.failure?.start, 8); XCTAssertEqual(report.prefixWindowCount, 1)
    }

    func testUnavailableDiagnosticNeverGrantsRecovery() throws {
        let report = try decode(["schema_version": 1, "available": false, "recoverable_tail": false,
                                 "prefix_window_count": 0, "message": "无可用诊断"])
        XCTAssertTrue(report.isSupported); XCTAssertFalse(report.canRecoverTail)
    }

    func testFutureSchemaIsRejected() throws {
        var value = payload(); value["schema_version"] = 2
        XCTAssertFalse(try decode(value).isSupported)
    }

    func testMissingOrMalformedBindingCannotEnableRecovery() throws {
        for field in ["diagnostic_token", "source_sha256"] {
            for invalid: Any in [NSNull(), "", "../outside", String(repeating: "A", count: 64)] {
                var value = payload(); value[field] = invalid
                XCTAssertFalse(try decode(value).isSupported, field)
            }
        }
    }

    func testInvalidWindowRangeIsRejected() throws {
        for (start, end) in [(-1.0, 12.5), (8, 8), (13, 12.5), (8, 13)] {
            var value = payload()
            value["failure"] = ["window_index": 2, "start": start, "end": end, "reason": "repetition"]
            XCTAssertFalse(try decode(value).isSupported)
        }
    }

    func testMiddleWindowCanBeInspectedButNotConfirmedAsTail() throws {
        var value = payload()
        value["failure"] = ["window_index": 2, "start": 8.0, "end": 10.0, "reason": "repetition"]
        XCTAssertFalse(try decode(value).isSupported)
        value["recoverable_tail"] = false
        let report = try decode(value)
        XCTAssertTrue(report.isSupported); XCTAssertFalse(report.canRecoverTail)
    }

    func testPrefixCountMustFitBeforeFailureWindow() throws {
        for count in [-1, 2, 100_001] {
            var value = payload(); value["prefix_window_count"] = count
            XCTAssertFalse(try decode(value).isSupported)
        }
    }

    func testMissingWindowOrDurationCannotEnableRecovery() throws {
        for field in ["failure", "duration_seconds"] {
            var value = payload(); value[field] = NSNull()
            XCTAssertFalse(try decode(value).isSupported)
        }
    }

    func testConfirmationWireHasOnlyTokenAndExplicitConsent() throws {
        let data = try JSONEncoder().encode(SourceAudioTailConfirmation(diagnosticToken: digest))
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(Set(body.keys), ["diagnostic_token", "confirm_non_speech"])
        XCTAssertEqual(body["diagnostic_token"] as? String, digest)
        XCTAssertEqual(body["confirm_non_speech"] as? Bool, true)
    }

    func testSourceTailDecodesServerPrefixTokenWithoutInventingOne() throws {
        var value: [String: Any] = ["source_sha256": digest, "start": 8, "kind": "user_confirmed_non_speech"]
        func decodeTail() throws -> SourceAudioTailConfiguration {
            try JSONDecoder().decode(SourceAudioTailConfiguration.self, from: JSONSerialization.data(withJSONObject: value))
        }
        XCTAssertNil(try decodeTail().prefixCacheToken)
        value["prefix_cache_token"] = digest
        let tail = try decodeTail()
        XCTAssertEqual(tail.prefixCacheToken, digest)
        let encoded = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(tail)) as? [String: Any])
        XCTAssertEqual(encoded["prefix_cache_token"] as? String, digest)
    }

    func testInvalidServerPrefixTokenIsRejected() throws {
        let value: [String: Any] = ["source_sha256": digest, "start": 8, "kind": "user_confirmed_non_speech", "prefix_cache_token": "invalid"]
        XCTAssertThrowsError(try JSONDecoder().decode(SourceAudioTailConfiguration.self, from: JSONSerialization.data(withJSONObject: value)))
    }

    func testASRAnomalyBlocksEveryOrdinaryRestartEvenWithUnknownConsent() {
        let job = JobRestartSnapshot(state: "failed", stages: ["download": "done", "separate": "skipped", "transcribe": "failed"],
                                     errorCode: "ASR_TIMING_EVIDENCE_INSUFFICIENT", errorStage: "transcribe")
        for unknown in [false, true] {
            XCTAssertNil(JobRestartPolicy.retryStage(for: job, retryUnknownRequests: unknown))
            XCTAssertFalse(JobRestartPolicy.mayRestart(status: job, serviceReady: true, operationInProgress: false,
                                                       modalPresented: false, retryUnknownRequests: unknown))
        }
    }

    func testRecoveryGuidanceRequiresExactFailureStateAndCode() {
        XCTAssertTrue(TranscriptionRecoveryPolicy.needsDiagnostic(state: "failed", errorCode: "ASR_TIMING_EVIDENCE_INSUFFICIENT"))
        XCTAssertFalse(TranscriptionRecoveryPolicy.needsDiagnostic(state: "running", errorCode: "ASR_TIMING_EVIDENCE_INSUFFICIENT"))
        XCTAssertFalse(TranscriptionRecoveryPolicy.needsDiagnostic(state: "failed", errorCode: "ASR_FAILED"))
        XCTAssertTrue(JobRestartPolicy.mayRestart(status: JobRestartSnapshot(state: "failed", errorCode: "ASR_FAILED"),
            serviceReady: true, operationInProgress: false, modalPresented: false))
    }

    func testRecoveryIdentityBindsJobConnectionAndToken() {
        let connection = UUID()
        let original = TranscriptionRecoveryIdentity(jobID: "first", connectionID: connection, diagnosticToken: digest)
        XCTAssertNotEqual(original, TranscriptionRecoveryIdentity(jobID: "other", connectionID: connection, diagnosticToken: digest))
        XCTAssertNotEqual(original, TranscriptionRecoveryIdentity(jobID: "first", connectionID: UUID(), diagnosticToken: digest))
        XCTAssertNotEqual(original, TranscriptionRecoveryIdentity(jobID: "first", connectionID: connection, diagnosticToken: String(repeating: "c", count: 64)))
    }
}
