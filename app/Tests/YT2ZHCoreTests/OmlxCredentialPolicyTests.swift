import XCTest
@testable import YT2ZHCore

final class OmlxCredentialPolicyTests: XCTestCase {
    func testHeaderInjectionAndInternalWhitespaceRejected() throws {
        for value in ["key\r\nOther: value", "key\n", "test key", "a\tkey", "a\u{0}key", "中文key", "é-key", ""] {
            XCTAssertThrowsError(try OmlxCredentialPolicy.normalizedKey(value))
        }
        XCTAssertEqual(try OmlxCredentialPolicy.normalizedKey(" key "), "key")
    }
}
