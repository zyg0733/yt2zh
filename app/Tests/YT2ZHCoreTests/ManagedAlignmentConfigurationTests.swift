import Foundation
import XCTest
@testable import YT2ZHCore

final class ManagedAlignmentConfigurationTests: XCTestCase {
    private func report(available: Bool = true, path: String? = "/synthetic/Qwen3-ForcedAligner", model: String? = "qwen3-forcedaligner-0.6b", digest: String? = String(repeating: "a", count: 64), error: String? = nil) throws -> ManagedAlignmentInspection {
        var value: [String: Any] = ["available": available]
        if let path { value["model_path"] = path }
        if let model { value["model_id"] = model }
        if let digest { value["model_sha256"] = digest }
        if let error { value["error"] = error }
        return try JSONDecoder().decode(ManagedAlignmentInspection.self, from: JSONSerialization.data(withJSONObject: value))
    }
    func testInspectedModelMakesAnIndependentLocalBindingAndRoundTrips() throws {
        let original = ProviderServiceConfig.localDual
        let config = try ManagedAlignmentConfiguration.applying(report(), to: original)
        XCTAssertEqual(config.roles, original.roles)
        XCTAssertEqual(config.alignment?.protocol, .managedMLX)
        XCTAssertEqual(config.alignment?.localModelPath, "/synthetic/Qwen3-ForcedAligner")
        XCTAssertEqual(config.alignmentProfile?.id, "local-alignment")
        XCTAssertNil(config.alignmentProfile?.credentialEnv)
        XCTAssertEqual(config.alignmentProfile?.discovery, .disabled)
        XCTAssertEqual(config.alignmentProfile?.maxUploadBytes, 16 * 1024 * 1024)
        XCTAssertTrue(config.usesOnlyLoopbackProviders)
        XCTAssertFalse(config.hasCloudProviders)
        XCTAssertEqual(try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONEncoder().encode(config)), config)
    }
    func testMissingFilesReportDoesNotBecomeUsable() throws {
        let response = Data(#"{"available":false,"issue":"model_files","installation_source":"LM Studio"}"#.utf8)
        let found = try JSONDecoder().decode(ManagedAlignmentInspection.self, from: response)
        XCTAssertEqual(found.issue, "model_files")
        XCTAssertEqual(found.installationSource, "LM Studio")
        XCTAssertFalse(found.usable)
        let missing = try report(available: false, path: nil, model: nil, digest: nil, error: "未找到模型")
        XCTAssertFalse(missing.usable)
        XCTAssertThrowsError(try ManagedAlignmentConfiguration.applying(missing, to: .localDual))
    }
    func testAvailableRequiresCompleteModelIdentity() throws {
        for report in [try report(path: nil), try report(model: "other-model"), try report(digest: nil), try report(digest: "bad"), try report(error: "损坏")] {
            XCTAssertFalse(report.usable)
            XCTAssertThrowsError(try ManagedAlignmentConfiguration.applying(report, to: .localDual))
        }
    }
    func testRelativeOrTraversalPathsCannotBeBound() throws {
        for path in ["", "models/aligner", "~/models/aligner", "/", "/models/../aligner", "/models/./aligner", "/models/aligner\n"] {
            XCTAssertFalse(ManagedAlignmentConfiguration.validModelPath(path), path)
            XCTAssertThrowsError(try ManagedAlignmentConfiguration.applying(report(path: path), to: .localDual))
        }
        XCTAssertTrue(ManagedAlignmentConfiguration.validModelPath("/Users/synthetic/Local Models/aligner"))
    }
    func testManagedBindingRequiresDigestAndTheReservedIdentifiers() throws {
        let valid = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
        for field in ["local_model_path", "local_model_sha256", "model_id", "provider_id"] {
            var value = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(valid)) as? [String: Any])
            var binding = try XCTUnwrap(value["alignment"] as? [String: Any])
            binding.removeValue(forKey: field); value["alignment"] = binding
            XCTAssertThrowsError(try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONSerialization.data(withJSONObject: value)), field)
        }
    }
    func testManagedProfileCannotBeRedirectedAuthenticatedOrDiscovered() throws {
        let valid = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
        let index = try XCTUnwrap(valid.providers.firstIndex { $0.id == ManagedAlignmentConfiguration.providerID })
        for mutate in [
            { (profile: inout ProviderProfile) in profile.baseURL = "http://127.0.0.1:8000/v1" },
            { (profile: inout ProviderProfile) in profile.baseURL = "https://example.invalid/v1"; profile.deployment = .cloud },
            { (profile: inout ProviderProfile) in profile.credentialEnv = "OMLX_API_KEY" },
            { (profile: inout ProviderProfile) in profile.discovery = .optional },
            { (profile: inout ProviderProfile) in profile.dialect = .omlx }
        ] {
            var changed = valid; mutate(&changed.providers[index])
            XCTAssertThrowsError(try changed.validate())
        }
    }
    func testReservedProfileCannotBeUsedByOtherRoles() throws {
        var config = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
        config.roles.asr.providerID = ManagedAlignmentConfiguration.providerID
        XCTAssertThrowsError(try config.validate())
        XCTAssertThrowsError(try ManagedAlignmentConfiguration.applying(report(), to: config))
        config.alignment = nil
        XCTAssertThrowsError(try config.validate(), "an inactive managed profile must not become a normal HTTP endpoint")
    }
    func testExternalHTTPBindingRejectsLocalModelFields() {
        let binding = ProviderAlignmentBinding(providerID: "audio", modelID: "aligner", protocol: .mlxAudio,
            localModelPath: "/synthetic/aligner", localModelSHA256: String(repeating: "a", count: 64))
        XCTAssertThrowsError(try binding.validate())
        XCTAssertThrowsError(try ProviderAlignmentBinding(providerID: ManagedAlignmentConfiguration.providerID,
            modelID: "aligner", protocol: .mlxAudio).validate())
        for policy in ProviderAlignmentResolutionPolicy.allCases {
            var external = ProviderAlignmentBinding(providerID: "audio", modelID: "aligner", protocol: .mlxAudio)
            external.resolutionPolicy = policy
            XCTAssertThrowsError(try external.validate())
        }
    }
    func testReinspectionUpdatesOneReservedProfileWithoutChangingFourRoles() throws {
        var config = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
        config.alignment?.sourceLanguage = "en"
        let changed = try ManagedAlignmentConfiguration.applying(report(path: "/synthetic/another-model", digest: String(repeating: "b", count: 64)), to: config)
        XCTAssertEqual(changed.providers.count, config.providers.count)
        XCTAssertEqual(changed.roles, config.roles)
        XCTAssertEqual(changed.alignment?.localModelPath, "/synthetic/another-model")
        XCTAssertEqual(changed.alignment?.localModelSHA256, String(repeating: "b", count: 64))
        XCTAssertEqual(changed.alignment?.sourceLanguage, "en")
    }
    func testInspectionRequestDoesNotContainServiceCredentialsOrEphemeralEndpoint() throws {
        let request = ManagedAlignmentInspectionRequest(modelPath: "/synthetic/model")
        let raw = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(request)) as? [String: Any])
        XCTAssertEqual(Set(raw.keys), ["model_path"])
    }
    func testSourceAlignmentLanguageIsIndependentOfTheASRRequest() throws {
        var config = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
        let asr = config.roles.asr
        config.alignment?.sourceLanguage = "English"
        try config.validate()
        let decoded = try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONEncoder().encode(config))
        XCTAssertEqual(decoded.alignment?.sourceLanguage, "English")
        XCTAssertEqual(decoded.roles.asr, asr)
        var external = ProviderAlignmentBinding(providerID: "audio", modelID: "aligner")
        external.sourceLanguage = "en"
        try external.validate()
    }
    func testInvalidSourceAlignmentLanguageIsRejected() throws {
        for language in ["", "  ", "en\n", String(repeating: "x", count: 33)] {
            var config = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
            config.alignment?.sourceLanguage = language
            XCTAssertThrowsError(try config.validate())
        }
    }
    func testResolutionPoliciesRoundTripWithoutChangingASR() throws {
        for policy in ProviderAlignmentResolutionPolicy.allCases {
            var config = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
            let asr = config.roles.asr
            config.alignment?.resolutionPolicy = policy
            let decoded = try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONEncoder().encode(config))
            XCTAssertEqual(decoded.alignment?.resolutionPolicy, policy)
            XCTAssertEqual(decoded.alignment?.effectiveResolutionPolicy, policy)
            XCTAssertEqual(decoded.roles.asr, asr)
            XCTAssertEqual(try ManagedAlignmentConfiguration.applying(report(), to: config).alignment?.resolutionPolicy, policy)
        }
    }
    func testNewManagedBindingDeclaresPhrasePolicyWhileAbsentPolicyKeepsWordGroups() throws {
        var config = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
        XCTAssertEqual(config.alignment?.resolutionPolicy, .wordOrPhrase)
        config.alignment?.resolutionPolicy = nil
        let raw = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(config.alignment)) as? [String: Any])
        XCTAssertNil(raw["resolution_policy"])
        XCTAssertEqual(config.alignment?.effectiveResolutionPolicy, .wordGroups)
        let inspectedAgain = try ManagedAlignmentConfiguration.applying(report(), to: config)
        XCTAssertNil(inspectedAgain.alignment?.resolutionPolicy)
        XCTAssertEqual(inspectedAgain.alignment?.effectiveResolutionPolicy, .wordGroups)
    }
    func testUnknownResolutionPolicyCannotSilentlyEnableDegradedTiming() throws {
        let config = try ManagedAlignmentConfiguration.applying(report(), to: .localDual)
        var raw = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(config)) as? [String: Any])
        var binding = try XCTUnwrap(raw["alignment"] as? [String: Any])
        binding["resolution_policy"] = "automatic"
        raw["alignment"] = binding
        XCTAssertThrowsError(try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONSerialization.data(withJSONObject: raw)))
    }
}
