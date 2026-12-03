import XCTest
@testable import YT2ZHCore

final class SourceReviewCheckpointTests: XCTestCase {
    private var token: String { String(repeating: "a", count: 64) }
    private func value(_ fields: [String: Any] = [:]) throws -> SourceReviewCheckpointStatus {
        var json: [String: Any] = ["schema_version": 1, "kind": "source", "state": "awaiting_review", "enabled": true,
            "available": true, "token": token, "source_revision": token, "source_revision_number": 0,
            "glossary_token": token, "approved": false, "can_continue": true]
        for (key, value) in fields { json[key] = value }
        return try JSONDecoder().decode(SourceReviewCheckpointStatus.self, from: JSONSerialization.data(withJSONObject: json))
    }
    func testSourceCheckpointAllowsOriginalRevisionZero() throws {
        XCTAssertTrue(try value().isSupported)
    }
    func testUnknownSchemaAndWrongKindCannotBecomeSourceApproval() throws {
        XCTAssertFalse(try value(["schema_version": 2]).isSupported)
        XCTAssertFalse(try value(["kind": "translation"]).isSupported)
    }
    func testAvailableCheckpointRequiresEveryValidBinding() throws {
        for key in ["token", "source_revision", "glossary_token", "source_revision_number"] {
            XCTAssertFalse(try value([key: NSNull()]).isSupported)
        }
        XCTAssertFalse(try value(["token": "bad"]).isSupported)
        XCTAssertFalse(try value(["source_revision_number": -1]).isSupported)
    }
    func testContinueRequiresEnabledAvailableAwaitingState() throws {
        XCTAssertFalse(try value(["enabled": false]).isSupported)
        XCTAssertFalse(try value(["available": false]).isSupported)
        XCTAssertFalse(try value(["state": "running"]).isSupported)
    }
    func testUnavailableReadOnlyStatusHasNoApprovalOrContinue() throws {
        XCTAssertTrue(try value(["available": false, "enabled": false, "token": NSNull(), "source_revision": NSNull(),
            "source_revision_number": NSNull(), "glossary_token": NSNull(), "can_continue": false]).isSupported)
        XCTAssertFalse(try value(["available": false, "approved": true, "can_continue": false]).isSupported)
    }
    func testSourceStateValidatesKindAndAllHashes() throws {
        let state = SourceReviewCheckpointState(kind: "source", token: token, sourceRevision: token,
            sourceRevisionNumber: 0, glossaryToken: token, approved: false)
        XCTAssertTrue(state.isSupported)
        XCTAssertFalse(SourceReviewCheckpointState(kind: "translation", token: token, sourceRevision: token,
            sourceRevisionNumber: 0, glossaryToken: token, approved: false).isSupported)
        XCTAssertFalse(SourceReviewCheckpointState(kind: "source", token: token, sourceRevision: token,
            sourceRevisionNumber: 0, glossaryToken: "bad", approved: false).isSupported)
    }
    func testConfirmationEncodesExplicitTokenAndConsentOnly() throws {
        let data = try JSONEncoder().encode(SourceReviewCheckpointConfirmation(baseToken: token))
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(Set(json.keys), ["base_token", "confirmed"])
        XCTAssertEqual(json["base_token"] as? String, token)
        XCTAssertEqual(json["confirmed"] as? Bool, true)
    }
    func testUnknownCheckpointKindIsNotTreatedAsTranslation() throws {
        XCTAssertThrowsError(try JSONDecoder().decode(ReviewCheckpointKind.self, from: Data("\"unknown\"".utf8)))
        XCTAssertEqual(try JSONDecoder().decode(ReviewCheckpointKind.self, from: Data("\"source\"".utf8)), .source)
    }
}
