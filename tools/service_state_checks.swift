import Foundation

// Dependency fixtures only: all state transitions below execute production
// OmlxMonitor, RuntimeCapabilitiesModel and JobViewModel implementations.
@MainActor private final class MonitorFixture {
    var endpoint = "http://localhost:8000/v1"
    var credentials = 0
    var requests = 0
    var launches = 0
    var opens = 0
    var isolated = false
    var credentialError = false
    var handler: @MainActor (URLRequest) async throws -> (Data, URLResponse) = { request in
        ServiceStateRegression.reply(url: request.url!)
    }
    func monitor() -> OmlxMonitor {
        OmlxMonitor(endpointProvider: { self.endpoint }, credentialProvider: { _ in
            self.credentials += 1
            if self.credentialError { throw URLError(.userAuthenticationRequired) }
            return "synthetic-key"
        }, transport: { request in
            self.requests += 1
            guard request.value(forHTTPHeaderField: "Authorization") == "Bearer synthetic-key" else {
                throw URLError(.badServerResponse)
            }
            return try await self.handler(request)
        }, isolated: { self.isolated }, launchServer: { self.launches += 1; return true },
           openURL: { _ in self.opens += 1 })
    }
}

@main struct ServiceStateRegression {
    @MainActor static func check(_ value: Bool, _ message: String) throws {
        try VMRegression.check(value, message)
    }
    @MainActor static func waitUntil(_ predicate: () -> Bool) async throws {
        try await VMRegression.waitUntil(predicate)
    }
    static func reply(url: URL = URL(string: "http://localhost:8000/v1/models")!,
                      body: String = #"{"data":[{"id":"synthetic"}]}"#,
                      code: Int = 200) -> (Data, URLResponse) {
        (Data(body.utf8), HTTPURLResponse(url: url, statusCode: code, httpVersion: "HTTP/1.1", headerFields: nil)!)
    }
    static func capabilities(count: Int = 1, readOnly: Bool = true) -> RuntimeCapabilities {
        RuntimeCapabilities(readOnly: readOnly, schemaStatus: "unavailable", inventoryStatus: "ok",
            inventoryCount: count, operations: [:],
            residency: .init(truth: "unknown", status: "not_reported", models: []), message: "synthetic")
    }
    static func options(_ endpoint: String = "http://localhost:8000/v1") -> JobOptions {
        var options = JobOptions.externalLocal
        let providerID = options.services.roles.asr.providerID
        guard let index = options.services.providers.firstIndex(where: { $0.id == providerID }) else {
            preconditionFailure("Missing synthetic audio service")
        }
        options.services.providers[index].baseURL = endpoint
        return options
    }

