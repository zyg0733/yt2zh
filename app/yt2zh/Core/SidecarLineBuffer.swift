import Foundation

/// A byte-bounded, strict UTF-8 decoder for stdout/stderr pipe chunks.
/// The limit excludes LF and the optional CR in CRLF. A bare CR at EOF is
/// content. At most limit + 1 bytes are held, with the extra byte only a CR
/// waiting for LF. Decode/size failures terminate the stream and discard tail.
struct SidecarLineBuffer: Sendable {
    enum BufferError: Error, Equatable, Sendable {
        case lineTooLong
        case invalidUTF8
        case finished
    }

    private let maxLineBytes: Int
    private var pending = Data()
    private var isFinished = false

    init(maxLineBytes: Int = 256 * 1024) {
        precondition(maxLineBytes >= 0)
        self.maxLineBytes = maxLineBytes
    }

    mutating func append(_ data: Data) throws -> [String] {
        guard !isFinished else { throw BufferError.finished }
        var lines: [String] = []
        do {
            // Process before retaining: even a huge chunk cannot first grow
            // pending past the single-line cap.
            for byte in data {
                if byte == 0x0A {
                    if pending.last == 0x0D { pending.removeLast() }
                    lines.append(try decodePending())
                    pending.removeAll(keepingCapacity: true)
                } else {
                    guard pending.count < maxLineBytes
                            || (pending.count == maxLineBytes && byte == 0x0D) else {
                        throw BufferError.lineTooLong
                    }
                    pending.append(byte)
                }
            }
            return lines
        } catch {
            cancel()
            throw error
        }
    }

    mutating func finish() throws -> [String] {
        guard !isFinished else { return [] }
        isFinished = true
        defer { pending.removeAll(keepingCapacity: false) }
        guard !pending.isEmpty else { return [] }
        guard pending.count <= maxLineBytes else { throw BufferError.lineTooLong }
        return [try decodePending()]
    }

    mutating func cancel() {
        pending.removeAll(keepingCapacity: false)
        isFinished = true
    }

    private func decodePending() throws -> String {
        guard let line = String(data: pending, encoding: .utf8) else {
            throw BufferError.invalidUTF8
        }
        return line
    }
}
