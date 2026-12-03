import Foundation
import Combine

@MainActor
final class VoiceReferenceModel: ObservableObject {
    @Published private(set) var state = VoiceReferenceRequestState()
    private var task: Task<Void, Never>?
    private var stamp: VoiceReferenceFileIdentity?

    func cancel() { task?.cancel(); task = nil; state.cancel(); stamp = nil }
    private func fileStamp(_ source: String) -> VoiceReferenceFileIdentity? { VoiceReferenceFileIdentity.read(source) }
    func canUse(source: String, connectionIdentity: UUID?, startFrame: Int? = nil, endFrame: Int? = nil) -> Bool {
        let source = source.trimmingCharacters(in: .whitespacesAndNewlines)
        return connectionIdentity != nil && stamp != nil && fileStamp(source) == stamp
            && state.report(for: VoiceReferenceKey(source: source, connectionIdentity: connectionIdentity, startFrame: startFrame, endFrame: endFrame))?.usable == true
    }
    func inspect(source: String, startFrame: Int? = nil, endFrame: Int? = nil, client: SidecarClient?, connectionIdentity: @escaping @MainActor () -> UUID?) async {
        guard !Task.isCancelled else { return }
        cancel()
        let source = source.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !source.isEmpty, !Task.isCancelled else { return }
        let connection = connectionIdentity()
        let request = state.begin(VoiceReferenceKey(source: source, connectionIdentity: connection, startFrame: startFrame, endFrame: endFrame))
        let expectedStamp = fileStamp(source)
        guard let client, client.connectionID == connection else {
            state.fail("请先连接本地处理服务。", request: request, connection: connection); return
        }
        let work = Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let report = try await client.inspectReference(source: source, startFrame: startFrame, endFrame: endFrame)
                try Task.checkCancellation()
                guard expectedStamp != nil, self.fileStamp(source) == expectedStamp else {
                    self.state.fail("参考文件已变化，请重新检查。", request: request, connection: connectionIdentity()); return
                }
                if self.state.complete(report, request: request, connection: connectionIdentity()) { self.stamp = expectedStamp }
            } catch {
                if RequestLifecycle.isCancellation(error, taskCancelled: Task.isCancelled) { return }
                self.state.fail(error.localizedDescription, request: request, connection: connectionIdentity())
            }
        }
        task = work
        await withTaskCancellationHandler(operation: { await work.value }, onCancel: { work.cancel() })
    }
}
