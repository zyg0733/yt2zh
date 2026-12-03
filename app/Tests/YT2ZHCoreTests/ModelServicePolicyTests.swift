import Foundation
import XCTest
@testable import YT2ZHCore

final class ModelServicePolicyTests: XCTestCase {
    func testBlankLMEndpointUsesLMPort() throws {
        XCTAssertEqual(try ModelService.lmstudio.resolve("").canonicalBaseURL, "http://localhost:1234/v1")
    }
    func testBlankAudioEndpointUsesAudioPort() throws {
        XCTAssertEqual(try ModelService.omlx.resolve("").canonicalBaseURL, "http://localhost:8000/v1")
    }
    func testLMEndpointCannotStartAudioServerEvenAtAudioOrigin() throws {
        XCTAssertFalse(try ModelService.lmstudio.resolve("http://localhost:8000/v1").canStartLocalServer)
        XCTAssertTrue(try ModelService.omlx.resolve("http://localhost:8000/v1").canStartLocalServer)
    }
    func testModelRoutesKeepProxyMountWithoutMixingPorts() throws {
        let endpoint = try ModelService.lmstudio.resolve("HTTPS://EXAMPLE.TEST:2345/models-proxy/")
        XCTAssertEqual(endpoint.canonicalBaseURL, "https://example.test:2345/models-proxy/v1")
        XCTAssertEqual(endpoint.origin, "https://example.test:2345")
        XCTAssertFalse(endpoint.canStartLocalServer)
    }
    func testBothServicesRejectURLCredentials() {
        for service in ModelService.allCases {
            XCTAssertThrowsError(try service.resolve("https://user:key@example.test/v1"))
        }
    }
    func testBothServicesRejectQueriesAndInvalidPorts() {
        for service in ModelService.allCases {
            for raw in ["http://localhost:0/v1", "http://localhost:1234/v1?key=value", "http://localhost:1234/v1#fragment"] {
                XCTAssertThrowsError(try service.resolve(raw))
            }
        }
    }
    func testEnvironmentKeysAreSeparateForBothPartsOfSnapshot() {
        XCTAssertNotEqual(ModelService.omlx.baseURLEnvironmentKey, ModelService.lmstudio.baseURLEnvironmentKey)
    }
}
