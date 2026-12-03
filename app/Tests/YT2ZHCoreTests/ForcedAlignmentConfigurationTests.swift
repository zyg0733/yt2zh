import Foundation
import XCTest
@testable import YT2ZHCore

final class ForcedAlignmentConfigurationTests: XCTestCase {
    private func object(_ config: ProviderServiceConfig) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(config)) as? [String: Any])
    }
    private func decode(_ raw: [String: Any]) throws -> ProviderServiceConfig {
        try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONSerialization.data(withJSONObject: raw))
    }
    func testDefaultDoesNotAddAlignmentOrChangeTheFourRoles() throws {
        let raw = try object(.localDual)
        XCTAssertNil(raw["alignment"])
        XCTAssertEqual(Set(try XCTUnwrap(raw["roles"] as? [String: Any]).keys), ["asr", "translate", "rewrite", "tts"])
        XCTAssertNil(try decode(raw).alignment)
    }
    func testKnownTextProtocolAndModelRoundTripIndependentlyOfASR() throws {
        for protocolValue in ProviderAlignmentProtocol.allCases.filter({ $0 != .managedMLX }) {
            var value = ProviderServiceConfig.localDual
            value.alignment = ProviderAlignmentBinding(providerID: "audio", modelID: "Qwen3-ForcedAligner-0.6B-8bit", protocol: protocolValue)
            let decoded = try decode(object(value))
            XCTAssertEqual(decoded, value)
            XCTAssertEqual(decoded.roles.asr.modelID, "Qwen3-ASR-1.7B-8bit")
            XCTAssertEqual(decoded.alignmentProfile?.id, "audio")
        }
    }
    func testUnknownAlignmentProtocolIsNotSilentlyChanged() throws {
        var raw = try object(.localDual)
        raw["alignment"] = ["provider_id": "audio", "model_id": "aligner", "protocol": "words_magic"]
        XCTAssertThrowsError(try decode(raw))
    }
    func testEmbeddedAlignmentSecretOrUnknownParameterIsRejected() throws {
        var raw = try object(.localDual)
        raw["alignment"] = ["provider_id": "audio", "model_id": "aligner", "api_key": "synthetic"]
        XCTAssertThrowsError(try decode(raw))
    }
    func testMissingAlignmentProviderIsRejected() {
        var value = ProviderServiceConfig.localDual
        value.alignment = ProviderAlignmentBinding(providerID: "missing", modelID: "aligner")
        XCTAssertThrowsError(try value.validate())
    }
    func testUnrelatedVendorDialectsCannotClaimKnownTextExtension() {
        for dialect in [ProviderDialect.lmstudio, .openai, .siliconflow] {
            var value = ProviderServiceConfig.localDual
            value.providers.append(ProviderProfile(id: "align", name: "", dialect: dialect,
                baseURL: "https://example.invalid/v1", deployment: .remote))
            value.alignment = ProviderAlignmentBinding(providerID: "align", modelID: "aligner")
            XCTAssertThrowsError(try value.validate())
        }
    }
    func testIndependentAlignmentProviderParticipatesInUploadBoundary() throws {
        var value = ProviderServiceConfig.localDual
        value.providers.append(ProviderProfile(id: "align", name: "", dialect: .openAICompatible,
            baseURL: "https://example.invalid/align/v1", deployment: .cloud))
        value.alignment = ProviderAlignmentBinding(providerID: "align", modelID: "aligner")
        try value.validate()
        XCTAssertTrue(value.hasCloudProviders)
        XCTAssertFalse(value.usesOnlyLoopbackProviders)
        XCTAssertEqual(try decode(object(value)).alignmentProfile?.baseURL, "https://example.invalid/align/v1")
    }
    func testLoopbackAlignmentKeepsLocalBoundary() throws {
        var value = ProviderServiceConfig.localDual
        value.alignment = ProviderAlignmentBinding(providerID: "audio", modelID: "aligner")
        try value.validate()
        XCTAssertTrue(value.usesOnlyLoopbackProviders)
        XCTAssertFalse(value.hasCloudProviders)
    }
    func testInvalidAlignmentIdentifiersAreRejected() {
        for name in ["", "   ", "bad\nmodel", String(repeating: "a", count: 257)] {
            var value = ProviderServiceConfig.localDual
            value.alignment = ProviderAlignmentBinding(providerID: "audio", modelID: name)
            XCTAssertThrowsError(try value.validate())
        }
    }
    func testAlignmentModeWireNamesAreExplicit() throws {
        XCTAssertEqual(String(data: try JSONEncoder().encode(ForcedAlignmentMode.sourceAndDubbed), encoding: .utf8), "\"source_and_dubbed\"")
        XCTAssertThrowsError(try JSONDecoder().decode(ForcedAlignmentMode.self, from: Data("\"auto\"".utf8)))
    }
}
