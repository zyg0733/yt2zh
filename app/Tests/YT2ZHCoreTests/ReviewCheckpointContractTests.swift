import XCTest
@testable import YT2ZHCore

final class ReviewCheckpointContractTests: XCTestCase {
    private func checkpoint(_ changes: [String: Any] = [:]) throws -> ReviewCheckpointStatus {
        var value: [String: Any] = ["schema_version": 1, "state": "awaiting_review", "enabled": true,
                                  "available": true, "revision": String(repeating: "a", count: 64),
                                  "revision_number": 2, "approved": false, "can_continue": true]
        value.merge(changes) { _, new in new }
        return try JSONDecoder().decode(ReviewCheckpointStatus.self, from: JSONSerialization.data(withJSONObject: value))
    }
    func testSavedRevisionCanBeConfirmedWhileWaiting() throws {
        XCTAssertTrue(try checkpoint().isSupported)
        let body = try JSONSerialization.jsonObject(with: JSONEncoder().encode(
            ReviewCheckpointConfirmation(baseRevision: String(repeating: "a", count: 64)))) as! [String: Any]
        XCTAssertEqual(Set(body.keys), ["base_revision", "confirmed"])
        XCTAssertEqual(body["confirmed"] as? Bool, true)
    }
    func testUnavailableCheckpointCannotAuthorizeWithoutRevision() throws {
        let empty: [String: Any] = ["available": false, "revision": NSNull(), "revision_number": NSNull(),
                                    "approved": false, "can_continue": false]
        XCTAssertTrue(try checkpoint(empty).isSupported)
        XCTAssertFalse(try checkpoint(["revision": NSNull(), "revision_number": NSNull()]).isSupported)
    }
    func testBadRevisionSchemaAndActiveStateCannotClaimContinue() throws {
        for changes: [String: Any] in [["schema_version": 2], ["revision": "invalid"],
                                      ["revision_number": 0], ["state": "running"],
                                      ["enabled": false], ["available": false]] {
            XCTAssertFalse(try checkpoint(changes).isSupported)
        }
    }
}
