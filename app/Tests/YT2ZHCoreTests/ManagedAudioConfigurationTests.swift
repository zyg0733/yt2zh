import Foundation
import XCTest
@testable import YT2ZHCore

final class ManagedAudioConfigurationTests: XCTestCase {
    private func report(_ role: InferenceRole = .asr, path: String? = "/synthetic/audio-model",
                        hash: String? = String(repeating: "a", count: 64), available: Bool = true,
                        capabilities: ProviderCapabilities? = ManagedAudioConfiguration.capabilities) -> ManagedAudioInspection {
        ManagedAudioInspection(role: role, available: available, modelPath: path,
            modelID: ManagedAudioConfiguration.modelID(for: role), modelSHA256: hash,
            capabilities: capabilities, error: available ? nil : "未找到模型")
    }
    private func native(_ role: InferenceRole = .asr) throws -> ProviderServiceConfig {
        try ManagedAudioConfiguration.applying(report(role), for: role, to: .localDual)
    }
    func testLocalTextDraftBindsOnlyCheckedInputsAndKeepsLegacyRoutes() throws {
        let original = BuiltInModels.draft
        XCTAssertEqual(original.providers.map(\.id), ["local-audio", "local-text"])
        XCTAssertThrowsError(try original.validate())
        var value = original
        for role in [InferenceRole.translate, .rewrite] {
            let item = ManagedAudioInspection(role: role, available: true, modelPath: "/models/" + role.rawValue,
                modelID: BuiltInModels.binding(for: role).modelID, modelSHA256: String(repeating: "c", count: 64),
                capabilities: BuiltInModels.textProfile.capabilities, error: nil)
            XCTAssertTrue(item.usable)
            value = try BuiltInModels.applying(item, role: role, to: value)
            let binding = try XCTUnwrap(value.roles[role])
            XCTAssertNoThrow(try BuiltInModels.validateText(binding, role: role))
            var invalid = binding; invalid.quantization = "Q4_K_S"
            XCTAssertThrowsError(try BuiltInModels.validateText(invalid, role: role))
            invalid = binding; invalid.contextOutput = .jsonSchema
            XCTAssertThrowsError(try BuiltInModels.validateText(invalid, role: role))
        }
        let srt = BuiltInModels.submission(value, activeRoles: [.translate])
        XCTAssertNoThrow(try srt.validate())
        XCTAssertNil(srt.roles.rewrite)
        XCTAssertEqual(srt.roles.translate.localModelPath, "/models/translate")
        XCTAssertEqual(srt.roles.tts, ProviderServiceConfig.localDual.roles.tts)
        XCTAssertEqual(try JSONDecoder().decode(ProviderServiceConfig.self,
            from: JSONEncoder().encode(ProviderServiceConfig.localDual)), .localDual)
        var impostor = BuiltInModels.textProfile; impostor.dialect = .openAICompatible
        XCTAssertThrowsError(try impostor.validate())
        impostor = BuiltInModels.textProfile; impostor.credentialEnv = "EXTERNAL_KEY"
        XCTAssertThrowsError(try impostor.validate())
    }
    func testAudioInspectionAppliesOnlyTheSelectedRole() throws {
        let original = ProviderServiceConfig.localDual
        let value = try native()
        XCTAssertEqual(value.roles.asr.modelID, "qwen3-asr")
        XCTAssertEqual(value.roles.asr.maxTokens, 16384)
        XCTAssertEqual(value.roles.asr.localModelPath, "/synthetic/audio-model")
        XCTAssertEqual(value.roles.tts, original.roles.tts)
        XCTAssertEqual(value.roles.translate, original.roles.translate)
        XCTAssertEqual(value.roles.rewrite, original.roles.rewrite)
        XCTAssertEqual(value.alignment, original.alignment)
    }
    func testInspectingOneRoleDoesNotRequireFinishingAnotherRoleDraft() throws {
        var draft = ProviderServiceConfig.localDual
        draft.roles.tts = ProviderRoleBinding(providerID: "", modelID: "")
        let result = try ManagedAudioConfiguration.applying(report(), for: .asr, to: draft)
        XCTAssertEqual(result.roles.asr.modelID, "qwen3-asr")
        XCTAssertEqual(result.roles.tts, draft.roles.tts)
        XCTAssertThrowsError(try result.validate(), "an incomplete other role must still block task creation")
    }
    func testBothAudioRolesShareOneStableProfileAndRoundTrip() throws {
        let value = try ManagedAudioConfiguration.applying(report(.tts), for: .tts, to: native())
        XCTAssertEqual(value.providers.filter { $0.id == "local-audio" }.count, 1)
        XCTAssertEqual(value.profile(for: .asr), value.profile(for: .tts))
        XCTAssertNil(value.profile(for: .tts)?.credentialEnv)
        XCTAssertEqual(value.profile(for: .asr)?.maxUploadBytes, 100 * 1024 * 1024)
        XCTAssertEqual(value.roles.tts.modelID, "qwen3-tts-base")
        XCTAssertEqual(value.roles.tts.language, "zh")
        XCTAssertEqual(value.roles.tts.temperature, 0.3)
        XCTAssertEqual(value.roles.tts.maxTokens, 4096)
        try value.validate(cloneVoice: true)
        XCTAssertEqual(try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONEncoder().encode(value)), value)
    }
    func testExternalBindingsOmitNativeFields() throws {
        let data = try JSONSerialization.jsonObject(with: JSONEncoder().encode(ProviderServiceConfig.localDual.roles.asr)) as! [String: Any]
        XCTAssertNil(data["local_model_path"])
        XCTAssertNil(data["local_model_sha256"])
    }
    func testNativeFieldsCannotTravelToExternalProviders() throws {
        var value = try native()
        value.roles.asr.providerID = "audio"
        XCTAssertThrowsError(try value.validate())
        value.roles.asr.localModelPath = nil; value.roles.asr.localModelSHA256 = nil
        XCTAssertNoThrow(try value.validate())
    }
    func testNativeRolesRejectPresetVoiceAndGGUFBudgetHints() throws {
        for role in [InferenceRole.asr, .tts] {
            for field in ["voice", "quantization"] {
                var value = try native(role)
                if field == "voice" { value.roles[role]?.voice = "preset" }
                else { value.roles[role]?.quantization = "Q4_K_M" }
                XCTAssertThrowsError(try value.validate(), "\(role).\(field)")
            }
        }
    }
    func testPartialOrMalformedNativeIdentityIsRejected() throws {
        let response = Data(#"{"role":"asr","available":false,"issue":"runtime","installation_source":"oMLX"}"#.utf8)
        let found = try JSONDecoder().decode(ManagedAudioInspection.self, from: response)
        XCTAssertEqual(found.issue, "runtime")
        XCTAssertEqual(found.installationSource, "oMLX")
        XCTAssertFalse(found.usable)
        for sample in [report(path: nil), report(hash: nil), report(hash: "bad"), report(hash: String(repeating: "A", count: 64))] {
            XCTAssertFalse(sample.usable)
            XCTAssertThrowsError(try ManagedAudioConfiguration.applying(sample, for: .asr, to: .localDual))
        }
        for path in ["/", ".", "../models", "~/models", "/models/../asr", "/models/./asr", "/models/asr\n", "/" + String(repeating: "x", count: 4096)] {
            XCTAssertFalse(report(path: path).usable, path)
        }
    }
    func testWrongRoleInspectionCannotRebindARequestedCapability() throws {
        XCTAssertThrowsError(try ManagedAudioConfiguration.applying(report(.tts), for: .asr, to: .localDual))
        XCTAssertThrowsError(try ManagedAudioConfiguration.applying(report(.translate), for: .translate, to: .localDual))
    }
    func testFileInspectionNeverAcceptsVerifiedCapabilityClaims() {
        var caps = ManagedAudioConfiguration.capabilities; caps.asr = .verified
        XCTAssertFalse(report(capabilities: caps).usable)
        caps = ManagedAudioConfiguration.capabilities; caps.voiceClone = .verified
        XCTAssertFalse(report(.tts, capabilities: caps).usable)
        caps.voiceClone = .unsupported
        XCTAssertFalse(report(.tts, capabilities: caps).usable)
        XCTAssertFalse(report(capabilities: nil).usable)
        XCTAssertFalse(report(available: false).usable)
    }
    func testReservedProfileCannotBecomeARemoteAuthenticatedOrEditableEndpoint() throws {
        let value = try native(); let index = try XCTUnwrap(value.providers.firstIndex { $0.id == "local-audio" })
        for mutate in [
            { (p: inout ProviderProfile) in p.baseURL = "http://127.0.0.1:8000/v1" },
            { (p: inout ProviderProfile) in p.credentialEnv = "OMLX_API_KEY" },
            { (p: inout ProviderProfile) in p.discovery = .optional },
            { (p: inout ProviderProfile) in p.deployment = .remote },
            { (p: inout ProviderProfile) in p.dialect = .omlx },
            { (p: inout ProviderProfile) in p.concurrency = 2 },
            { (p: inout ProviderProfile) in p.maxUploadBytes = 16 * 1024 * 1024 },
            { (p: inout ProviderProfile) in p.capabilities.asr = .verified },
            { (p: inout ProviderProfile) in p.id = "custom-native" }
        ] {
            var changed = value; mutate(&changed.providers[index])
            XCTAssertThrowsError(try changed.validate())
        }
    }
    func testTextAndAlignmentCannotBorrowTheAudioProfile() throws {
        for role in [InferenceRole.translate, .rewrite] {
            var value = try native(); value.roles[role] = value.roles.asr
            XCTAssertThrowsError(try value.validate())
        }
        var value = try native()
        value.alignment = ProviderAlignmentBinding(providerID: "local-audio", modelID: "aligner")
        XCTAssertThrowsError(try value.validate())
    }
    func testExplicitWordRequirementIsNotSilentlyErased() throws {
        var original = ProviderServiceConfig.localDual
        original.roles.asr.timestampMode = .word
        XCTAssertThrowsError(try ManagedAudioConfiguration.applying(report(), for: .asr, to: original))
        XCTAssertEqual(original.roles.asr.timestampMode, .word)
        original.roles.asr.timestampMode = .segment
        let value = try ManagedAudioConfiguration.applying(report(), for: .asr, to: original)
        XCTAssertEqual(value.roles.asr.timestampMode, .segment)
    }
    func testPresetVoiceRequiresExplicitClearingAndBaseRequiresCloning() throws {
        var original = ProviderServiceConfig.localDual; original.roles.tts.voice = "preset"
        XCTAssertThrowsError(try ManagedAudioConfiguration.applying(report(.tts), for: .tts, to: original))
        XCTAssertEqual(original.roles.tts.voice, "preset")
        original.roles.tts.voice = nil
        let value = try ManagedAudioConfiguration.applying(report(.tts), for: .tts, to: original)
        XCTAssertThrowsError(try value.validate(cloneVoice: false))
        XCTAssertNoThrow(try value.validate(cloneVoice: true))
    }
    func testReinspectionKeepsOtherRoleAndNativeParameters() throws {
        var value = try native(); value.roles.asr.maxTokens = 24000; value.roles.asr.language = "en"; value.roles.asr.prompt = "RLHF"
        let updated = try ManagedAudioConfiguration.applying(report(path: "/synthetic/another-asr", hash: String(repeating: "b", count: 64)), for: .asr, to: value)
        XCTAssertEqual(updated.roles.asr.maxTokens, 24000)
        XCTAssertEqual(updated.roles.asr.language, "en")
        XCTAssertEqual(updated.roles.asr.prompt, "RLHF")
        XCTAssertEqual(updated.roles.tts, value.roles.tts)
    }
    func testInspectionRequestsContainOnlyRoleAndOptionalDirectory() throws {
        let request = ManagedAudioInspectionRequest(role: .tts, modelPath: "/synthetic/tts")
        let raw = try JSONSerialization.jsonObject(with: JSONEncoder().encode(request)) as! [String: String]
        XCTAssertEqual(raw, ["role": "tts", "model_path": "/synthetic/tts"])
        let automatic = try JSONSerialization.jsonObject(with: JSONEncoder().encode(ManagedAudioInspectionRequest(role: .asr, modelPath: nil))) as! [String: String]
        XCTAssertEqual(automatic, ["role": "asr"])
    }
    func testDefaultSetupRequiresBothRolesAndExternalChoiceIsIndependent() {
        var state = ManagedAudioSetupState()
        XCTAssertTrue(state.isPending)
        state.setPending(false, for: .asr)
        XCTAssertTrue(state.isPending)
        XCTAssertFalse(state.asrPending)
        state.setPending(false, for: .tts)
        XCTAssertFalse(state.isPending)
        state.setPending(true, for: .asr)
        XCTAssertTrue(state.isPending)
        XCTAssertFalse(state.ttsPending)
    }
    func testMissingRoleModelIdentityCannotDecodeAsUsableNativeConfiguration() throws {
        let value = try native()
        for field in ["local_model_path", "local_model_sha256"] {
            var raw = try JSONSerialization.jsonObject(with: JSONEncoder().encode(value)) as! [String: Any]
            var roles = raw["roles"] as! [String: Any]; var asr = roles["asr"] as! [String: Any]
            asr.removeValue(forKey: field); roles["asr"] = asr; raw["roles"] = roles
            XCTAssertThrowsError(try JSONDecoder().decode(ProviderServiceConfig.self, from: JSONSerialization.data(withJSONObject: raw)))
        }
    }
}
