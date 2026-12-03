import Foundation
import XCTest
@testable import YT2ZHCore

final class ProviderConfigurationTests: XCTestCase {
    func testUnspecifiedTimestampModeDoesNotAddSnapshotField() throws {
        let config = ProviderServiceConfig.localDual
        let raw = try object(config)
        let roles = try XCTUnwrap(raw["roles"] as? [String: Any])
        let asr = try XCTUnwrap(roles["asr"] as? [String: Any])
        XCTAssertNil(asr["timestamp_mode"])
        XCTAssertNil(try decode(raw).roles.asr.timestampMode)
    }
    func testExplicitASRTimestampModesRoundTrip() throws {
        for mode in ProviderTimestampMode.allCases {
            var config = ProviderServiceConfig.localDual
            config.roles.asr.timestampMode = mode
            XCTAssertEqual(try decode(object(config)).roles.asr.timestampMode, mode)
        }
    }
    func testTimestampModeCannotBeAssignedToTextOrTTSRoles() {
        for role in [InferenceRole.translate, .rewrite, .tts] {
            var config = ProviderServiceConfig.localDual
            var binding = config.roles[role]!
            binding.timestampMode = .word
            config.roles[role] = binding
            XCTAssertThrowsError(try config.validate())
        }
    }
    func testUndeclaredSiliconFlowTimestampParameterIsRejected() {
        var config = ProviderServiceConfig.localDual
        config.providers[0].dialect = .siliconflow
        config.roles.asr.timestampMode = .word
        XCTAssertThrowsError(try config.validate())
    }
    func testUnknownTimestampModeCannotSilentlyFallBack() throws {
        var raw = try object()
        var roles = try XCTUnwrap(raw["roles"] as? [String: Any])
        var asr = try XCTUnwrap(roles["asr"] as? [String: Any])
        asr["timestamp_mode"] = "forced_aligner_magic"
        roles["asr"] = asr
        raw["roles"] = roles
        XCTAssertThrowsError(try decode(raw))
    }
    private func object(_ config: ProviderServiceConfig = .localDual) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(config)) as? [String: Any])
    }
    private func decode(_ payload: [String: Any]) throws -> ProviderServiceConfig {
        try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONSerialization.data(withJSONObject: payload))
    }
    func testLocalDualDefaultsRoundTrip() throws {
        let config = ProviderServiceConfig.localDual
        try config.validate(cloneVoice: true)
        XCTAssertEqual(try decode(object()), config)
        XCTAssertEqual(config.profile(for: .asr)?.baseURL, "http://localhost:8000/v1")
        XCTAssertEqual(config.profile(for: .translate)?.baseURL, "http://localhost:1234/v1")
        XCTAssertEqual(config.roles.tts.temperature, 0.3)
    }
    func testMLXServeIsAnOptionalLocalRoleWithExplicitModelID() throws {
        var config = ProviderServiceConfig.localDual
        let preset = ProviderProfile.localMLXServe
        XCTAssertFalse(config.providers.contains(preset))
        config.providers.append(preset)
        config.roles.translate.providerID = preset.id
        config.roles.rewrite?.providerID = preset.id
        config.roles.asr.providerID = preset.id
        XCTAssertEqual(try decode(object(config)), config)
        XCTAssertEqual(config.profile(for: .tts)?.dialect, .omlx)
        let studio = try XCTUnwrap(ProviderServiceConfig.localDual.profile(for: .translate))
        XCTAssertEqual(studio.manualIndexModelPage(modelID: "index-translate-9b")?.path, "/IndexTeam/Index-Translate-9B-GGUF")
        XCTAssertEqual(studio.manualIndexModelPage(modelID: "index-homura-9b")?.path, "/IndexTeam/Index-Homura-9B-GGUF")
        XCTAssertEqual(preset.manualIndexModelPage(modelID: "index-translate-9b")?.path, "/mlx-community/Index-Translate-9B-MLX-mxfp8")
        XCTAssertEqual(preset.manualIndexModelPage(modelID: "index-homura-9b")?.path, "/IndexTeam/Index-Homura-9B")
        XCTAssertNil(preset.manualIndexModelPage(modelID: "custom-Homura-9B"))
        for invalid in ["index@remote", "/tmp/weights", "mlx-serve"] {
            var copy = config
            copy.roles.translate.modelID = invalid
            XCTAssertThrowsError(try copy.validate())
        }
        config.roles.tts.providerID = preset.id
        XCTAssertThrowsError(try config.validate())
        var remote = preset
        remote.deployment = .remote
        XCTAssertThrowsError(try remote.validate())
        XCTAssertNil(remote.manualIndexModelPage(modelID: "index-translate-9b"))
    }
    func testFourRolesUseIndependentProviders() throws {
        var config = ProviderServiceConfig.localDual
        config.providers.append(ProviderProfile(id: "remote-rewrite", name: "", dialect: .openAICompatible,
            baseURL: "https://example.invalid/gateway", deployment: .remote))
        config.roles.rewrite?.providerID = "remote-rewrite"
        try config.validate()
        XCTAssertEqual(config.profile(for: .rewrite)?.id, "remote-rewrite")
        XCTAssertEqual(config.profile(for: .translate)?.id, "text")
    }
    func testCompleteBasePathPreserved() throws {
        XCTAssertEqual(try ProviderEndpointPolicy.resolve("https://example.invalid/a/v2/", deployment: .cloud, allowInsecureHTTP: false), "https://example.invalid/a/v2")
    }
    func testHostOnlyAddressDoesNotGainV1() throws {
        XCTAssertEqual(try ProviderEndpointPolicy.resolve("https://example.invalid", deployment: .cloud, allowInsecureHTTP: false), "https://example.invalid")
    }
    func testLoopbackHTTPAllowed() throws {
        for host in ["localhost", "127.0.0.1", "127.8.9.10", "[::1]"] {
            XCTAssertNoThrow(try ProviderEndpointPolicy.resolve("http://\(host):8123/base", deployment: .local, allowInsecureHTTP: false))
        }
    }
    func testNonLoopbackCannotClaimLocal() {
        XCTAssertThrowsError(try ProviderEndpointPolicy.resolve("https://example.invalid/v1", deployment: .local, allowInsecureHTTP: false))
    }
    func testRemoteHTTPExplicitOptIn() throws {
        XCTAssertThrowsError(try ProviderEndpointPolicy.resolve("http://example.invalid/v1", deployment: .remote, allowInsecureHTTP: false))
        XCTAssertEqual(try ProviderEndpointPolicy.resolve("http://example.invalid/v1", deployment: .remote, allowInsecureHTTP: true), "http://example.invalid/v1")
    }
    func testCloudAlwaysRequiresHTTPS() {
        for host in ["example.invalid", "localhost"] {
            XCTAssertThrowsError(try ProviderEndpointPolicy.resolve("http://\(host)/v1", deployment: .cloud, allowInsecureHTTP: true))
        }
    }
    func testCredentialsQueryFragmentAndRelativePathsRejected() {
        for value in ["https://user:pass@example.invalid", "https://example.invalid/?key=value", "https://example.invalid/#key", "https://example.invalid/a/../b", "https://example.invalid:0/v1", "https://example.invalid/a b"] {
            XCTAssertThrowsError(try ProviderEndpointPolicy.resolve(value, deployment: .remote, allowInsecureHTTP: true))
        }
    }
    func testDuplicateProviderIDRejected() {
        var config = ProviderServiceConfig.localDual; config.providers.append(config.providers[0])
        XCTAssertThrowsError(try config.validate())
    }
    func testUnknownProviderReferenceRejected() {
        var config = ProviderServiceConfig.localDual; config.roles.asr.providerID = "missing"
        XCTAssertThrowsError(try config.validate())
    }
    func testUnsupportedRoleRejected() {
        var config = ProviderServiceConfig.localDual; config.providers[0].capabilities.asr = .unsupported
        XCTAssertThrowsError(try config.validate())
    }
    func testUnknownCapabilityDoesNotBecomeVerified() throws {
        var config = ProviderServiceConfig.localDual; config.providers[0].capabilities.asr = .unknown
        try config.validate()
        XCTAssertEqual(try decode(object(config)).providers[0].capabilities.asr, .unknown)
    }
    func testLMStudioCannotBeAudioService() {
        var config = ProviderServiceConfig.localDual; config.roles.asr.providerID = "text"
        XCTAssertThrowsError(try config.validate())
    }
    func testRewriteDisabledEncodedAsExplicitNull() throws {
        var config = ProviderServiceConfig.localDual; config.roles.rewrite = nil
        let roles = try XCTUnwrap(object(config)["roles"] as? [String: Any])
        XCTAssertTrue(roles["rewrite"] is NSNull)
        XCTAssertNil(try decode(object(config)).roles.rewrite)
    }
    func testMissingRewriteFieldIsRejected() throws {
        var payload = try object(), roles = try XCTUnwrap(payload["roles"] as? [String: Any])
        roles.removeValue(forKey: "rewrite"); payload["roles"] = roles
        XCTAssertThrowsError(try decode(payload))
    }
    func testUnknownSchemaVersionIsRejected() throws {
        var payload = try object(); payload["schema_version"] = 2
        XCTAssertThrowsError(try decode(payload))
    }
    func testUnexpectedRoleIsRejected() throws {
        var payload = try object(), roles = try XCTUnwrap(payload["roles"] as? [String: Any])
        roles["future"] = roles["asr"]; payload["roles"] = roles
        XCTAssertThrowsError(try decode(payload))
    }
    func testEmbeddedSecretsInProfileRejected() throws {
        var payload = try object(), profiles = try XCTUnwrap(payload["providers"] as? [[String: Any]])
        profiles[0]["api_key"] = "synthetic-not-a-secret"; payload["providers"] = profiles
        XCTAssertThrowsError(try decode(payload))
    }
    func testCredentialReferenceContainsNoSecret() throws {
        var config = ProviderServiceConfig.localDual; config.providers[0].credentialEnv = "PROJECT_AUDIO_KEY"
        XCTAssertEqual(try decode(object(config)).providers[0].credentialEnv, "PROJECT_AUDIO_KEY")
        config.providers[0].credentialEnv = "bad token"
        XCTAssertThrowsError(try config.validate())
    }
    func testCloneAndPresetVoiceConflict() {
        var config = ProviderServiceConfig.localDual; config.roles.tts.voice = "preset"
        XCTAssertThrowsError(try config.validate(cloneVoice: true))
    }
    func testCloneRequiresExplicitDeclaration() {
        var config = ProviderServiceConfig.localDual; config.providers[0].capabilities.voiceClone = .unknown
        XCTAssertThrowsError(try config.validate(cloneVoice: true))
    }
    func testUnmappedCloudTTSLanguageRejected() {
        var config = ProviderServiceConfig.localDual; config.providers[0].dialect = .siliconflow
        XCTAssertThrowsError(try config.validate())
    }
    func testASRPromptDoesNotLeakIntoOtherRoles() {
        var config = ProviderServiceConfig.localDual; config.roles.translate.prompt = "term"
        XCTAssertThrowsError(try config.validate())
    }
    func testInvalidGenerationAndTimeoutBoundsRejected() {
        var config = ProviderServiceConfig.localDual; config.roles.translate.temperature = .infinity
        XCTAssertThrowsError(try config.validate())
        config.roles.translate.temperature = 0; config.providers[0].timeout = -1
        XCTAssertThrowsError(try config.validate())
    }
    func testTaskSnapshotIsIndependentFromEditedProfile() {
        var config = ProviderServiceConfig.localDual; let snapshot = config
        config.providers[0].name = "changed"; config.roles.translate.modelID = "changed-model"
        XCTAssertEqual(snapshot.providers[0].name, "oMLX")
        XCTAssertEqual(snapshot.roles.translate.modelID, "index-translate-9b")
    }
    func testCloudAndLoopbackClassificationUsesBoundRoles() {
        var config = ProviderServiceConfig.localDual
        config.providers.append(ProviderProfile(id: "unused", name: "", dialect: .openai, baseURL: "https://example.invalid", deployment: .cloud))
        XCTAssertFalse(config.hasCloudProviders); XCTAssertTrue(config.usesOnlyLoopbackProviders)
        config.roles.translate.providerID = "unused"
        XCTAssertTrue(config.hasCloudProviders); XCTAssertFalse(config.usesOnlyLoopbackProviders)
    }
    func testOrdinaryCloudTTSRequiresExplicitVoice() throws {
        var config = ProviderServiceConfig.localDual
        config.providers[0].dialect = .openai; config.roles.tts.language = nil
        XCTAssertThrowsError(try config.validate(cloneVoice: false))
        config.roles.tts.voice = "alloy"
        XCTAssertNoThrow(try config.validate(cloneVoice: false))
    }
    func testSiliconFlowASRUnsupportedOptionsRejectedBeforeTask() {
        var config = ProviderServiceConfig.localDual
        config.providers[0].dialect = .siliconflow; config.roles.tts.language = nil; config.roles.tts.voice = "cosy:alex"
        config.roles.asr.language = "en"
        XCTAssertThrowsError(try config.validate())
    }
    func testContextOutputProtocolRoundTripsOnlyForTranslate() throws {
        let config = ProviderServiceConfig.localDual
        XCTAssertEqual(config.roles.translate.contextOutput, .jsonSchema)
        let encoded = try JSONEncoder().encode(config)
        let decoded = try JSONDecoder().decode(ProviderServiceConfig.self, from: encoded)
        XCTAssertEqual(decoded.roles.translate.contextOutput, .jsonSchema)
        var invalid = config; invalid.roles.tts.contextOutput = .promptJSON
        XCTAssertThrowsError(try invalid.validate())
    }
    func testOrdinaryTranslateCanUseDefaultPromptProtocol() throws {
        var config = ProviderServiceConfig.localDual
        config.roles.translate.contextOutput = nil
        XCTAssertNoThrow(try config.validate())
        let data = try JSONEncoder().encode(config)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        let roles = try XCTUnwrap(object["roles"] as? [String: Any])
        let translate = try XCTUnwrap(roles["translate"] as? [String: Any])
        XCTAssertNil(translate["context_output"])
    }

}
