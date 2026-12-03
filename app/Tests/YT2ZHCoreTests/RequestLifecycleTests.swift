import Foundation
import XCTest
@testable import YT2ZHCore

final class RequestLifecycleTests: XCTestCase {
    func testReconnectRejectsOldServerEvenWhenOperationGenerationMatches() {
        let old = RequestIdentity(generation: 7, connectionID: UUID())
        XCTAssertFalse(old.isCurrent(generation: 7, connectionID: UUID(), cancelled: false))
    }

    func testStoppedConnectionCannotAcceptAnInFlightCompletion() {
        let request = RequestIdentity(generation: 7, connectionID: UUID())
        XCTAssertFalse(request.isCurrent(generation: 7, connectionID: nil, cancelled: false))
    }

    func testReplacementStreamRejectsOldCompletionOnSameConnection() {
        let connection = UUID()
        let old = RequestIdentity(generation: 7, connectionID: connection)
        XCTAssertFalse(old.isCurrent(generation: 8, connectionID: connection, cancelled: false))
    }

    func testCancellationRejectsOtherwiseCurrentCompletion() {
        let connection = UUID()
        let request = RequestIdentity(generation: 7, connectionID: connection)
        XCTAssertFalse(request.isCurrent(generation: 7, connectionID: connection, cancelled: true))
        XCTAssertTrue(request.isCurrent(generation: 7, connectionID: connection, cancelled: false))
    }

    func testURLSessionCancellationRemainsCancellationControlFlow() {
        XCTAssertTrue(RequestLifecycle.isCancellation(URLError(.cancelled), taskCancelled: false))
        XCTAssertTrue(RequestLifecycle.isCancellation(CancellationError(), taskCancelled: false))
    }

    func testCancelledTaskDoesNotSurfaceItsLateTransportFailure() {
        XCTAssertTrue(RequestLifecycle.isCancellation(URLError(.networkConnectionLost), taskCancelled: true))
    }

    func testActiveConnectionFailureStillRequiresErrorHandling() {
        XCTAssertFalse(RequestLifecycle.isCancellation(URLError(.timedOut), taskCancelled: false))
        XCTAssertFalse(RequestLifecycle.isCancellation(URLError(.cannotConnectToHost), taskCancelled: false))
    }
}
