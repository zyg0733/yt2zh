import AppKit
import XCTest

@MainActor
final class FirstInstallTests: XCTestCase {
    private var launchedApp: XCUIApplication?

    override func tearDown() async throws {
        await MainActor.run {
            if let app = launchedApp, app.state != .notRunning, (testRun?.failureCount ?? 0) > 0 {
                print("Installed application at failure:\n" + String(app.debugDescription.prefix(22000)))
            }
        }
    }

    private func installedApp() throws -> XCUIApplication {
        continueAfterFailure = false
        // The test runner has its own container home. The installer supplies
        // the path it verified and launched using Launch Services.
        let pathFile = try XCTUnwrap(Bundle(for: Self.self).url(forResource: "installed-app-path", withExtension: "txt"))
        let path = try String(contentsOf: pathFile, encoding: .utf8)
        let running = NSRunningApplication.runningApplications(withBundleIdentifier: "com.yt2zh.app")
        let actual = running.compactMap { $0.bundleURL?.standardizedFileURL.path }
        XCTAssertEqual(actual, [URL(fileURLWithPath: path).standardizedFileURL.path],
                       "The visible process must be the installed copy. Observed \(actual)")
        let app = XCUIApplication(bundleIdentifier: "com.yt2zh.app")
        launchedApp = app
        app.activate()
        XCTAssertEqual(app.state, .runningForeground)
        return app
    }

    private func until(_ condition: @escaping () -> Bool, seconds: Double = 30) {
        let deadline = Date().addingTimeInterval(seconds)
        while !condition(), Date() < deadline {
            RunLoop.current.run(until: Date().addingTimeInterval(0.2))
        }
        XCTAssertTrue(condition())
    }

    private func text(_ item: XCUIElement) -> String {
        [item.label, item.title, item.value as? String ?? ""].joined(separator: " ")
    }

    private func quit(_ app: XCUIApplication) {
        app.typeKey("q", modifierFlags: .command)
        let confirm = app.buttons["退出并中断任务"]
        if confirm.waitForExistence(timeout: 2) { confirm.click() }
        XCTAssertTrue(app.wait(for: .notRunning, timeout: 12))
    }

    func testFirstLaunchWithNoModels() throws {
        let app = try installedApp()
        let elements = app.descendants(matching: .any)
        let close = app.buttons["setup.close"]
        XCTAssertTrue(close.waitForExistence(timeout: 45))
        for role in ["asr", "translate", "rewrite", "tts"] {
            let state = elements["models.\(role).status"].firstMatch
            until({ state.exists && self.text(state).contains("缺少本机权重") }, seconds: 100)
            print("FIRST_INSTALL role=\(role) missing=true")
        }
        let links = elements.matching(NSPredicate(format: "label BEGINSWITH %@ OR title BEGINSWITH %@", "手动下载权重", "手动下载权重"))
        let directories = elements.matching(NSPredicate(format: "label BEGINSWITH %@ OR title BEGINSWITH %@", "选择目录", "选择目录"))
        XCTAssertEqual(links.count, 4)
        XCTAssertEqual(directories.count, 4)
        for element in links.allElementsBoundByIndex + directories.allElementsBoundByIndex {
            XCTAssertTrue(element.isEnabled)
        }
        print("FIRST_INSTALL manual_links=4 choose_directories=4")
        close.click()
        quit(app)
    }

    private func scrollTo(_ element: XCUIElement, in app: XCUIApplication) {
        let detail = app.scrollViews["job.detailScroll"]
        let scroll = detail.exists ? detail : app.scrollViews.firstMatch
        for _ in 0..<14 {
            if element.exists && element.isHittable { break }
            if scroll.exists { scroll.scroll(byDeltaX: 0, deltaY: -235) }
        }
        XCTAssertTrue(element.exists && element.isHittable)
    }

    private func clockSeconds(_ clock: XCUIElement) -> Double {
        let value = clock.value as? String ?? ""
        return Double(value.components(separatedBy: " / ").first ?? "") ?? -1
    }

    private func saturatedPixels(_ screenshot: XCUIScreenshot) throws -> Int {
        let image = try XCTUnwrap(NSBitmapImageRep(data: screenshot.pngRepresentation))
        XCTAssertGreaterThan(image.pixelsWide, 50)
        XCTAssertGreaterThan(image.pixelsHigh, 50)
        var count = 0
        for row in 3...5 {
            for column in 1...15 {
                let color = image.colorAt(x: image.pixelsWide * column / 16, y: image.pixelsHigh * row / 9)
                guard let rgb = color?.usingColorSpace(.deviceRGB) else { continue }
                let components = [rgb.redComponent, rgb.greenComponent, rgb.blueComponent]
                if components.max()! - components.min()! > 0.3 { count += 1 }
            }
        }
        return count
    }

    func testInstalledAppPlaysLocalMovieMuted() throws {
        let app = try installedApp()
        let title = app.staticTexts.matching(NSPredicate(format: "label CONTAINS[c] %@ OR value CONTAINS[c] %@", "Color bars", "Color bars")).firstMatch
        XCTAssertTrue(title.waitForExistence(timeout: 45))
        let open = app.buttons["job.openMedia"]
        if !open.exists { title.click() }
        XCTAssertTrue(open.waitForExistence(timeout: 30))
        scrollTo(open, in: app)
        open.click()
        let player = app.images["media.nativePlayer"]
        XCTAssertTrue(player.waitForExistence(timeout: 30))
        until({ self.text(player).contains("视频画面已就绪") })
        scrollTo(player, in: app)
        let colorCount = try saturatedPixels(player.screenshot())
        XCTAssertGreaterThan(colorCount, 10)
        let mute = app.buttons["media.mute"]
        scrollTo(mute, in: app)
        if !text(mute).contains("取消静音") { mute.click() }
        until({ self.text(mute).contains("取消静音") })
        print("FIRST_INSTALL colored_samples=\(colorCount) muted=true")
        let clock = app.staticTexts["media.clock"]
        let toggle = app.buttons["media.toggle"]
        XCTAssertTrue(clock.exists && toggle.isEnabled)
        XCTAssertGreaterThanOrEqual(clockSeconds(clock), 0)
        toggle.click()
        until({ self.clockSeconds(clock) >= 1 }, seconds: 6)
        toggle.click()
        until({ self.text(toggle).contains("播放") })
        let paused = clockSeconds(clock)
        let forward = app.buttons["前进五秒"]
        scrollTo(forward, in: app)
        forward.click()
        until({ abs(self.clockSeconds(clock) - paused - 5) < 0.4 })
        let seekTime = clockSeconds(clock)
        XCTAssertTrue(text(mute).contains("取消静音"))
        print("FIRST_INSTALL paused_seconds=\(paused) seek_seconds=\(seekTime) muted=true")
        quit(app)
    }
}
