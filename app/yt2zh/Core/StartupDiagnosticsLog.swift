import Foundation
import CoreFoundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

/// Local, bounded startup diagnostics. Callers supply a dedicated directory;
/// this type never discovers user data or sends data over the network.
/// Only the fixed vocabulary below can cross the persistence/export boundary.
public final class StartupDiagnosticsLog: @unchecked Sendable {
    public static let maximumSessionBytes = 256 * 1024
    public static let maximumSessions = 3

    private let lock = NSLock()
    private let sessionID = UUID().uuidString.lowercased()
    private var directoryFD: Int32 = -1
    private var fileFD: Int32 = -1
    private var current = Data()
    private var previous: [[String: Any]] = []
    private var sequence = 0
    private var limited = false
    private var discardedProcessLines = 0
    private var status = "memory_only_disabled"

    public init(directory: URL?, metadata: [String: String] = [:]) {
        if let directory {
            status = "memory_only_unavailable"
            directoryFD = Self.openPrivateDirectory(directory)
            if directoryFD >= 0 {
                let histories = Self.loadHistory(directoryFD)
                previous = histories.sessions
                if histories.safeToWrite {
                    let name = "startup-\(sessionID).jsonl"
                    fileFD = name.withCString {
                        openat(directoryFD, $0, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
                    }
                    if fileFD >= 0 {
                        var info = stat()
                        if fstat(fileFD, &info) == 0, Self.isPrivateRegular(info), fchmod(fileFD, 0o600) == 0 {
                            status = "persistent"
                        } else {
                            close(fileFD); fileFD = -1
                        }
                    }
                }
            }
        }
        append(event: "session_started", fields: Self.validatedFields(metadata))
    }

    deinit {
        if fileFD >= 0 { close(fileFD) }
        if directoryFD >= 0 { close(directoryFD) }
    }

    public var persistenceStatus: String {
        lock.lock(); defer { lock.unlock() }
        return status
    }

    public func record(event: String, fields: [String: String] = [:]) {
        guard Self.events.contains(event), event != "session_started", event != "log_limit_reached" else { return }
        lock.lock(); defer { lock.unlock() }
        append(event: event, fields: Self.validatedFields(fields))
    }

    /// Raw output is classified in memory and immediately discarded. In
    /// particular traceback source lines, paths, URLs and error prose are never
    /// recorded, including when they resemble a supported event or JSON object.
    public func recordProcessOutput(_ line: String, stream: String) {
        guard ["stdout", "stderr"].contains(stream) else { return }
        let sample = String(line.prefix(16_384)).trimmingCharacters(in: .whitespacesAndNewlines)
        var fields = ["stream": stream, "classification": "unclassified", "count": "1"]
        if sample == "Traceback (most recent call last):" {
            fields["classification"] = "python_traceback"
        } else {
            for type in Self.errorTypes.sorted(by: { $0.count > $1.count }) where sample.hasPrefix(type + ":") {
                fields["classification"] = "python_exception"
                fields["error_type"] = type
                if let module = Self.module(from: sample) { fields["module"] = module }
                if let code = Self.match(#"\[Errno (-?[0-9]{1,5})\]"#, in: sample) { fields["error_code"] = code }
                break
            }
        }
        // Exact fixed messages only: HTTP request lines and server addresses
        // intentionally remain unclassified and contribute a count only.
        if ["INFO:     Application startup complete.", "Application startup complete."].contains(sample) {
            fields["classification"] = "application_startup_complete"
        } else if ["INFO:     Application shutdown complete.", "Application shutdown complete."].contains(sample) {
            fields["classification"] = "application_shutdown_complete"
        }
        if fields["classification"] == "unclassified" {
            // Normal server request lines can contain URLs and can be very
            // numerous. A saturated count cannot exhaust the failure budget.
            lock.lock(); defer { lock.unlock() }
            discardedProcessLines = min(1_000_000, discardedProcessLines + 1)
            return
        }
        record(event: "process_output", fields: fields)
    }

    /// A self-contained JSON document containing current and up to two previous
    /// sessions. Previously persisted input is parsed and revalidated, never
    /// copied verbatim into an export.
    public func snapshot() -> Data {
        lock.lock(); defer { lock.unlock() }
        let active: [String: Any] = ["session_id": sessionID, "events": Self.decodeRecords(current)]
        let document: [String: Any] = [
            "schema_version": 1,
            "persistence_status": status,
            "privacy": ["automatic_upload": false, "structured_events_only": true],
            "maximum_session_bytes": Self.maximumSessionBytes,
            "maximum_sessions": Self.maximumSessions,
            "discarded_process_lines": discardedProcessLines,
            "sessions": previous + [active],
        ]
        return (try? JSONSerialization.data(withJSONObject: document, options: [.sortedKeys])) ?? Data()
    }

    private func append(event: String, fields: [String: String]) {
        guard !limited else { return }
        let now = ISO8601DateFormatter().string(from: Date())
        var record: [String: Any] = ["event": event, "fields": fields, "sequence": sequence, "timestamp": now]
        guard var encoded = try? JSONSerialization.data(withJSONObject: record, options: [.sortedKeys]) else { return }
        encoded.append(0x0A)
        // Reserve enough room for one explicit truncation marker.
        if current.count + encoded.count > Self.maximumSessionBytes - 512 {
            limited = true
            record = ["event": "log_limit_reached", "fields": [:] as [String: String],
                      "sequence": sequence, "timestamp": now]
            guard var marker = try? JSONSerialization.data(withJSONObject: record, options: [.sortedKeys]) else { return }
            marker.append(0x0A)
            persist(marker, synchronize: true)
            return
        }
        sequence += 1
        persist(encoded, synchronize: event == "session_started" || event.hasSuffix("failed") || event == "app_terminate")
    }

    private func persist(_ data: Data, synchronize: Bool) {
        current.append(data)
        guard fileFD >= 0 else { return }
        var info = stat()
        guard fstat(fileFD, &info) == 0, Self.isPrivateRegular(info), (info.st_mode & 0o777) == 0o600 else {
            persistenceFailed(); return
        }
        let complete = data.withUnsafeBytes { buffer -> Bool in
            guard let base = buffer.baseAddress else { return true }
            var written = 0
            while written < buffer.count {
                let count = write(fileFD, base.advanced(by: written), buffer.count - written)
                if count < 0 && errno == EINTR { continue }
                if count <= 0 { return false }
                written += count
            }
            return true
        }
        if !complete || (synchronize && fsync(fileFD) != 0) { persistenceFailed() }
    }

    private func persistenceFailed() {
        if fileFD >= 0 { close(fileFD); fileFD = -1 }
        status = "memory_only_write_failed"
    }

    private static let events: Set<String> = [
        "session_started", "app_launch", "app_terminate", "credentials_check", "runtime_check",
        "sidecar_start_requested", "sidecar_process_started", "sidecar_spawn_failed", "sidecar_ready",
        "sidecar_handshake_received", "sidecar_handshake_failed", "sidecar_retry_scheduled", "sidecar_pipe_failed",
        "sidecar_health_check", "sidecar_start_failed", "sidecar_terminated", "sidecar_stop_requested", "sidecar_stopped",
        "startup_export_requested", "process_output", "log_limit_reached",
    ]
    private static let errorTypes: Set<String> = [
        "ModuleNotFoundError", "ImportError", "OSError", "PermissionError", "FileNotFoundError",
        "RuntimeError", "ValueError", "TypeError", "AttributeError", "KeyError", "AssertionError",
        "SyntaxError", "IndentationError", "MemoryError", "TimeoutError", "ConnectionError",
        "UnicodeDecodeError", "SystemExit", "KeyboardInterrupt", "NSError", "POSIXError", "CocoaError",
    ]
    private static let modules: Set<String> = [
        "yt2zh", "uvicorn", "fastapi", "starlette", "pydantic", "pydantic_core", "numpy", "httpx",
        "httpcore", "anyio", "ssl", "sqlite3", "certifi", "psutil", "soundfile", "webrtcvad",
        "mlx", "librosa", "torch", "tokenizers", "transformers", "cryptography", "python",
    ]
    private static let vocabularies: [String: Set<String>] = [
        "phase": ["runtime", "credentials", "test_session", "spawn", "stdout", "stderr", "handshake", "health", "shutdown"],
        "component": ["app", "sidecar", "python", "runtime", "credentials", "pipe", "health"],
        "reason": ["runtime_unavailable", "credentials_unavailable", "test_session_invalid", "spawn_error",
                   "invalid_handshake", "eof_before_handshake", "line_read_failed", "reader_setup_failed", "timeout",
                   "unexpected_exit", "user_retry", "configuration_restart", "app_exit", "failed"],
        "status": ["starting", "running", "restarting", "failed", "stopped", "pass", "fail", "external_credentials_unavailable"],
        "stream": ["stdout", "stderr"],
        "classification": ["unclassified", "python_traceback", "python_exception", "application_startup_complete", "application_shutdown_complete"],
        "runtime_mode": ["bundled", "development"],
        "build_configuration": ["Debug", "Release"],
        "platform": ["macOS", "Linux"],
        "architecture": ["arm64", "x86_64"],
    ]
    private static let integerRanges: [String: ClosedRange<Int>] = [
        "exit_code": -128...255, "signal": 0...128, "attempt": 0...100_000,
        "http_status": 100...599, "duration_ms": 0...86_400_000,
        "error_code": -99_999...99_999, "count": 0...1_000_000,
    ]

    private static func validatedFields(_ values: [String: String]) -> [String: String] {
        var accepted: [String: String] = [:]
        for (key, value) in values {
            guard value.utf8.count <= 80 else { continue }
            if let allowed = vocabularies[key], allowed.contains(value) { accepted[key] = value }
            else if let range = integerRanges[key], let number = Int(value), range.contains(number), String(number) == value { accepted[key] = value }
            else if key == "error_type", errorTypes.contains(value) { accepted[key] = value }
            else if key == "module", modules.contains(value) { accepted[key] = value }
            else if key == "app_version", matches(#"^[0-9]{1,4}(\.[0-9]{1,4}){0,3}(-(dev|beta|rc)[0-9]{0,3})?$"#, value) { accepted[key] = value }
            else if key == "build_number", matches(#"^[0-9]{1,12}$"#, value) { accepted[key] = value }
            else if key == "source_identity", matches(#"^[a-f0-9]{64}$"#, value) { accepted[key] = value }
        }
        return accepted
    }

    private static func module(from text: String) -> String? {
        guard let name = match(#"(?:No module named |from )['\"]([A-Za-z_][A-Za-z0-9_.]{0,100})['\"]"#, in: text),
              let root = name.split(separator: ".").first.map(String.init), modules.contains(root) else { return nil }
        return root
    }
    private static func matches(_ pattern: String, _ text: String) -> Bool {
        text.range(of: pattern, options: .regularExpression) != nil
    }
    private static func match(_ pattern: String, in text: String) -> String? {
        guard let expression = try? NSRegularExpression(pattern: pattern),
              let result = expression.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)),
              result.numberOfRanges > 1, let range = Range(result.range(at: 1), in: text) else { return nil }
        return String(text[range])
    }

    private static func isPrivateRegular(_ info: stat) -> Bool {
        (info.st_mode & S_IFMT) == S_IFREG && info.st_uid == geteuid() && info.st_nlink == 1
    }

    /// Walk with directory descriptors so symlinks in every path component are
    /// rejected. Only the dedicated final directory has permissions tightened.
    private static func openPrivateDirectory(_ url: URL) -> Int32 {
        guard url.isFileURL, url.path.hasPrefix("/"), !url.path.contains("\0") else { return -1 }
        let components = url.path.split(separator: "/").map(String.init)
        guard !components.isEmpty, !components.contains(".."), !components.contains(".") else { return -1 }
        var descriptor = open("/", O_RDONLY | O_DIRECTORY | O_CLOEXEC)
        guard descriptor >= 0 else { return -1 }
        for component in components {
            var next = component.withCString { openat(descriptor, $0, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC) }
            if next < 0 && errno == ENOENT {
                let made = component.withCString { mkdirat(descriptor, $0, 0o700) }
                if made == 0 || errno == EEXIST {
                    next = component.withCString { openat(descriptor, $0, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC) }
                }
            }
            close(descriptor)
            guard next >= 0 else { return -1 }
            descriptor = next
        }
        var info = stat()
        guard fstat(descriptor, &info) == 0, info.st_uid == geteuid(),
              (info.st_mode & S_IFMT) == S_IFDIR, fchmod(descriptor, 0o700) == 0 else { close(descriptor); return -1 }
        return descriptor
    }

    private static func loadHistory(_ descriptor: Int32) -> (sessions: [[String: Any]], safeToWrite: Bool) {
        let duplicate = dup(descriptor)
        guard duplicate >= 0, let directory = fdopendir(duplicate) else {
            if duplicate >= 0 { close(duplicate) }; return ([], false)
        }
        defer { closedir(directory) }
        var candidates: [(String, Double)] = []
        var visited = 0
        while let entry = readdir(directory) {
            visited += 1
            guard visited <= 4096 else { return ([], false) }
            let name = withUnsafePointer(to: &entry.pointee.d_name) { pointer in
                pointer.withMemoryRebound(to: CChar.self, capacity: MemoryLayout.size(ofValue: entry.pointee.d_name)) { String(cString: $0) }
            }
            guard matches(#"^startup-[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}\.jsonl$"#, name) else { continue }
            let input = name.withCString { openat(descriptor, $0, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC) }
            guard input >= 0 else { continue }
            var info = stat()
            guard fstat(input, &info) == 0, isPrivateRegular(info), (info.st_mode & 0o777) == 0o600,
                  info.st_size >= 0, info.st_size <= maximumSessionBytes else { close(input); continue }
            close(input)
            #if canImport(Darwin)
            let modified = Double(info.st_mtimespec.tv_sec) + Double(info.st_mtimespec.tv_nsec) / 1_000_000_000
            #else
            let modified = Double(info.st_mtim.tv_sec) + Double(info.st_mtim.tv_nsec) / 1_000_000_000
            #endif
            candidates.append((name, modified))
        }
        candidates.sort { $0.1 == $1.1 ? $0.0 < $1.0 : $0.1 < $1.1 }
        let retained = Array(candidates.suffix(maximumSessions - 1))
        for old in candidates.dropLast(maximumSessions - 1) {
            // No recursive removal and no following links: only our strict
            // session filenames, opened above as private, single-link files.
            old.0.withCString { _ = unlinkat(descriptor, $0, 0) }
        }
        let sessions: [[String: Any]] = retained.compactMap { item in
            let input = item.0.withCString { openat(descriptor, $0, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC) }
            guard input >= 0 else { return nil }
            defer { close(input) }
            var info = stat()
            guard fstat(input, &info) == 0, isPrivateRegular(info), (info.st_mode & 0o777) == 0o600,
                  info.st_size >= 0, info.st_size <= maximumSessionBytes else { return nil }
            var bytes = Data(count: Int(info.st_size))
            let count = bytes.withUnsafeMutableBytes { buffer in read(input, buffer.baseAddress, buffer.count) }
            guard count == bytes.count else { return nil }
            return ["session_id": String(item.0.dropFirst(8).dropLast(6)), "events": decodeRecords(bytes)]
        }
        return (sessions, true)
    }

    private static func decodeRecords(_ data: Data) -> [[String: Any]] {
        var records: [[String: Any]] = []
        for line in data.split(separator: 0x0A) {
            guard line.count <= 4096,
                  let item = try? JSONSerialization.jsonObject(with: Data(line)) as? [String: Any],
                  let event = item["event"] as? String, events.contains(event),
                  let rawFields = item["fields"] as? [String: String],
                  let sequence = item["sequence"] as? NSNumber, CFGetTypeID(sequence) != CFBooleanGetTypeID(),
                  sequence.doubleValue >= 0, sequence.doubleValue <= 1_000_000,
                  sequence.doubleValue.rounded() == sequence.doubleValue,
                  let timestamp = item["timestamp"] as? String,
                  matches(#"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"#, timestamp) else { continue }
            records.append(["event": event, "fields": validatedFields(rawFields), "sequence": sequence.intValue, "timestamp": timestamp])
        }
        return records
    }
}
