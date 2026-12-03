import Foundation

private final class MemoryCredentialPreferences: UserDefaults, @unchecked Sendable {
    private var values: [String: Any] = [:]
    private(set) var readKeys: [String] = []
    override func string(forKey name: String) -> String? { readKeys.append(name); return values[name] as? String }
    override func set(_ value: Any?, forKey name: String) { values[name] = value }
    override func removeObject(forKey name: String) { values.removeValue(forKey: name) }
}

private final class CredentialFixture: @unchecked Sendable {
    let root: URL
    let directory: URL
    let preferences = MemoryCredentialPreferences()
    var factoryCalls = 0
    var failFactory = false
    var factoryHook: (() throws -> Void)?
    init(root: URL) { self.root = root; self.directory = root.appendingPathComponent("credentials", isDirectory: true) }
    func disk() -> AppPrivateCredentialStore { AppPrivateCredentialStore(directory: directory) }
    func makeStore(session: CredentialSessionCache = CredentialSessionCache(), isolated: Bool = false) -> ServiceCredentialStore {
        ServiceCredentialStore(preferences: preferences, session: session, privateStoreFactory: {
            self.factoryCalls += 1
            try self.factoryHook?()
            if self.failFactory { throw PrivateCredentialBehaviorHarness.Failure.synthetic }
            return self.disk()
        }, isolated: { isolated })
    }
}

