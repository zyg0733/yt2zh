import XCTest
import Foundation
import AppKit

/// Runs against the application's actual Python/HTTP/Mock-media pipeline.
/// A generated test-bundle resource selects the explicitly prepared interpreter.
/// Missing prerequisites are errors, never skipped/synthetic successes.
@MainActor
final class MediaWorkflowTests: XCTestCase {
    private var app: XCUIApplication!
    private var root: URL!
    private var ready = false

    override func setUp() async throws {
        try await MainActor.run { try self.prepareApplication() }
    }
    private func prepareApplication() throws {
        continueAfterFailure = false
        let fixture = try NativeUITestFixture.load(testName: name, className: String(describing: Self.self), bundle: Bundle(for: Self.self))
        root = fixture.root
        app = XCUIApplication()
        app.launchArguments = ["-yt2zh.setup.dismissed.v1", "YES"]
        fixture.configure(app)
        app.launch()
        let newJob = app.buttons["toolbar.newJob"]
        guard newJob.waitForExistence(timeout: 30) else {
            throw startupFailure("Isolated application did not present its main window")
        }
        let startup = XCTNSPredicateExpectation(predicate: NSPredicate(format: "isEnabled == true"), object: newJob)
        guard XCTWaiter.wait(for: [startup], timeout: 20) == .completed else {
            throw startupFailure("Isolated sidecar did not become ready")
        }
        ready = true
    }
    private func startupFailure(_ message: String) -> NSError {
        let state = app.debugDescription
        print("Isolated startup state:\n" + state)
        for text in app.sheets.staticTexts.allElementsBoundByIndex {
            print("Isolated startup message: " + text.label + " / " + String(describing: text.value))
        }
        let attachment = XCTAttachment(string: state)
        attachment.name = "Isolated startup accessibility state"; attachment.lifetime = .keepAlways; add(attachment)
        return NSError(domain: "yt2zh.NativeTestStartup", code: 2,
            userInfo: [NSLocalizedDescriptionKey: message + "; startup state attached"])
    }
    override func tearDown() async throws {
        await MainActor.run { self.finishApplication() }
    }
    private func finishApplication() {
        guard let app else { return }
        if !ready {
            let dismissError = app.buttons["好"]
            if dismissError.exists && dismissError.isEnabled { dismissError.click() }
            app.terminate()
            if let root {
                let attachment = XCTAttachment(string: "Failed isolated startup retained: " + root.path)
                attachment.lifetime = .keepAlways; add(attachment)
            }
            return
        }
        // Use the application's normal quit path so it can stop its own sidecar.
        // Keep synthetic media on disk even on success: never delete files while
        // an unobserved child process might still hold them after a failure.
        if app.state != .notRunning {
            for id in ["review.close", "storage.close", "newJob.cancel"] {
                let button = app.buttons[id]
                if button.exists && button.isEnabled { button.click() }
            }
            let keep = app.buttons["review.keepDraft"]
            if keep.exists { keep.click() }
            app.typeKey("q", modifierFlags: .command)
            let interrupt = app.buttons["退出并中断任务"]
            if interrupt.waitForExistence(timeout: 2) { interrupt.click() }
            if !app.wait(for: .notRunning, timeout: 10) {
                app.terminate()
                XCTFail("Normal application termination did not complete; synthetic directory retained")
            }
        }
        if let root {
            let attachment = XCTAttachment(string: "Isolated synthetic artifacts: " + root.path)
            attachment.lifetime = .keepAlways
            add(attachment)
        }
    }
    private func expect(_ predicate: NSPredicate, on element: Any, timeout: TimeInterval = 20) {
        let exp = XCTNSPredicateExpectation(predicate: predicate, object: element)
        XCTAssertEqual(XCTWaiter.wait(for: [exp], timeout: timeout), .completed)
    }
    private func createCompletedJob(source: String = "source.wav") {
        app.buttons["toolbar.newJob"].click()
        XCTAssertTrue(app.textFields["newJob.source"].waitForExistence(timeout: 10))
        XCTAssertTrue((app.textFields["newJob.source"].value as? String)?.contains("source.wav") == true)
        if source != "source.wav" {
            let field = app.textFields["newJob.source"]
            field.click(); field.typeKey("a", modifierFlags: .command); field.typeText(root.appendingPathComponent(source).path)
            expect(NSPredicate(format: "value ENDSWITH %@", source), on: field)
        }
        XCTAssertTrue(app.descendants(matching: .any)["newJob.mediaInfo"].waitForExistence(timeout: 20))
        let create = app.buttons["newJob.create"]
        expect(NSPredicate(format: "isEnabled == true"), on: create)
        create.click()
        XCTAssertTrue(app.descendants(matching: .any)["job.state.done"].waitForExistence(timeout: 90))
    }
    private func openReview() -> XCUIElement {
        app.typeKey("e", modifierFlags: [.command, .shift])
        let editor = app.textViews.matching(NSPredicate(format: "identifier BEGINSWITH %@", "review.edit.")).firstMatch
        XCTAssertTrue(editor.waitForExistence(timeout: 20))
        return editor
    }
    func testVideoTrackSwitchKeepsFrameClockAndSaveReleasesLease() async throws {
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("source.mp4").path))
        createCompletedJob(source: "source.mp4")
        _ = openReview()
        print("Opened video review accessibility state:\n" + app.debugDescription)
        let player = app.images["media.nativePlayer"]
        XCTAssertTrue(player.waitForExistence(timeout: 20))
        expect(NSPredicate(format: "value == %@", "视频画面已就绪"), on: player)
        let original = app.radioButtons["原声"]
        let dubbed = app.radioButtons["中文配音"]
        XCTAssertTrue(dubbed.waitForExistence(timeout: 15))
        let clock = app.staticTexts["media.clock"]
        XCTAssertTrue(clock.waitForExistence(timeout: 10))
        let initialClock = clock.value as? String ?? clock.label
        app.buttons["media.toggle"].click()
        expect(NSPredicate(format: "value != %@ AND value ENDSWITH ' 秒'", initialClock), on: clock, timeout: 10)
        app.buttons["media.toggle"].click()
        try await Task.sleep(for: .milliseconds(180))
        let before = clock.value as? String ?? clock.label
        let originalFrame = player.screenshot()
        let pixelsBefore = try framePixels(originalFrame)
        XCTAssertGreaterThan(stride(from: 0, to: pixelsBefore.count, by: 3).filter { index in
            Int(pixelsBefore[index...index + 2].max()!) - Int(pixelsBefore[index...index + 2].min()!) > 40
        }.count, 10, "Synthetic test pattern must be drawn by the video layer")
        dubbed.click()
        expect(NSPredicate(format: "value == %@", before), on: clock)
        XCTAssertTrue(player.exists)
        XCTAssertEqual(try framePixels(player.screenshot()), pixelsBefore, "Paused video frame changed when selecting dubbed audio")
        original.click()
        expect(NSPredicate(format: "value == %@", before), on: clock)
        let frame = XCTAttachment(screenshot: app.screenshot())
        frame.name = "Same video frame after original and dubbed track switch"; frame.lifetime = .keepAlways; add(frame)
        let timeline = app.sliders["media.timeline"]
        XCTAssertTrue(timeline.isHittable)
        timeline.adjust(toNormalizedSliderPosition: 0.2)
        print("Video clock after native slider gesture: \(String(describing: clock.value)); slider: \(String(describing: timeline.value))")
        expect(NSPredicate(format: "value MATCHES '^2[.][1-7] / .*'"), on: clock)
        XCTAssertTrue(app.descendants(matching: .any)["media.activeSubtitle"].waitForExistence(timeout: 10))
        XCTAssertTrue(app.descendants(matching: .any).matching(NSPredicate(format: "identifier BEGINSWITH %@", "review.active.")).firstMatch.waitForExistence(timeout: 10))
        let editors = app.textViews.matching(NSPredicate(format: "identifier BEGINSWITH %@", "review.edit.")).allElementsBoundByIndex
        guard let editor = editors.first(where: { $0.isHittable }) else {
            print("No visible editor after subtitle following:\n" + app.debugDescription)
            XCTFail("Subtitle following must leave a visible editor to edit")
            return
        }
        editor.click(); editor.typeText("播放后保存")
        app.buttons["review.save"].click()
        expect(NSPredicate(format: "isEnabled == false"), on: app.buttons["review.save"])
        XCTAssertFalse(player.exists)
        app.buttons["review.close"].click()
        XCTAssertTrue(app.descendants(matching: .any)["review.result.stale"].waitForExistence(timeout: 20))
    }
    private func framePixels(_ screenshot: XCUIScreenshot) throws -> [UInt8] {
        guard let image = NSBitmapImageRep(data: screenshot.pngRepresentation), image.pixelsWide > 20, image.pixelsHigh > 20 else {
            throw NSError(domain: "yt2zh.VideoFrameTest", code: 1, userInfo: [NSLocalizedDescriptionKey: "Video frame screenshot is empty"])
        }
        var pixels = [UInt8]()
        // Avoid the workbench's title and subtitle overlays when comparing
        // the paused video pixels after an audio-only track change.
        for row in 3...5 {
            for column in 1...15 {
                guard let color = image.colorAt(x: image.pixelsWide * column / 16, y: image.pixelsHigh * row / 9)?.usingColorSpace(.deviceRGB) else { continue }
                pixels += [color.redComponent, color.greenComponent, color.blueComponent].map { UInt8(max(0, min(255, ($0 * 255).rounded()))) }
            }
        }
        return pixels
    }
    func testLocalMediaCompletesAndOriginalIsPreserved() throws {
        let before = try Data(contentsOf: root.appendingPathComponent("source.wav"))
        createCompletedJob()
        XCTAssertEqual(try Data(contentsOf: root.appendingPathComponent("source.wav")), before)
        XCTAssertTrue(app.buttons["job.manageStorage"].exists)
    }
    func testRestartKeepsTaskAndSourceAndReleasesPreview() async throws {
        let source = root.appendingPathComponent("source.wav")
        let originalSource = try Data(contentsOf: source)
        createCompletedJob()
        let jobs = root.appendingPathComponent("jobs", isDirectory: true)
        func taskDirectories() throws -> [URL] {
            try FileManager.default.contentsOfDirectory(at: jobs, includingPropertiesForKeys: nil)
                .filter { FileManager.default.fileExists(atPath: $0.appendingPathComponent("job.json").path) }
        }
        let originalTasks = try taskDirectories()
        XCTAssertEqual(originalTasks.count, 1)
        let task = try XCTUnwrap(originalTasks.first)
        let statusFile = task.appendingPathComponent("job.json")
        let originalStatus = try Data(contentsOf: statusFile)
        let originalModified = try XCTUnwrap(try FileManager.default.attributesOfItem(atPath: statusFile.path)[.modificationDate] as? Date)
        let output = task.appendingPathComponent("07_output.wav")
        let originalOutput = try Data(contentsOf: output)
        let previous = task.appendingPathComponent(".review_previous.json")
        XCTAssertFalse(FileManager.default.fileExists(atPath: previous.path))

        let openMedia = app.buttons["job.openMedia"]
        XCTAssertTrue(openMedia.waitForExistence(timeout: 10))
        let details = app.scrollViews["job.detailScroll"]
        for _ in 0..<6 {
            if openMedia.isHittable { break }
            details.scroll(byDeltaX: 0, deltaY: -300)
        }
        XCTAssertTrue(openMedia.isHittable)
        openMedia.click()
        // The clock is presented only after the real media-open operation has
        // acquired its backend read lease and attached the AVPlayer item.
        XCTAssertTrue(app.staticTexts["media.clock"].waitForExistence(timeout: 20))

        let restart = app.buttons["job.restart"]
        for _ in 0..<6 {
            if restart.isHittable { break }
            details.scroll(byDeltaX: 0, deltaY: 300)
        }
        expect(NSPredicate(format: "isHittable == true AND isEnabled == true"), on: restart)
        restart.click()
        let confirm = app.buttons["从头重新生成"]
        XCTAssertTrue(confirm.waitForExistence(timeout: 10))
        let cancel = app.buttons["取消"]
        XCTAssertTrue(cancel.exists)
        cancel.click()
        expect(NSPredicate(format: "exists == false"), on: confirm)
        XCTAssertEqual(try Data(contentsOf: output), originalOutput, "Canceling restart must preserve the existing result")
        XCTAssertEqual(try Data(contentsOf: statusFile), originalStatus, "Canceling restart must not mutate the task")
        XCTAssertFalse(FileManager.default.fileExists(atPath: previous.path), "Canceling must not begin backup or regeneration")
        XCTAssertTrue(app.staticTexts["media.clock"].exists, "Canceling must leave the existing preview open")

        restart.click()
        XCTAssertTrue(confirm.waitForExistence(timeout: 10))
        confirm.click()
        func waitForSyntheticState(_ condition: () -> Bool, message: String) async throws {
            let deadline = Date().addingTimeInterval(90)
            while !condition(), Date() < deadline {
                try await Task.sleep(for: .milliseconds(200))
            }
            XCTAssertTrue(condition(), message)
        }
        try await waitForSyntheticState({ FileManager.default.fileExists(atPath: previous.path) },
            message: "Restart must create a real previous-result backup before replacing outputs")
        try await waitForSyntheticState({
            guard let data = try? Data(contentsOf: statusFile),
                  let status = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let attributes = try? FileManager.default.attributesOfItem(atPath: statusFile.path),
                  let modified = attributes[.modificationDate] as? Date else { return false }
            return status["state"] as? String == "done" && modified > originalModified
        }, message: "Restart must finish the same task; a held preview lease must not leave it busy")
        XCTAssertEqual(try taskDirectories().map(\.lastPathComponent), originalTasks.map(\.lastPathComponent),
                       "Restart must reuse the existing task instead of creating a duplicate")
        XCTAssertEqual(try Data(contentsOf: source), originalSource, "Restart must preserve the synthetic source bytes")
        XCTAssertTrue(FileManager.default.fileExists(atPath: output.path))
        XCTAssertTrue(app.descendants(matching: .any)["job.state.done"].waitForExistence(timeout: 20))
        expect(NSPredicate(format: "exists == false"), on: app.staticTexts["media.clock"])
        expect(NSPredicate(format: "isEnabled == true"), on: restart)
        expect(NSPredicate(format: "isEnabled == true"), on: app.buttons["job.manageStorage"])
    }
    func testInvalidInputDoesNotCreateTask() throws {
        app.buttons["toolbar.newJob"].click()
        let field = app.textFields["newJob.source"]
        XCTAssertTrue(field.waitForExistence(timeout: 10))
        let missingSource = root.appendingPathComponent("missing.wav").path
        field.click(); field.typeKey("a", modifierFlags: .command); field.typeText(missingSource)
        expect(NSPredicate(format: "value == %@", missingSource), on: field)
        XCTAssertTrue(app.descendants(matching: .any)["newJob.mediaError"].waitForExistence(timeout: 5))
        expect(NSPredicate(format: "isEnabled == false"), on: app.buttons["newJob.create"])
        let jobs = try FileManager.default.contentsOfDirectory(at: root.appendingPathComponent("jobs"), includingPropertiesForKeys: nil)
        XCTAssertFalse(jobs.contains { FileManager.default.fileExists(atPath: $0.appendingPathComponent("job.json").path) },
                       "Invalid media input created a task record")
        app.buttons["newJob.cancel"].click()
    }
    func testSourceLayoutStaysStableForTypedURLs() throws {
        app.buttons["toolbar.newJob"].click()
        let field = app.textFields["newJob.source"]
        XCTAssertTrue(field.waitForExistence(timeout: 10))
        replaceSource(field, with: "")
        let emptyFrame = sourceLayoutSnapshot("Empty source")

        let valid = "https://www.youtube.com/watch?v=mockSrc0--A"
        replaceSource(field, with: valid)
        XCTAssertTrue(app.descendants(matching: .any)["newJob.urlValid"].waitForExistence(timeout: 5))
        assertSameSourceFrame(sourceLayoutSnapshot("Typed URL"), as: emptyFrame)

        let longValid = valid + "&feature=" + String(repeating: "longtracking", count: 8)
        replaceSource(field, with: longValid)
        XCTAssertTrue(app.descendants(matching: .any)["newJob.urlValid"].exists)
        assertSameSourceFrame(sourceLayoutSnapshot("Typed long URL"), as: emptyFrame)

        let invalid = "https://example.invalid/" + String(repeating: "longpath", count: 16)
        replaceSource(field, with: invalid)
        XCTAssertFalse(app.descendants(matching: .any)["newJob.urlValid"].exists)
        app.buttons["newJob.create"].click()
        XCTAssertTrue(app.descendants(matching: .any)["newJob.validationError"].waitForExistence(timeout: 5))
        assertSameSourceFrame(sourceLayoutSnapshot("Rejected long URL"), as: emptyFrame)
        try assertNoSourceTaskCreated()
    }
    func testSourcePasteUsesSyntheticClipboardAndKeepsLayout() throws {
        // This uniquely named board belongs only to this validated fixture.
        // Neither the runner nor the isolated App reads NSPasteboard.general.
        let clipboard = NSPasteboard(name: .init(root.lastPathComponent))
        defer { clipboard.releaseGlobally() }
        let pasted = "https://www.youtube.com/watch?v=mockSrc0--A&feature="
            + String(repeating: "tracking", count: 18)
        clipboard.clearContents()
        XCTAssertTrue(clipboard.setString("  " + pasted + "\n", forType: .string))
        app.buttons["toolbar.newJob"].click()
        let field = app.textFields["newJob.source"]
        XCTAssertTrue(field.waitForExistence(timeout: 10))
        replaceSource(field, with: "not-a-video")
        app.buttons["newJob.create"].click()
        XCTAssertTrue(app.descendants(matching: .any)["newJob.validationError"].waitForExistence(timeout: 5))
        let beforePaste = sourceLayoutSnapshot("Before synthetic paste")
        app.buttons["newJob.paste"].click()
        expect(NSPredicate(format: "value == %@", pasted), on: field)
        XCTAssertTrue(app.descendants(matching: .any)["newJob.urlValid"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.descendants(matching: .any)["newJob.validationError"].exists)
        assertSameSourceFrame(sourceLayoutSnapshot("Pasted long URL"), as: beforePaste)
        replaceSource(field, with: "https://youtu.be/mockSrc0--A")
        XCTAssertTrue(app.descendants(matching: .any)["newJob.urlValid"].exists,
                      "A pasted URL must remain editable")
        try assertNoSourceTaskCreated()
    }
    private func replaceSource(_ field: XCUIElement, with value: String) {
        field.click()
        field.typeKey("a", modifierFlags: .command)
        if value.isEmpty { field.typeKey(.delete, modifierFlags: []) }
        else { field.typeText(value) }
        expect(NSPredicate(format: "value == %@", value), on: field)
    }
    private func sourceLayoutSnapshot(_ name: String) -> CGRect {
        let card = app.descendants(matching: .any)["newJob.sourceCard"]
        let field = app.textFields["newJob.source"]
        let paste = app.buttons["newJob.paste"]
        let file = app.buttons["newJob.chooseFile"]
        XCTAssertTrue(card.exists)
        XCTAssertTrue(field.isHittable)
        XCTAssertTrue(paste.isHittable)
        XCTAssertTrue(file.isHittable)
        let bounds = card.frame
        for element in [field, paste, file] {
            XCTAssertGreaterThan(element.frame.width, 0)
            XCTAssertGreaterThanOrEqual(element.frame.minX, bounds.minX)
            XCTAssertLessThanOrEqual(element.frame.maxX, bounds.maxX)
            XCTAssertGreaterThanOrEqual(element.frame.minY, bounds.minY)
            XCTAssertLessThanOrEqual(element.frame.maxY, bounds.maxY)
        }
        XCTAssertGreaterThan(field.frame.width, 400, "The source field must own the card's full content width")
        XCTAssertGreaterThanOrEqual(paste.frame.minY, field.frame.maxY,
                                    "Action buttons must not squeeze or overlap the source field")
        XCTAssertLessThanOrEqual(paste.frame.maxX, file.frame.minX)
        XCTAssertEqual(paste.frame.midY, file.frame.midY, accuracy: 2)
        let screenshot = XCTAttachment(screenshot: app.screenshot())
        screenshot.name = name; screenshot.lifetime = .keepAlways; add(screenshot)
        let geometry = XCTAttachment(string: "card=\(bounds); source=\(field.frame); paste=\(paste.frame); file=\(file.frame)")
        geometry.name = name + " geometry"; geometry.lifetime = .keepAlways; add(geometry)
        return field.frame
    }
    private func assertSameSourceFrame(_ frame: CGRect, as original: CGRect) {
        XCTAssertEqual(frame.minX, original.minX, accuracy: 2)
        XCTAssertEqual(frame.minY, original.minY, accuracy: 2)
        XCTAssertEqual(frame.width, original.width, accuracy: 2)
        XCTAssertEqual(frame.height, original.height, accuracy: 2)
    }
    private func assertNoSourceTaskCreated() throws {
        let jobs = try FileManager.default.contentsOfDirectory(at: root.appendingPathComponent("jobs"), includingPropertiesForKeys: nil)
        XCTAssertFalse(jobs.contains { FileManager.default.fileExists(atPath: $0.appendingPathComponent("job.json").path) },
                       "Typing, rejecting or pasting a source must not create or download a task")
    }
    func testDraftSurvivesClosingAndReopeningWorkspace() {
        createCompletedJob()
        let editor = openReview(); editor.click(); editor.typeKey(.end, modifierFlags: .command); editor.typeText(" 本地草稿检查")
        app.buttons["review.close"].click()
        XCTAssertTrue(app.buttons["review.keepDraft"].waitForExistence(timeout: 5))
        app.buttons["review.keepDraft"].click()
        expect(NSPredicate(format: "exists == false"), on: app.buttons["review.close"])
        let reopened = openReview()
        expect(NSPredicate(format: "value CONTAINS %@", "本地草稿检查"), on: reopened)
    }
    func testSavedEditMakesOldResultStale() {
        createCompletedJob()
        let editor = openReview(); editor.click(); editor.typeText("修订检查")
        app.buttons["review.save"].click()
        expect(NSPredicate(format: "isEnabled == false"), on: app.buttons["review.save"])
        expect(NSPredicate(format: "isEnabled == true"), on: app.buttons["review.close"])
        app.buttons["review.close"].click()
        XCTAssertTrue(app.descendants(matching: .any)["review.result.stale"].waitForExistence(timeout: 20))
    }
    func testStoragePanelHasSeparateOperations() {
        createCompletedJob()
        app.buttons["job.manageStorage"].click()
        XCTAssertTrue(app.buttons["storage.cleanup"].waitForExistence(timeout: 15))
        XCTAssertTrue(app.buttons["storage.deleteRecord"].exists)
        app.buttons["storage.close"].click()
        XCTAssertTrue(app.descendants(matching: .any)["job.state.done"].exists)
    }
    func testSegmentPlaybackShowsOnlyCurrentDurationAndReferenceCanRefresh() {
        createCompletedJob()
        _ = openReview()
        let seek = app.buttons.matching(NSPredicate(format: "identifier BEGINSWITH %@", "review.seek.")).firstMatch
        XCTAssertTrue(seek.waitForExistence(timeout: 10)); seek.click()
        let duration = app.descendants(matching: .any).matching(NSPredicate(format: "identifier BEGINSWITH %@", "review.duration.")).firstMatch
        XCTAssertTrue(duration.waitForExistence(timeout: 10))
        app.buttons["review.close"].click()
        let reference = app.descendants(matching: .any)["reference.snapshot"]
        XCTAssertTrue(reference.waitForExistence(timeout: 10))
        let disclosure = app.disclosureTriangles.matching(NSPredicate(format: "label == %@", "实际使用的参考音频")).firstMatch
        XCTAssertTrue(disclosure.waitForExistence(timeout: 10))
        let details = app.scrollViews.containing(.any, identifier: "reference.snapshot").firstMatch
        XCTAssertTrue(details.waitForExistence(timeout: 5))
        func visibleDisclosure() -> Bool {
            let frame = disclosure.frame
            return disclosure.isHittable && frame.origin.x.isFinite && frame.origin.y.isFinite &&
                frame.width.isFinite && frame.height.isFinite && !frame.isEmpty
        }
        for _ in 0..<3 {
            if visibleDisclosure() { break }
            details.scroll(byDeltaX: 0, deltaY: -300)
        }
        guard visibleDisclosure() else {
            let attachment = XCTAttachment(string: app.debugDescription)
            attachment.name = "Reference disclosure is outside the visible detail view"
            attachment.lifetime = .keepAlways; add(attachment)
            XCTFail("Reference disclosure must be visible and hittable before expanding")
            return
        }
        // The native disclosure arrow sits inside the detail view's padding;
        // its accessibility rectangle also includes the leading label inset.
        disclosure.coordinate(withNormalizedOffset: CGVector(dx: 0.17, dy: 0.5)).click()
        let expanded = XCTNSPredicateExpectation(predicate: NSPredicate(format: "value == 1 OR value == '1'"), object: disclosure)
        guard XCTWaiter.wait(for: [expanded], timeout: 20) == .completed else {
            let state = app.debugDescription
            print("Reference disclosure did not expand:\n" + state)
            let attachment = XCTAttachment(string: state)
            attachment.name = "Reference disclosure did not expand"
            attachment.lifetime = .keepAlways; add(attachment)
            XCTFail("Reference disclosure did not expand after clicking its visible arrow")
            return
        }
        let refresh = app.descendants(matching: .any)["reference.refresh"]
        guard refresh.waitForExistence(timeout: 10) else {
            let state = app.debugDescription
            print("Expanded reference accessibility state:\n" + state)
            let attachment = XCTAttachment(string: state)
            attachment.name = "Expanded reference accessibility state"
            attachment.lifetime = .keepAlways; add(attachment)
            XCTFail("Expanded reference must present its refresh operation")
            return
        }
        refresh.click()
        XCTAssertTrue(app.descendants(matching: .any)["job.state.done"].exists)
    }
}
