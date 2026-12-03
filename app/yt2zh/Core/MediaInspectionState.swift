import Foundation

enum MediaInspectionState: Sendable, Equatable {
    case idle
    case inspecting
    case ready(MediaInspectionReport)
    case failure(String)
}

struct MediaInspectionRequestKey: Sendable, Equatable {
    let source: String
    let output: String
    let connectionIdentity: UUID?
}

struct MediaInspectionOperation: Sendable, Equatable {
    let generation: Int
    let key: MediaInspectionRequestKey
}

/// The UI also checks the key before a replacement .task has started, so an
/// earlier ready report cannot enable creation for a newly selected source.
struct MediaInspectionRequestState: Sendable {
    private(set) var state: MediaInspectionState = .idle
    private(set) var operation: MediaInspectionOperation?
    private var generation = 0

    mutating func begin(key: MediaInspectionRequestKey) -> MediaInspectionOperation {
        generation += 1
        let current = MediaInspectionOperation(generation: generation, key: key)
        operation = current
        state = .inspecting
        return current
    }

    mutating func cancel() {
        generation += 1
        operation = nil
        state = .idle
    }

    @discardableResult
    mutating func cancel(operation requested: MediaInspectionOperation) -> Bool {
        guard operation == requested else { return false }
        cancel()
        return true
    }

    private func accepts(_ requested: MediaInspectionOperation, connectionIdentity: UUID?) -> Bool {
        operation == requested && requested.generation == generation
            && requested.key.connectionIdentity == connectionIdentity && state == .inspecting
    }

    @discardableResult
    mutating func complete(_ report: MediaInspectionReport, operation requested: MediaInspectionOperation,
                           connectionIdentity: UUID?) -> Bool {
        guard accepts(requested, connectionIdentity: connectionIdentity) else { return false }
        let sourceIsSubtitle = URL(fileURLWithPath: requested.key.source).pathExtension.lowercased() == "srt"
        guard connectionIdentity != nil, report.isSupported, (report.hasAudio || report.sourceKind == "subtitle"),
              sourceIsSubtitle == (report.sourceKind == "subtitle"),
              report.matchesOutput(requested.key.output) else {
            state = .failure("媒体预检响应不受支持或与当前输出选择不一致。")
            return false
        }
        state = .ready(report)
        return true
    }

    @discardableResult
    mutating func fail(_ message: String, operation requested: MediaInspectionOperation,
                      connectionIdentity: UUID?) -> Bool {
        guard accepts(requested, connectionIdentity: connectionIdentity) else { return false }
        state = .failure(message)
        return true
    }

    func state(for key: MediaInspectionRequestKey) -> MediaInspectionState {
        operation?.key == key ? state : .idle
    }

    func report(for key: MediaInspectionRequestKey) -> MediaInspectionReport? {
        guard case .ready(let report) = state(for: key), report.isSupported else { return nil }
        return report
    }
}
