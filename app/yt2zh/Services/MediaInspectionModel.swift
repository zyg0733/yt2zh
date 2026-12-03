import Foundation
import Combine

@MainActor
final class MediaInspectionModel: ObservableObject {
    @Published private(set) var state: MediaInspectionState = .idle
    private var requests = MediaInspectionRequestState()
    private var task: Task<Void, Never>?
    private var taskOperation: MediaInspectionOperation?

    func cancel() {
        task?.cancel()
        task = nil
        taskOperation = nil
        requests.cancel()
        state = requests.state
    }

    func inspect(source: String, output: OutputFormat, store: JobStore) async {
        guard !Task.isCancelled else { return }
        task?.cancel()
        task = nil
        taskOperation = nil
        guard !source.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            requests.cancel()
            state = requests.state
            return
        }
        let operation = requests.begin(key: key(source: source, output: output,
                                                connectionIdentity: store.connectionIdentity))
        state = requests.state
        let work = Task { @MainActor [weak self, weak store] in
            guard let self, let store else { return }
            do {
                let report = try await store.inspectMedia(source: source, output: output)
                try Task.checkCancellation()
                self.requests.complete(report, operation: operation,
                                       connectionIdentity: store.connectionIdentity)
            } catch {
                if RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) {
                    self.requests.cancel(operation: operation)
                } else {
                    self.requests.fail(error.localizedDescription, operation: operation,
                                       connectionIdentity: store.connectionIdentity)
                }
            }
            self.state = self.requests.state
        }
        task = work
        taskOperation = operation
        await withTaskCancellationHandler(operation: { await work.value }, onCancel: { work.cancel() })
        if taskOperation == operation { task = nil; taskOperation = nil }
    }

    func report(source: String, output: OutputFormat, connectionIdentity: UUID?) -> MediaInspectionReport? {
        requests.report(for: key(source: source, output: output, connectionIdentity: connectionIdentity))
    }

    func isInspecting(source: String, output: OutputFormat, connectionIdentity: UUID?) -> Bool {
        requests.state(for: key(source: source, output: output, connectionIdentity: connectionIdentity)) == .inspecting
    }

    func failure(source: String, output: OutputFormat, connectionIdentity: UUID?) -> String? {
        guard case .failure(let message) = requests.state(for: key(source: source, output: output,
                                                                  connectionIdentity: connectionIdentity)) else { return nil }
        return message
    }

    private func key(source: String, output: OutputFormat, connectionIdentity: UUID?) -> MediaInspectionRequestKey {
        MediaInspectionRequestKey(source: source, output: output.rawValue, connectionIdentity: connectionIdentity)
    }
}
