import Foundation
import XCTest
@testable import YT2ZHCore

final class CredentialSessionCacheTests: XCTestCase {
    private let service = "omlx"
    private let origin = "https://audio.test:443"

    func testUnloadedSessionRequiresExplicitAuthorization() {
        let cache = CredentialSessionCache()
        XCTAssertEqual(cache.state(service: service, origin: origin), .notLoaded)
        for _ in 0..<100 {
            XCTAssertThrowsError(try cache.cachedKey(service: service, origin: origin))
        }
    }

    func testOneAuthorizedReadServesRepeatedConsumers() throws {
        let cache = CredentialSessionCache(); var reads = 0
        try cache.authorize(service: service, origin: origin) { reads += 1; return "synthetic-key" }
        for _ in 0..<100 { XCTAssertEqual(try cache.cachedKey(service: service, origin: origin), "synthetic-key") }
        XCTAssertEqual(reads, 1)
        XCTAssertEqual(cache.state(service: service, origin: origin), .authorized)
    }

    func testMissingResultIsNegativeCached() throws {
        let cache = CredentialSessionCache(); var reads = 0
        try cache.authorize(service: service, origin: origin) { reads += 1; return nil }
        for _ in 0..<100 { XCTAssertNil(try cache.cachedKey(service: service, origin: origin)) }
        XCTAssertEqual(reads, 1)
        XCTAssertEqual(cache.state(service: service, origin: origin), .missing)
    }

    func testFailedReadIsNotRetriedByConsumersAndExplicitRetryCanRecover() throws {
        enum Denied: Error { case cancelled }
        let cache = CredentialSessionCache(); var reads = 0
        XCTAssertThrowsError(try cache.authorize(service: service, origin: origin) {
            reads += 1; throw Denied.cancelled
        })
        XCTAssertEqual(cache.state(service: service, origin: origin), .authorizationRequired)
        for _ in 0..<100 { XCTAssertThrowsError(try cache.cachedKey(service: service, origin: origin)) }
        XCTAssertEqual(reads, 1)
        try cache.authorize(service: service, origin: origin) { reads += 1; return "explicit-retry" }
        XCTAssertEqual(reads, 2)
        XCTAssertEqual(try cache.cachedKey(service: service, origin: origin), "explicit-retry")
    }

    func testInFlightAuthorizationRejectsDuplicateLoader() throws {
        let cache = CredentialSessionCache(); var duplicateReads = 0
        try cache.authorize(service: service, origin: origin) {
            XCTAssertEqual(cache.state(service: service, origin: origin), .authorizing)
            XCTAssertThrowsError(try cache.cachedKey(service: service, origin: origin))
            XCTAssertThrowsError(try cache.authorize(service: service, origin: origin) {
                duplicateReads += 1; return "wrong"
            })
            return "one-result"
        }
        XCTAssertEqual(duplicateReads, 0)
        XCTAssertEqual(try cache.cachedKey(service: service, origin: origin), "one-result")
    }

    func testScopeIncludesServiceSchemeHostAndPort() throws {
        let cache = CredentialSessionCache()
        cache.rememberSaved("audio", service: service, origin: origin)
        cache.rememberSaved("text", service: "lmstudio", origin: origin)
        XCTAssertEqual(try cache.cachedKey(service: service, origin: origin), "audio")
        XCTAssertEqual(try cache.cachedKey(service: "lmstudio", origin: origin), "text")
        for other in ["http://audio.test:443", "https://other.test:443", "https://audio.test:8443"] {
            XCTAssertThrowsError(try cache.cachedKey(service: service, origin: other))
        }
    }

    func testLateReadCannotReplaceSuccessfulSave() throws {
        let cache = CredentialSessionCache()
        XCTAssertThrowsError(try cache.authorize(service: service, origin: origin) {
            cache.rememberSaved("new-save", service: service, origin: origin)
            return "stale-read"
        })
        XCTAssertEqual(try cache.cachedKey(service: service, origin: origin), "new-save")
    }

    func testLateFailureCannotEraseSuccessfulSave() throws {
        enum Denied: Error { case denied }
        let cache = CredentialSessionCache()
        XCTAssertThrowsError(try cache.authorize(service: service, origin: origin) {
            cache.rememberSaved("new-save", service: service, origin: origin)
            throw Denied.denied
        })
        XCTAssertEqual(try cache.cachedKey(service: service, origin: origin), "new-save")
    }

    func testDeletedCredentialCannotReappearFromLateRead() {
        let cache = CredentialSessionCache()
        XCTAssertThrowsError(try cache.authorize(service: service, origin: origin) {
            cache.rememberDeleted(service: service); return "deleted-old-key"
        })
        XCTAssertNil(try cache.cachedKey(service: service, origin: origin))
        XCTAssertNil(try cache.cachedKey(service: service, origin: "https://other.test:443"))
    }

    func testEndpointInvalidationBlocksBothOldAndLateRead() {
        let cache = CredentialSessionCache()
        XCTAssertThrowsError(try cache.authorize(service: service, origin: origin) {
            cache.invalidate(service: service); return "old-endpoint-key"
        })
        XCTAssertThrowsError(try cache.cachedKey(service: service, origin: origin))
        XCTAssertEqual(cache.state(service: service, origin: origin), .notLoaded)
    }

}
