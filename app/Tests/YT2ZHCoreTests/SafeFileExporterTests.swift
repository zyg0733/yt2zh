import Foundation
import XCTest
@testable import YT2ZHCore

final class SafeFileExporterTests: XCTestCase {
    func testSamePathPreservesSource() throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("original.wav")
        try Data("ORIGINAL".utf8).write(to: source)
        XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: source, overwrite: true))
        XCTAssertEqual(try? Data(contentsOf: source), Data("ORIGINAL".utf8))
    }


    func testNewDestination() throws {
        try withFiles { source, dest, _ in
            try SafeFileExporter().export(source: source, destination: dest)
            XCTAssertEqual(try Data(contentsOf: dest), Data("ORIGINAL".utf8))
            XCTAssertEqual(try Data(contentsOf: source), Data("ORIGINAL".utf8))
        }
    }

    func testExplicitOverwritePublishesCompleteCopy() throws {
        try withFiles { source, dest, _ in
            try Data("OLD".utf8).write(to: dest)
            try SafeFileExporter().export(source: source, destination: dest, overwrite: true)
            XCTAssertEqual(try Data(contentsOf: dest), Data("ORIGINAL".utf8))
            XCTAssertEqual(try Data(contentsOf: source), Data("ORIGINAL".utf8))
        }
    }

    func testOverwriteForbiddenByDefault() throws {
        try withFiles { source, dest, _ in
            try Data("OLD".utf8).write(to: dest)
            XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: dest))
            XCTAssertEqual(try Data(contentsOf: dest), Data("OLD".utf8))
        }
    }

    func testNormalizedSamePath() throws {
        try withFiles { source, _, root in
            let alias = root.appendingPathComponent("child/../original.wav")
            XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: alias, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: source), Data("ORIGINAL".utf8))
        }
    }

    func testHardLinkToSourceIsRejected() throws {
        try withFiles { source, dest, _ in
            try FileManager.default.linkItem(at: source, to: dest)
            XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: source), Data("ORIGINAL".utf8))
            XCTAssertEqual(try Data(contentsOf: dest), Data("ORIGINAL".utf8))
        }
    }

    func testDestinationSymlinkIsRejected() throws {
        try withFiles { source, dest, root in
            let unrelated = root.appendingPathComponent("unrelated")
            try Data("PRIVATE".utf8).write(to: unrelated)
            try FileManager.default.createSymbolicLink(at: dest, withDestinationURL: unrelated)
            XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: unrelated), Data("PRIVATE".utf8))
            XCTAssertEqual(try FileManager.default.destinationOfSymbolicLink(atPath: dest.path), unrelated.path)
        }
    }

    func testDanglingSymlinkIsRejected() throws {
        try withFiles { source, dest, root in
            let missing = root.appendingPathComponent("does-not-exist")
            try FileManager.default.createSymbolicLink(at: dest, withDestinationURL: missing)
            XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: dest, overwrite: true))
            XCTAssertFalse(FileManager.default.fileExists(atPath: missing.path))
            XCTAssertEqual(try FileManager.default.destinationOfSymbolicLink(atPath: dest.path), missing.path)
        }
    }

    func testParentSymlinkAliasToSourceIsRejected() throws {
        try withFiles { source, _, root in
            let parentAlias = root.appendingPathComponent("parent-alias")
            try FileManager.default.createSymbolicLink(at: parentAlias, withDestinationURL: root)
            XCTAssertThrowsError(try SafeFileExporter().export(source: source,
                destination: parentAlias.appendingPathComponent("original.wav"), overwrite: true))
            XCTAssertEqual(try Data(contentsOf: source), Data("ORIGINAL".utf8))
        }
    }

    func testDirectoryTargetIsNeverDeleted() throws {
        try withFiles { source, dest, _ in
            try FileManager.default.createDirectory(at: dest, withIntermediateDirectories: false)
            let child = dest.appendingPathComponent("important")
            try Data("KEEP".utf8).write(to: child)
            XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: child), Data("KEEP".utf8))
        }
    }

    func testCopyFailureKeepsExistingTargetAndCleansStaging() throws {
        try withFiles { source, dest, root in
            try Data("OLD".utf8).write(to: dest)
            let exporter = SafeFileExporter(copy: { _, temp in
                try Data("PARTIAL".utf8).write(to: temp)
                throw POSIXError(.ENOSPC)
            })
            XCTAssertThrowsError(try exporter.export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: dest), Data("OLD".utf8))
            XCTAssertEqual(try Data(contentsOf: source), Data("ORIGINAL".utf8))
            try assertNoStaging(root)
        }
    }

    func testPublishFailureKeepsExistingTargetAndCleansStaging() throws {
        try withFiles { source, dest, root in
            try Data("OLD".utf8).write(to: dest)
            let exporter = SafeFileExporter(publish: { _, _, _ in throw POSIXError(.EACCES) })
            XCTAssertThrowsError(try exporter.export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: dest), Data("OLD".utf8))
            XCTAssertEqual(try Data(contentsOf: source), Data("ORIGINAL".utf8))
            try assertNoStaging(root)
        }
    }

    func testIncompleteCopyDoesNotPublish() throws {
        try withFiles { source, dest, root in
            try Data("OLD".utf8).write(to: dest)
            let exporter = SafeFileExporter(copy: { _, temp in try Data("P".utf8).write(to: temp) })
            XCTAssertThrowsError(try exporter.export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: dest), Data("OLD".utf8))
            try assertNoStaging(root)
        }
    }

    func testSourceChangesDuringCopy() throws {
        try withFiles { source, dest, root in
            try Data("OLD".utf8).write(to: dest)
            let exporter = SafeFileExporter(copy: { src, temp in
                try FileManager.default.copyItem(at: src, to: temp)
                try Data("EXTERNAL EDIT".utf8).write(to: src, options: .atomic)
            })
            XCTAssertThrowsError(try exporter.export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: dest), Data("OLD".utf8))
            XCTAssertEqual(try Data(contentsOf: source), Data("EXTERNAL EDIT".utf8))
            try assertNoStaging(root)
        }
    }

    func testTargetChangesDuringCopy() throws {
        try withFiles { source, dest, root in
            try Data("OLD".utf8).write(to: dest)
            let exporter = SafeFileExporter(copy: { src, temp in
                try FileManager.default.copyItem(at: src, to: temp)
                try Data("EXTERNAL EDIT".utf8).write(to: dest, options: .atomic)
            })
            XCTAssertThrowsError(try exporter.export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: dest), Data("EXTERNAL EDIT".utf8))
            try assertNoStaging(root)
        }
    }

    func testTargetAppearsDuringCopy() throws {
        try withFiles { source, dest, root in
            let exporter = SafeFileExporter(copy: { src, temp in
                try FileManager.default.copyItem(at: src, to: temp)
                try Data("NEW EXTERNAL FILE".utf8).write(to: dest)
            })
            XCTAssertThrowsError(try exporter.export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: dest), Data("NEW EXTERNAL FILE".utf8))
            try assertNoStaging(root)
        }
    }

    func testMissingSourcePreservesTarget() throws {
        try withFiles { source, dest, _ in
            try Data("OLD".utf8).write(to: dest)
            try FileManager.default.removeItem(at: source)
            XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: dest, overwrite: true))
            XCTAssertEqual(try Data(contentsOf: dest), Data("OLD".utf8))
        }
    }

    func testUnicodeFileNameAndCleanup() throws {
        try withFiles { source, _, root in
            let dest = root.appendingPathComponent("中文 配音 ' # 100%.wav")
            try SafeFileExporter().export(source: source, destination: dest)
            XCTAssertEqual(try Data(contentsOf: dest), Data("ORIGINAL".utf8))
            try assertNoStaging(root)
        }
    }

    func testNonFileURLIsRejected() throws {
        try withFiles { source, _, _ in
            XCTAssertThrowsError(try SafeFileExporter().export(source: source, destination: URL(string: "https://example.invalid/output")!))
            XCTAssertEqual(try Data(contentsOf: source), Data("ORIGINAL".utf8))
        }
    }

    private func withFiles(_ body: (URL, URL, URL) throws -> Void) throws {
        let root = try sandbox(); defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("original.wav")
        try Data("ORIGINAL".utf8).write(to: source)
        try body(source, root.appendingPathComponent("output.wav"), root)
    }

    private func assertNoStaging(_ root: URL, file: StaticString = #filePath, line: UInt = #line) throws {
        let names = try FileManager.default.contentsOfDirectory(atPath: root.path)
        XCTAssertFalse(names.contains { $0.hasPrefix(".yt2zh-export-") }, file: file, line: line)
    }

    private func sandbox() throws -> URL {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("yt2zh-unit-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        return root
    }
}