@main struct PrivateCredentialBehaviorHarness {
    enum Failure: Error { case failed(String), synthetic }
    static func require(_ value: Bool, _ message: String) throws { if !value { throw Failure.failed(message) } }
    @discardableResult static func rejects(_ body: () throws -> Void) throws -> Error {
        do { try body() } catch { return error }
        throw Failure.failed("operation unexpectedly succeeded")
    }
    static let endpoint = "http://localhost:8000/v1"
    static let origin = "http://localhost:8000"
    private static func fixture(_ root: URL, _ name: String) throws -> CredentialFixture {
        let url = root.appendingPathComponent(name, isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        return CredentialFixture(root: url)
    }
    @MainActor static func main() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("yt2zh-private-credential-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: root) }
        var results: [[String: String]] = []
        func check(_ name: String, _ body: () throws -> Void) throws {
            try body(); results.append(["name": name, "status": "PASS"])
        }
        try check("fresh_session_automatically_reads_omlx_file_once") {
            let f = try fixture(root, "fresh"); let writer = f.makeStore()
            try writer.save("synthetic-file-key", for: .omlx, endpoint: endpoint)
            let before = f.factoryCalls; let reader = f.makeStore()
            for _ in 0..<20 { try require(try reader.cachedAPIKey(for: .omlx, endpoint: endpoint) == "synthetic-file-key", "fresh session did not load oMLX key") }
            let env = try reader.childEnvironment(["OMLX_API_KEY":"shell-key", "LMSTUDIO_API_KEY":"shell-text", ServiceCredentialStore.omlxCredentialErrorEnvironmentKey:"unavailable"],
                omlxEndpoint: endpoint, lmstudioEndpoint: "http://localhost:1234/v1")
            try require(env["OMLX_API_KEY"] == "synthetic-file-key" && env["LMSTUDIO_API_KEY"] == nil && env[ServiceCredentialStore.omlxCredentialErrorEnvironmentKey] == nil && f.factoryCalls == before + 1,
                "consumers did not share one file read or leaked LM key")
            let dirMode = try FileManager.default.attributesOfItem(atPath: f.directory.path)[.posixPermissions] as? NSNumber
            let fileMode = try FileManager.default.attributesOfItem(atPath: f.directory.appendingPathComponent("omlx.json").path)[.posixPermissions] as? NSNumber
            try require(dirMode?.intValue == 0o700 && fileMode?.intValue == 0o600, "private permissions changed")
        }
        try check("save_delete_return_revision_and_update_cache") {
            let f = try fixture(root, "save-delete"); let store = f.makeStore()
            let saved = try store.save("saved-key", for: .omlx, endpoint: endpoint)
            let calls = f.factoryCalls
            try require(try store.revision(for: .omlx) == saved && store.cachedAPIKey(for: .omlx, endpoint: endpoint) == "saved-key",
                "save revision or cache incorrect")
            try require(f.factoryCalls == calls, "successful save reread file")
            let deleted = try store.delete(for: .omlx, endpoint: endpoint)
            try require(deleted > saved && store.revision(for: .omlx) == deleted, "delete did not advance revision")
            try require(try store.cachedAPIKey(for: .omlx, endpoint: endpoint) == nil && store.state(for: .omlx, endpoint: endpoint) == .missing,
                "deleted file retained a key")
        }
        try check("missing_key_is_negative_cached_and_allows_no_header") {
            let f = try fixture(root, "missing"); let store = f.makeStore()
            for _ in 0..<20 { try require(try store.cachedAPIKey(for: .omlx, endpoint: endpoint) == nil, "missing key became an error or inherited key") }
            let env = try store.childEnvironment(["OMLX_API_KEY":"shell-old", "LMSTUDIO_API_KEY":"shell-old", "KEEP":"yes", ServiceCredentialStore.omlxCredentialErrorEnvironmentKey:"unavailable"],
                omlxEndpoint: endpoint, lmstudioEndpoint: "http://localhost:1234/v1")
            try require(f.factoryCalls == 1 && env["OMLX_API_KEY"] == nil && env["LMSTUDIO_API_KEY"] == nil && env["KEEP"] == "yes" && env[ServiceCredentialStore.omlxCredentialErrorEnvironmentKey] == nil,
                "missing file retried or forwarded inherited credentials")
        }
        try check("origin_change_never_reuses_old_file_key") {
            let f = try fixture(root, "origin"); let store = f.makeStore()
            try store.save("old-origin-key", for: .omlx, endpoint: endpoint)
            let before = try store.revision(for: .omlx)
            try store.invalidate(for: .omlx)
            try require(try store.revision(for: .omlx) > before, "endpoint invalidation did not advance revision")
            let env = try store.childEnvironment(["OMLX_API_KEY":"shell-old"],
                omlxEndpoint: "http://localhost:9000/v1", lmstudioEndpoint: "http://localhost:1234/v1")
            try require(env["OMLX_API_KEY"] == nil && env["OMLX_BASE_URL"] == "http://localhost:9000/v1", "new origin inherited old key")
            try require(try store.cachedAPIKey(for: .omlx, endpoint: endpoint) == "old-origin-key", "origin mismatch modified stored key")
        }
        try check("lm_credentials_return_constants_without_preferences_file_or_cache") {
            let f = try fixture(root, "lm-constant")
            try f.disk().save("old-lm-file", service: "lmstudio", origin: "http://localhost:1234")
            let session = CredentialSessionCache()
            session.rememberSaved("old-lm-cache", service: "lmstudio", origin: "http://localhost:1234")
            let store = f.makeStore(session: session)
            for _ in 0..<20 {
                try require(try store.cachedAPIKey(for: .lmstudio, endpoint: "invalid") == nil,
                    "LM credential path used old data")
                try require(try store.state(for: .lmstudio, endpoint: "invalid") == .notRequired, "LM key state is not constant")
            }
            try require(f.factoryCalls == 0 && f.preferences.readKeys.isEmpty, "LM key path read preferences or file")
            try require(try session.cachedKey(service: "lmstudio", origin: "http://localhost:1234") == "old-lm-cache",
                "LM key path mutated legacy cache")
        }
        try check("lm_save_delete_reject_without_accessing_storage") {
            let f = try fixture(root, "lm-mutation"); let store = f.makeStore()
            try rejects { try store.save("must-not-save", for: .lmstudio, endpoint: "invalid") }
            try rejects { try store.delete(for: .lmstudio, endpoint: "invalid") }
            try require(f.factoryCalls == 0 && f.preferences.readKeys.isEmpty && !FileManager.default.fileExists(atPath: f.directory.path),
                "LM mutation accessed private credential storage")
        }
        try check("legacy_credential_preferences_are_not_read_migrated_or_deleted") {
            let f = try fixture(root, "old-preferences")
            let old = ["yt2zh.credentials.omlx.storageMode":"keychain", "yt2zh.credentials.omlx.anonymousOrigin":origin,
                       "yt2zh.credentials.lmstudio.storageMode":"appPrivateFile", "yt2zh.credentials.omlx.keychain.anonymousOrigin":origin]
            for (key, value) in old { f.preferences.set(value, forKey: key) }
            try f.disk().save("current-private-key", service: "omlx", origin: origin)
            let store = f.makeStore()
            try require(try store.cachedAPIKey(for: .omlx, endpoint: endpoint) == "current-private-key", "old preference shadowed file key")
            try require(f.preferences.readKeys.isEmpty, "credential preferences were consulted")
            for (key, value) in old { try require(f.preferences.string(forKey: key) == value, "legacy preference was altered") }
        }
        try check("state_reports_cache_without_reading_secret_file") {
            let f = try fixture(root, "state"); let store = f.makeStore()
            try require(try store.state(for: .omlx, endpoint: endpoint) == .notLoaded && f.factoryCalls == 0,
                "status-only call read a secret file")
            try require(try store.cachedAPIKey(for: .omlx, endpoint: endpoint) == nil, "absent file should be optional")
            try require(try store.state(for: .omlx, endpoint: endpoint) == .missing && f.factoryCalls == 1, "missing status reread file")
        }
        try check("corrupt_file_blocks_then_explicit_delete_and_save_recovers") {
            let f = try fixture(root, "corrupt"); try f.disk().save("original-file", service: "omlx", origin: origin)
            let path = f.directory.appendingPathComponent("omlx.json")
            try Data("{invalid-json synthetic-private-value".utf8).write(to: path)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
            let store = f.makeStore()
            let error = try rejects { _ = try store.cachedAPIKey(for: .omlx, endpoint: endpoint) }
            try require(!error.localizedDescription.contains("synthetic-private-value") && !error.localizedDescription.contains(path.path), "error leaked file contents or path")
            try require(try store.state(for: .omlx, endpoint: endpoint) == .unavailable, "bad file hidden as missing")
            let env = try store.childEnvironment(["OMLX_API_KEY":"shell-key"], omlxEndpoint: endpoint, lmstudioEndpoint: "http://localhost:1234/v1")
            try require(env["OMLX_API_KEY"] == nil && env[ServiceCredentialStore.omlxCredentialErrorEnvironmentKey] == "unavailable",
                "damaged external credential blocked native startup or became anonymous without a blocking marker")
            try rejects { try store.save("must-not-overwrite", for: .omlx, endpoint: endpoint) }
            try store.delete(for: .omlx, endpoint: endpoint)
            try store.save("recovered-key", for: .omlx, endpoint: endpoint)
            try require(try store.cachedAPIKey(for: .omlx, endpoint: endpoint) == "recovered-key", "explicit corrupt-file recovery failed")
        }
        try check("failed_read_is_not_automatically_retried") {
            let f = try fixture(root, "read-failure"); let store = f.makeStore(); f.failFactory = true
            try rejects { _ = try store.cachedAPIKey(for: .omlx, endpoint: endpoint) }
            f.failFactory = false
            for _ in 0..<10 { try rejects { _ = try store.cachedAPIKey(for: .omlx, endpoint: endpoint) } }
            try require(f.factoryCalls == 1, "failed read silently retried")
            try store.delete(for: .omlx, endpoint: endpoint); try store.save("explicit-recovery", for: .omlx, endpoint: endpoint)
            try require(try store.cachedAPIKey(for: .omlx, endpoint: endpoint) == "explicit-recovery", "explicit recovery failed")
        }
        try check("failed_save_or_delete_clears_ready_cache_and_blocks_inference") {
            for operation in ["save", "delete"] {
                let f = try fixture(root, "mutation-\(operation)"); let store = f.makeStore()
                try store.save("old-ready-key", for: .omlx, endpoint: endpoint); f.failFactory = true
                try rejects {
                    if operation == "save" { try store.save("not-saved", for: .omlx, endpoint: endpoint) }
                    else { try store.delete(for: .omlx, endpoint: endpoint) }
                }
                f.failFactory = false; let calls = f.factoryCalls
                try rejects { _ = try store.cachedAPIKey(for: .omlx, endpoint: endpoint) }
                let env = try store.childEnvironment(["OMLX_API_KEY":"shell-key"], omlxEndpoint: endpoint, lmstudioEndpoint: "http://localhost:1234/v1")
                try require(env["OMLX_API_KEY"] == nil && env[ServiceCredentialStore.omlxCredentialErrorEnvironmentKey] == "unavailable",
                    "failed mutation reused old key or silently authorized anonymous external calls")
                try require(f.factoryCalls == calls, "failed mutation silently reloaded old key")
            }
        }
        try check("late_file_read_after_invalidation_is_rejected") {
            let f = try fixture(root, "late-read"); try f.disk().save("file-key", service: "omlx", origin: origin)
            let store = f.makeStore(); f.factoryHook = { try store.invalidate(for: .omlx) }
            try rejects { _ = try store.cachedAPIKey(for: .omlx, endpoint: endpoint) }
            f.factoryHook = nil
            try require(try store.cachedAPIKey(for: .omlx, endpoint: endpoint) == "file-key", "late result poisoned next generation")
        }
        try check("late_save_does_not_write_after_generation_changed") {
            let f = try fixture(root, "late-save"); try f.disk().save("unchanged-file", service: "omlx", origin: origin)
            let store = f.makeStore(); f.factoryHook = { try store.invalidate(for: .omlx) }
            try rejects { try store.save("stale-write", for: .omlx, endpoint: endpoint) }
            try require(try f.disk().load(service: "omlx", origin: origin) == "unchanged-file", "stale save changed disk")
        }
        try check("child_snapshot_rejects_lm_endpoint_revision_changed_during_omlx_read") {
            let f = try fixture(root, "snapshot"); try f.disk().save("snapshot-key", service: "omlx", origin: origin)
            let store = f.makeStore(); f.factoryHook = { try store.invalidate(for: .lmstudio) }
            let error = try rejects { _ = try store.childEnvironment(["OMLX_API_KEY":"shell-old", "LMSTUDIO_API_KEY":"shell-old"],
                omlxEndpoint: endpoint, lmstudioEndpoint: "http://localhost:1234/v1") }
            try require(error is ServiceCredentialStore.AccessError, "mixed child snapshot was not rejected")
        }
        try check("child_uses_only_independent_url_preferences") {
            let f = try fixture(root, "url-preferences")
            f.preferences.set(endpoint, forKey: ModelService.omlx.baseURLDefaultsKey)
            f.preferences.set("http://localhost:4321/v1", forKey: ModelService.lmstudio.baseURLDefaultsKey)
            let env = try f.makeStore().childEnvironment(["LMSTUDIO_API_KEY":"must-be-stripped"])
            try require(env["OMLX_BASE_URL"] == endpoint && env["LMSTUDIO_BASE_URL"] == "http://localhost:4321/v1" && env["LMSTUDIO_API_KEY"] == nil,
                "service URL preferences crossed or LM key remained")
            try require(Set(f.preferences.readKeys) == Set([ModelService.omlx.baseURLDefaultsKey, ModelService.lmstudio.baseURLDefaultsKey]),
                "child consulted credential preferences")
        }
        try check("invalid_save_does_not_touch_file_or_advance_revision") {
            let f = try fixture(root, "invalid-input"); let store = f.makeStore(); let before = try store.revision(for: .omlx)
            try rejects { try store.save("key\r\nHeader: bad", for: .omlx, endpoint: endpoint) }
            try rejects { try store.save("valid-key", for: .omlx, endpoint: "http://user:secret@localhost") }
            try require(f.factoryCalls == 0 && store.revision(for: .omlx) == before, "invalid input touched storage or changed generation")
        }
        try check("isolated_calls_never_access_preferences_path_or_file") {
            let f = try fixture(root, "isolated"); let store = f.makeStore(isolated: true)
            try rejects { _ = try store.state(for: .omlx, endpoint: "invalid") }
            try rejects { _ = try store.cachedAPIKey(for: .omlx, endpoint: "invalid") }
            try rejects { try store.save("synthetic", for: .omlx, endpoint: "invalid") }
            try rejects { try store.delete(for: .omlx, endpoint: "invalid") }
            try rejects { _ = try store.revision(for: .omlx) }
            try rejects { try store.invalidate(for: .omlx) }
            try require(try store.state(for: .lmstudio, endpoint: "invalid") == .notRequired && store.cachedAPIKey(for: .lmstudio, endpoint: "invalid") == nil,
                "LM constant credential path changed under isolation")
            let env = try store.childEnvironment(["OMLX_API_KEY":"shell", "LMSTUDIO_API_KEY":"shell", "KEEP":"yes", ServiceCredentialStore.omlxCredentialErrorEnvironmentKey:"unavailable"],
                omlxEndpoint: "invalid", lmstudioEndpoint: "invalid")
            try require(env == ["KEEP":"yes"] && f.preferences.readKeys.isEmpty && f.factoryCalls == 0,
                "isolated call accessed real storage boundary")
        }

        try check("child_snapshot_does_not_downgrade_loading_to_missing_or_unavailable") {
            let f = try fixture(root, "loading-snapshot"); let session = CredentialSessionCache()
            let store = f.makeStore(session: session)
            _ = try session.authorize(service: "omlx", origin: origin) {
                let error = try rejects { _ = try store.childEnvironment(["OMLX_API_KEY":"shell-old"],
                    omlxEndpoint: endpoint, lmstudioEndpoint: "http://localhost:1234/v1") }
                guard case ServiceCredentialStore.AccessError.loading = error else { throw Failure.failed("loading snapshot was downgraded") }
                return "synthetic-authorized-after-check"
            }
            try require(f.factoryCalls == 0, "loading credential attempted a second file read")
        }

        let f = try fixture(root, "monitor"); let store = f.makeStore()
        try store.save("monitor-file-key", for: .omlx, endpoint: endpoint)
        var requests = 0; var expectedKey: String? = "Bearer monitor-file-key"
        let monitor = OmlxMonitor(endpointProvider: { endpoint }, credentialStore: store, transport: { request in
            requests += 1
            try require(request.value(forHTTPHeaderField: "Authorization") == expectedKey, "oMLX probe used wrong credential state")
            return (Data(#"{"data":[{"id":"synthetic"}]}"#.utf8),
                    HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: nil)!)
        }, isolated: { false })
        await monitor.probe(); try store.delete(for: .omlx, endpoint: endpoint); expectedKey = nil; await monitor.probe()
        try require(requests == 2 && monitor.state == .running(modelCount: 1), "missing optional key prevented no-header probe")
        try store.save("make-bad-file", for: .omlx, endpoint: endpoint)
        try Data("{damaged".utf8).write(to: f.directory.appendingPathComponent("omlx.json"))
        try store.invalidate(for: .omlx); await monitor.probe()
        try require(requests == 2 && monitor.state == .stopped, "corrupt file caused anonymous network fallback")
        results.append(["name":"production_omlx_monitor_uses_file_and_allows_missing_but_blocks_damage", "status":"PASS"])

        let report: [String: Any] = ["status":"PASS", "tests":results.count, "checks":results,
            "real_preferences":"NOT_ACCESSED", "real_user_credentials":"NOT_ACCESSED", "network_requests":0,
            "real_cloud":"NOT_RUN_USER_CONFIRMATION_REQUIRED", "scope":"file-only oMLX wrapper and production monitor; LM always has no key"]
        print(String(decoding: try JSONSerialization.data(withJSONObject: report, options: .sortedKeys), as: UTF8.self))
    }
}
