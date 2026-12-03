import XCTest
@testable import YT2ZHCore

final class RuntimeMemoryPresentationTests: XCTestCase {
    func testHTTPZeroReservationDoesNotBecomeZeroMeasuredMemory() {
        let lines = RuntimeMemoryPresentation.preflightLines(memoryScope: "project_owned_inference_only",
            estimateBasis: "inprocess_estimates_http_service_weights_advisory", clientWorkingSetGB: nil, estimatedPeakGB: 0)
        XCTAssertEqual(lines, ["外部模型内存由服务管理；客户端工作集未测量。"])
    }

    func testMixedPositiveReservationIsClearlyLimitedToInProcessEstimate() {
        let lines = RuntimeMemoryPresentation.preflightLines(memoryScope: "project_owned_inference_only",
            estimateBasis: "inprocess_estimates_http_service_weights_advisory", clientWorkingSetGB: nil, estimatedPeakGB: 2.5)
        XCTAssertEqual(lines.count, 2)
        XCTAssertTrue(lines[0].contains("客户端工作集未测量"))
        XCTAssertEqual(lines[1], "进程内推理预约估算 2.5 GB（不代表实际占用）")
    }

    func testOldOrUnknownScopeCannotBePromotedToKnownOwnershipOrMeasurement() {
        for scope in [nil, "future_scope"] {
            let lines = RuntimeMemoryPresentation.preflightLines(memoryScope: scope,
                estimateBasis: "inprocess_estimates_http_service_weights_advisory", clientWorkingSetGB: nil, estimatedPeakGB: 2.5)
            XCTAssertEqual(lines, ["内存估算 2.5 GB（范围与依据未标注，不代表实际占用）"])
        }
        let unknown = RuntimeMemoryPresentation.preflightLines(memoryScope: "project_owned_inference_only",
            estimateBasis: nil, clientWorkingSetGB: nil, estimatedPeakGB: 0)
        XCTAssertEqual(unknown, ["内存估算范围与依据未标注，不能据此判断实际占用。"])
        let unmeasured = RuntimeMemoryPresentation.preflightLines(memoryScope: "project_owned_inference_only",
            estimateBasis: "inprocess_estimates_http_service_weights_advisory", clientWorkingSetGB: 1, estimatedPeakGB: .nan)
        XCTAssertEqual(unmeasured, ["外部模型内存由服务管理；客户端工作集未标注测量依据。"])
    }
}
