import Foundation

/// SSE framing must retain blank lines; Foundation AsyncBytes.lines may omit
/// them. Bound UTF-8 lines and complete event payloads before JSON decoding.
struct ServerEventBuffer: Sendable {
    enum FrameError: Error { case eventTooLarge }
    private var lines: SidecarLineBuffer
    private let maxEventBytes: Int
    private var dataLines: [String] = []
    private var size = 0

    init(maxLineBytes: Int = 256 * 1024, maxEventBytes: Int = 512 * 1024) {
        lines = SidecarLineBuffer(maxLineBytes: maxLineBytes)
        self.maxEventBytes = maxEventBytes
    }
    mutating func append(_ bytes: Data) throws -> [String] {
        let input = try lines.append(bytes)
        return try consume(input)
    }
    mutating func finish() throws -> [String] {
        let input = try lines.finish()
        var result = try consume(input)
        if let payload = flush() { result.append(payload) }
        return result
    }
    private mutating func flush() -> String? {
        guard !dataLines.isEmpty else { return nil }
        defer { dataLines.removeAll(keepingCapacity: true); size = 0 }
        return dataLines.joined(separator: "\n")
    }
    private mutating func consume(_ input: [String]) throws -> [String] {
        var result: [String] = []
        for line in input {
            if line.isEmpty {
                if let payload = flush() { result.append(payload) }
            } else if line.hasPrefix("data:") {
                var value = line.dropFirst(5)
                if value.hasPrefix(" ") { value = value.dropFirst() }
                let extra = value.utf8.count + (dataLines.isEmpty ? 0 : 1)
                guard extra <= maxEventBytes - size else { throw FrameError.eventTooLarge }
                size += extra; dataLines.append(String(value))
            }
        }
        return result
    }
}
