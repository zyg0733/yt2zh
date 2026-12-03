import Foundation
import Combine

/// Read-only capability results belong to the options and sidecar connection
/// that requested them. The UI reads through keyed accessors during transitions.
@MainActor
final class RuntimeCapabilitiesModel: ObservableObject {
    @Published private(set) var revision = 0
    private var generation = 0
    private var task: Task<Void, Never>?
    private var requestedOptions: JobOptions?
    private var requestedConnection: UUID?
    private var requestedEndpoints: [String: String]?
    private var result: RuntimeCapabilities?
    private var error: String?
    private var checking = false

    func cancel() {
        generation += 1
        task?.cancel(); task = nil
        requestedOptions = nil; requestedConnection = nil; requestedEndpoints = nil
        result = nil; error = nil; checking = false
        revision += 1
    }

    func check(options: JobOptions, store: JobStore) async {
        guard !Task.isCancelled else { return }
        cancel()
        let current = generation
        requestedOptions = options; requestedConnection = store.connectionIdentity
        guard requestedConnection != nil else {
            error = SidecarError.notReady.localizedDescription; revision += 1
            return
        }
        checking = true; revision += 1
        let work = Task { @MainActor [weak self, weak store] in
            guard let self, let store else { return }
            do {
                self.requestedEndpoints = try self.endpoints(for: options)
                let report = try await store.runtimeCapabilities(options: options)
                try Task.checkCancellation()
                guard self.accepts(current, connection: store.connectionIdentity) else { return }
                guard report.readOnly else { throw SidecarError.underlying("能力响应没有声明只读边界。") }
                self.result = report; self.error = nil
            } catch {
                guard self.accepts(current, connection: store.connectionIdentity) else { return }
                if RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) {
                    self.cancel()
                    return
                }
                self.result = nil; self.error = error.localizedDescription
            }
            guard current == self.generation else { return }
            self.checking = false; self.revision += 1
        }
        task = work
        await withTaskCancellationHandler(operation: { await work.value }, onCancel: { work.cancel() })
        if current == generation { task = nil }
    }

    func report(options: JobOptions, connectionIdentity: UUID?) -> RuntimeCapabilities? {
        matches(options, connection: connectionIdentity) ? result : nil
    }
    func failure(options: JobOptions, connectionIdentity: UUID?) -> String? {
        matches(options, connection: connectionIdentity) ? error : nil
    }
    func isChecking(options: JobOptions, connectionIdentity: UUID?) -> Bool {
        matches(options, connection: connectionIdentity) && checking
    }
    private func matches(_ options: JobOptions, connection: UUID?) -> Bool {
        requestedOptions == options && requestedConnection == connection
            && (requestedEndpoints == nil || requestedEndpoints == (try? endpoints(for: options)))
    }
    private func endpoints(for options: JobOptions) throws -> [String: String] {
        let services = try options.services.canonicalized()
        return Dictionary(uniqueKeysWithValues: services.providers.map { ($0.id, $0.baseURL) })
    }
    private func accepts(_ requested: Int, connection: UUID?) -> Bool {
        requested == generation && requestedConnection == connection && connection != nil
            && (requestedOptions.map { matches($0, connection: connection) } ?? false)
    }
}
