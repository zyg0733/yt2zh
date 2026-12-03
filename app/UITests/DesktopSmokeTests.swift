import XCTest
import Foundation

/// Native-only execution. Does not fake a model or silently use a system Python.
/// Run on an interactive Mac with Xcode; NOT_RUN in Linux source verification.
@MainActor
final class DesktopSmokeTests: XCTestCase {
    var app: XCUIApplication!
    private var root: URL!
    override func setUp() async throws {
        try await MainActor.run { try self.prepareApplication() }
    }
    private func prepareApplication() throws {
        continueAfterFailure = false
        let fixture = try NativeUITestFixture.load(testName: name, className: String(describing: Self.self), bundle: Bundle(for: Self.self))
        root = fixture.root
        app = XCUIApplication()
        app.launchArguments = ["-yt2zh.setup.dismissed.v1", "NO"]
        fixture.configure(app)
        app.launchEnvironment["YT2ZH_PYTHON"] = "/nonexistent/yt2zh-ui-smoke/python3"
        app.launch()
    }
    override func tearDown() async throws {
        await MainActor.run {
            app?.terminate()
            if let root {
                let attachment = XCTAttachment(string: "Isolated smoke artifacts: " + root.path)
                attachment.lifetime = .keepAlways; add(attachment)
            }
        }
    }
    func testFirstRunExplainsEnvironmentAndAllowsDismissal() {
        let close = app.buttons["setup.close"]
        XCTAssertTrue(close.waitForExistence(timeout: 10))
        XCTAssertTrue(app.buttons["setup.notifications"].exists)
        close.click()
        XCTAssertTrue(app.buttons["toolbar.newJob"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.buttons["toolbar.newJob"].isEnabled)
    }
    func testGuideCanBeReopenedWhenRuntimeMissing() {
        XCTAssertTrue(app.buttons["setup.close"].waitForExistence(timeout: 10))
        app.buttons["setup.close"].click()
        app.buttons["toolbar.setup"].click()
        XCTAssertTrue(app.buttons["setup.check"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.buttons["setup.check"].isEnabled)
    }
}
