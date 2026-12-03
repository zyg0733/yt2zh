import Foundation
import XCTest
@testable import YT2ZHCore

final class DesktopPolicyTests: XCTestCase {
    private var ready: DesktopContext { DesktopContext(serviceReady:true,hasSelection:true,selectionTerminal:true,
        selectionBusy:false,reviewAvailable:true,hasDirectory:true,modalPresented:false) }
    func testStartupAllowsGuidanceNotCreation() {
        let c=DesktopContext(); XCTAssertTrue(c.permits(.setup)); XCTAssertFalse(c.permits(.newJob)); XCTAssertFalse(c.permits(.importMedia))
    }
    func testReadyTerminalCanReviewAndMaintain() {
        let c=ready; XCTAssertTrue(c.permits(.review));XCTAssertTrue(c.permits(.storage));XCTAssertFalse(c.permits(.cancel))
    }
    func testActiveCanCancelNotEdit() {
        var c=ready;c.selectionTerminal=false
        XCTAssertTrue(c.permits(.cancel));XCTAssertFalse(c.permits(.storage));XCTAssertFalse(c.permits(.review))
    }
    func testFileOperationBlocksSelectionActions() {
        var c=ready;c.selectionBusy=true
        for action in [DesktopCommand.review,.storage,.reveal,.cancel] { XCTAssertFalse(c.permits(action)) }
    }
    func testMissingTranslationCannotReview() { var c=ready;c.reviewAvailable=false;XCTAssertFalse(c.permits(.review)) }
    func testMissingSelectionBlocksTaskCommands() {
        var c=ready;c.hasSelection=false
        for action in [DesktopCommand.review,.storage,.reveal,.cancel] { XCTAssertFalse(c.permits(action)) }
    }
    func testGlobalStorageLibraryRequiresServiceWithoutSelectedTask() {
        var context = DesktopContext(serviceReady: true)
        XCTAssertTrue(context.permits(.storageLibrary))
        context.serviceReady = false
        XCTAssertFalse(context.permits(.storageLibrary))
    }
    func testOfflineStillAllowsReadOnlyFinder() { var c=ready;c.serviceReady=false;XCTAssertTrue(c.permits(.reveal));XCTAssertFalse(c.permits(.review)) }
    func testModalBlocksEveryRootCommand() {
        var c=ready;c.modalPresented=true
        for action in DesktopCommand.allCases { XCTAssertFalse(c.permits(action)) }
    }
    func testPolicyExhaustiveBusyInvariant() {
        for mask in 0..<128 {
            let c=DesktopContext(serviceReady:mask&1 != 0,hasSelection:mask&2 != 0,selectionTerminal:mask&4 != 0,
                selectionBusy:mask&8 != 0,reviewAvailable:mask&16 != 0,hasDirectory:mask&32 != 0,modalPresented:mask&64 != 0)
            if c.permits(.review) { XCTAssertTrue(c.serviceReady && c.hasSelection && c.selectionTerminal && !c.selectionBusy && c.reviewAvailable && !c.modalPresented) }
            if c.permits(.cancel) { XCTAssertTrue(c.serviceReady && c.hasSelection && !c.selectionTerminal && !c.selectionBusy && !c.modalPresented) }
        }
    }
    func testQuitIdle() { XCTAssertEqual(QuitDisposition.resolve(runningJobs:0,fileOperations:0,reviewOpen:false,dialogOpen:false),.allow) }
    func testQuitRequiresRunningConfirmation() { XCTAssertEqual(QuitDisposition.resolve(runningJobs:2,fileOperations:0,reviewOpen:false,dialogOpen:false),.confirmRunningJobs) }
    func testQuitFileTakesPriority() { XCTAssertEqual(QuitDisposition.resolve(runningJobs:2,fileOperations:1,reviewOpen:true,dialogOpen:true),.finishFileOperation) }
    func testQuitBlocksOpenReviewEvenClean() { XCTAssertEqual(QuitDisposition.resolve(runningJobs:0,fileOperations:0,reviewOpen:true,dialogOpen:false),.closeReview) }
    func testQuitBlocksPendingDialog() { XCTAssertEqual(QuitDisposition.resolve(runningJobs:0,fileOperations:0,reviewOpen:false,dialogOpen:true),.closeDialog) }
    func testMediaExtensionsCaseInsensitive() { XCTAssertTrue(MediaImportPolicy.accepts(URL(fileURLWithPath:"/tmp/音频.WAV"))) }
    func testMediaRejectsDirectory() { XCTAssertFalse(MediaImportPolicy.accepts(URL(fileURLWithPath:"/tmp/folder.mp4"),isDirectory:true)) }
    func testMediaRejectsRemoteAndUnsupported() { XCTAssertFalse(MediaImportPolicy.accepts(URL(string:"https://example.org/file.wav")!));XCTAssertFalse(MediaImportPolicy.accepts(URL(fileURLWithPath:"/tmp/file.exe"))) }
    func testAudioImportsChooseAudioOutputForEveryEntryPoint() {
        for ext in MediaImportPolicy.audioExtensions {
            let source = URL(fileURLWithPath: "/tmp/中文 空格.\(ext.uppercased())")
            XCTAssertEqual(MediaOutputPolicy.output(for: source, requested: .mp4), .m4a)
        }
    }
    func testAudioImportsPreserveExplicitAudioFormat() {
        let source = URL(fileURLWithPath: "/tmp/audio.wav")
        XCTAssertEqual(MediaOutputPolicy.output(for: source, requested: .wav), .wav)
        XCTAssertEqual(MediaOutputPolicy.output(for: source, requested: .m4a), .m4a)
    }
    func testVideoAndRemoteInputsKeepRequestedFormat() {
        for source in [URL(fileURLWithPath: "/tmp/video.mp4"), URL(string: "https://www.youtube.com/watch?v=123")!] {
            XCTAssertEqual(MediaOutputPolicy.output(for: source, requested: .mp4), .mp4)
            XCTAssertEqual(MediaOutputPolicy.output(for: source, requested: .wav), .wav)
        }
    }

