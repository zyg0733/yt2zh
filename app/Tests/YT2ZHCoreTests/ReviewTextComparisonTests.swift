import XCTest
@testable import YT2ZHCore

final class ReviewTextComparisonTests: XCTestCase {
    private func comparison(_ original: String, _ revised: String,
                            file: StaticString = #filePath, line: UInt = #line) -> ReviewTextComparison {
        let value = ReviewTextComparison.compare(original: original, revised: revised)
        XCTAssertTrue(value.original.map(\.text).joined().utf8.elementsEqual(original.utf8), file: file, line: line)
        XCTAssertTrue(value.revised.map(\.text).joined().utf8.elementsEqual(revised.utf8), file: file, line: line)
        XCTAssertEqual(value.hasChanges, !original.utf8.elementsEqual(revised.utf8), file: file, line: line)
        XCTAssertFalse(value.original.contains { $0.change == .inserted || $0.text.isEmpty }, file: file, line: line)
        XCTAssertFalse(value.revised.contains { $0.change == .removed || $0.text.isEmpty }, file: file, line: line)
        for side in [value.original, value.revised] {
            XCTAssertFalse(zip(side, side.dropFirst()).contains { $0.change == $1.change }, file: file, line: line)
        }
        return value
    }

    func testIdenticalAndEmptyTextHaveNoChanges() {
        XCTAssertEqual(comparison("", "").original, [])
        let text = "Claude Code：保持原样。\n"
        XCTAssertEqual(comparison(text, text).original, [ReviewTextFragment(text: text, change: .unchanged)])
    }

    func testInsertionsRemainOnRevisedSide() {
        for (before, after, inserted) in [("", "新增", "新增"), ("听我", "请听我", "请"),
                                          ("听我", "听听我", "听"), ("听我", "听我！", "！")] {
            let value = comparison(before, after)
            XCTAssertEqual(value.revised.filter { $0.change == .inserted }.map(\.text).joined(), inserted)
            XCTAssertTrue(value.original.allSatisfy { $0.change == .unchanged })
        }
    }

    func testDeletionsRemainOnOriginalSide() {
        for (before, after, removed) in [("删除", "", "删除"), ("请听我", "听我", "请"),
                                         ("听听我", "听我", "听"), ("听我！", "听我", "！")] {
            let value = comparison(before, after)
            XCTAssertEqual(value.original.filter { $0.change == .removed }.map(\.text).joined(), removed)
            XCTAssertTrue(value.revised.allSatisfy { $0.change == .unchanged })
        }
    }

    func testLostObjectAndNegationAreVisible() {
        for (before, after, removed) in [("为何听我的？", "为何听？", "我的"),
                                         ("我不喜欢它。", "我喜欢它。", "不")] {
            let value = comparison(before, after)
            XCTAssertEqual(value.original.filter { $0.change == .removed }.map(\.text), [removed])
            XCTAssertTrue(value.revised.allSatisfy { $0.change == .unchanged })
        }
    }

    func testSeparateEditsRetainUnchangedTextBetweenThem() {
        let value = comparison("A1-B2-C3", "A4-B5-C3")
        XCTAssertEqual(value.original.filter { $0.change == .removed }.map(\.text), ["1", "2"])
        XCTAssertEqual(value.revised.filter { $0.change == .inserted }.map(\.text), ["4", "5"])
        XCTAssertTrue(value.original.contains(ReviewTextFragment(text: "-B", change: .unchanged)))
    }

    func testMixedTextKeepsEmojiAndCombiningCharactersWhole() {
        let value = comparison("Claude 👩🏽‍💻说：e\u{301}！", "Claude 👨🏽‍💻说：e\u{301}？")
        XCTAssertEqual(value.original.filter { $0.change == .removed }.map(\.text), ["👩🏽‍💻", "！"])
        XCTAssertEqual(value.revised.filter { $0.change == .inserted }.map(\.text), ["👨🏽‍💻", "？"])
        XCTAssertTrue(value.original.contains(ReviewTextFragment(text: "说：e\u{301}", change: .unchanged)))
    }

    func testCanonicalEquivalenceDoesNotNormalizeEitherSide() {
        let value = comparison("é", "e\u{301}")
        XCTAssertEqual(value.original.map(\.change), [.removed])
        XCTAssertEqual(value.revised.map(\.change), [.inserted])
    }

    func testWhitespaceAndLineBreaksAreComparedWithoutTrimming() {
        let value = comparison("A \nB", "A\tB ")
        XCTAssertEqual(value.original.filter { $0.change == .removed }.map(\.text).joined(), " \n")
        XCTAssertEqual(value.revised.filter { $0.change == .inserted }.map(\.text).joined(), "\t ")
    }

    func testLargeUnrelatedMiddleUsesConservativeWholeMiddleHighlights() {
        let before = String(repeating: "甲", count: 600) + "相同中段" + String(repeating: "乙", count: 600)
        let after = String(repeating: "乙", count: 600) + "相同中段" + String(repeating: "甲", count: 600)
        let value = comparison("开头" + before + "末尾", "开头" + after + "末尾")
        XCTAssertEqual(value.original, [ReviewTextFragment(text: "开头", change: .unchanged),
                                        ReviewTextFragment(text: before, change: .removed),
                                        ReviewTextFragment(text: "末尾", change: .unchanged)])
        XCTAssertEqual(value.revised, [ReviewTextFragment(text: "开头", change: .unchanged),
                                       ReviewTextFragment(text: after, change: .inserted),
                                       ReviewTextFragment(text: "末尾", change: .unchanged)])
    }

    func testLongSharedContextLeavesOnlyActualSmallEditHighlighted() {
        let prefix = String(repeating: "原文", count: 5_000)
        let suffix = String(repeating: "后文", count: 5_000)
        let value = comparison(prefix + "不" + suffix, prefix + "仍" + suffix)
        XCTAssertEqual(value.original.filter { $0.change == .removed }.map(\.text), ["不"])
        XCTAssertEqual(value.revised.filter { $0.change == .inserted }.map(\.text), ["仍"])
    }
}
