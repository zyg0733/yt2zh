import Foundation

/// A completion belongs to both the operation that started it and its sidecar
/// connection. A matching generation alone cannot identify a restarted server.
struct RequestIdentity: Sendable {
    let generation: Int
    let connectionID: UUID

    func isCurrent(generation currentGeneration: Int, connectionID currentConnectionID: UUID?,
                   cancelled: Bool) -> Bool {
        !cancelled && generation == currentGeneration && connectionID == currentConnectionID
    }
}

enum RequestLifecycle {
    /// URLSession commonly reports cancellation as URLError.cancelled rather
    /// than CancellationError. Preserve that control flow before wrapping errors.
    static func isCancellation(_ error: Error, taskCancelled: Bool) -> Bool {
        taskCancelled || error is CancellationError || (error as? URLError)?.code == .cancelled
    }
}
