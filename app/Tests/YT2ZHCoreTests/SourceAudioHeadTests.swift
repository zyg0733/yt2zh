import Foundation
import XCTest
@testable import YT2ZHCore

final class SourceAudioHeadTests: XCTestCase {
    private let digest = String(repeating: "a", count: 64)
    private func decode(_ changes: [String: Any] = [:]) throws -> SourceAudioHeadConfiguration {
        var value: [String: Any] = ["source_sha256": digest, "end": 7.86, "kind": "user_confirmed_non_speech"]
        value.merge(changes) { _, value in value }
        return try JSONDecoder().decode(SourceAudioHeadConfiguration.self, from: JSONSerialization.data(withJSONObject: value))
    }
    func testOpeningIsSourceBoundAndRoundTripsOnlyItsThreeFields() throws {
        let value = try decode()
        XCTAssertEqual(value.sourceSHA256, digest)
        XCTAssertEqual(value.end, 7.86)
        let raw = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(value)) as? [String: Any])
        XCTAssertEqual(Set(raw.keys), ["source_sha256", "end", "kind"])
        XCTAssertEqual(try JSONDecoder().decode(SourceAudioHeadConfiguration.self, from: JSONEncoder().encode(value)), value)
    }
    func testOpeningRejectsZeroNegativeOrNonFiniteEnd() throws {
        let invalid: [Any] = [0, -0.1, "NaN", "Infinity", true, NSNull()]
        for end in invalid {
            XCTAssertThrowsError(try decode(["end": end]))
        }
        let text = #"{"source_sha256":"DIGEST","end":"Infinity","kind":"user_confirmed_non_speech"}"#.replacingOccurrences(of: "DIGEST", with: digest)
        let decoder = JSONDecoder(); decoder.nonConformingFloatDecodingStrategy = .convertFromString(positiveInfinity: "Infinity", negativeInfinity: "-Infinity", nan: "NaN")
        XCTAssertThrowsError(try decoder.decode(SourceAudioHeadConfiguration.self, from: Data(text.utf8)))
    }
    func testOpeningRejectsInvalidSourceOrInferredConsent() {
        for sha in ["", "bad", String(repeating: "A", count: 64), String(repeating: "a", count: 63)] {
            XCTAssertThrowsError(try decode(["source_sha256": sha]))
        }
        for kind in ["music_detected", "auto", "speech", ""] {
            XCTAssertThrowsError(try decode(["kind": kind]))
        }
    }
    func testOpeningCannotBecomeArbitraryRangesOrCacheAuthority() {
        for field in ["start", "ranges", "prefix_cache_token", "approved", "model"] {
            XCTAssertThrowsError(try decode([field: "unsupported"]))
        }
    }
}