    @MainActor static func monitorNewerReplyWins() async throws {
        let fixture = MonitorFixture(), gate = ResponseGate<(Data, URLResponse)>()
        fixture.handler = { _ in try await gate.wait() }
        let monitor = fixture.monitor()
        let old = Task { await monitor.probe() }
        try await waitUntil { fixture.requests == 1 }
        fixture.handler = { request in reply(url: request.url!, body: #"{"data":[]}"#) }
        await monitor.probe()
        await gate.release(.success(reply())); await old.value
        try check(monitor.state == .running(modelCount: 0), "old probe overwrote newer reply")
        monitor.stop()
    }
    @MainActor static func monitorEndpointChangeRejectsLateReply() async throws {
        let fixture = MonitorFixture(), gate = ResponseGate<(Data, URLResponse)>()
        fixture.handler = { _ in try await gate.wait() }
        let monitor = fixture.monitor()
        let request = Task { await monitor.probe() }
        try await waitUntil { fixture.requests == 1 }
        fixture.endpoint = "https://new.synthetic/v1"
        await gate.release(.success(reply())); await request.value
        try check(monitor.state == .checking, "changed endpoint accepted old ready state")
        monitor.stop()
    }
    @MainActor static func monitorCredentialGenerationRejectsLateReply() async throws {
        let fixture = MonitorFixture(), gate = ResponseGate<(Data, URLResponse)>()
        fixture.handler = { _ in try await gate.wait() }
        let monitor = fixture.monitor()
        let old = Task { await monitor.probe() }
        try await waitUntil { fixture.requests == 1 }
        monitor.settingsDidChange()
        await gate.release(.success(reply())); await old.value
        try check(monitor.state == .checking, "same endpoint credential apply accepted old reply")
        monitor.stop()
    }
    @MainActor static func monitorStopRejectsLateReply() async throws {
        let fixture = MonitorFixture(), gate = ResponseGate<(Data, URLResponse)>()
        fixture.handler = { _ in try await gate.wait() }
        let monitor = fixture.monitor()
        let request = Task { await monitor.probe() }
        try await waitUntil { fixture.requests == 1 }
        monitor.stop()
        await gate.release(.success(reply())); await request.value
        try check(monitor.state == .checking, "stopped monitor accepted old response")
    }
    @MainActor static func monitorCallerCancelRejectsLateReply() async throws {
        let fixture = MonitorFixture(), gate = ResponseGate<(Data, URLResponse)>()
        fixture.handler = { _ in try await gate.wait() }
        let monitor = fixture.monitor()
        let request = Task { await monitor.probe() }
        try await waitUntil { fixture.requests == 1 }
        request.cancel()
        await gate.release(.success(reply())); await request.value
        try check(monitor.state == .checking, "canceled monitor request became running")
        monitor.stop()
    }
    @MainActor static func monitorMalformedSuccessIsStopped() async throws {
        let fixture = MonitorFixture()
        fixture.handler = { request in reply(url: request.url!, body: "{}") }
        let monitor = fixture.monitor(); await monitor.probe()
        try check(monitor.state == .stopped && monitor.lastError != nil, "invalid 2xx became running")
        monitor.stop()
    }
    @MainActor static func monitorCredentialFailureIsExplicit() async throws {
        let fixture = MonitorFixture(); fixture.credentialError = true
        let monitor = fixture.monitor(); await monitor.probe()
        try check(fixture.requests == 0 && monitor.state == .stopped && monitor.lastError != nil,
                  "credential failure degraded to anonymous request")
        monitor.stop()
    }
    @MainActor static func monitorInvalidEndpointNeverFallsBack() async throws {
        let fixture = MonitorFixture(); fixture.endpoint = "https://user:secret@synthetic/v1"
        let monitor = fixture.monitor(); await monitor.probe(); monitor.openAdmin(); monitor.startServer()
        try check(fixture.credentials == 0 && fixture.requests == 0 && fixture.opens == 0 && fixture.launches == 0,
                  "invalid configured endpoint caused fallback or credential access")
        monitor.stop()
    }
    @MainActor static func monitorIsolationBlocksAllExternalEffects() async throws {
        let fixture = MonitorFixture(); fixture.isolated = true
        let monitor = fixture.monitor()
        monitor.start(); await monitor.probe(); monitor.startServer(); monitor.openAdmin()
        try check(fixture.credentials == 0 && fixture.requests == 0 && fixture.launches == 0 && fixture.opens == 0,
                  "isolated test touched user credentials/service/process/browser")
        monitor.stop()
    }
    @MainActor static func monitorDefaultDebugIsolationIsFailClosed() async throws {
        let fixture = MonitorFixture()
        let monitor = OmlxMonitor(endpointProvider: { fixture.endpoint }, credentialProvider: { _ in
            fixture.credentials += 1; return nil
        }, transport: { request in fixture.requests += 1; return reply(url: request.url!) },
           launchServer: { fixture.launches += 1; return true }, openURL: { _ in fixture.opens += 1 })
        try check(DevelopmentTestSession.isRequested, "runner did not enable the explicit DEBUG isolated session")
        monitor.start(); await monitor.probe(); monitor.startServer(); monitor.openAdmin()
        try check(fixture.credentials == 0 && fixture.requests == 0 && fixture.launches == 0 && fixture.opens == 0,
                  "default monitor entry bypassed DEBUG test isolation")
        monitor.stop()
    }
    @MainActor static func monitorLocalStartupAndRecovery() async throws {
        let fixture = MonitorFixture(); fixture.endpoint = "https://remote.synthetic/v1"
        let monitor = fixture.monitor(); monitor.startServer()
        try check(fixture.launches == 0 && monitor.lastError != nil, "remote config launched local server")
        fixture.endpoint = "http://localhost:8000/v1"; monitor.settingsDidChange()
        monitor.startServer(); monitor.startServer()
        try check(fixture.launches == 1 && monitor.state == .starting, "startup launched duplicate processes")
        fixture.credentialError = true
        await monitor.probe()
        try check(monitor.state == .starting, "temporary credential failure enabled another launch")
        fixture.credentialError = false
        fixture.handler = { request in reply(url: request.url!, code: 503) }
        await monitor.probe()
        try check(monitor.state == .starting, "temporary startup failure enabled another launch")
        fixture.handler = { request in reply(url: request.url!) }
        await monitor.probe()
        try check(monitor.state == .running(modelCount: 1), "startup failed to recover")
        monitor.stop()
    }
    @MainActor static func monitorRedirectPolicyRejectsForwarding() async throws {
        let fixture = MonitorFixture()
        fixture.handler = { request in reply(url: request.url!, body: "secret remote body", code: 302) }
        let monitor = fixture.monitor(); await monitor.probe()
        try check(monitor.state == .stopped && !(monitor.lastError ?? "").contains("secret"),
                  "redirect response leaked content or became running")
        let request = URLRequest(url: URL(string: "https://redirect.synthetic/v1/models")!)
        let config = URLSessionConfiguration.ephemeral
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel(); monitor.stop() }
        let response = HTTPURLResponse(url: request.url!, statusCode: 302, httpVersion: nil, headerFields: nil)!
        let called = await withCheckedContinuation { continuation in
            OmlxProbeRedirectPolicy().urlSession(session, task: session.dataTask(with: request),
                willPerformHTTPRedirection: response, newRequest: request) { redirected in
                    continuation.resume(returning: redirected == nil)
                }
        }
        try check(called, "production redirect delegate forwarded credentials")
    }

    @MainActor static func capabilitiesConnectionKeyRejectsOldResult() async throws {
        let store = JobStore(), model = RuntimeCapabilitiesModel(), gate = ResponseGate<RuntimeCapabilities>()
        store.capabilityHandler = { _ in try await gate.wait() }
        let options = options(), oldConnection = store.connectionIdentity
        let old = Task { await model.check(options: options, store: store) }
        try await waitUntil { store.capabilityCalls == 1 }
        store.connectionIdentity = UUID()
        await gate.release(.success(capabilities())); await old.value
        try check(model.report(options: options, connectionIdentity: oldConnection) == nil
                  && model.report(options: options, connectionIdentity: store.connectionIdentity) == nil,
                  "reconnected capabilities installed an old response")
        model.cancel()
    }
    @MainActor static func capabilitiesOptionsGenerationRejectsOldResult() async throws {
        let store = JobStore(), model = RuntimeCapabilitiesModel(), gate = ResponseGate<RuntimeCapabilities>()
        store.capabilityHandler = { _ in try await gate.wait() }
        let oldOptions = options(), newOptions = options("http://localhost:8001/v1")
        let old = Task { await model.check(options: oldOptions, store: store) }
        try await waitUntil { store.capabilityCalls == 1 }
        store.capabilityHandler = { _ in capabilities(count: 2) }
        await model.check(options: newOptions, store: store)
        await gate.release(.success(capabilities(count: 1))); await old.value
        try check(model.report(options: oldOptions, connectionIdentity: store.connectionIdentity) == nil
                  && model.report(options: newOptions, connectionIdentity: store.connectionIdentity)?.inventoryCount == 2,
                  "old options overwrote new capability report")
    }
    @MainActor static func capabilitiesCloseRejectsLateResult() async throws {
        let store = JobStore(), model = RuntimeCapabilitiesModel(), gate = ResponseGate<RuntimeCapabilities>()
        store.capabilityHandler = { _ in try await gate.wait() }
        let options = options()
        let old = Task { await model.check(options: options, store: store) }
        try await waitUntil { store.capabilityCalls == 1 }
        model.cancel(); await gate.release(.success(capabilities())); await old.value
        try check(model.report(options: options, connectionIdentity: store.connectionIdentity) == nil
                  && !model.isChecking(options: options, connectionIdentity: store.connectionIdentity),
                  "closed capabilities accepted response")
    }
    @MainActor static func capabilitiesCancelClearsChecking() async throws {
        let store = JobStore(), model = RuntimeCapabilitiesModel(), gate = ResponseGate<RuntimeCapabilities>()
        store.capabilityHandler = { _ in try await gate.wait() }
        let options = options()
        let old = Task { await model.check(options: options, store: store) }
        try await waitUntil { store.capabilityCalls == 1 }
        old.cancel(); await gate.release(.success(capabilities())); await old.value
        try check(!model.isChecking(options: options, connectionIdentity: store.connectionIdentity)
                  && model.report(options: options, connectionIdentity: store.connectionIdentity) == nil,
                  "canceled capabilities kept busy/ready state")
    }
    @MainActor static func capabilitiesFailureHasExactKey() async throws {
        let store = JobStore(), model = RuntimeCapabilitiesModel(), options = options()
        store.capabilityHandler = { _ in throw URLError(.cannotConnectToHost) }
        await model.check(options: options, store: store)
        try check(model.failure(options: options, connectionIdentity: store.connectionIdentity) != nil
                  && model.failure(options: self.options("http://localhost:8001/v1"), connectionIdentity: store.connectionIdentity) == nil,
                  "capability error missing or attached to another endpoint")
    }
    @MainActor static func capabilitiesRejectsWritableBoundary() async throws {
        let store = JobStore(), model = RuntimeCapabilitiesModel(), options = options()
        store.capabilityHandler = { _ in capabilities(readOnly: false) }
        await model.check(options: options, store: store)
        try check(model.report(options: options, connectionIdentity: store.connectionIdentity) == nil
                  && model.failure(options: options, connectionIdentity: store.connectionIdentity) != nil,
                  "writable report was advertised as read-only capability result")
    }
    @MainActor static func capabilitiesUnknownResidencyStaysUnknown() async throws {
        let store = JobStore(), model = RuntimeCapabilitiesModel(), options = options()
        store.capabilityHandler = { _ in capabilities(count: 12) }
        await model.check(options: options, store: store)
        let report = model.report(options: options, connectionIdentity: store.connectionIdentity)
        try check(report?.inventoryCount == 12 && report?.residency.truth == "unknown"
                  && report?.residency.models.isEmpty == true, "inventory inferred residency")
        try check(model.report(options: self.options("http://localhost:8001/v1"), connectionIdentity: store.connectionIdentity) == nil,
                  "new options read previous ready before starting next check")
    }
    @MainActor static func capabilitiesOfflineCheckFinishesWithError() async throws {
        let store = JobStore(), model = RuntimeCapabilitiesModel(), options = options()
        store.connectionIdentity = nil
        await model.check(options: options, store: store)
        try check(store.capabilityCalls == 0 && model.failure(options: options, connectionIdentity: nil) != nil
                  && !model.isChecking(options: options, connectionIdentity: nil),
                  "offline capability check remained busy or called stale transport")
    }
    @MainActor static func qualityFailureIsDistinctFromReviewFailure() async throws {
        let requests = MockRequests(status: VMRegression.status(.done), document: VMRegression.document())
        requests.qualityHandler = { throw URLError(.cannotConnectToHost) }
        let (vm, _) = VMRegression.makeVM(requests)
        await vm.refreshReview()
        try check(vm.reviewDocument != nil && vm.reviewStatusError == nil && vm.outputQuality == nil && vm.qualityError != nil,
                  "quality read failure disappeared or hid valid review document")
        vm.stopStreaming()
    }
    @MainActor static func qualityLateFailureCannotOverrideNewSession() async throws {
        let gate = ResponseGate<OutputQualityReport>()
        let requests = MockRequests(status: VMRegression.status(.done), document: VMRegression.document())
        requests.qualityHandler = { try await gate.wait() }
        let (vm, box) = VMRegression.makeVM(requests)
        let old = Task { await vm.refreshReview() }
        try await waitUntil { requests.qualityCalls == 1 }
        let replacement = MockRequests(status: VMRegression.status(.done), document: VMRegression.document("新修订", revision: "b"))
        replacement.qualityHandler = { throw URLError(.timedOut) }
        box.client = SidecarClient(requests: replacement)
        await vm.refreshReview()
        let error = vm.qualityError
        await gate.release(.failure(URLError(.cannotConnectToHost))); await old.value
        try check(vm.reviewDocument?.revision == String(repeating: "b", count: 64) && vm.qualityError == error,
                  "obsolete quality failure overwrote new session")
        vm.stopStreaming()
    }
    @MainActor static func reviewCancellationDoesNotRetryOrBecomeError() async throws {
        let requests = MockRequests(status: VMRegression.status(.done), document: VMRegression.document())
        requests.reviewHandler = { throw URLError(.cancelled) }
        let (vm, _) = VMRegression.makeVM(requests)
        await vm.refreshReview()
        try check(requests.reviewCalls == 1 && vm.reviewStatusError == nil && vm.qualityError == nil,
                  "canceled review refresh retried or displayed an error")
        vm.stopStreaming()
    }
    @MainActor static func main() async throws {
        let cases: [@MainActor () async throws -> Void] = [
            monitorNewerReplyWins, monitorEndpointChangeRejectsLateReply,
            monitorCredentialGenerationRejectsLateReply, monitorStopRejectsLateReply,
            monitorCallerCancelRejectsLateReply, monitorMalformedSuccessIsStopped,
            monitorCredentialFailureIsExplicit, monitorInvalidEndpointNeverFallsBack,
            monitorIsolationBlocksAllExternalEffects, monitorDefaultDebugIsolationIsFailClosed, monitorLocalStartupAndRecovery,
            monitorRedirectPolicyRejectsForwarding, capabilitiesConnectionKeyRejectsOldResult,
            capabilitiesOptionsGenerationRejectsOldResult, capabilitiesCloseRejectsLateResult,
            capabilitiesCancelClearsChecking, capabilitiesFailureHasExactKey,
            capabilitiesRejectsWritableBoundary, capabilitiesUnknownResidencyStaysUnknown,
            capabilitiesOfflineCheckFinishesWithError, qualityFailureIsDistinctFromReviewFailure,
            qualityLateFailureCannotOverrideNewSession, reviewCancellationDoesNotRetryOrBecomeError
        ]
        var passed = 0
        for test in cases { try await test(); passed += 1 }
        print("PASS_SERVICES_REQUEST_LIFECYCLE cases=\(passed); production monitor, capabilities and quality state; synthetic dependencies only")
    }
}
