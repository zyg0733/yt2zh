import XCTest
import Foundation

/// Exercises the application's startup failure window and actual NSSavePanel.
/// All persistence/export paths belong to one validated synthetic fixture.
@MainActor
final class StartupDiagnosticsTests: XCTestCase {
    private var app: XCUIApplication!
    private var root: URL!
    private let secretMarker = "synthetic-startup-key-must-not-be-exported"

    override func setUp() async throws {
        try await MainActor.run {
            self.continueAfterFailure = false
            let fixture = try NativeUITestFixture.load(
                testName: self.name, className: String(describing: Self.self), bundle: Bundle(for: Self.self))
            self.root = fixture.root
            self.app = XCUIApplication()
            self.app.launchArguments = ["-yt2zh.setup.dismissed.v1", "YES"]
            fixture.configure(self.app)
            self.app.launchEnvironment["YT2ZH_UI_STARTUP_FAILURE"] = "1"
            self.app.launchEnvironment["OMLX_API_KEY"] = self.secretMarker
            self.app.launch()
        }
    }

    override func tearDown() async throws {
        await MainActor.run {
            if let app = self.app, app.state != .notRunning {
                app.typeKey("q", modifierFlags: .command)
                if !app.wait(for: .notRunning, timeout: 10) {
                    let state = XCTAttachment(string: app.debugDescription)
                    state.name = "Startup diagnostics termination state"
                    state.lifetime = .keepAlways
                    self.add(state)
                    app.terminate()
                    XCTFail("Normal application termination failed; isolated artifacts retained")
                }
            }
            if let root = self.root {
                let attachment = XCTAttachment(string: "Retained isolated startup diagnostics: " + root.path)
                attachment.lifetime = .keepAlways
                self.add(attachment)
            }
        }
    }

    func testStartupFailurePersistsAndExportsWithoutSidecar() throws {
        let source = root.appendingPathComponent("source.wav")
        let sourceBefore = try Data(contentsOf: source)
        try openFailureDiagnostics()
        let destination = root.appendingPathComponent("yt2zh-startup-diagnostics.json")
        XCTAssertFalse(FileManager.default.fileExists(atPath: destination.path))
        let firstData = try exportDiagnostics(destination: destination, replacing: false)
        let first = try validatedExport(firstData)
        XCTAssertEqual(first.sessions.count, 1)
        let firstSession = try XCTUnwrap(first.sessions.last)
        assertRuntimeFailure(firstSession)

        app.typeKey("q", modifierFlags: .command)
        XCTAssertTrue(app.wait(for: .notRunning, timeout: 10), "Startup failure must still permit normal Quit")
        app.launch()
        try openFailureDiagnostics()
        let secondData = try exportDiagnostics(destination: destination, replacing: true)
        let second = try validatedExport(secondData)
        XCTAssertEqual(second.sessions.count, 2, "Restart must preserve the previous failed startup session")
        let previous = try XCTUnwrap(second.sessions.first(where: { $0.session_id == firstSession.session_id }))
        assertRuntimeFailure(previous)
        let current = try XCTUnwrap(second.sessions.last)
        XCTAssertNotEqual(current.session_id, firstSession.session_id)
        assertRuntimeFailure(current)
        XCTAssertNotEqual(secondData, firstData, "The second export must contain the new startup session")
        XCTAssertEqual(try Data(contentsOf: source), sourceBefore, "Startup diagnostics must not modify the fixture's media")
    }

    private func openFailureDiagnostics() throws {
        let showLog = app.buttons["查看启动日志"]
        guard showLog.waitForExistence(timeout: 20) else {
            throw failure("Runtime failure did not expose its startup log action")
        }
        showLog.click()
        let content = app.descendants(matching: .any)["startup.content"]
        guard content.waitForExistence(timeout: 10) else {
            throw failure("Startup log window did not open without a running sidecar")
        }
        let containsFailure = XCTNSPredicateExpectation(
            predicate: NSPredicate(format: "label CONTAINS %@ OR value CONTAINS %@", "runtime_unavailable", "runtime_unavailable"),
            object: content)
        XCTAssertEqual(XCTWaiter.wait(for: [containsFailure], timeout: 10), .completed)
        XCTAssertTrue(app.buttons["startup.export"].isEnabled)
    }

