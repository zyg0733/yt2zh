import Foundation
// Only these dependency boundaries are fixtures. OmlxMonitor
// and RuntimeCapabilitiesModel are compiled unchanged from production sources.
@MainActor final class JobStore {
    var connectionIdentity: UUID? = UUID()
    var handler: @MainActor (JobOptions) async throws -> RuntimeCapabilities = { _ in
        DualServiceBehaviorHarness.capabilities(count: 1)
    }
    func runtimeCapabilities(options: JobOptions) async throws -> RuntimeCapabilities { try await handler(options) }
}

@MainActor private final class Gate<Value: Sendable> {
    var reached = false
    private var continuation: CheckedContinuation<Value, Never>?
    func wait() async -> Value {
        await withCheckedContinuation { continuation in self.continuation = continuation; reached = true }
    }
    func send(_ value: Value) { continuation?.resume(returning: value); continuation = nil }
}

@MainActor private final class EndpointFixture {
    var value = "http://old.test:1234/v1"
}

@main struct DualServiceBehaviorHarness {
    enum Failure: Error { case failed(String) }
    static func require(_ value: Bool, _ message: String) throws { if !value { throw Failure.failed(message) } }
    @MainActor static func waitUntil(_ predicate: () -> Bool) async throws {
        for _ in 0..<10_000 { if predicate() { return }; await Task.yield() }
        throw Failure.failed("fixture did not reach request boundary")
    }
    static func reply(_ request: URLRequest, status: Int = 200, ids: [String] = ["synthetic-text"]) -> (Data, URLResponse) {
        let data = try! JSONSerialization.data(withJSONObject: ["data": ids.map { ["id": $0] }])
        return (data, HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: "HTTP/1.1", headerFields: nil)!)
    }
    static func capabilities(count: Int) -> RuntimeCapabilities {
        RuntimeCapabilities(readOnly: true, schemaStatus: "not_probed", inventoryStatus: "observed", inventoryCount: count,
            operations: [:], residency: .init(truth: "unknown", status: "not_probed", models: []), message: "synthetic")
    }
    static func options() -> JobOptions {
        var value = JobOptions.externalLocal
        value.omlxBaseURL = "http://audio.test:8000/v1"; value.lmstudioBaseURL = "http://text.test:1234/v1"
        return value
    }
    @MainActor static func main() async throws {
        let tests: [(String, @MainActor () async throws -> Void)] = [
            ("text_monitor_skips_credentials_and_reports_actual_inventory_ids", {
                var requests = 0, credentialReads = 0
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { "http://text.test:1234/v1" }, credentialProvider: { endpoint in
                    credentialReads += 1
                    return "synthetic-text"
                }, transport: { request in
                    requests += 1
                    try require(request.url?.absoluteString == "http://text.test:1234/v1/models", "wrong service inventory")
                    try require(request.value(forHTTPHeaderField: "Authorization") == nil, "text inventory sent a credential")
                    return reply(request, ids: ["index-homura-9b", "index-translate-9b"])
                }, isolated: { false })
                await monitor.probe()
                try require(requests == 1 && credentialReads == 0 && monitor.modelIDs == ["index-homura-9b", "index-translate-9b"], "text inventory read a credential or omitted model IDs")
            }),
            ("text_monitor_never_launches_or_opens_audio_admin", {
                var launches = 0, opens = 0
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { "http://localhost:8000/v1" }, credentialProvider: { _ in nil }, isolated: { false },
                    launchServer: { launches += 1; return true }, openURL: { _ in opens += 1 })
                monitor.startServer(); monitor.openAdmin()
                try require(launches == 0 && opens == 0 && monitor.state != .starting, "text monitor managed audio server")
            }),
            ("isolated_text_monitor_never_reads_live_configuration", {
                var endpoints = 0, keys = 0, requests = 0
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { endpoints += 1; return "invalid" },
                    credentialProvider: { _ in keys += 1; return "synthetic" }, transport: { request in requests += 1; return reply(request) }, isolated: { true })
                try require(monitor.modelIDs.isEmpty && monitor.effectiveBaseURL == "http://localhost:1234/v1", "isolated inventory exposed live configuration")
                let outcome = await monitor.probe(); monitor.startServer(); monitor.openAdmin()
                try require(endpoints == 0 && keys == 0 && requests == 0, "isolated monitor accessed live dependencies")
                try require(outcome == .isolated, "isolated check had no explicit outcome")
            }),
            ("text_auth_failure_is_not_inventory_success", {
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { "http://text.test:1234/v1" }, credentialProvider: { _ in nil },
                    transport: { reply($0, status: 401) }, isolated: { false })
                let outcome = await monitor.probe()
                try require(monitor.state == .stopped && monitor.modelIDs.isEmpty && monitor.lastError?.contains("LM Studio") == true && monitor.lastError?.contains("鉴权") == true, "text unauthorized response called connected")
                try require(outcome == .failed(message: monitor.lastError!), "authorization failure did not report this check's error")
            }),
            ("text_inventory_late_reply_cannot_restore_old_settings", {
                let endpoint = EndpointFixture()
                let gate = Gate<(Data, URLResponse)>()
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { endpoint.value }, credentialProvider: { _ in nil },
                    transport: { _ in await gate.wait() }, isolated: { false })
                let work = Task { await monitor.probe() }
                try await waitUntil { gate.reached }
                endpoint.value = "http://new.test:1234/v1"; monitor.settingsDidChange()
                gate.send(reply(URLRequest(url: URL(string:"http://old.test:1234/v1/models")!), ids:["old-model"]))
                let outcome = await work.value
                try require(monitor.modelIDs.isEmpty && monitor.state == .checking, "old inventory restored")
                try require(outcome == .superseded, "settings change had no explicit stale-result outcome")
            }),
            ("manual_check_waits_for_its_response_instead_of_previous_inventory", {
                let gate = Gate<(Data, URLResponse)>()
                var requests = 0, finished = false
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { "http://text.test:1234/v1" },
                    transport: { request in
                        requests += 1
                        return requests == 1 ? reply(request, ids: ["old"]) : await gate.wait()
                    }, isolated: { false })
                await monitor.probe()
                let work = Task {
                    let result = await monitor.probe()
                    finished = true
                    return result
                }
                try await waitUntil { gate.reached }
                try require(!finished && requests == 2, "manual check returned old state without awaiting its request")
                gate.send(reply(URLRequest(url: URL(string: "http://text.test:1234/v1/models")!), ids: ["new-a", "new-b"]))
                let outcome = await work.value
                try require(outcome == .connected(endpoint: "http://text.test:1234/v1", modelCount: 2), "manual outcome was not bound to its response")
                try require(monitor.modelIDs == ["new-a", "new-b"], "manual response did not replace previous inventory")
            }),
            ("background_poll_joins_pending_manual_without_duplicate_request", {
                let gate = Gate<(Data, URLResponse)>()
                var requests = 0, keys = 0, joined = false, finished = false
                let monitor = OmlxMonitor(endpointProvider: { "http://audio.test:8000/v1" }, credentialProvider: { _ in keys += 1; return "synthetic-audio" },
                    transport: { _ in requests += 1; return await gate.wait() }, isolated: { false })
                let manual = Task { await monitor.probe() }
                try await waitUntil { gate.reached }
                let background = Task {
                    joined = true
                    let outcome = await monitor.probe(intent: .background)
                    finished = true
                    return outcome
                }
                try await waitUntil { joined }
                try require(requests == 1 && keys == 1 && !finished, "background probe interrupted, duplicated, or skipped pending manual work")
                gate.send(reply(URLRequest(url: URL(string: "http://audio.test:8000/v1/models")!), ids: ["one", "two"]))
                let first = await manual.value, second = await background.value
                try require(first == .connected(endpoint: "http://audio.test:8000/v1", modelCount: 2) && second == first, "joined checks did not receive the same current result")
                try require(requests == 1 && keys == 1 && monitor.state == .running(modelCount: 2), "joined probe duplicated dependencies or canceled manual success")
            }),
            ("canceled_background_waiter_does_not_cancel_manual_request", {
                let gate = Gate<(Data, URLResponse)>()
                var requests = 0, joined = false, transportCanceled = false
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { "http://text.test:1234/v1" },
                    transport: { _ in
                        requests += 1
                        let value = await gate.wait()
                        transportCanceled = Task.isCancelled
                        return value
                    }, isolated: { false })
                let manual = Task { await monitor.probe() }
                try await waitUntil { gate.reached }
                let background = Task { joined = true; return await monitor.probe(intent: .background) }
                try await waitUntil { joined }
                background.cancel()
                gate.send(reply(URLRequest(url: URL(string: "http://text.test:1234/v1/models")!)))
                let first = await manual.value, second = await background.value
                try require(first == .connected(endpoint: "http://text.test:1234/v1", modelCount: 1) && second == .canceled, "canceled poll canceled the manual result or masqueraded as its own success")
                try require(requests == 1 && !transportCanceled && monitor.state == .running(modelCount: 1), "canceling background waiter canceled shared transport")
            }),
            ("manual_probe_supersedes_old_background_and_awaits_new_request", {
                let gate = Gate<(Data, URLResponse)>()
                var requests = 0
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { "http://text.test:1234/v1" },
                    transport: { request in
                        requests += 1
                        return requests == 1 ? await gate.wait() : reply(request, ids: ["new-a", "new-b"])
                    }, isolated: { false })
                let background = Task { await monitor.probe(intent: .background) }
                try await waitUntil { gate.reached }
                let outcome = await monitor.probe()
                gate.send(reply(URLRequest(url: URL(string: "http://text.test:1234/v1/models")!), ids: ["old"]))
                let superseded = await background.value
                try require(requests == 2 && outcome == .connected(endpoint: "http://text.test:1234/v1", modelCount: 2), "manual check reused the old background response")
                try require(superseded == .superseded && monitor.modelIDs == ["new-a", "new-b"], "old background result replaced manual success")
            }),
            ("manual_cancellation_returns_explicit_outcome_and_rejects_late_reply", {
                let gate = Gate<(Data, URLResponse)>()
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { "http://text.test:1234/v1" },
                    transport: { _ in await gate.wait() }, isolated: { false })
                let work = Task { await monitor.probe() }
                try await waitUntil { gate.reached }
                work.cancel()
                gate.send(reply(URLRequest(url: URL(string: "http://text.test:1234/v1/models")!)))
                let outcome = await work.value
                try require(outcome == .canceled && monitor.state == .checking && monitor.modelIDs.isEmpty && monitor.lastError == nil, "manual cancellation accepted a late success or error")
            }),
            ("timeout_has_explicit_failed_outcome_without_retry_or_stale_inventory", {
                var requests = 0
                let monitor = OmlxMonitor(service: .lmstudio, endpointProvider: { "http://text.test:1234/v1" },
                    transport: { request in
                        requests += 1
                        if requests == 1 { return reply(request) }
                        throw URLError(.timedOut)
                    }, isolated: { false })
                await monitor.probe()
                let outcome = await monitor.probe()
                guard case .failed(let message) = outcome else { throw Failure.failed("timeout did not return failed outcome") }
                try require(requests == 2 && message.contains("超时") && monitor.lastError == message && monitor.state == .stopped && monitor.modelIDs.isEmpty, "timeout retried or retained stale success")
            }),
            ("audio_probe_uses_canonical_origin_and_matching_credential", {
                var endpoints: [String] = []
                let monitor = OmlxMonitor(endpointProvider: { "http://AUDIO.test:8000/v1/" }, credentialProvider: { endpoint in
                    endpoints.append(endpoint); return "synthetic-origin-bound"
                }, transport: { request in
                    try require(request.url?.absoluteString == "http://audio.test:8000/v1/models", "audio request not canonical")
                    try require(request.value(forHTTPHeaderField: "Authorization") == "Bearer synthetic-origin-bound", "audio credential missing or changed")
                    try require(request.timeoutInterval == 3, "connection check has no bounded request timeout")
                    return reply(request)
                }, isolated: { false })
                let outcome = await monitor.probe()
                try require(endpoints == ["http://audio.test:8000/v1"] && outcome == .connected(endpoint: "http://audio.test:8000/v1", modelCount: 1), "audio credential origin or typed endpoint differed")
            }),
            ("capability_route_change_rejects_old_reply", {
                let store = JobStore(), model = RuntimeCapabilitiesModel(), gate = Gate<RuntimeCapabilities>()
                let old = options(); store.handler = { _ in await gate.wait() }
                let work = Task { await model.check(options: old, store: store) }
                try await waitUntil { gate.reached }
                var changed = old; changed.textBackend = .omlx
                store.handler = { _ in capabilities(count: 2) }
                await model.check(options: changed, store: store)
                gate.send(capabilities(count: 1)); await work.value
                try require(model.report(options: changed, connectionIdentity: store.connectionIdentity)?.inventoryCount == 2, "old service route response won")
                try require(model.report(options: old, connectionIdentity: store.connectionIdentity) == nil, "old route report remains current")
            }),
            ("capability_text_origin_change_invalidates_matching_result", {
                let store = JobStore(), model = RuntimeCapabilitiesModel(); let old = options()
                await model.check(options: old, store: store)
                var changed = old; changed.lmstudioBaseURL = "http://new.test:1234/v1"
                try require(model.report(options: changed, connectionIdentity: store.connectionIdentity) == nil, "text origin reused old capabilities")
            }),
            ("capability_connection_change_invalidates_dual_result", {
                let store = JobStore(), model = RuntimeCapabilitiesModel(); let submitted = options()
                await model.check(options: submitted, store: store); store.connectionIdentity = UUID()
                try require(model.report(options: submitted, connectionIdentity: store.connectionIdentity) == nil, "restarted connection reused old report")
            }),
            ("dual_capability_payload_preserves_unknown_residency", {
                let raw = #"""
                {"read_only":true,"schema_status":"not_probed","inventory_status":"observed","inventory_count":1,"operations":{},"residency":{"truth":"unknown","status":"not_probed","models":[]},"message":"audio",
                 "services":{"lmstudio":{"schema_status":"not_probed","inventory_status":"observed","inventory_count":1,"inventory_models":["index-homura-9b"],"operations":{},"residency":{"truth":"unknown","status":"not_probed","models":[]},"message":"text"}}}
                """#
                let report = try JSONDecoder().decode(RuntimeCapabilities.self, from: Data(raw.utf8))
                try require(report.services?["lmstudio"]?.inventoryModels == ["index-homura-9b"] && report.services?["lmstudio"]?.residency.truth == "unknown", "text inventory invented residency")
            })
        ]
        var results: [[String: String]] = []
        for (name, run) in tests { try await run(); results.append(["name": name, "status": "PASS"]) }
        let report: [String: Any] = ["status":"PASS", "tests":results.count, "checks":results, "real_services":"NOT_RUN"]
        print(String(decoding: try JSONSerialization.data(withJSONObject: report, options: .sortedKeys), as: UTF8.self))
    }
}
