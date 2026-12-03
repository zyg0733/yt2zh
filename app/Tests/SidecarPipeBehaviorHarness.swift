
import Foundation
import Darwin

// Production manager/descriptor readers are compiled unchanged. Executable
// fixtures only emit synthetic protocol/log bytes; injected health never opens
// a socket. All files live in a freshly owned synthetic directory.
private final class Events: @unchecked Sendable {
    private let lock = NSLock()
    private var recordedLines: [String] = []
    private var recordedStates: [SidecarState] = []
    private var recordedHandshakes: [(URL, String)] = []
    private var failures = 0
    private var ends = 0
    func line(_ value: String) { lock.withLock { recordedLines.append(value) } }
    func state(_ value: SidecarState) { lock.withLock { recordedStates.append(value) } }
    func handshake(_ url: URL, _ token: String) { lock.withLock { recordedHandshakes.append((url, token)) } }
    func failure() { lock.withLock { failures += 1 } }
    func end() { lock.withLock { ends += 1 } }
    var lines: [String] { lock.withLock { recordedLines } }
    var states: [SidecarState] { lock.withLock { recordedStates } }
    var handshakes: [(URL, String)] { lock.withLock { recordedHandshakes } }
    var failureCount: Int { lock.withLock { failures } }
    var endCount: Int { lock.withLock { ends } }
}
private final class RuntimeSequence: @unchecked Sendable {
    private let lock = NSLock()
    private let locations: [RuntimeLocation]
    private var index = 0
    init(_ scripts: [URL]) { locations = scripts.map { RuntimeLocation(python: $0, pythonPath: nil, bundled: false) } }
    func next() -> RuntimeLocation { lock.withLock { defer { index += 1 }; return locations[min(index, locations.count - 1)] } }
}
private actor HealthGate {
    var reached = false
    private var continuation: CheckedContinuation<(Data, URLResponse), Never>?
    func wait(_ request: URLRequest) async -> (Data, URLResponse) {
        await withCheckedContinuation { continuation = $0; reached = true }
    }
    func respond(_ request: URLRequest) { continuation?.resume(returning: SidecarPipeBehaviorHarness.health(request)); continuation = nil }
}
@main struct SidecarPipeBehaviorHarness {
    enum Failure: Error { case failed(String) }
    static func require(_ value: Bool, _ message: String) throws { if !value { throw Failure.failed(message) } }
    @MainActor static func eventually(_ predicate: @MainActor () async -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline { if await predicate() { return }; try await Task.sleep(for: .milliseconds(10)) }
        throw Failure.failed("synthetic condition did not complete")
    }
    static func health(_ request: URLRequest) -> (Data, URLResponse) {
        (Data(#"{"ok":true,"version":"synthetic","models":{}}"#.utf8),
         HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: nil)!)
    }
    static func script(_ root: URL, name: String, body: String) throws -> URL {
        let path = root.appendingPathComponent(name)
        try ("#!/bin/sh\n" + body + "\n").write(to: path, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: path.path)
        return path
    }
    static func emitting(_ port: Int) -> String {
        "printf '%s\\n' '{\"port\":\(port),\"token\":\"synthetic-token\"}'\nexec /bin/sleep 20"
    }
    private static func manager(_ scripts: [URL], session: DevelopmentTestSession, events: Events,
                        transport: (@Sendable (URLRequest) async throws -> (Data, URLResponse))? = nil,
                        inherited: [String: String] = ["PATH": "/usr/bin:/bin"],
                        diagnostics: StartupDiagnosticsLog? = nil) -> SidecarManager {
        let sequence = RuntimeSequence(scripts)
        let manager = SidecarManager(runtimeProvider: { sequence.next() }, testSessionProvider: { session },
            environmentProvider: { inherited }, healthTransport: transport ?? { health($0) }, diagnostics: diagnostics)
        manager.onLogLine = { events.line($0) }; manager.onStateChange = { events.state($0) }
        manager.onHandshake = { events.handshake($0, $1) }
        return manager
    }
    static func session(_ root: URL) throws -> DevelopmentTestSession {
        let result = DevelopmentTestSession(root: root)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try "yt2zh-synthetic-v1\n".write(to: root.appendingPathComponent(".synthetic-test-session"), atomically: true, encoding: .utf8)
        try Data().write(to: result.source)
        return result
    }
    static func diagnosticEvents(_ data: Data) throws -> [[String: Any]] {
        guard let report = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              report["schema_version"] as? Int == 1,
              let privacy = report["privacy"] as? [String: Bool], privacy["automatic_upload"] == false,
              let sessions = report["sessions"] as? [[String: Any]], sessions.count == 1,
              let records = sessions[0]["events"] as? [[String: Any]] else {
            throw Failure.failed("startup snapshot was not a self-contained private single-session export")
        }
        return records
    }
    static func containsDiagnostic(_ records: [[String: Any]], event: String,
                                   fields expected: [String: String] = [:]) -> Bool {
        records.contains { record in
            guard record["event"] as? String == event,
                  let fields = record["fields"] as? [String: String] else { return false }
            return expected.allSatisfy { fields[$0.key] == $0.value }
        }
    }
    static func exportDiagnostic(_ diagnostics: StartupDiagnosticsLog, to path: URL) throws -> Data {
        let data = diagnostics.snapshot()
        try data.write(to: path, options: .atomic)
        try require(try Data(contentsOf: path) == data, "startup snapshot could not be exported independently of sidecar readiness")
        return data
    }
    @MainActor static func main() async throws {
        signal(SIGPIPE, SIG_IGN)
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
            .appendingPathComponent("yt2zh-ui-" + UUID().uuidString, isDirectory: true)
        let isolated = try session(root)
        let tests: [(String, @MainActor () async throws -> Void)] = [
            ("silent_stderr_allows_stdout_handshake_and_health", {
                let events = Events(), executable = try script(root, name: "silent", body: emitting(32101))
                let manager = manager([executable], session: isolated, events: events); defer { manager.terminateSync() }
                manager.start(); try await eventually { manager.state == .running(port: 32101) }
                try require(events.handshakes.count == 1, "handshake not delivered once")
                try require(manager.isCurrentHandshake(baseURL: events.handshakes[0].0, token: events.handshakes[0].1), "active handshake not recognized")
            }),
            ("independent_streams_deliver_split_utf8_and_chunked_handshake", {
                let events = Events()
                let body = #"""
                printf '{"port":'
                /bin/sleep 0.02
                printf '32102,"token":"synthetic-token"}\n'
                printf '\344\270'
                printf '\346' >&2
                /bin/sleep 0.02
                printf '\255\n'
                printf '\226\207\n' >&2
                exec /bin/sleep 20
                """#
                let executable = try script(root, name: "both", body: body)
                let manager = manager([executable], session: isolated, events: events); defer { manager.terminateSync() }
                manager.start(); try await eventually { manager.state == .running(port: 32102) && events.lines.contains("[sidecar] 中") && events.lines.contains("[sidecar:err] 文") }
                try require(events.handshakes.count == 1, "fragmented handshake duplicated")
            }),
            ("descriptor_reader_flushes_utf8_tail_at_eof", {
                let events = Events(), pipe = Pipe()
                let reader = try SidecarPipeReader(handle: pipe.fileHandleForReading, onLine: { events.line($0) }, onEOF: { events.end() }, onFailure: { _ in events.failure() })
                defer { reader.cancel() }
                try pipe.fileHandleForWriting.write(contentsOf: Data("末尾".utf8)); try pipe.fileHandleForWriting.close()
                try await eventually { events.endCount == 1 }
                try require(events.lines == ["末尾"] && events.failureCount == 0, "EOF tail lost or duplicated")
            }),
            ("descriptor_cancel_discards_partial_and_queued_bytes", {
                let events = Events(), pipe = Pipe()
                let reader = try SidecarPipeReader(handle: pipe.fileHandleForReading, onLine: { events.line($0) }, onEOF: { events.end() }, onFailure: { _ in events.failure() })
                try pipe.fileHandleForWriting.write(contentsOf: Data("partial".utf8))
                try await Task.sleep(for: .milliseconds(20)); reader.cancel()
                try? pipe.fileHandleForWriting.write(contentsOf: Data("-late\n".utf8)); try? pipe.fileHandleForWriting.close()
                try await Task.sleep(for: .milliseconds(50))
                try require(events.lines.isEmpty && events.endCount == 0 && events.failureCount == 0, "cancelled reader published queued data or EOF")
            }),
            ("descriptor_oversized_line_fails_once_without_emitting", {
                let events = Events(), pipe = Pipe()
                let reader = try SidecarPipeReader(handle: pipe.fileHandleForReading, maxLineBytes: 8, onLine: { events.line($0) }, onEOF: { events.end() }, onFailure: { _ in events.failure() })
                defer { reader.cancel() }
                try pipe.fileHandleForWriting.write(contentsOf: Data("123456789".utf8))
                try await eventually { events.failureCount == 1 }; try? pipe.fileHandleForWriting.close()
                try await Task.sleep(for: .milliseconds(30))
                try require(events.lines.isEmpty && events.failureCount == 1 && events.endCount == 0, "oversized pipe line escaped bounds")
            }),
            ("descriptor_invalid_utf8_fails_without_replacement_text", {
                let events = Events(), pipe = Pipe()
                let reader = try SidecarPipeReader(handle: pipe.fileHandleForReading, onLine: { events.line($0) }, onEOF: { events.end() }, onFailure: { _ in events.failure() })
                defer { reader.cancel() }
                try pipe.fileHandleForWriting.write(contentsOf: Data([0xFF, 10])); try? pipe.fileHandleForWriting.close()
                try await eventually { events.failureCount == 1 }
                try require(events.lines.isEmpty && events.endCount == 0, "invalid pipe text treated as a valid protocol line")
            }),
            ("restart_rejects_old_handshake_and_late_old_health", {
                let events = Events(), gate = HealthGate()
                let old = try script(root, name: "old", body: emitting(32103)), new = try script(root, name: "new", body: emitting(32104))
                let manager = manager([old, new], session: isolated, events: events, transport: { request in
                    if request.url?.port == 32103 { return await gate.wait(request) }; return health(request)
                }); defer { manager.terminateSync() }
                manager.start(); try await eventually { await gate.reached }
                let first = events.handshakes[0]; manager.restart()
                try await eventually { manager.state == .running(port: 32104) }
                try require(!manager.isCurrentHandshake(baseURL: first.0, token: first.1), "old UI handshake still current")
                await gate.respond(URLRequest(url: first.0.appendingPathComponent("health")))
                try await Task.sleep(for: .milliseconds(50))
                try require(manager.state == .running(port: 32104) && events.handshakes.count == 2, "late old health overwrote replacement")
            }),
            ("termination_rejects_queued_handshake_and_late_health", {
                let events = Events(), gate = HealthGate(), executable = try script(root, name: "cancel", body: emitting(32105))
                let manager = manager([executable], session: isolated, events: events, transport: { await gate.wait($0) })
                manager.start(); try await eventually { await gate.reached }
                let first = events.handshakes[0]; manager.terminateSync()
                try require(!manager.isCurrentHandshake(baseURL: first.0, token: first.1), "stopped UI handshake still current")
                await gate.respond(URLRequest(url: first.0.appendingPathComponent("health")))
                try await Task.sleep(for: .milliseconds(50))
                try require(manager.state == .stopped && !events.states.contains(where: { $0.isRunning }), "late health revived stopped manager")
            }),
            ("process_exit_before_handshake_does_not_publish_ready", {
                let events = Events(), executable = try script(root, name: "early-exit", body: "printf '{\"port\":32106'; exit 0")
                let manager = manager([executable], session: isolated, events: events); defer { manager.terminateSync() }
                manager.start(); try await eventually { if case .restarting = manager.state { return true }; return false }
                try require(events.handshakes.isEmpty && !events.states.contains(where: { $0.isRunning }), "exited process became ready")
            }),
            ("invalid_handshake_is_blocked_without_echoing_raw_input", {
                let events = Events(), executable = try script(root, name: "invalid", body: "printf 'not-json-synthetic-secret\\n'; exec /bin/sleep 20")
                let manager = manager([executable], session: isolated, events: events); defer { manager.terminateSync() }
                manager.start(); try await eventually { if case .restarting = manager.state { return true }; return false }
                try require(events.handshakes.isEmpty && events.lines.contains(where: { $0.contains("首行不是合法握手") }), "invalid first line was accepted")
                try require(!events.lines.contains(where: { $0.contains("synthetic-secret") }), "invalid handshake echoed raw input")
            }),
            ("repeated_silent_stderr_starts_remain_independent", {
                for index in 0..<8 {
                    let events = Events(), port = 32110 + index
                    let executable = try script(root, name: "repeat-\(index)", body: emitting(port))
                    let manager = manager([executable], session: isolated, events: events)
                    manager.start(); do { try await eventually { manager.state == .running(port: port) } } catch { manager.terminateSync(); throw error }
                    try require(events.handshakes.count == 1, "repeat handshake missing or duplicate")
                    manager.terminateSync()
                }
            }),
            ("startup_runtime_failure_retains_exportable_memory_diagnostics", {
                let diagnostics = StartupDiagnosticsLog(directory: nil)
                let secret = "synthetic-private-runtime-token"
                let manager = SidecarManager(runtimeProvider: {
                    throw NSError(domain: "SyntheticRuntime", code: 701,
                        userInfo: [NSLocalizedDescriptionKey: "\(secret) /Users/synthetic-private/runtime.py https://synthetic.invalid/runtime"])
                }, testSessionProvider: { isolated }, environmentProvider: { ["PATH": "/usr/bin:/bin"] },
                   healthTransport: { health($0) }, diagnostics: diagnostics)
                defer { manager.terminateSync() }
                manager.start()
                guard case .failed = manager.state else { throw Failure.failed("runtime failure did not reach failed state") }
                let data = try exportDiagnostic(diagnostics, to: root.appendingPathComponent("runtime-startup-export.json"))
                let records = try diagnosticEvents(data)
                try require(containsDiagnostic(records, event: "sidecar_start_failed", fields: ["phase": "runtime", "reason": "runtime_unavailable", "error_code": "701"]), "runtime phase or error code missing from export")
                try require(!containsDiagnostic(records, event: "sidecar_process_started"), "runtime failure unexpectedly spawned a process")
                let text = String(decoding: data, as: UTF8.self)
                try require(diagnostics.persistenceStatus == "memory_only_disabled" && !text.contains(secret) && !text.contains("synthetic-private") && !text.contains("synthetic.invalid"), "runtime failure leaked prose or lost the memory-only fallback")
            }),
            ("startup_invalid_handshake_records_failure_without_token_or_payload", {
                let events = Events(), diagnostics = StartupDiagnosticsLog(directory: nil)
                let secret = "synthetic-private-handshake-token"
                let executable = try script(root, name: "diagnostic-invalid-handshake", body:
                    "printf '%s\\n' '{\"port\":70000,\"token\":\"\(secret)\",\"input\":\"private-user-text\",\"url\":\"https://synthetic.invalid/private\"}'; exec /bin/sleep 20")
                let manager = manager([executable], session: isolated, events: events, diagnostics: diagnostics)
                defer { manager.terminateSync() }; manager.start()
                try await eventually { if case .restarting = manager.state { return true }; return false }
                let data = diagnostics.snapshot(), records = try diagnosticEvents(data)
                try require(containsDiagnostic(records, event: "sidecar_pipe_failed", fields: ["reason": "invalid_handshake"]), "invalid handshake diagnostic missing")
                try require(containsDiagnostic(records, event: "sidecar_retry_scheduled", fields: ["attempt": "1"]), "failed handshake retry stage missing")
                let text = String(decoding: data, as: UTF8.self)
                try require(events.handshakes.isEmpty && !text.contains(secret) && !text.contains("private-user-text") && !text.contains("synthetic.invalid"), "invalid handshake token or payload escaped into export")
            }),
            ("startup_stderr_classifies_python_failure_and_discards_sensitive_prose", {
                let events = Events(), diagnostics = StartupDiagnosticsLog(directory: nil)
                let body = #"""
                printf '%s\n' '{"port":32131,"token":"synthetic-token"}'
                printf '%s\n' 'Traceback (most recent call last):' '  File "/Users/synthetic-private/private.py", line 1, in <module>' "ModuleNotFoundError: No module named 'uvicorn'; payload=synthetic-private-payload" 'Authorization: Bearer synthetic-stderr-private-key https://synthetic.invalid/private' >&2
                exec /bin/sleep 20
                """#
                let executable = try script(root, name: "diagnostic-stderr", body: body)
                let manager = manager([executable], session: isolated, events: events, diagnostics: diagnostics)
                defer { manager.terminateSync() }; manager.start()
                try await eventually { manager.state.isRunning && events.lines.contains(where: { $0.contains("synthetic-stderr-private-key") }) }
                let data = diagnostics.snapshot(), records = try diagnosticEvents(data)
                try require(containsDiagnostic(records, event: "process_output", fields: ["stream": "stderr", "classification": "python_traceback"]), "traceback was not classified from the production stderr reader")
                try require(containsDiagnostic(records, event: "process_output", fields: ["stream": "stderr", "classification": "python_exception", "error_type": "ModuleNotFoundError", "module": "uvicorn"]), "Python exception type and known dependency were not retained")
                let text = String(decoding: data, as: UTF8.self)
                for forbidden in ["synthetic-private", "synthetic-stderr-private-key", "synthetic.invalid", "Authorization", "synthetic-token"] {
                    try require(!text.contains(forbidden), "startup stderr export retained sensitive raw process output")
                }
            }),
            ("startup_stdout_eof_preserves_stderr_diagnostics_emitted_during_termination", {
                let events = Events(), diagnostics = StartupDiagnosticsLog(directory: nil)
                let marker = root.appendingPathComponent("late-stderr-emitted")
                let body = #"""
                emit_failure_on_termination() {
                    printf '%s\n' 'trap-fired' > "$YT2ZH_SYNTHETIC_EXIT_MARKER"
                    printf '%s\n' 'Traceback (most recent call last):' "ModuleNotFoundError: No module named 'uvicorn'; token=synthetic-late-stderr-token https://synthetic.invalid/private" >&2
                    exit 0
                }
                trap emit_failure_on_termination TERM
                exec 1>&-
                while :; do /bin/sleep 20; done
                """#
                let executable = try script(root, name: "diagnostic-stderr-after-eof", body: body)
                let manager = manager([executable], session: isolated, events: events,
                    inherited: ["PATH": "/usr/bin:/bin", "YT2ZH_SYNTHETIC_EXIT_MARKER": marker.path], diagnostics: diagnostics)
                defer { manager.terminateSync() }; manager.start()
                // The marker is written only by the TERM trap: stderr is emitted
                // after stdout EOF made the real manager terminate its process.
                try await eventually { FileManager.default.fileExists(atPath: marker.path) }
                try await eventually {
                    guard let records = try? diagnosticEvents(diagnostics.snapshot()) else { return false }
                    return containsDiagnostic(records, event: "process_output", fields: ["stream": "stderr", "classification": "python_exception", "error_type": "ModuleNotFoundError", "module": "uvicorn"])
                }
                let data = diagnostics.snapshot(), records = try diagnosticEvents(data)
                try require(containsDiagnostic(records, event: "sidecar_pipe_failed", fields: ["reason": "eof_before_handshake"]), "fixture did not reach the stdout-first EOF failure path")
                try require(containsDiagnostic(records, event: "process_output", fields: ["stream": "stderr", "classification": "python_traceback"]), "termination discarded the buffered stderr traceback")
                let text = String(decoding: data, as: UTF8.self)
                try require(events.handshakes.isEmpty && !text.contains("synthetic-late-stderr-token") && !text.contains("synthetic.invalid"), "late stderr diagnostics retained a token or raw URL")
            }),
            ("startup_success_and_explicit_stop_export_ordered_lifecycle_without_token", {
                let events = Events(), diagnostics = StartupDiagnosticsLog(directory: nil)
                let executable = try script(root, name: "diagnostic-success", body: emitting(32132))
                let manager = manager([executable], session: isolated, events: events, diagnostics: diagnostics)
                defer { manager.terminateSync() }; manager.start()
                try await eventually { manager.state.isRunning && (try? diagnosticEvents(diagnostics.snapshot())).map { containsDiagnostic($0, event: "sidecar_ready") } == true }
                manager.terminateSync()
                let data = try exportDiagnostic(diagnostics, to: root.appendingPathComponent("successful-startup-export.json"))
                let records = try diagnosticEvents(data), names = records.compactMap { $0["event"] as? String }
                let ordered = ["sidecar_start_requested", "runtime_check", "credentials_check", "sidecar_process_started", "sidecar_handshake_received", "sidecar_health_check", "sidecar_ready", "sidecar_stop_requested", "sidecar_stopped"]
                var previous = -1
                for event in ordered {
                    guard let index = names.firstIndex(of: event) else { throw Failure.failed("successful lifecycle omitted \(event)") }
                    try require(index > previous, "successful lifecycle stages were exported out of order")
                    previous = index
                }
                try require(manager.state == .stopped && !String(decoding: data, as: UTF8.self).contains("synthetic-token"), "stopped lifecycle retained token or failed to stop")
            }),
            ("startup_spawn_failure_exports_code_and_retry_without_executable_path", {
                let events = Events(), diagnostics = StartupDiagnosticsLog(directory: nil)
                let missing = root.appendingPathComponent("synthetic-private-nonexistent-python")
                let manager = manager([missing], session: isolated, events: events, diagnostics: diagnostics)
                defer { manager.terminateSync() }; manager.start()
                try await eventually { if case .restarting = manager.state { return true }; return false }
                let data = try exportDiagnostic(diagnostics, to: root.appendingPathComponent("spawn-startup-export.json"))
                let records = try diagnosticEvents(data)
                guard let failed = records.first(where: { $0["event"] as? String == "sidecar_spawn_failed" }),
                      let fields = failed["fields"] as? [String: String], let code = fields["error_code"].flatMap(Int.init) else {
                    throw Failure.failed("spawn failure lost structured error code")
                }
                try require(code != 0 && fields["phase"] == "spawn" && fields["reason"] == "spawn_error", "spawn failure lost phase or nonzero error code")
                try require(containsDiagnostic(records, event: "sidecar_retry_scheduled", fields: ["attempt": "1"]) && events.handshakes.isEmpty, "spawn failure retry or handshake state incorrect")
                try require(!String(decoding: data, as: UTF8.self).contains("synthetic-private-nonexistent-python"), "spawn export disclosed executable path")
            }),
            ("isolated_spawn_removes_both_service_credentials", {
                let events = Events()
                let body = emitting(32130).replacingOccurrences(of: "exec /bin/sleep 20", with: #"printf 'environment=%s,%s,%s,%s,%s\n' "${OMLX_BASE_URL-unset}" "${OMLX_API_KEY-unset}" "${LMSTUDIO_BASE_URL-unset}" "${LMSTUDIO_API_KEY-unset}" "${YT2ZH_CREDENTIAL_ERROR_OMLX-unset}"; exec /bin/sleep 20"#)
                let executable = try script(root, name: "environment", body: body)
                let manager = manager([executable], session: isolated, events: events, inherited: ["PATH": "/usr/bin:/bin", "OMLX_BASE_URL":"synthetic-audio", "OMLX_API_KEY":"synthetic-audio-key", "LMSTUDIO_BASE_URL":"synthetic-text", "LMSTUDIO_API_KEY":"synthetic-text-key", ServiceCredentialStore.omlxCredentialErrorEnvironmentKey: "unavailable"])
                defer { manager.terminateSync() }; manager.start()
                try await eventually { manager.state.isRunning && events.lines.contains("[sidecar] environment=unset,unset,unset,unset,unset") }
            })
        ]
        var checks: [[String: String]] = []
        for (name, test) in tests { try await test(); checks.append(["name": name, "status": "PASS"]) }
        let report: [String: Any] = ["status":"PASS", "tests":checks.count, "checks":checks,
            "scope":"production_pipe_manager_with_synthetic_executables_NOT_native_UI", "model_services":"NOT_RUN", "synthetic_root":root.path]
        print(String(decoding: try JSONSerialization.data(withJSONObject: report, options: [.sortedKeys]), as: UTF8.self))
    }
}
