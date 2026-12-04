import Foundation
import XCTest
@testable import YT2ZHCore
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

final class StartupDiagnosticsLogTests: XCTestCase {
    func testExternalCredentialFailureRemainsVisibleWithoutSecretOrPath() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let log = StartupDiagnosticsLog(directory: root.appendingPathComponent("startup"))
        log.record(event: "credentials_check", fields: ["status": "external_credentials_unavailable",
            "message": "synthetic-secret-file-content", "path": "/synthetic/private-credentials"])
        let fields = try XCTUnwrap(try events(log).last?["fields"] as? [String: String])
        XCTAssertEqual(fields, ["status": "external_credentials_unavailable"])
        let snapshot = String(decoding: log.snapshot(), as: UTF8.self)
        XCTAssertFalse(snapshot.contains("synthetic-secret"))
        XCTAssertFalse(snapshot.contains("private-credentials"))
    }

    func testExportContainsCurrentSessionAndVersionWithoutPaths() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let log = StartupDiagnosticsLog(directory: root.appendingPathComponent("startup"), metadata: [
            "app_version": "0.7.0", "build_number": "20261022", "build_configuration": "Release",
        ])
        log.record(event: "app_launch", fields: ["runtime_mode": "bundled"])
        log.record(event: "sidecar_start_failed", fields: ["reason": "timeout", "attempt": "2"])
        XCTAssertEqual(log.persistenceStatus, "persistent")
        let document = try json(log)
        XCTAssertEqual(document["schema_version"] as? Int, 1)
        XCTAssertEqual((document["privacy"] as? [String: Bool])?["automatic_upload"], false)
        let records = try events(log)
        XCTAssertEqual(records.compactMap { $0["event"] as? String }, ["session_started", "app_launch", "sidecar_start_failed"])
        XCTAssertEqual((records[0]["fields"] as? [String: String])?["app_version"], "0.7.0")
        XCTAssertEqual((records[2]["fields"] as? [String: String])?["attempt"], "2")
        XCTAssertFalse(String(decoding: log.snapshot(), as: UTF8.self).contains(root.path))
    }

    func testRestartExportsPreviousFailuresAndKeepsThreeSessions() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let directory = root.appendingPathComponent("startup")
        for index in 1...5 {
            let log = StartupDiagnosticsLog(directory: directory)
            log.record(event: "sidecar_start_failed", fields: ["reason": "spawn_error", "attempt": String(index)])
            XCTAssertEqual(log.persistenceStatus, "persistent")
        }
        let log = StartupDiagnosticsLog(directory: directory)
        let sessions = try XCTUnwrap(try json(log)["sessions"] as? [[String: Any]])
        XCTAssertEqual(sessions.count, 3)
        let previousAttempts = sessions.dropLast().flatMap { ($0["events"] as? [[String: Any]]) ?? [] }
            .compactMap { ($0["fields"] as? [String: String])?["attempt"] }
        XCTAssertEqual(previousAttempts, ["4", "5"])
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: directory.path).count, 3)
    }

    func testEveryStoredFileAndDedicatedDirectoryArePrivate() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let directory = root.appendingPathComponent("nested/startup")
        let log = StartupDiagnosticsLog(directory: directory)
        XCTAssertEqual(log.persistenceStatus, "persistent")
        XCTAssertEqual(try permissions(directory), 0o700)
        let files = try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
        XCTAssertEqual(files.count, 1)
        XCTAssertEqual(try permissions(files[0]), 0o600)
    }

    func testUnknownEventsFieldsAndArbitraryErrorTextNeverCrossBoundary() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let secret = "sk-" + "secret-user-content-4dff61"
        let directory = root.appendingPathComponent("startup")
        let log = StartupDiagnosticsLog(directory: directory, metadata: [
            "api_key": secret, "app_version": secret, "build_number": "https://secret.invalid/key",
        ])
        log.record(event: secret, fields: ["message": secret])
        log.record(event: "sidecar_start_failed", fields: [
            "reason": secret, "message": secret, "phase": "https://secret.invalid/key",
            "module": secret, "error_type": "UserSecretError", "error_code": "13 " + secret,
            "runtime_mode": "/Users/private-name/media.mp4", "status": "fail", "attempt": "1",
        ])
        log.recordProcessOutput("ERROR: request https://secret.invalid/key?token=\(secret)", stream: "stderr")
        log.recordProcessOutput("  File \"/Users/private-name/\(secret).py\", line 12, in private_function", stream: "stderr")
        log.recordProcessOutput("ValueError: \(secret) /Users/private-name/media.mp4", stream: "stderr")
        log.recordProcessOutput("ModuleNotFoundError: No module named '\(secret)'", stream: "stderr")
        let export = String(decoding: log.snapshot(), as: UTF8.self)
        for forbidden in [secret, "secret.invalid", "private-name", "private_function", "UserSecretError", "api_key"] {
            XCTAssertFalse(export.contains(forbidden), forbidden)
        }
        let files = try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
        let disk = String(decoding: try Data(contentsOf: files[0]), as: UTF8.self)
        XCTAssertFalse(disk.contains(secret))
        XCTAssertFalse(disk.contains("private-name"))
        let fields = try events(log).compactMap { $0["fields"] as? [String: String] }
        XCTAssertTrue(fields.contains { $0["error_type"] == "ValueError" })
        XCTAssertEqual(try json(log)["discarded_process_lines"] as? Int, 2)
    }

    func testTracebacksAndKnownPackagesAreClassifiedWithoutProse() throws {
        let log = StartupDiagnosticsLog(directory: nil)
        log.recordProcessOutput("Traceback (most recent call last):", stream: "stderr")
        log.recordProcessOutput("ModuleNotFoundError: No module named 'uvicorn.main'", stream: "stderr")
        log.recordProcessOutput("ImportError: cannot import name 'SECRET' from 'fastapi.routing' (/Users/name/private.py)", stream: "stderr")
        log.recordProcessOutput("PermissionError: [Errno 13] SECRET /Users/name/private.py", stream: "stderr")
        log.recordProcessOutput("INFO:     Application startup complete.", stream: "stdout")
        log.recordProcessOutput("SECRET", stream: "arbitrary-stream")
        let fields = try events(log).compactMap { $0["fields"] as? [String: String] }
        XCTAssertTrue(fields.contains { $0["classification"] == "python_traceback" })
        XCTAssertTrue(fields.contains { $0["module"] == "uvicorn" && $0["error_type"] == "ModuleNotFoundError" })
        XCTAssertTrue(fields.contains { $0["module"] == "fastapi" && $0["error_type"] == "ImportError" })
        XCTAssertTrue(fields.contains { $0["error_code"] == "13" && $0["error_type"] == "PermissionError" })
        XCTAssertTrue(fields.contains { $0["classification"] == "application_startup_complete" })
        XCTAssertFalse(String(decoding: log.snapshot(), as: UTF8.self).contains("SECRET"))
        XCTAssertEqual(try events(log).count, 6)
    }

    func testPerSessionLimitIsBoundedAndMarkerSurvivesRestart() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let directory = root.appendingPathComponent("startup")
        do {
            let log = StartupDiagnosticsLog(directory: directory)
            for _ in 0..<4_000 { log.recordProcessOutput("RuntimeError: arbitrary private response", stream: "stderr") }
            let files = try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            XCTAssertLessThanOrEqual(try Data(contentsOf: files[0]).count, StartupDiagnosticsLog.maximumSessionBytes)
            XCTAssertEqual(try events(log).filter { $0["event"] as? String == "log_limit_reached" }.count, 1)
        }
        let restarted = StartupDiagnosticsLog(directory: directory)
        let sessions = try XCTUnwrap(try json(restarted)["sessions"] as? [[String: Any]])
        XCTAssertEqual(sessions.count, 2)
        XCTAssertEqual((sessions[0]["events"] as? [[String: Any]])?.last?["event"] as? String, "log_limit_reached")
    }

    func testUnavailableDirectoryFallsBackToExportableMemory() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let occupied = root.appendingPathComponent("regular-file")
        try Data("KEEP".utf8).write(to: occupied)
        let log = StartupDiagnosticsLog(directory: occupied.appendingPathComponent("startup"))
        log.record(event: "sidecar_start_failed", fields: ["reason": "runtime_unavailable"])
        XCTAssertEqual(log.persistenceStatus, "memory_only_unavailable")
        XCTAssertEqual(try events(log).last?["event"] as? String, "sidecar_start_failed")
        XCTAssertEqual(try Data(contentsOf: occupied), Data("KEEP".utf8))
        let disabled = StartupDiagnosticsLog(directory: nil)
        XCTAssertEqual(disabled.persistenceStatus, "memory_only_disabled")
        XCTAssertFalse(disabled.snapshot().isEmpty)
    }

    func testTenThousandUnknownLinesCannotConsumeFailureBudget() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let directory = root.appendingPathComponent("startup")
        let log = StartupDiagnosticsLog(directory: directory)
        for _ in 0..<10_000 {
            log.recordProcessOutput("INFO request https://private.invalid/token=SECRET /Users/private-name/media.mp4", stream: "stderr")
        }
        log.record(event: "sidecar_start_failed", fields: ["phase": "runtime", "reason": "runtime_unavailable", "attempt": "2"])
        XCTAssertEqual(try json(log)["discarded_process_lines"] as? Int, 10_000)
        XCTAssertEqual(try events(log).count, 2)
        XCTAssertEqual(try events(log).last?["event"] as? String, "sidecar_start_failed")
        let files = try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
        XCTAssertLessThan(try Data(contentsOf: files[0]).count, 1_024)
        XCTAssertFalse(String(decoding: log.snapshot(), as: UTF8.self).contains("SECRET"))
    }

    func testConcurrentRecordsAndSnapshotsRemainCompleteAndOrdered() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let log = StartupDiagnosticsLog(directory: root.appendingPathComponent("startup"))
        DispatchQueue.concurrentPerform(iterations: 300) { index in
            log.record(event: "sidecar_health_check", fields: ["attempt": String(index), "status": "pass"])
            _ = log.snapshot()
        }
        let records = try events(log)
        XCTAssertEqual(records.count, 301)
        XCTAssertEqual(records.compactMap { $0["sequence"] as? Int }, Array(0...300))
        XCTAssertEqual(Set(records.compactMap { ($0["fields"] as? [String: String])?["attempt"] }).count, 300)
    }

    func testDirectorySymlinkAndAncestorSymlinkAreRejected() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let real = root.appendingPathComponent("real")
        try FileManager.default.createDirectory(at: real, withIntermediateDirectories: false)
        let alias = root.appendingPathComponent("alias")
        try FileManager.default.createSymbolicLink(at: alias, withDestinationURL: real)
        let direct = StartupDiagnosticsLog(directory: alias)
        let nested = StartupDiagnosticsLog(directory: alias.appendingPathComponent("startup"))
        XCTAssertEqual(direct.persistenceStatus, "memory_only_unavailable")
        XCTAssertEqual(nested.persistenceStatus, "memory_only_unavailable")
        XCTAssertTrue(try FileManager.default.contentsOfDirectory(atPath: real.path).isEmpty)
    }

    func testSymlinkHardlinkAndUnrelatedHistoryFilesAreUntouched() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let directory = root.appendingPathComponent("startup")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        let outside = root.appendingPathComponent("private.txt")
        try Data("PRIVATE-UNRELATED-CONTENT".utf8).write(to: outside)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: outside.path)
        let symlink = directory.appendingPathComponent("startup-00000000-0000-0000-0000-000000000001.jsonl")
        let hardlink = directory.appendingPathComponent("startup-00000000-0000-0000-0000-000000000002.jsonl")
        try FileManager.default.createSymbolicLink(at: symlink, withDestinationURL: outside)
        try FileManager.default.linkItem(at: outside, to: hardlink)
        let unrelated = directory.appendingPathComponent("user-notes.txt")
        try Data("KEEP-NOTES".utf8).write(to: unrelated)
        for _ in 0..<5 { _ = StartupDiagnosticsLog(directory: directory) }
        let log = StartupDiagnosticsLog(directory: directory)
        XCTAssertFalse(String(decoding: log.snapshot(), as: UTF8.self).contains("PRIVATE-UNRELATED-CONTENT"))
        XCTAssertEqual(try Data(contentsOf: outside), Data("PRIVATE-UNRELATED-CONTENT".utf8))
        XCTAssertEqual(try FileManager.default.destinationOfSymbolicLink(atPath: symlink.path), outside.path)
        XCTAssertTrue(FileManager.default.fileExists(atPath: hardlink.path))
        XCTAssertEqual(try Data(contentsOf: unrelated), Data("KEEP-NOTES".utf8))
    }

    func testModifiedHistoricalRecordIsRevalidatedBeforeExport() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let directory = root.appendingPathComponent("startup")
        do { _ = StartupDiagnosticsLog(directory: directory) }
        let history = try XCTUnwrap(try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil).first)
        let forged = #"{"event":"sidecar_start_failed","timestamp":"2026-10-22T00:00:00Z","sequence":1,"fields":{"reason":"timeout","message":"PRIVATE-SECRET","phase":"/Users/private-name"},"raw":"PRIVATE-SECRET"}"#
        let unknown = #"{"event":"PRIVATE-SECRET","timestamp":"2026-10-22T00:00:00Z","sequence":2,"fields":{}}"#
        let malformed = #"{"event":"sidecar_start_failed","timestamp":"PRIVATE-SECRET","sequence":3,"fields":{}}"#
        try Data((forged + "\n" + unknown + "\n" + malformed + "\n").utf8).write(to: history)
        let restarted = StartupDiagnosticsLog(directory: directory)
        let text = String(decoding: restarted.snapshot(), as: UTF8.self)
        XCTAssertFalse(text.contains("PRIVATE-SECRET"))
        XCTAssertFalse(text.contains("private-name"))
        let sessions = try XCTUnwrap(try json(restarted)["sessions"] as? [[String: Any]])
        let historical = try XCTUnwrap(sessions.first?["events"] as? [[String: Any]])
        XCTAssertEqual(historical.count, 1)
        XCTAssertEqual(historical[0]["fields"] as? [String: String], ["reason": "timeout"])
    }

    func testLinkingOpenLogStopsPersistenceAndKeepsMemoryExport() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let directory = root.appendingPathComponent("startup")
        let log = StartupDiagnosticsLog(directory: directory)
        let file = try XCTUnwrap(try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil).first)
        let before = try Data(contentsOf: file)
        try FileManager.default.linkItem(at: file, to: root.appendingPathComponent("external-link"))
        log.record(event: "sidecar_start_failed", fields: ["reason": "timeout"])
        XCTAssertEqual(log.persistenceStatus, "memory_only_write_failed")
        XCTAssertEqual(try Data(contentsOf: file), before)
        XCTAssertEqual(try events(log).last?["event"] as? String, "sidecar_start_failed")
    }

    func testIntegerAndVersionValidationRejectsCoercionAndUnboundedValues() throws {
        let log = StartupDiagnosticsLog(directory: nil, metadata: ["app_version": "0.7.0-dev", "build_number": "1"])
        log.record(event: "sidecar_terminated", fields: ["exit_code": "-15", "signal": "15", "duration_ms": "300"])
        log.record(event: "sidecar_start_failed", fields: ["attempt": "01", "error_code": "1.5", "exit_code": "9999",
                                                            "duration_ms": "99999999999", "source_identity": String(repeating: "x", count: 64)])
        let records = try events(log)
        XCTAssertEqual((records[1]["fields"] as? [String: String])?["exit_code"], "-15")
        XCTAssertEqual(records[2]["fields"] as? [String: String], [:])
    }

    private func json(_ log: StartupDiagnosticsLog) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: log.snapshot()) as? [String: Any])
    }
    private func events(_ log: StartupDiagnosticsLog) throws -> [[String: Any]] {
        let sessions = try XCTUnwrap(try json(log)["sessions"] as? [[String: Any]])
        return try XCTUnwrap(sessions.last?["events"] as? [[String: Any]])
    }
    private func permissions(_ url: URL) throws -> Int {
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        return try XCTUnwrap((attributes[.posixPermissions] as? NSNumber)?.intValue) & 0o777
    }
    private func sandbox() throws -> URL {
        let temporary = FileManager.default.temporaryDirectory.path
        let canonical = try XCTUnwrap(temporary.withCString { realpath($0, nil) })
        defer { free(canonical) }
        let root = URL(fileURLWithPath: String(cString: canonical), isDirectory: true)
            .appendingPathComponent("yt2zh-startup-log-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        return root
    }
}