    private func report(_ changes:[String:Any]=[:]) throws -> EnvironmentReport {
        var data:[String:Any] = ["schema_version":1,"scope":"local_discovery_not_execution","python_supported":true,"python_version":"3.13.5","models_verified":false,"automatic_install":false,
            "tools":[["id":"ffmpeg","status":"found","required_for_local_media":true,"execution_verified":false],
                     ["id":"ffprobe","status":"found","required_for_local_media":true,"execution_verified":false]]]
        for (key,value) in changes { data[key]=value }
        return try JSONDecoder().decode(EnvironmentReport.self,from:JSONSerialization.data(withJSONObject:data))
    }
    func testReportIsDiscoveryNotExecution() throws { XCTAssertTrue(try report().localPrerequisitesFound) }
    func testUnknownSchemaDoesNotPass() throws { XCTAssertFalse(try report(["schema_version":2]).localPrerequisitesFound) }
    func testMissingMandatoryToolFailsClosed() throws { XCTAssertFalse(try report(["tools":[]]).localPrerequisitesFound) }
    func testMissingContractFieldsFailDecoding() { XCTAssertThrowsError(try JSONDecoder().decode(EnvironmentReport.self,from:Data("{}".utf8))) }
    func testUnexpectedExecutionScopeDoesNotPass() throws { XCTAssertFalse(try report(["scope":"everything_verified"]).localPrerequisitesFound) }
    func testUnsupportedPythonDoesNotPass() throws { XCTAssertFalse(try report(["python_supported":false]).localPrerequisitesFound) }
    func testAutoInstallIsNotDiscovery() throws { XCTAssertFalse(try report(["automatic_install":true]).localPrerequisitesFound) }
    func testUnknownToolStatusLabel() throws {
        let tool=try JSONDecoder().decode(EnvironmentTool.self,from:Data(#"{"id":"x","status":"future","required_for_local_media":false,"execution_verified":false}"#.utf8))
        XCTAssertEqual(tool.label,"未知")
    }
}

final class RuntimeLocationTests: XCTestCase {
    var root: URL!
    override func setUpWithError() throws { root=FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString);try FileManager.default.createDirectory(at:root,withIntermediateDirectories:true) }
    override func tearDownWithError() throws { try? FileManager.default.removeItem(at:root) }
    private func executable(_ name:String) throws -> URL {
        let u=root.appendingPathComponent(name);try FileManager.default.createDirectory(at:u.deletingLastPathComponent(),withIntermediateDirectories:true)
        try Data("placeholder".utf8).write(to:u);try FileManager.default.setAttributes([.posixPermissions:0o755],ofItemAtPath:u.path);return u
    }
    private func bundle() throws -> URL {
        let r=root.appendingPathComponent("resources")
        for name in ["python3","ffmpeg","ffprobe","yt-dlp","deno"] { _=try executable("resources/python-runtime/bin/"+name) }
        try Data(#"{"schema":1,"platform":"macos","architecture":"arm64","interpreter":"bin/python3"}"#.utf8)
            .write(to:r.appendingPathComponent("python-runtime/runtime-manifest.json"))
        return r
    }
    func testDebugUsesExplicitExecutable() throws {
        let py=try executable("python3");let r=try RuntimeLocator.resolve(resources:nil,environment:["YT2ZH_PYTHON":py.path,"YT2ZH_PYTHONPATH":"/source"],development:true)
        XCTAssertFalse(r.bundled);XCTAssertEqual(r.pythonPath,"/source");XCTAssertFalse(r.arguments.contains("-I"))
    }
    func testDebugNeverGuessesSystemPython() { XCTAssertThrowsError(try RuntimeLocator.resolve(resources:nil,environment:[:],development:true)) }
    func testInvalidOverrideDoesNotFallback() throws { XCTAssertThrowsError(try RuntimeLocator.resolve(resources:bundle(),environment:["YT2ZH_PYTHON":"/missing"],development:true)) }
    func testRelativeOverrideRejected() { XCTAssertThrowsError(try RuntimeLocator.resolve(resources:nil,environment:["YT2ZH_PYTHON":"python3"],development:true)) }
    func testReleaseIgnoresDeveloperOverride() throws {
        let resources=try bundle();let py=try executable("outside/python3")
        let r=try RuntimeLocator.resolve(resources:resources,environment:["YT2ZH_PYTHON":py.path,"YT2ZH_PYTHONPATH":"/bad"],development:false)
        XCTAssertTrue(r.bundled);XCTAssertNil(r.pythonPath);XCTAssertEqual(r.arguments.first,"-I");XCTAssertTrue(r.arguments.contains("-B"));XCTAssertNotEqual(r.python,py)
    }
    func testReleaseMissingBundleFails() throws { let py=try executable("python3");XCTAssertThrowsError(try RuntimeLocator.resolve(resources:nil,environment:["YT2ZH_PYTHON":py.path],development:false)) }
    func testReleaseRejectsVenv() throws {
        let r=try bundle();try Data("home=/outside".utf8).write(to:r.appendingPathComponent("python-runtime/pyvenv.cfg"))
        XCTAssertThrowsError(try RuntimeLocator.resolve(resources:r,environment:[:],development:false))
    }
    func testReleaseRejectsBrokenManifest() throws {
        let r=try bundle();let manifest=r.appendingPathComponent("python-runtime/runtime-manifest.json")
        try Data("{}".utf8).write(to:manifest)
        XCTAssertThrowsError(try RuntimeLocator.resolve(resources:r,environment:[:],development:false))
        try Data(repeating:32,count:8*1024*1024+1).write(to:manifest)
        XCTAssertThrowsError(try RuntimeLocator.resolve(resources:r,environment:[:],development:false))
        try FileManager.default.removeItem(at:manifest)
        let outside=try executable("outside-manifest")
        try FileManager.default.createSymbolicLink(at:manifest,withDestinationURL:outside)
        XCTAssertThrowsError(try RuntimeLocator.resolve(resources:r,environment:[:],development:false))
    }
    func testReleaseRejectsMissingFFprobe() throws {
        let r=try bundle();try FileManager.default.removeItem(at:r.appendingPathComponent("python-runtime/bin/ffprobe"))
        XCTAssertThrowsError(try RuntimeLocator.resolve(resources:r,environment:[:],development:false))
    }
    func testReleaseRejectsExternalExecutableLink() throws {
        let r=try bundle();let bad=try executable("outside/ffmpeg");let dest=r.appendingPathComponent("python-runtime/bin/ffmpeg")
        try FileManager.default.removeItem(at:dest);try FileManager.default.createSymbolicLink(at:dest,withDestinationURL:bad)
        XCTAssertThrowsError(try RuntimeLocator.resolve(resources:r,environment:[:],development:false))
    }
    func testReleaseEnvironmentRemovesInjection() throws {
        let r=try RuntimeLocator.resolve(resources:bundle(),environment:[:],development:false)
        let e=RuntimeLocator.childEnvironment(["PYTHONPATH":"/bad","PYTHONHOME":"/bad","PYTHONINSPECT":"1","DYLD_INSERT_LIBRARIES":"evil","PATH":"/evil"],runtime:r,resources:nil,home:"/home/test")
        XCTAssertNil(e["PYTHONPATH"]);XCTAssertNil(e["PYTHONHOME"]);XCTAssertNil(e["DYLD_INSERT_LIBRARIES"])
        XCTAssertFalse(e["PATH"]!.contains("/evil"));XCTAssertFalse(e["PATH"]!.contains("homebrew"))
    }
    func testDebugEnvironmentPreservesExplicitSource() throws {
        let py=try executable("bin/python3");let r=RuntimeLocation(python:py,pythonPath:"/source",bundled:false)
        let e=RuntimeLocator.childEnvironment(["PYTHONPATH":"/stale","PYTHONHOME":"/wrong","PATH":"/bin:/bin"],runtime:r,resources:nil,home:"/home/test")
        XCTAssertEqual(e["PYTHONPATH"],"/source");XCTAssertNil(e["PYTHONHOME"]);XCTAssertEqual(e["PATH"]!.components(separatedBy:":").filter{$0=="/bin"}.count,1)
    }
}
