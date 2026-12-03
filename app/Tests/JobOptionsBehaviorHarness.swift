import Foundation

// Compiles with the production Models and Core sources. All inputs are
// synthetic JSON; no service, filesystem media, or credential access occurs.
@main struct JobOptionsBehaviorHarness {
    struct Failure: Error { let message: String }
    static func check(_ condition: Bool, _ message: String) throws {
        if !condition { throw Failure(message: message) }
    }

    static let legacy = #"""
    {"quality":"high","separate_vocals":false,"clone_voice":true,
     "voice_ref_path":"/synthetic/old.wav","tts_backend":"qwen3_tts",
     "asr_model":"legacy-asr","translate_model":"legacy-translate",
     "max_chars_per_line":20,"realign_subtitles":false,"output":"m4a",
     "burn_subtitles":false,"mock":false,"backend_mode":"omlx"}
    """#

    static func legacyOptions() throws -> JobOptions {
        try JSONDecoder().decode(JobOptions.self, from: Data(legacy.utf8))
    }

    static func object<T: Encodable>(_ value: T) throws -> [String: Any] {
        guard let value = try JSONSerialization.jsonObject(with: JSONEncoder().encode(value)) as? [String: Any] else {
            throw Failure(message: "encoded JSON is not an object")
        }
        return value
    }

    static func main() throws {
        let tests: [(String, () throws -> Void)] = [
            ("reference_processing_pointer_is_opt_in_roundtrips_and_rejects_non_sha", {
                try check(try object(JobOptions.externalLocal)["voice_ref_processing"] == nil, "default task encoded a processing pointer")
                var value = JobOptions.externalLocal
                value.voiceRefPath = "/synthetic/processed.wav"; value.voiceRefProcessing = String(repeating: "a", count: 64)
                value.voiceRefStartFrame = 0; value.voiceRefEndFrame = 32000; value.voiceRefToken = String(repeating: "b", count: 64)
                let decoded = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value))
                try check(decoded == value && decoded.voiceRefProcessing == value.voiceRefProcessing, "processing pointer lost")
                var bad = try object(value); bad["voice_ref_processing"] = "relative.json"
                do { _ = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: bad)); throw Failure(message: "invalid pointer accepted") }
                catch is DecodingError {}
            }),
            ("manual_glossary_is_opt_in_and_survives_job_options_roundtrip", {
                try check(try object(JobOptions.externalLocal)["manual_glossary"] == nil, "default job inherited a glossary")
                var value = JobOptions.externalLocal
                value.manualGlossary = [GlossaryEntry(en: "cloud", zh: "云")]
                var decoded = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value))
                decoded.maxCharsPerLine = 32
                let encoded = try object(decoded)
                try check(encoded["manual_glossary"] as? [[String: String]] == [["en": "cloud", "zh": "云"]],
                          "editing a different option dropped the fixed glossary snapshot")
            }),
            ("new_task_does_not_invent_confirmed_source_opening", {
                let encoded = try object(JobOptions.externalLocal)
                try check(JobOptions.externalLocal.sourceAudioHead == nil && encoded["source_audio_head"] == nil,
                          "new task silently inherited an opening exclusion")
            }),
            ("confirmed_opening_roundtrips_without_altering_other_task_configuration", {
                var payload = try object(JobOptions.externalLocal)
                payload["source_audio_tail"] = ["source_sha256": String(repeating: "a", count: 64),
                    "start": 1073.11, "kind": "user_confirmed_non_speech"]
                let before = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload))
                payload["source_audio_head"] = ["source_sha256": String(repeating: "a", count: 64),
                    "end": 7.86, "kind": "user_confirmed_non_speech"]
                let options = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload))
                try check(options.sourceAudioHead?.end == 7.86 && options.sourceAudioTail == before.sourceAudioTail
                    && options.services == before.services, "opening changed ASR, TTS, alignment or confirmed tail")
                var encoded = try object(options); encoded.removeValue(forKey: "source_audio_head")
                try check(encoded as NSDictionary == (try object(before)) as NSDictionary,
                          "opening roundtrip dropped another option or added hidden cache authority")
                let creation = try object(CreateJobRequest(url: "/synthetic/source.mp4", options: options))
                let preflight = try object(RuntimePreflightRequest(options: options))
                try check(creation["options"] as? NSDictionary == preflight["options"] as? NSDictionary,
                          "creation and preflight disagree on the source-bound opening")
            }),
            ("confirmed_opening_rejects_wrong_source_or_overlapping_tail", {
                for sample in [(String(repeating: "b", count: 64), 1073.11), (String(repeating: "a", count: 64), 7.86),
                               (String(repeating: "a", count: 64), 7.0)] {
                    var payload = try object(JobOptions.externalLocal)
                    payload["source_audio_head"] = ["source_sha256": String(repeating: "a", count: 64), "end": 7.86, "kind": "user_confirmed_non_speech"]
                    payload["source_audio_tail"] = ["source_sha256": sample.0, "start": sample.1, "kind": "user_confirmed_non_speech"]
                    do { _ = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload)) }
                    catch DecodingError.dataCorrupted { continue }
                    throw Failure(message: "opening accepted a different source or overlapping tail")
                }
            }),
            ("managed_audio_roles_keep_creation_and_preflight_identical_without_external_credentials", {
                var value = JobOptions.externalLocal
                for role in [InferenceRole.asr, .tts] {
                    let report = ManagedAudioInspection(role: role, available: true, modelPath: "/synthetic/\(role.rawValue)",
                        modelID: ManagedAudioConfiguration.modelID(for: role), modelSHA256: String(repeating: "a", count: 64),
                        capabilities: ManagedAudioConfiguration.capabilities, error: nil)
                    value.services = try ManagedAudioConfiguration.applying(report, for: role, to: value.services)
                }
                let decoded = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value))
                try check(decoded == value, "native audio fields changed across task boundary")
                try check(decoded.services.roles.asr.maxTokens == 16384 && decoded.services.roles.tts.maxTokens == 4096,
                          "native token budgets were not explicit")
                try check(decoded.services.profile(for: .asr)?.credentialEnv == nil && decoded.services.profile(for: .tts)?.credentialEnv == nil,
                          "native audio inherited external credential reference")
                let creation = try object(CreateJobRequest(url: "/synthetic/source.wav", options: value))
                let preflight = try object(RuntimePreflightRequest(options: value))
                try check(creation["options"] as? NSDictionary == preflight["options"] as? NSDictionary,
                          "native audio creation and resource preflight differ")
            }),
            ("forced_alignment_default_is_absent_and_does_not_rebind_asr", {
                let encoded = try object(JobOptions.externalLocal)
                try check(encoded["forced_alignment"] == nil && JobOptions.externalLocal.services.alignment == nil,
                          "new task automatically enabled an unverified alignment service")
                try check(JobOptions.externalLocal.services.roles.asr.modelID == "Qwen3-ASR-1.7B-8bit", "aligner replaced ASR")
            }),
            ("forced_alignment_modes_roundtrip_in_creation_and_preflight", {
                for mode in ForcedAlignmentMode.allCases {
                    var value = JobOptions.externalLocal
                    value.forcedAlignment = mode
                    value.services.alignment = ProviderAlignmentBinding(providerID: "audio", modelID: "Qwen3-ForcedAligner-0.6B-8bit", protocol: .omlxKnownText)
                    let decoded = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value))
                    try check(decoded == value && decoded.forcedAlignment == mode, "known-text alignment snapshot changed")
                    let creation = try object(CreateJobRequest(url: "/synthetic/source.wav", options: value))
                    let preflight = try object(RuntimePreflightRequest(options: value))
                    try check(creation["options"] as? NSDictionary == preflight["options"] as? NSDictionary, "creation/preflight alignment differs")
                }
            }),
            ("managed_alignment_model_identity_survives_creation_and_preflight", {
                var value = JobOptions.externalLocal
                value.forcedAlignment = .sourceAndDubbed
                value.services = try ManagedAlignmentConfiguration.applying(
                    ManagedAlignmentInspection(available: true, modelPath: "/synthetic/Local Models/aligner",
                        modelID: "qwen3-forcedaligner-0.6b", modelSHA256: String(repeating: "a", count: 64), error: nil),
                    to: value.services)
                value.services.alignment?.sourceLanguage = "en"
                let decoded = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value))
                try check(decoded == value && decoded.services.alignment?.protocol == .managedMLX,
                          "managed model identity changed on the task boundary")
                try check(decoded.services.roles.asr.language == nil && decoded.services.alignment?.sourceLanguage == "en",
                          "alignment language changed the original ASR request")
                let creation = try object(CreateJobRequest(url: "/synthetic/source.wav", options: value))
                let preflight = try object(RuntimePreflightRequest(options: value))
                try check(creation["options"] as? NSDictionary == preflight["options"] as? NSDictionary,
                          "managed preflight and creation use different alignment models")
                let encoded = String(decoding: try JSONEncoder().encode(value), as: UTF8.self)
                try check(!encoded.contains("worker_token") && !encoded.contains("worker_port"),
                          "ephemeral worker credentials entered saved task options")
            }),
            ("forced_alignment_and_second_asr_are_mutually_exclusive", {
                var value = JobOptions.externalLocal; value.forcedAlignment = .dubbed; value.realignSubtitles = true
                do { _ = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value)) }
                catch DecodingError.dataCorrupted { return }
                throw Failure(message: "two independent word-timing modes were both accepted")
            }),
            ("alignment_resolution_policy_survives_creation_and_preflight_without_rebinding_asr", {
                var value = JobOptions.externalLocal
                value.forcedAlignment = .dubbed
                let originalASR = value.services.roles.asr
                value.services = try ManagedAlignmentConfiguration.applying(
                    ManagedAlignmentInspection(available: true, modelPath: "/synthetic/aligner",
                        modelID: "qwen3-forcedaligner-0.6b", modelSHA256: String(repeating: "a", count: 64), error: nil),
                    to: value.services)
                for policy in ProviderAlignmentResolutionPolicy.allCases {
                    value.services.alignment?.resolutionPolicy = policy
                    let decoded = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value))
                    try check(decoded.services.alignment?.resolutionPolicy == policy,
                              "explicit timing resolution policy disappeared")
                    try check(decoded.services.roles.asr == originalASR, "timing resolution changed the ASR request")
                    let creation = try object(CreateJobRequest(url: "/synthetic/source.wav", options: value))
                    let preflight = try object(RuntimePreflightRequest(options: value))
                    try check(creation["options"] as? NSDictionary == preflight["options"] as? NSDictionary,
                              "preflight and creation disagree about accepted timing resolution")
                }
            }),
            ("unknown_forced_alignment_mode_is_not_silently_disabled", {
                var payload = try object(JobOptions.externalLocal); payload["forced_alignment"] = "automatic"
                do { _ = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload)) }
                catch DecodingError.dataCorrupted { return }
                throw Failure(message: "unknown alignment mode silently changed")
            }),
            ("new_task_does_not_invent_reviewed_source_tail", {
                let encoded = try object(JobOptions.externalLocal)
                try check(JobOptions.externalLocal.sourceAudioTail == nil && encoded["source_audio_tail"] == nil,
                          "new task silently inherited a reviewed source tail")
            }),
            ("reviewed_source_tail_survives_options_roundtrip_and_requests", {
                var payload = try object(JobOptions.externalLocal)
                payload["source_audio_tail"] = ["source_sha256": String(repeating: "a", count: 64),
                                                "start": 1073.11, "kind": "user_confirmed_non_speech"]
                let options = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload))
                let encoded = try object(options)
                try check(options.sourceAudioTail?.start == 1073.11 && encoded["source_audio_tail"] is NSDictionary,
                          "reviewed source tail disappeared on decode/encode")
                let creation = try object(CreateJobRequest(url: "/synthetic/source.mp4", options: options))
                let preflight = try object(RuntimePreflightRequest(options: options))
                try check(creation["options"] as? NSDictionary == preflight["options"] as? NSDictionary,
                          "preflight and creation disagree about reviewed source tail")
            }),
            ("unbound_or_automatic_source_tail_is_rejected", {
                let invalidTails: [[String: Any]] = [
                    ["source_sha256": "bad", "start": 1.0, "kind": "user_confirmed_non_speech"],
                    ["source_sha256": String(repeating: "a", count: 64), "start": 1.0, "kind": "model_silence"],
                    ["source_sha256": String(repeating: "a", count: 64), "start": -1.0, "kind": "user_confirmed_non_speech"]
                ]
                for tail in invalidTails {
                    var payload = try object(JobOptions.externalLocal); payload["source_audio_tail"] = tail
                    do { _ = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload)) }
                    catch DecodingError.dataCorrupted { continue }
                    throw Failure(message: "unreviewed or unbound source tail accepted")
                }
            }),
            ("new_task_selects_and_binds_four_local_models", {
                var value = JobOptions.default
                for role in InferenceRole.allCases {
                    let caps = ManagedAudioConfiguration.supports(role) ? ManagedAudioConfiguration.capabilities : BuiltInModels.textProfile.capabilities
                    let report = ManagedAudioInspection(role: role, available: true, modelPath: "/synthetic/" + role.rawValue,
                        modelID: BuiltInModels.binding(for: role).modelID, modelSHA256: String(repeating: "c", count: 64),
                        capabilities: caps, error: nil)
                    value.services = try BuiltInModels.applying(report, role: role, to: value.services)
                }
                let restored = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value))
                try check(restored == value && restored.services.providers.count == 2, "Local roles lost across task boundary")
                try check(restored.services.roles.translate.contextOutput == .promptJSON && restored.services.roles.rewrite?.contextOutput == nil,
                          "Invalid local text contract")
                let encoded = try object(value)
                try check(encoded["config_version"] as? Int == 2 && encoded["services"] != nil, "versioned service snapshot missing")
                try check(encoded["asr_max_chars"] as? Int == 160 && encoded["translation_max_chars"] as? Int == 20
                          && encoded["max_chars_per_line"] as? Int == 20, "source defaults differ or generation budgets conflated with subtitles")
                try check(value.asrModel == "qwen3-asr", "ASR default differs")
                try check(value.translateModel == "index-translate-9b", "translation default differs")
                try check(value.rewriteModel == "index-homura-9b", "rewrite default differs")
                try check(value.ttsModel == "qwen3-tts-base", "TTS default differs")
            }),
            ("legacy_task_without_version_is_rejected", {
                do { _ = try legacyOptions() }
                catch DecodingError.dataCorrupted { return }
                throw Failure(message: "legacy task silently migrated")
            }),
            ("current_configuration_omitted_source_budget_uses_new_character_default", {
                var payload = try object(JobOptions.externalLocal)
                payload.removeValue(forKey: "asr_max_chars")
                let value = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload))
                try check(value.asrMaxChars == 160 && value.maxCharsPerLine == 20 && value.translationMaxChars == 20,
                          "current configuration decode changed independent budget defaults")
            }),
            ("explicit_twenty_source_characters_survives_requests_and_roundtrip", {
                var value = JobOptions.externalLocal
                value.asrMaxChars = 20
                let decoded = try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value))
                try check(decoded.asrMaxChars == 20 && decoded.translationMaxChars == 20 && decoded.maxCharsPerLine == 20,
                          "explicit source character budget was replaced by the new default")
                let creation = try object(CreateJobRequest(url: "/synthetic/source.wav", options: decoded))
                let preflight = try object(RuntimePreflightRequest(options: decoded))
                guard let createOptions = creation["options"] as? NSDictionary,
                      let preflightOptions = preflight["options"] as? NSDictionary else {
                    throw Failure(message: "options wrapper missing")
                }
                try check(createOptions["asr_max_chars"] as? Int == 20 && createOptions == preflightOptions,
                          "creation or preflight reinterpreted explicit source characters")
            }),
            ("task_requires_explicit_service_snapshot", {
                var payload = try object(JobOptions.externalLocal); payload.removeValue(forKey: "services")
                do { _ = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload)) }
                catch DecodingError.dataCorrupted { return }
                throw Failure(message: "missing service snapshot silently defaulted")
            }),
            ("explicit_extensions_roundtrip", {
                var value = JobOptions.externalLocal
                value.ttsModel = "custom-tts"; value.rewriteModel = "custom-rewrite"
                value.voiceRefText = "A synthetic reference transcript."
                let encoded = try object(value)
                try check(encoded["tts_model"] as? String == "custom-tts", "TTS snake_case field missing")
                try check(encoded["rewrite_model"] as? String == "custom-rewrite", "rewrite snake_case field missing")
                try check(encoded["voice_ref_text"] as? String == value.voiceRefText, "reference transcript field missing")
                try check(try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value)) == value, "extension roundtrip differs")
            }),
            ("explicit_null_extensions_decode_as_nil", {
                var payload = try object(JobOptions.externalLocal)
                payload["tts_model"] = NSNull(); payload["rewrite_model"] = NSNull(); payload["voice_ref_text"] = NSNull()
                let value = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload))
                try check(value.ttsModel == nil && value.rewriteModel == nil && value.voiceRefText == nil, "explicit null replaced by new defaults")
            }),
            ("tts_model_change_invalidates_option_identity", {
                var changed = JobOptions.externalLocal; changed.services.roles.tts.modelID = "another-tts"
                try check(changed != JobOptions.externalLocal, "TTS change omitted from Equatable")
            }),
            ("rewrite_model_change_invalidates_option_identity", {
                var changed = JobOptions.externalLocal; changed.services.roles.rewrite = nil
                try check(changed != JobOptions.externalLocal, "rewrite fallback omitted from Equatable")
            }),
            ("reference_range_and_token_roundtrip_and_creation_match", {
                var options = JobOptions.externalLocal
                options.voiceRefPath = "/tmp/reference.wav"; options.voiceRefStartFrame = 24000; options.voiceRefEndFrame = 96000
                options.voiceRefToken = String(repeating: "a", count: 64)
                let encoded = try object(options)
                let decoded = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: encoded))
                try check(options == decoded && encoded["voice_ref_start_frame"] as? Int == 24000 && encoded["voice_ref_end_frame"] as? Int == 96000, "selection was lost on roundtrip")
                let create = try object(CreateJobRequest(url: "/tmp/source.wav", options: options))
                let preflight = try object(RuntimePreflightRequest(options: options))
                try check(create["options"] as? NSDictionary == preflight["options"] as? NSDictionary, "preflight and create selection differ")
                var defaultWindow = JobOptions.externalLocal
                defaultWindow.voiceRefPath = "/tmp/long-reference.wav"; defaultWindow.voiceRefText = "Only these eight seconds."
                defaultWindow.voiceRefToken = String(repeating: "d", count: 64)
                let report = VoiceReferenceInspection(schemaVersion: 1, scope: "reference_pcm_not_voice_quality", durationSeconds: 20,
                    selectedSeconds: 8, sampleRate: 24000, channels: 1, usable: true, warnings: ["REFERENCE_WILL_BE_SLICED"], reason: nil,
                    totalFrames: 480000, selection: VoiceReferenceSelection(startFrame: 0, endFrame: 192000, sampleRate: 24000, channels: 1,
                        pcmSHA256: String(repeating: "c", count: 64), token: String(repeating: "d", count: 64)))
                try check(defaultWindow.bindInspectedReference(report) && defaultWindow.voiceRefStartFrame == 0 && defaultWindow.voiceRefEndFrame == 192000,
                    "default preview was not normalized into explicit frames")
                let normalized = try object(CreateJobRequest(url: "/tmp/source.wav", options: defaultWindow))
                let payload = normalized["options"] as? NSDictionary
                try check(payload?["voice_ref_start_frame"] as? Int == 0 && payload?["voice_ref_end_frame"] as? Int == 192000
                    && payload?["voice_ref_text"] as? String == "Only these eight seconds.", "default selection text or exact window lost in create")
                defaultWindow.voiceRefToken = String(repeating: "e", count: 64)
                try check(!defaultWindow.bindInspectedReference(report), "unrelated preview token normalized options")
            }),
            ("partial_or_invalid_reference_selection_rejected", {
                for patch: [String: Any] in [["voice_ref_start_frame": 0], ["voice_ref_start_frame": 1, "voice_ref_end_frame": 0],
                    ["voice_ref_token": "invalid"], ["voice_ref_start_frame": true, "voice_ref_end_frame": 100],
                    ["voice_ref_start_frame": "0", "voice_ref_end_frame": 100]] {
                    var payload = try object(JobOptions.externalLocal); payload["voice_ref_path"] = "/tmp/ref.wav"; payload.merge(patch) { _, new in new }
                    do { _ = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload)) }
                    catch { continue }
                    throw Failure(message: "invalid reference range decoded")
                }
            }),
            ("reference_selection_changes_option_identity_without_mutating_snapshot", {
                var options = JobOptions.externalLocal; options.voiceRefPath = "/tmp/ref.wav"; options.voiceRefStartFrame = 0; options.voiceRefEndFrame = 8000
                let saved = options; options.voiceRefStartFrame = 1000; options.voiceRefEndFrame = 9000
                try check(saved != options && saved.voiceRefStartFrame == 0, "range identity or submitted snapshot lost")
                options = saved; options.voiceRefToken = String(repeating: "b", count: 64)
                try check(saved != options, "inspection token omitted from identity")
            }),
            ("reference_text_change_invalidates_option_identity", {
                var changed = JobOptions.externalLocal; changed.voiceRefText = "Synthetic reference."
                try check(changed != JobOptions.externalLocal, "reference text omitted from Equatable")
            }),
            ("creation_and_preflight_encode_same_configuration", {
                var submitted = JobOptions.externalLocal
                submitted.voiceRefPath = "/synthetic/reference.wav"; submitted.voiceRefText = "A reference transcript."
                submitted.omlxBaseURL = "http://localhost:8000/v1"
                let create = try object(CreateJobRequest(url: "/synthetic/source.wav", options: submitted))
                let preflight = try object(RuntimePreflightRequest(options: submitted))
                guard let creationOptions = create["options"] as? NSDictionary, let preflightOptions = preflight["options"] as? NSDictionary else {
                    throw Failure(message: "options wrapper missing")
                }
                try check(creationOptions == preflightOptions, "creation and preflight options differ")
                try check(creationOptions["tts_model"] as? String == submitted.ttsModel, "create drops TTS model")
                try check(creationOptions["rewrite_model"] as? String == submitted.rewriteModel, "create drops rewrite model")
                try check(creationOptions["voice_ref_text"] as? String == submitted.voiceRefText, "create drops reference text")
            }),
            ("submitted_option_snapshot_preserves_extensions", {
                var edited = JobOptions.externalLocal
                edited.voiceRefText = "Original synthetic reference."
                let submitted = edited
                edited.ttsModel = nil; edited.rewriteModel = nil; edited.voiceRefText = "Changed reference."
                try check(submitted.ttsModel == JobOptions.externalLocal.ttsModel && submitted.rewriteModel == JobOptions.externalLocal.rewriteModel, "snapshot models mutated")
                try check(submitted.voiceRefText == "Original synthetic reference.", "snapshot transcript mutated")
                try check(submitted != edited, "snapshot identity does not distinguish edits")
            }),
            ("unknown_task_config_version_is_rejected", {
                var payload = try object(JobOptions.externalLocal); payload["config_version"] = 3
                do { _ = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload)) }
                catch DecodingError.dataCorrupted { return }
                throw Failure(message: "unknown config version silently accepted")
            }),
            ("new_task_explicitly_selects_lmstudio_and_quantization", {
                let value = JobOptions.externalLocal
                try check(value.textBackend == .lmstudio && value.translateQuantization == "Q4_K_S" && value.rewriteQuantization == "Q4_K_S", "new text route or GGUF specs missing")
            }),
            ("dual_service_configuration_roundtrips", {
                var value = JobOptions.externalLocal
                value.omlxBaseURL = "http://localhost:8000/v1"; value.lmstudioBaseURL = "http://localhost:1234/v1"
                let encoded = try object(value)
                try check(encoded["text_backend"] as? String == "lmstudio", "text route omitted")
                try check(encoded["lmstudio_base_url"] as? String == value.lmstudioBaseURL, "LM endpoint omitted")
                try check(encoded["translate_quantization"] as? String == "Q4_K_S" && encoded["rewrite_quantization"] as? String == "Q4_K_S", "GGUF specs omitted")
                try check(try JSONDecoder().decode(JobOptions.self, from: JSONEncoder().encode(value)) == value, "dual configuration changed")
                value.services.providers.append(.localMLXServe)
                value.services.roles.translate.providerID = ProviderProfile.localMLXServe.id
                let request = try object(CreateJobRequest(url: "/synthetic/input.mp4", options: value))
                let submitted = try JSONSerialization.data(withJSONObject: request["options"] as Any)
                let saved = try JSONDecoder().decode(JobOptions.self, from: submitted)
                try check(saved.services.profile(for: .translate)?.dialect == .mlxServe
                          && saved.services.profile(for: .tts)?.dialect == .omlx,
                          "selected MLX-Serve route or independent audio route was lost")
            }),
            ("text_service_change_invalidates_option_identity", {
                var changed = JobOptions.externalLocal; changed.services.roles.translate.providerID = "audio"
                try check(changed != JobOptions.externalLocal, "text route omitted from Equatable")
            }),
            ("lmstudio_endpoint_change_invalidates_option_identity", {
                var changed = JobOptions.externalLocal; changed.services.providers[1].baseURL = "https://another.test/v1"
                try check(changed != JobOptions.externalLocal, "LM endpoint omitted from Equatable")
            }),
            ("translate_quantization_change_invalidates_option_identity", {
                var changed = JobOptions.externalLocal; changed.services.roles.translate.quantization = "Q8_0"
                try check(changed != JobOptions.externalLocal, "translate quantization omitted from Equatable")
            }),
            ("rewrite_quantization_change_invalidates_option_identity", {
                var changed = JobOptions.externalLocal; changed.services.roles.rewrite?.quantization = nil
                try check(changed != JobOptions.externalLocal, "rewrite quantization omitted from Equatable")
            }),
            ("unsupported_text_backend_rejects_saved_configuration", {
                var payload = try object(JobOptions.externalLocal); payload["text_backend"] = "unsupported"
                do {
                    _ = try JSONDecoder().decode(JobOptions.self, from: JSONSerialization.data(withJSONObject: payload))
                } catch DecodingError.dataCorrupted { return }
                throw Failure(message: "unknown text service silently accepted")
            }),
            ("preflight_keeps_services_separate", {
                let raw = #"""
                {"ok":false,"backend_mode":"omlx","required_models":["audio-id","text-id"],"missing_models":["text-id"],"inventory_complete":true,"message":"synthetic",
                 "services":{"omlx":{"ok":true,"required_models":["audio-id"],"missing_models":[],"inventory_complete":true,"inventory_models":["audio-id"],"message":"audio"},
                             "lmstudio":{"ok":false,"required_models":["text-id"],"missing_models":["text-id"],"inventory_complete":true,"inventory_models":["audio-id"],"message":"text missing"}}}
                """#
                let value = try JSONDecoder().decode(RuntimePreflightResponse.self, from: Data(raw.utf8))
                try check(value.services?["omlx"]?.ok == true && value.services?["lmstudio"]?.ok == false, "service results merged")
                try check(value.services?["lmstudio"]?.missingModels == ["text-id"], "text missing model lost")
            }),
            ("legacy_preflight_has_no_synthesized_service_results", {
                let raw = #"{"ok":true,"backend_mode":"omlx","required_models":[],"missing_models":[],"inventory_complete":true,"message":"legacy"}"#
                let value = try JSONDecoder().decode(RuntimePreflightResponse.self, from: Data(raw.utf8))
                try check(value.services == nil, "old preflight invents separate service results")
            }),
            ("http_preflight_zero_reservation_keeps_advisory_and_unknown_client_memory", {
                let raw = #"{"ok":true,"backend_mode":"omlx","required_models":[],"missing_models":[],"inventory_complete":false,"message":"synthetic","estimated_peak_gb":0,"memory_scope":"project_owned_inference_only","estimate_basis":"inprocess_estimates_http_service_weights_advisory","client_working_set_gb":null,"model_footprints_basis":"advisory_not_measured_residency","model_footprints_gb":{"http-model":9.5}}"#
                let value = try JSONDecoder().decode(RuntimePreflightResponse.self, from: Data(raw.utf8))
                try check(value.memoryScope == "project_owned_inference_only"
                          && value.estimateBasis == "inprocess_estimates_http_service_weights_advisory"
                          && value.clientWorkingSetGB == nil && value.estimatedPeakGB == 0,
                          "HTTP reservation scope or unmeasured client memory changed on decode")
                try check(value.modelFootprintsBasis == "advisory_not_measured_residency"
                          && value.modelFootprintsGB?["http-model"] == 9.5,
                          "Advisory model footprint was lost or promoted into measured residency")
            }),
            ("unscoped_preflight_does_not_invent_memory_ownership_on_decode", {
                let raw = #"{"ok":true,"backend_mode":"omlx","required_models":[],"missing_models":[],"inventory_complete":true,"message":"synthetic","estimated_peak_gb":9.5}"#
                let value = try JSONDecoder().decode(RuntimePreflightResponse.self, from: Data(raw.utf8))
                try check(value.memoryScope == nil && value.estimateBasis == nil
                          && value.clientWorkingSetGB == nil && value.modelFootprintsBasis == nil,
                          "Unscoped preflight invented ownership, measurement or residency")
            }),
            ("same_model_at_two_services_has_distinct_list_identity", {
                let audio = RuntimeModelHint(model: "shared-model", uses: 1, active: 0, estimatedGB: 4,
                                             provider: "omlx", origin: "http://fixture.test:8000")
                let text = RuntimeModelHint(model: "shared-model", uses: 1, active: 1, estimatedGB: 4,
                                            provider: "lmstudio", origin: "http://fixture.test:8000")
                try check(Set([audio.id, text.id]).count == 2, "same-origin services collapse to one model row")
            }),
            ("same_model_at_changed_origin_has_distinct_list_identity", {
                let old = RuntimeModelHint(model: "shared-model", uses: 3, active: 0, estimatedGB: 4,
                                           provider: "lmstudio", origin: "http://fixture.test:1234")
                let current = RuntimeModelHint(model: "shared-model", uses: 1, active: 1, estimatedGB: 4,
                                               provider: "lmstudio", origin: "http://fixture.test:2345")
                try check(Set([old.id, current.id]).count == 2, "endpoint history collapses to one model row")
            }),
            ("legacy_model_hint_identity_is_stable_without_service_guess", {
                let raw = #"{"model":"shared-model","uses":2,"active":0,"estimated_gb":4.0}"#
                let old = try JSONDecoder().decode(RuntimeModelHint.self, from: Data(raw.utf8))
                let roundtrip = try JSONDecoder().decode(RuntimeModelHint.self, from: JSONEncoder().encode(old))
                let modern = RuntimeModelHint(model: old.model, uses: old.uses, active: old.active, estimatedGB: old.estimatedGB,
                                              provider: "omlx", origin: "http://fixture.test:8000")
                try check(old.provider == nil && old.origin == nil && old.id == roundtrip.id, "legacy hint changed or gained an invented service")
                try check(old.id != modern.id, "legacy unknown service collides with a known service")
            }),
            ("model_hint_service_labels_follow_saved_provider", {
                var value = RuntimeModelHint(model: "shared-model", uses: 1, active: 0, estimatedGB: 4)
                try check(value.serviceName == "服务未知", "missing provider mislabeled as oMLX")
                value.provider = "omlx"; try check(value.serviceName == "oMLX", "audio service label differs")
                value.provider = "lmstudio"; try check(value.serviceName == "LM Studio", "text service label differs")
                value.provider = "embedded"; try check(value.serviceName == "内置模型", "embedded service mislabeled")
                value.provider = "future-provider"; try check(value.serviceName == "future-provider", "unknown provider replaced by a guessed service")
            })
        ]
        var results: [[String: String]] = []
        for (name, run) in tests {
            try run()
            results.append(["name": name, "status": "PASS"])
        }
        let report: [String: Any] = ["status": "PASS", "tests": results.count, "checks": results, "real_omlx": "NOT_RUN"]
        let data = try JSONSerialization.data(withJSONObject: report, options: [.sortedKeys])
        print(String(decoding: data, as: UTF8.self))
    }
}
