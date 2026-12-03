import Foundation
import XCTest
@testable import YT2ZHCore
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

final class AppPrivateCredentialStoreTests: XCTestCase {
    private let origin = "http://localhost:8000"

    /// Every fixture is exclusively synthetic. Preserve its temporary tree for
    /// diagnosis; never inspect the user's App Support directory or Keychain.
    private func fixture() throws -> (parent: URL, directory: URL, store: AppPrivateCredentialStore) {
        let parent = FileManager.default.temporaryDirectory.appendingPathComponent("yt2zh-private-key-test-" + UUID().uuidString)
        try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: false,
                                               attributes: [.posixPermissions: 0o700])
        let directory = parent.appendingPathComponent("credentials", isDirectory: true)
        return (parent, directory, AppPrivateCredentialStore(directory: directory))
    }

    private func mode(_ url: URL) throws -> mode_t {
        var info = stat()
        guard lstat(url.path, &info) == 0 else { throw CocoaError(.fileReadUnknown) }
        return info.st_mode & mode_t(0o7777)
    }

    private func put(_ data: Data, at path: URL) throws {
        try data.write(to: path)
        XCTAssertEqual(chmod(path.path, mode_t(0o600)), 0)
    }

    private func assertAllRefuse(_ store: AppPrivateCredentialStore, file: StaticString = #filePath, line: UInt = #line) {
        XCTAssertThrowsError(try store.load(service: "omlx", origin: origin), file: file, line: line)
        XCTAssertThrowsError(try store.save("synthetic-replacement", service: "omlx", origin: origin), file: file, line: line)
        XCTAssertThrowsError(try store.delete(service: "omlx"), file: file, line: line)
    }

    func testReadDeleteAndInitializationNeverCreateMissingDirectories() throws {
        let f = try fixture()
        XCTAssertFalse(FileManager.default.fileExists(atPath: f.directory.path))
        XCTAssertNil(try f.store.load(service: "omlx", origin: origin))
        try f.store.delete(service: "omlx")
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: f.parent.path), [])
        let absent = f.parent.appendingPathComponent("missing-parent/credentials")
        let store = AppPrivateCredentialStore(directory: absent)
        XCTAssertNil(try store.load(service: "omlx", origin: origin))
        try store.delete(service: "omlx")
        XCTAssertThrowsError(try store.save("synthetic-key", service: "omlx", origin: origin))
        XCTAssertFalse(FileManager.default.fileExists(atPath: absent.deletingLastPathComponent().path))
    }

    func testSaveCreatesRealPrivateModesAndPersistsAcrossStoreReconstruction() throws {
        let f = try fixture()
        try f.store.save("  synthetic-local-key  ", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        var info = stat()
        XCTAssertEqual(lstat(file.path, &info), 0)
        XCTAssertEqual(info.st_uid, getuid()); XCTAssertEqual(info.st_nlink, 1)
        XCTAssertEqual(try mode(f.directory), mode_t(0o700)); XCTAssertEqual(try mode(file), mode_t(0o600))
        let reconstructed = AppPrivateCredentialStore(directory: f.directory)
        XCTAssertEqual(try reconstructed.load(service: "omlx", origin: origin), "synthetic-local-key")
        let saved = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any])
        XCTAssertEqual(Set(saved.keys), Set(["schema", "service", "origin", "key"]))
        XCTAssertEqual(saved["schema"] as? Int, 1)
        XCTAssertEqual(saved["service"] as? String, "omlx")
        XCTAssertEqual(saved["origin"] as? String, origin)
    }

    func testSaveAtomicallyReplacesInodeAndLeavesOneServiceRecord() throws {
        let f = try fixture()
        try f.store.save("synthetic-old", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        var before = stat(); XCTAssertEqual(lstat(file.path, &before), 0)
        let reader = try FileHandle(forReadingFrom: file)
        defer { try? reader.close() }
        try f.store.save("synthetic-new", service: "omlx", origin: origin)
        var after = stat(); XCTAssertEqual(lstat(file.path, &after), 0)
        XCTAssertNotEqual(before.st_ino, after.st_ino)
        XCTAssertTrue(String(decoding: try reader.readToEnd() ?? Data(), as: UTF8.self).contains("synthetic-old"))
        XCTAssertEqual(try f.store.load(service: "omlx", origin: origin), "synthetic-new")
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: f.directory.path), ["omlx.json"])
        XCTAssertEqual(try mode(file), mode_t(0o600))
    }

    func testServicesAtTheSameOriginNeverShareCredentials() throws {
        let f = try fixture()
        try f.store.save("synthetic-audio", service: "omlx", origin: origin)
        XCTAssertNil(try f.store.load(service: "lmstudio", origin: origin))
        try f.store.save("synthetic-text", service: "lmstudio", origin: origin)
        XCTAssertEqual(try f.store.load(service: "omlx", origin: origin), "synthetic-audio")
        XCTAssertEqual(try f.store.load(service: "lmstudio", origin: origin), "synthetic-text")
        try f.store.delete(service: "omlx")
        XCTAssertEqual(try f.store.load(service: "lmstudio", origin: origin), "synthetic-text")
    }

    func testCanonicalOriginNormalizesCaseAndDefaultPort() throws {
        let f = try fixture()
        try f.store.save("synthetic-key", service: "omlx", origin: "HTTPS://Example.Test/")
        XCTAssertEqual(try f.store.load(service: "omlx", origin: "https://example.test:443"), "synthetic-key")
        XCTAssertEqual(try f.store.load(service: "omlx", origin: "https://EXAMPLE.test"), "synthetic-key")
        try f.store.save("synthetic-ipv6", service: "lmstudio", origin: "http://[::1]")
        XCTAssertEqual(try f.store.load(service: "lmstudio", origin: "http://[::1]:80"), "synthetic-ipv6")
    }

    func testOriginMismatchReturnsNoKeyWithoutChangingTheRecord() throws {
        let f = try fixture()
        try f.store.save("synthetic-key", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        let before = try Data(contentsOf: file)
        for other in ["https://localhost:8000", "http://localhost:8001", "http://127.0.0.1:8000", "http://other.test:8000"] {
            XCTAssertNil(try f.store.load(service: "omlx", origin: other))
        }
        XCTAssertEqual(try Data(contentsOf: file), before)
    }

    func testExplicitOriginReplacementDoesNotCreateCredentialHistory() throws {
        let f = try fixture()
        try f.store.save("synthetic-old", service: "omlx", origin: origin)
        try f.store.save("synthetic-new", service: "omlx", origin: "https://example.test:443")
        XCTAssertNil(try f.store.load(service: "omlx", origin: origin))
        XCTAssertEqual(try f.store.load(service: "omlx", origin: "https://example.test"), "synthetic-new")
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: f.directory.path), ["omlx.json"])
    }

    func testInvalidKeyNeverChangesPreviouslySavedBytes() throws {
        let f = try fixture()
        try f.store.save("synthetic-old", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        let before = try Data(contentsOf: file)
        for value in ["", " ", "key\n", "key\r\nHeader:x", "key\t", "test key", "\0", "中文", String(repeating: "x", count: 4097)] {
            XCTAssertThrowsError(try f.store.save(value, service: "omlx", origin: origin))
            XCTAssertEqual(try Data(contentsOf: file), before)
        }
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: f.directory.path), ["omlx.json"])
    }

    func testUnrecognizedServiceNamesNeverBecomePaths() throws {
        let f = try fixture()
        for service in ["", "../omlx", "omlx/other", "/tmp/outside", "OMLX", "ai.yt2zh.omlx", "omlx\0.json", "future-service"] {
            XCTAssertThrowsError(try f.store.load(service: service, origin: origin))
            XCTAssertThrowsError(try f.store.save("synthetic", service: service, origin: origin))
            XCTAssertThrowsError(try f.store.delete(service: service))
        }
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: f.parent.path), [])
    }

    func testInvalidOriginsNeverReplaceAnExistingCredential() throws {
        let f = try fixture()
        try f.store.save("synthetic-old", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        let before = try Data(contentsOf: file)
        for value in ["", "localhost", "file:///tmp/key", "https://x.test/v1", "https://u:p@x.test", "https://x.test?q=a", "https://x.test#x", "https://x.test:0", "https://x.test:65536", " https://x.test", "https://x.test\n"] {
            XCTAssertThrowsError(try f.store.load(service: "omlx", origin: value))
            XCTAssertThrowsError(try f.store.save("synthetic-new", service: "omlx", origin: value))
        }
        XCTAssertEqual(try Data(contentsOf: file), before)
    }

    func testDirectoryPermissionsAreRejectedWithoutAutomaticRepair() throws {
        for permissions in [0o755, 0o777, 0o1700, 0o500] {
            let f = try fixture()
            try f.store.save("synthetic-key", service: "omlx", origin: origin)
            XCTAssertEqual(chmod(f.directory.path, mode_t(permissions)), 0)
            assertAllRefuse(f.store)
            XCTAssertEqual(try mode(f.directory), mode_t(permissions))
        }
    }

    func testFilePermissionsAreRejectedWithoutAutomaticRepairOrDeletion() throws {
        for permissions in [0o644, 0o660, 0o666, 0o400] {
            let f = try fixture()
            try f.store.save("synthetic-key", service: "omlx", origin: origin)
            let file = f.directory.appendingPathComponent("omlx.json")
            let before = try Data(contentsOf: file)
            XCTAssertEqual(chmod(file.path, mode_t(permissions)), 0)
            XCTAssertEqual(try mode(file), mode_t(permissions))
            assertAllRefuse(f.store)
            XCTAssertEqual(try mode(file), mode_t(permissions))
            XCTAssertEqual(try Data(contentsOf: file), before)
        }
    }

    func testFinalDirectorySymlinkNeverChangesItsTarget() throws {
        let f = try fixture()
        let outside = f.parent.appendingPathComponent("outside")
        try FileManager.default.createDirectory(at: outside, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        let file = outside.appendingPathComponent("omlx.json")
        try put(Data("UNRELATED-SYNTHETIC-CONTENT".utf8), at: file)
        try FileManager.default.createSymbolicLink(at: f.directory, withDestinationURL: outside)
        assertAllRefuse(f.store)
        XCTAssertEqual(try Data(contentsOf: file), Data("UNRELATED-SYNTHETIC-CONTENT".utf8))
    }

    func testUserSymlinkInAncestorIsRejectedEvenWhenTargetLooksPrivate() throws {
        let f = try fixture()
        try f.store.save("synthetic-key", service: "omlx", origin: origin)
        let alias = f.parent.appendingPathComponent("alias")
        try FileManager.default.createSymbolicLink(at: alias, withDestinationURL: f.parent)
        let store = AppPrivateCredentialStore(directory: alias.appendingPathComponent("credentials"))
        assertAllRefuse(store)
        XCTAssertEqual(try f.store.load(service: "omlx", origin: origin), "synthetic-key")
    }

    func testCredentialFileSymlinkAndBrokenSymlinkAreNeverFollowedOrRemoved() throws {
        for broken in [false, true] {
            let f = try fixture()
            try f.store.save("synthetic-key", service: "omlx", origin: origin)
            let file = f.directory.appendingPathComponent("omlx.json")
            let target = f.parent.appendingPathComponent("outside.json")
            if !broken { try FileManager.default.moveItem(at: file, to: target) }
            else { try FileManager.default.removeItem(at: file) }
            try FileManager.default.createSymbolicLink(at: file, withDestinationURL: target)
            assertAllRefuse(f.store)
            XCTAssertEqual(try FileManager.default.destinationOfSymbolicLink(atPath: file.path), target.path)
            if !broken { XCTAssertTrue(FileManager.default.fileExists(atPath: target.path)) }
        }
    }

    func testHardlinkedCredentialIsRejectedAndBothNamesSurvive() throws {
        let f = try fixture()
        try f.store.save("synthetic-key", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        let linked = f.parent.appendingPathComponent("linked.json")
        XCTAssertEqual(link(file.path, linked.path), 0)
        let before = try Data(contentsOf: file)
        assertAllRefuse(f.store)
        XCTAssertEqual(try Data(contentsOf: file), before)
        XCTAssertEqual(try Data(contentsOf: linked), before)
    }

    func testFIFOAndDirectoryCredentialsFailWithoutWaitingForData() throws {
        for isFIFO in [true, false] {
            let f = try fixture()
            try f.store.save("synthetic-key", service: "omlx", origin: origin)
            let file = f.directory.appendingPathComponent("omlx.json")
            try FileManager.default.removeItem(at: file)
            if isFIFO { XCTAssertEqual(mkfifo(file.path, mode_t(0o600)), 0) }
            else { try FileManager.default.createDirectory(at: file, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700]) }
            let start = ProcessInfo.processInfo.systemUptime
            assertAllRefuse(f.store)
            XCTAssertLessThan(ProcessInfo.processInfo.systemUptime - start, 1)
        }
    }

    private func checkExplicitCorruptRecovery(_ bytes: Data) throws {
        let f = try fixture()
        try f.store.save("synthetic-old", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        try put(bytes, at: file)
        XCTAssertThrowsError(try f.store.load(service: "omlx", origin: origin))
        XCTAssertThrowsError(try f.store.save("synthetic-new", service: "omlx", origin: origin))
        XCTAssertEqual(try Data(contentsOf: file), bytes)
        try f.store.delete(service: "omlx")
        XCTAssertFalse(FileManager.default.fileExists(atPath: file.path))
        try f.store.save("synthetic-recovered", service: "omlx", origin: origin)
        XCTAssertEqual(try f.store.load(service: "omlx", origin: origin), "synthetic-recovered")
    }

    func testExplicitDeleteThenSaveRecoversCorruptJSONWithoutBlindOverwrite() throws {
        try checkExplicitCorruptRecovery(Data("{broken-synthetic-json".utf8))
    }

    func testExplicitDeleteThenSaveRecoversEmptyRecord() throws {
        try checkExplicitCorruptRecovery(Data())
    }

    func testExplicitDeleteThenSaveRecoversOversizeRecordWithoutParsingIt() throws {
        try checkExplicitCorruptRecovery(Data(repeating: 0x78, count: 65536))
    }

    func testInvalidRecordFieldsAndBinaryNeverReturnAKey() throws {
        let invalid: [Data] = [Data([0xff, 0xfe]), Data("[]".utf8),
            Data(#"{"schema":2,"service":"omlx","origin":"http://localhost:8000","key":"synthetic"}"#.utf8),
            Data(#"{"schema":1,"service":"lmstudio","origin":"http://localhost:8000","key":"synthetic"}"#.utf8),
            Data(#"{"schema":1,"service":"omlx","origin":"http://localhost","key":"synthetic"}"#.utf8),
            Data(#"{"schema":1,"service":"omlx","origin":"http://localhost:8000","key":"bad key"}"#.utf8),
            Data(#"{"schema":1,"service":"omlx","origin":"http://localhost:8000","key":"synthetic","extra":true}"#.utf8)]
        for bytes in invalid {
            let f = try fixture()
            try f.store.save("synthetic-original", service: "omlx", origin: origin)
            let file = f.directory.appendingPathComponent("omlx.json")
            try put(bytes, at: file)
            XCTAssertThrowsError(try f.store.load(service: "omlx", origin: origin))
            XCTAssertThrowsError(try f.store.save("synthetic-new", service: "omlx", origin: origin))
            XCTAssertEqual(try Data(contentsOf: file), bytes)
            try f.store.delete(service: "omlx")
        }
    }

    func testErrorsNeverExposeTheKeyOrRawJSON() throws {
        let f = try fixture()
        try f.store.save("synthetic-sensitive-never-log", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        try put(Data(#"{"key":"synthetic-sensitive-never-log","unexpected":"raw-json"}"#.utf8), at: file)
        do {
            _ = try f.store.load(service: "omlx", origin: origin)
            XCTFail("corrupt record was accepted")
        } catch {
            let description = error.localizedDescription + String(reflecting: error)
            XCTAssertFalse(description.contains("synthetic-sensitive"))
            XCTAssertFalse(description.contains("raw-json"))
            XCTAssertFalse(description.contains(f.directory.path))
        }
    }

    func testExistingOwned755ParentIsAcceptedAndNeverChmodded() throws {
        let f = try fixture()
        XCTAssertEqual(chmod(f.parent.path, mode_t(0o755)), 0)
        try f.store.save("synthetic-key", service: "omlx", origin: origin)
        XCTAssertEqual(try mode(f.parent), mode_t(0o755))
        XCTAssertEqual(try mode(f.directory), mode_t(0o700))
    }

    func testWritableByOthersParentIsRejectedWithoutCreatingCredentialDirectory() throws {
        let f = try fixture()
        XCTAssertEqual(chmod(f.parent.path, mode_t(0o777)), 0)
        assertAllRefuse(f.store)
        XCTAssertFalse(FileManager.default.fileExists(atPath: f.directory.path))
        XCTAssertEqual(try mode(f.parent), mode_t(0o777))
    }

    func testDirectoryLockContentionKeepsPreviousBytesAndReturnsWithoutBlocking() throws {
        let f = try fixture()
        try f.store.save("synthetic-old", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        let before = try Data(contentsOf: file)
        let fd = open(f.directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        XCTAssertGreaterThanOrEqual(fd, 0)
        defer { _ = close(fd) }
        XCTAssertEqual(flock(fd, LOCK_EX | LOCK_NB), 0)
        let start = ProcessInfo.processInfo.systemUptime
        assertAllRefuse(f.store)
        XCTAssertLessThan(ProcessInfo.processInfo.systemUptime - start, 1)
        XCTAssertEqual(try Data(contentsOf: file), before)
        XCTAssertEqual(flock(fd, LOCK_UN), 0)
        XCTAssertEqual(try f.store.load(service: "omlx", origin: origin), "synthetic-old")
    }

    func testDeleteIsIdempotentAndLeavesOtherServiceAndUnknownFilesUntouched() throws {
        let f = try fixture()
        try f.store.save("synthetic-audio", service: "omlx", origin: origin)
        try f.store.save("synthetic-text", service: "lmstudio", origin: origin)
        let unknown = f.directory.appendingPathComponent("private-note.txt")
        try put(Data("UNKNOWN-SYNTHETIC-FILE".utf8), at: unknown)
        try f.store.delete(service: "omlx"); try f.store.delete(service: "omlx")
        XCTAssertNil(try f.store.load(service: "omlx", origin: origin))
        XCTAssertEqual(try f.store.load(service: "lmstudio", origin: origin), "synthetic-text")
        XCTAssertEqual(try Data(contentsOf: unknown), Data("UNKNOWN-SYNTHETIC-FILE".utf8))
    }

    #if canImport(Darwin)
    private func addACL(_ rule: String, to url: URL) throws {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/chmod")
        process.arguments = ["+a", rule, url.path]
        let output = Pipe(); process.standardOutput = output; process.standardError = output
        try process.run(); process.waitUntilExit()
        XCTAssertEqual(process.terminationStatus, 0, String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self))
    }

    func testMacExtendedDirectoryACLIsRejectedEvenWith700Mode() throws {
        let f = try fixture()
        try f.store.save("synthetic-key", service: "omlx", origin: origin)
        try addACL("everyone allow read,write,execute", to: f.directory)
        XCTAssertEqual(try mode(f.directory), mode_t(0o700))
        assertAllRefuse(f.store)
    }

    func testMacExtendedFileACLIsRejectedEvenWith600Mode() throws {
        let f = try fixture()
        try f.store.save("synthetic-key", service: "omlx", origin: origin)
        let file = f.directory.appendingPathComponent("omlx.json")
        let before = try Data(contentsOf: file)
        try addACL("everyone allow read,write", to: file)
        XCTAssertEqual(try mode(file), mode_t(0o600))
        assertAllRefuse(f.store)
        XCTAssertEqual(try Data(contentsOf: file), before)
    }

    func testMacInheritableParentACLIsRejectedBeforeWritingAnyKey() throws {
        let f = try fixture()
        try addACL("everyone allow read,write,execute,file_inherit,directory_inherit", to: f.parent)
        assertAllRefuse(f.store)
        XCTAssertFalse(FileManager.default.fileExists(atPath: f.directory.path))
    }
    #endif
}
