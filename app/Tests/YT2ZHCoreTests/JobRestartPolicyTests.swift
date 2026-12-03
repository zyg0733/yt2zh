import XCTest
@testable import YT2ZHCore

final class JobRestartPolicyTests: XCTestCase {
    private func mayRestart(_ snapshot: JobRestartSnapshot, ready: Bool = true,
                            busy: Bool = false, modal: Bool = false) -> Bool {
        JobRestartPolicy.mayRestart(status: snapshot, serviceReady: ready,
                                    operationInProgress: busy, modalPresented: modal)
    }

    func testPreflightFailureWithoutStageProgressStartsAtDownload() {
        let job = JobRestartSnapshot(state: "failed", errorCode: "RUNTIME_PREFLIGHT")
        XCTAssertEqual(JobRestartPolicy.retryStage(for: job), "download")
        XCTAssertTrue(mayRestart(job))
    }

    func testRetryReusesDoneAndSkippedPredecessors() {
        let job = JobRestartSnapshot(state: "failed", stages: [
            "download": "done", "separate": "skipped", "transcribe": "failed"
        ], errorCode: "ASR_FAILED", errorStage: "transcribe")
        XCTAssertEqual(JobRestartPolicy.retryStage(for: job), "transcribe")
    }

    func testErrorStageCannotSkipEarlierUnfinishedWork() {
        let job = JobRestartSnapshot(state: "failed", stages: [
            "download": "done", "separate": "skipped", "transcribe": "pending",
            "translate": "failed"
        ], errorStage: "translate")
        XCTAssertEqual(JobRestartPolicy.retryStage(for: job), "transcribe")
    }

    func testCanceledRunningStageCanBeRetriedAfterCompletedPredecessors() {
        let job = JobRestartSnapshot(state: "canceled", stages: [
            "download": "done", "separate": "skipped", "transcribe": "done",
            "translate": "running"
        ])
        XCTAssertEqual(JobRestartPolicy.retryStage(for: job), "translate")
        XCTAssertTrue(mayRestart(job))
    }

    func testMissingPredecessorDoesNotCountAsCompleted() {
        let job = JobRestartSnapshot(state: "failed", stages: [
            "download": "done", "transcribe": "failed"
        ], errorStage: "transcribe")
        XCTAssertEqual(JobRestartPolicy.retryStage(for: job), "separate")
    }

    func testUnknownStageStatusAndFutureStageCannotEnableSkipping() {
        let job = JobRestartSnapshot(state: "failed", stages: [
            "download": "future", "separate": "done", "future_stage": "failed"
        ], errorStage: "future_stage")
        XCTAssertEqual(JobRestartPolicy.retryStage(for: job), "download")
    }

    func testDoneCanRegenerateButDoesNotOfferFailureRetry() {
        let job = JobRestartSnapshot(state: "done")
        XCTAssertNil(JobRestartPolicy.retryStage(for: job))
        XCTAssertTrue(mayRestart(job))
    }

    func testAllCompletedFailureDoesNotInventFailedStep() {
        let job = JobRestartSnapshot(state: "failed", stages: [
            "download": "done", "separate": "skipped", "transcribe": "done",
            "translate": "done", "synthesize": "done", "align": "done", "mux": "done"
        ], errorStage: "translate")
        XCTAssertNil(JobRestartPolicy.retryStage(for: job))
        XCTAssertTrue(mayRestart(job))
    }

    func testActivePausedAndUnknownJobsCannotRestart() {
        for state in ["running", "queued", "paused", "unknown", "future", ""] {
            let job = JobRestartSnapshot(state: state)
            XCTAssertNil(JobRestartPolicy.retryStage(for: job), state)
            XCTAssertFalse(mayRestart(job), state)
        }
    }

    func testUnknownRequestBlocksRetryAndFullRegeneration() {
        for code in ["REQUEST_RESULT_UNKNOWN", "REQUEST_REPLAY_BLOCKED"] {
            for state in ["failed", "canceled", "done"] {
                let job = JobRestartSnapshot(state: state, errorCode: code, errorStage: "translate")
                XCTAssertTrue(JobRestartPolicy.hasUnknownRequest(for: job))
                XCTAssertNil(JobRestartPolicy.retryStage(for: job))
                XCTAssertFalse(mayRestart(job))
            }
        }
    }

    func testInvalidRequestJournalFailsClosedWithoutClaimingUnknownOutcome() {
        let job = JobRestartSnapshot(state: "failed", errorCode: "REQUEST_STATE_INVALID")
        XCTAssertFalse(JobRestartPolicy.hasUnknownRequest(for: job))
        XCTAssertNil(JobRestartPolicy.retryStage(for: job))
        XCTAssertFalse(mayRestart(job))
    }

    func testAvailabilityOperationAndModalEachPreventRestart() {
        let job = JobRestartSnapshot(state: "failed")
        XCTAssertTrue(mayRestart(job))
        XCTAssertFalse(mayRestart(job, ready: false))
        XCTAssertFalse(mayRestart(job, busy: true))
        XCTAssertFalse(mayRestart(job, modal: true))
    }

    func testExplicitUnknownConsentEnablesFirstUnfinishedStageWithoutSkippingPredecessors() {
        let job = JobRestartSnapshot(state: "failed", stages: [
            "download": "done", "separate": "skipped", "transcribe": "done", "translate": "failed"
        ], errorCode: "REQUEST_RESULT_UNKNOWN", errorStage: "synthesize")
        XCTAssertNil(JobRestartPolicy.retryStage(for: job))
        XCTAssertEqual(JobRestartPolicy.retryStage(for: job, retryUnknownRequests: true), "translate")
        XCTAssertTrue(JobRestartPolicy.mayRestart(status: job, serviceReady: true,
            operationInProgress: false, modalPresented: false, retryUnknownRequests: true))
    }

    func testExplicitUnknownConsentDoesNotOverrideInvalidJournalOrActiveJob() {
        for job in [JobRestartSnapshot(state: "failed", errorCode: "REQUEST_STATE_INVALID"),
                    JobRestartSnapshot(state: "running", errorCode: "REQUEST_RESULT_UNKNOWN")] {
            XCTAssertNil(JobRestartPolicy.retryStage(for: job, retryUnknownRequests: true))
            XCTAssertFalse(JobRestartPolicy.mayRestart(status: job, serviceReady: true,
                operationInProgress: false, modalPresented: false, retryUnknownRequests: true))
        }
    }

    func testExplicitUnknownConsentStillRequiresAvailableServiceAndIdleUI() {
        let job = JobRestartSnapshot(state: "failed", errorCode: "REQUEST_RESULT_UNKNOWN")
        for (ready, busy, modal) in [(false, false, false), (true, true, false), (true, false, true)] {
            XCTAssertFalse(JobRestartPolicy.mayRestart(status: job, serviceReady: ready,
                operationInProgress: busy, modalPresented: modal, retryUnknownRequests: true))
        }
    }

    func testOrdinaryStageErrorDoesNotBecomeUnknownFromStageHint() {
        let job = JobRestartSnapshot(state: "failed", errorCode: "ASR_FAILED",
                                     errorStage: "REQUEST_RESULT_UNKNOWN")
        XCTAssertFalse(JobRestartPolicy.hasUnknownRequest(for: job))
        XCTAssertTrue(mayRestart(job))
        XCTAssertEqual(JobRestartPolicy.retryStage(for: job), "download")
    }
}
