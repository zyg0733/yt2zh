import Foundation
import XCTest
@testable import YT2ZHCore

final class OmlxEndpointPolicyTests: XCTestCase {
    func testEmptyUsesExplicitDefault() throws {
        XCTAssertEqual(try OmlxEndpointPolicy.resolve("").canonicalBaseURL, "http://localhost:8000/v1")
        XCTAssertTrue(try OmlxEndpointPolicy.resolve(" ").canStartLocalServer)
    }
    func testCanonicalSchemeHostAndTrailingSlash() throws {
        let endpoint = try OmlxEndpointPolicy.resolve(" HTTPS://EXAMPLE.COM:443/proxy/v1/// ")
        XCTAssertEqual(endpoint.canonicalBaseURL, "https://example.com:443/proxy/v1")
        XCTAssertEqual(endpoint.origin, "https://example.com:443")
    }
    func testDefaultPortsHaveSameOrigin() throws {
        XCTAssertEqual(try OmlxEndpointPolicy.resolve("http://example.com/v1").origin,
                       try OmlxEndpointPolicy.resolve("http://example.com:80/v1").origin)
        XCTAssertEqual(try OmlxEndpointPolicy.resolve("https://example.com/v1").origin,
                       try OmlxEndpointPolicy.resolve("https://example.com:443/v1").origin)
    }
    func testDifferentOriginsAreNeverMerged() throws {
        let local = try OmlxEndpointPolicy.resolve("http://localhost:8000/v1")
        XCTAssertNotEqual(local.origin, try OmlxEndpointPolicy.resolve("http://127.0.0.1:8000/v1").origin)
        XCTAssertNotEqual(local.origin, try OmlxEndpointPolicy.resolve("https://localhost:8000/v1").origin)
        XCTAssertNotEqual(local.origin, try OmlxEndpointPolicy.resolve("http://localhost:8001/v1").origin)
    }
    func testIPv6OriginAndLocalStartup() throws {
        let endpoint = try OmlxEndpointPolicy.resolve("http://[::1]:8000/v1")
        XCTAssertEqual(endpoint.origin, "http://[::1]:8000")
        XCTAssertTrue(endpoint.canStartLocalServer)
    }
    func testProxyAdminKeepsMount() throws {
        XCTAssertEqual(try OmlxEndpointPolicy.resolve("https://host.test/services/omlx/v1").adminURL.absoluteString,
                       "https://host.test/services/omlx/admin")
        XCTAssertEqual(try OmlxEndpointPolicy.resolve("https://host.test/services/omlx").adminURL.absoluteString,
                       "https://host.test/services/omlx/admin")
    }
    func testMissingV1SuffixMatchesBackendEndpointNormalization() throws {
        XCTAssertEqual(try OmlxEndpointPolicy.resolve("http://localhost:8000").canonicalBaseURL,
                       "http://localhost:8000/v1")
        XCTAssertTrue(try OmlxEndpointPolicy.resolve("http://localhost:8000").canStartLocalServer)
        XCTAssertEqual(try OmlxEndpointPolicy.resolve("https://host.test/proxy").canonicalBaseURL,
                       "https://host.test/proxy/v1")
    }
    func testRemoteOrNondefaultMountCannotStartLocalServer() throws {
        for endpoint in ["http://remote.test:8000/v1", "http://localhost:9000/v1",
                         "http://localhost:8000/proxy/v1", "https://localhost:8000/v1"] {
            XCTAssertFalse(try OmlxEndpointPolicy.resolve(endpoint).canStartLocalServer)
        }
    }
    func testUserInfoQueryAndFragmentAreRejected() {
        for endpoint in ["http://user:secret@localhost:8000/v1", "http://user@host/v1",
                         "https://host/v1?token=secret", "https://host/v1#fragment"] {
            XCTAssertThrowsError(try OmlxEndpointPolicy.resolve(endpoint))
        }
    }
    func testNonHttpMissingHostAndInvalidPortAreRejected() {
        for endpoint in ["file:///tmp/x", "http:///v1", "http://host:0/v1", "http://host:65536/v1",
                         "http://host:abc/v1", "http://host:-1/v1"] {
            XCTAssertThrowsError(try OmlxEndpointPolicy.resolve(endpoint), endpoint)
        }
    }
    func testRawAndEncodedWhitespaceOrControlAreRejected() {
        for endpoint in ["http://host/a b", "http://host/v1\n", "http://host/\u{0}",
                         "http://host/%0A", "http://host/%20", "http://host/a\\b"] {
            XCTAssertThrowsError(try OmlxEndpointPolicy.resolve(endpoint), endpoint)
        }
    }
    func testInventoryRequiresDataArrayAndModelIDs() throws {
        XCTAssertThrowsError(try JSONDecoder().decode(OmlxModelInventory.self, from: Data("{}".utf8)))
        XCTAssertThrowsError(try JSONDecoder().decode(OmlxModelInventory.self, from: Data(#"{"data":[{}]}"#.utf8)))
        XCTAssertThrowsError(try JSONDecoder().decode(OmlxModelInventory.self, from: Data(#"{"data":null}"#.utf8)))
    }
    func testEmptyInventoryIsValidWithoutResidencyClaim() throws {
        let inventory = try JSONDecoder().decode(OmlxModelInventory.self, from: Data(#"{"data":[]}"#.utf8))
        XCTAssertEqual(inventory.modelCount, 0)
    }
    func testInventoryCountReadsActualEntries() throws {
        let inventory = try JSONDecoder().decode(OmlxModelInventory.self,
            from: Data(#"{"data":[{"id":"asr","owned_by":"fixture"},{"id":"tts"}]}"#.utf8))
        XCTAssertEqual(inventory.modelCount, 2)
        XCTAssertTrue(inventory.isSupported)
    }
    func testInventoryIDsAreNonblankAndBounded() {
        for id in ["", " \n", String(repeating: "x", count: 513)] {
            XCTAssertFalse(OmlxModelInventory(data: [.init(id: id)]).isSupported)
        }
        XCTAssertFalse(OmlxModelInventory(data: Array(repeating: .init(id: "x"), count: 5001)).isSupported)
    }
    func testInventoryRejectsEveryASCIIControlInOtherwiseValidIDs() {
        for value in Array(0..<32) + [127] {
            let id = "model-\(UnicodeScalar(value)!)-id"
            let inventory = OmlxModelInventory(data: [.init(id: "valid"), .init(id: id)])
            XCTAssertFalse(inventory.isSupported, "accepted ASCII control \(value)")
        }
    }
    func testInventoryKeepsExactUnicodeAndBoundedModelIDs() {
        let ids = ["模型/translate-9b", " model-with-spaces ", String(repeating: "模", count: 512)]
        let inventory = OmlxModelInventory(data: ids.map { .init(id: $0) })
        XCTAssertTrue(inventory.isSupported)
        XCTAssertEqual(inventory.data.map(\.id), ids)
    }
}
