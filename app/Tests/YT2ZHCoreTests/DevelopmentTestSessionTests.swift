import XCTest
import Foundation
@testable import YT2ZHCore

final class DevelopmentTestSessionTests: XCTestCase {
    private func fixture() throws -> (URL, [String:String]) {
        let parent = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
        let root = parent.appendingPathComponent("yt2zh-ui-"+UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try "yt2zh-synthetic-v1\n".write(to: root.appendingPathComponent(".synthetic-test-session"), atomically: true, encoding: .utf8)
        try Data("RIFF-fixture-not-playable".utf8).write(to: root.appendingPathComponent("source.wav"))
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        return (root, ["YT2ZH_UI_TESTING":"1", "YT2ZH_UI_ROOT":root.path])
    }
    func testReleaseNeverActivatesTestSession() throws {
        let (_, env) = try fixture()
        XCTAssertNil(try DevelopmentTestSession.resolve(environment:env,temporaryDirectory:FileManager.default.temporaryDirectory,development:false))
    }
    func testOptInRequired() throws {
        let (root,_) = try fixture()
        XCTAssertNil(try DevelopmentTestSession.resolve(environment:["YT2ZH_UI_ROOT":root.path],temporaryDirectory:FileManager.default.temporaryDirectory,development:true))
    }
    func testAllStorageIsUnderOwnTemporaryRoot() throws {
        let (root, env) = try fixture()
        let s = try XCTUnwrap(DevelopmentTestSession.resolve(environment:env,temporaryDirectory:FileManager.default.temporaryDirectory,development:true))
        for url in [s.jobs,s.drafts,s.home,s.source] { XCTAssertTrue(url.path.hasPrefix(root.path+"/")) }
    }
    func testMarkerRequired() throws {
        let (root,env) = try fixture(); try FileManager.default.removeItem(at:root.appendingPathComponent(".synthetic-test-session"))
        XCTAssertThrowsError(try DevelopmentTestSession.resolve(environment:env,temporaryDirectory:FileManager.default.temporaryDirectory,development:true))
    }
    func testBadMarkerRejected() throws {
        let (root,env) = try fixture(); try "not a test".write(to:root.appendingPathComponent(".synthetic-test-session"),atomically:true,encoding:.utf8)
        XCTAssertThrowsError(try DevelopmentTestSession.resolve(environment:env,temporaryDirectory:FileManager.default.temporaryDirectory,development:true))
    }
    func testOutsideRootRejected() throws {
        let (_,env) = try fixture()
        XCTAssertThrowsError(try DevelopmentTestSession.resolve(environment:env,temporaryDirectory:URL(fileURLWithPath:"/different-root"),development:true))
    }
    func testDirectoryLinksRejected() throws {
        let (root,env) = try fixture();try FileManager.default.createSymbolicLink(at:root.appendingPathComponent("jobs"),withDestinationURL:FileManager.default.temporaryDirectory)
        XCTAssertThrowsError(try DevelopmentTestSession.resolve(environment:env,temporaryDirectory:FileManager.default.temporaryDirectory,development:true))
    }
    func testSourceLinkRejected() throws {
        let (root,env) = try fixture();let source=root.appendingPathComponent("source.wav")
        try FileManager.default.removeItem(at:source)
        try FileManager.default.createSymbolicLink(at:source,withDestinationURL:root.appendingPathComponent(".synthetic-test-session"))
        XCTAssertThrowsError(try DevelopmentTestSession.resolve(environment:env,temporaryDirectory:FileManager.default.temporaryDirectory,development:true))
    }
    func testSealedRuntimeSetsCAAndReadOnlyFlag() {
        let r=RuntimeLocation(python:URL(fileURLWithPath:"/bundle/bin/python3"),pythonPath:nil,bundled:true)
        let env=RuntimeLocator.childEnvironment(["PATH":"/opt/homebrew/bin","SSL_CERT_DIR":"/untrusted"],runtime:r,resources:nil,home:"/test-home")
        XCTAssertEqual(env["YT2ZH_BUNDLED_RUNTIME"],"1")
        XCTAssertEqual(env["SSL_CERT_FILE"],"/bundle/ssl/cert.pem")
        XCTAssertNil(env["SSL_CERT_DIR"])
        XCTAssertFalse(env["PATH"]!.contains("homebrew"))
        XCTAssertEqual(env["DENO_NO_UPDATE_CHECK"],"1")
    }
    func testDevelopmentDoesNotInheritReleaseMarker() {
        let r=RuntimeLocation(python:URL(fileURLWithPath:"/dev/bin/python3"),pythonPath:nil,bundled:false)
        let env=RuntimeLocator.childEnvironment(["YT2ZH_BUNDLED_RUNTIME":"1"],runtime:r,resources:nil,home:"/test-home")
        XCTAssertNil(env["YT2ZH_BUNDLED_RUNTIME"])
    }
}
