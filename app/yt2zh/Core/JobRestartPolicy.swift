import Foundation

/// A value-only projection of the job contract, independent of App/HTTP models.
struct JobRestartSnapshot: Equatable, Sendable {
    var state: String
    var stages: [String: String]
    var errorCode: String?
    var errorStage: String?

    init(state: String, stages: [String: String] = [:], errorCode: String? = nil,
         errorStage: String? = nil) {
        self.state = state
        self.stages = stages
        self.errorCode = errorCode
        self.errorStage = errorStage
    }
}

/// Presentation policy only. The core still checks persistent request history,
/// ownership, leases and prerequisites before accepting a restart.
enum JobRestartPolicy {
    private static let orderedStages = [
        "download", "separate", "transcribe", "translate", "synthesize", "align", "mux"
    ]

    static func hasUnknownRequest(for status: JobRestartSnapshot) -> Bool {
        status.errorCode == "REQUEST_RESULT_UNKNOWN" || status.errorCode == "REQUEST_REPLAY_BLOCKED"
    }

    private static func requestStateBlocksRestart(_ status: JobRestartSnapshot,
                                                 retryUnknownRequests: Bool) -> Bool {
        (hasUnknownRequest(for: status) && !retryUnknownRequests) || status.errorCode == "REQUEST_STATE_INVALID"
            || TranscriptionRecoveryPolicy.needsDiagnostic(state: status.state, errorCode: status.errorCode)
    }

    /// A rejected preflight has no completed stages, so it restarts at download.
    /// Error/current-stage hints cannot skip a missing or unfinished predecessor.
    static func retryStage(for status: JobRestartSnapshot, retryUnknownRequests: Bool = false) -> String? {
        guard ["failed", "canceled"].contains(status.state),
              !requestStateBlocksRestart(status, retryUnknownRequests: retryUnknownRequests) else { return nil }
        return orderedStages.first { stage in
            let state = status.stages[stage]
            return state != "done" && state != "skipped"
        }
    }

    /// A finished job may regenerate from the start, but has no failed-step retry.
    /// Unknown outcomes remain blocked unless the caller explicitly carries
    /// confirmation from the dedicated replay/regenerate dialog.
    static func mayRestart(status: JobRestartSnapshot, serviceReady: Bool,
                           operationInProgress: Bool, modalPresented: Bool,
                           retryUnknownRequests: Bool = false) -> Bool {
        serviceReady && !operationInProgress && !modalPresented
            && ["done", "failed", "canceled"].contains(status.state)
            && !requestStateBlocksRestart(status, retryUnknownRequests: retryUnknownRequests)
    }
}