    private func exportDiagnostics(destination: URL, replacing: Bool) throws -> Data {
        // Open only the App's own save panel. Never select a system permission
        // window, another application, the clipboard, or a real user directory.
        app.buttons["startup.export"].click()
        let save = app.buttons.matching(NSPredicate(format: "label == %@ OR label == %@", "保存", "Save")).firstMatch
        guard save.waitForExistence(timeout: 10) else {
            throw failure("Startup export did not present its NSSavePanel")
        }
        app.typeKey("g", modifierFlags: [.command, .shift])
        let goTo = app.descendants(matching: .any)["GoToFolder"]
        let folderField: XCUIElement
        if goTo.waitForExistence(timeout: 2) {
            folderField = goTo
        } else {
            // AppKit presents Go to Folder as a child sheet; its path input is
            // a combo box on current macOS and a text field on earlier builds.
            let sheet = app.sheets.firstMatch
            guard sheet.waitForExistence(timeout: 5) else {
                throw failure("Save panel did not show its Go to Folder sheet")
            }
            let combo = sheet.comboBoxes.firstMatch
            folderField = combo.exists ? combo : sheet.textFields.firstMatch
        }
        guard folderField.waitForExistence(timeout: 5), folderField.isHittable else {
            throw failure("Save panel's folder path field was not available")
        }
        folderField.click()
        folderField.typeKey("a", modifierFlags: .command)
        folderField.typeText(root.path)
        folderField.typeKey(.return, modifierFlags: [])
        let saveReady = XCTNSPredicateExpectation(predicate: NSPredicate(format: "isHittable == true AND isEnabled == true"), object: save)
        XCTAssertEqual(XCTWaiter.wait(for: [saveReady], timeout: 10), .completed)
        save.click()
        if replacing {
            let replace = app.buttons.matching(NSPredicate(format: "label == %@ OR label == %@", "替换", "Replace")).firstMatch
            guard replace.waitForExistence(timeout: 5) else {
                throw failure("Replacing the synthetic export did not request confirmation")
            }
            replace.click()
        }
        let result = app.descendants(matching: .any)["startup.exportResult"]
        guard result.waitForExistence(timeout: 10) else {
            throw failure("Startup export did not report its result")
        }
        let saved = XCTNSPredicateExpectation(
            predicate: NSPredicate(format: "label CONTAINS %@ OR value CONTAINS %@", "启动日志已保存", "启动日志已保存"), object: result)
        XCTAssertEqual(XCTWaiter.wait(for: [saved], timeout: 10), .completed)
        XCTAssertTrue(FileManager.default.fileExists(atPath: destination.path))
        return try Data(contentsOf: destination)
    }

    private func validatedExport(_ data: Data) throws -> ExportDocument {
        let export = try JSONDecoder().decode(ExportDocument.self, from: data)
        XCTAssertEqual(export.schema_version, 1)
        XCTAssertEqual(export.persistence_status, "persistent")
        XCTAssertFalse(export.privacy.automatic_upload)
        XCTAssertTrue(export.privacy.structured_events_only)
        let text = String(decoding: data, as: UTF8.self).replacingOccurrences(of: "\\/", with: "/")
        for sensitive in [secretMarker, root.path, "source.wav", "http://", "https://", "Bearer ", "OMLX_API_KEY", "ref_audio"] {
            XCTAssertFalse(text.contains(sensitive), "Startup diagnostics leaked an excluded field or synthetic value")
        }
        return export
    }

    private func assertRuntimeFailure(_ session: ExportSession) {
        XCTAssertNotNil(UUID(uuidString: session.session_id))
        XCTAssertTrue(session.events.contains(where: {
            $0.event == "sidecar_start_failed" && $0.fields["phase"] == "runtime"
                && $0.fields["reason"] == "runtime_unavailable" && $0.fields["error_code"] == "42"
        }), "Export must preserve the actual injected runtime failure classification")
        XCTAssertFalse(session.events.contains(where: { $0.event == "sidecar_process_started" || $0.event == "sidecar_ready" }))
    }

    private func failure(_ message: String) -> NSError {
        let attachment = XCTAttachment(string: app.debugDescription)
        attachment.name = "Startup diagnostics accessibility state"
        attachment.lifetime = .keepAlways
        add(attachment)
        return NSError(domain: "yt2zh.StartupDiagnosticsUITest", code: 1,
                       userInfo: [NSLocalizedDescriptionKey: message])
    }

    private struct ExportDocument: Decodable {
        let schema_version: Int
        let persistence_status: String
        let privacy: ExportPrivacy
        let sessions: [ExportSession]
    }
    private struct ExportPrivacy: Decodable {
        let automatic_upload: Bool
        let structured_events_only: Bool
    }
    private struct ExportSession: Decodable {
        let session_id: String
        let events: [ExportEvent]
    }
    private struct ExportEvent: Decodable {
        let event: String
        let fields: [String: String]
    }
}
