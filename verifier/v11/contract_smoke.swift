import Foundation

@main
struct ContractSmoke {
    static func main() throws {
        let url = URL(fileURLWithPath: CommandLine.arguments[1])
        let fixtures = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as! [String: Any]
        func decode<T: Decodable>(_ name: String, _ type: T.Type) throws -> T {
            try JSONDecoder().decode(type, from: JSONSerialization.data(withJSONObject: fixtures[name]!))
        }
        let normal = try decode("normal_options", JobOptions.self)
        precondition(normal.priority == .normal && !normal.reviewBeforeTTS && !normal.reviewBeforeTranslate)
        let new = try decode("high_options", JobOptions.self)
        precondition(new.priority == .high && new.reviewBeforeTTS && new.reviewBeforeTranslate)
        let sourceWaiting = try decode("source_waiting_status", JobStatus.self)
        precondition(sourceWaiting.state == .awaitingReview && sourceWaiting.reviewCheckpointKind == .source)
        precondition(sourceWaiting.sourceReviewCheckpoint?.token == String(repeating: "b", count: 64)
            && sourceWaiting.sourceReviewCheckpoint?.sourceRevision == String(repeating: "c", count: 64)
            && sourceWaiting.sourceReviewCheckpoint?.sourceRevisionNumber == 0
            && sourceWaiting.sourceReviewCheckpoint?.approved == false)
        let waiting = try decode("waiting_status", JobStatus.self)
        precondition(waiting.state == .awaitingReview && waiting.state.isIdle && !waiting.state.isTerminal)
        precondition(waiting.reviewCheckpoint?.revision == String(repeating:"a",count:64)
            && waiting.reviewCheckpoint?.approved == false)
        let encoded = try JSONSerialization.jsonObject(with: JSONEncoder().encode(new)) as! [String: Any]
        precondition(encoded["priority"] as? String == "high")
        precondition(encoded["review_before_translate"] as? Bool == true)
        let outputs = try decode("outputs", JobOutputs.self)
        precondition(outputs.audio == "07_output.wav" && outputs.srtZh == "07_subtitles.zh.srt")
        let metrics = try decode("metrics", JobMetrics.self)
        precondition(metrics.eta.status == "uncalibrated" && !metrics.eta.queueIncluded)
        let capability = try decode("capabilities", RuntimeCapabilities.self)
        precondition(capability.readOnly && capability.operations["unload"]?.advertised == nil)
        let preflight = try decode("preflight", RuntimePreflightResponse.self)
        precondition(preflight.ok && preflight.memoryBudget?.possible == true)
        let unknown = try decode("unknown_memory", RuntimePreflightResponse.self)
        precondition(unknown.memoryBudget?.capacityGB == nil)
        print("PASS: Python API -> Swift decode; v2 four-role config and priority round-trip")
    }
}
