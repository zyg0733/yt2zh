import Foundation
import XCTest
@testable import YT2ZHCore

final class SidecarLineBufferTests: XCTestCase {
    private func assertError(_ expected: SidecarLineBuffer.BufferError,
                             _ operation: () throws -> [String],
                             file: StaticString = #filePath, line: UInt = #line) {
        XCTAssertThrowsError(try operation(), file: file, line: line) { error in
            XCTAssertEqual(error as? SidecarLineBuffer.BufferError, expected, file: file, line: line)
        }
    }

    func testUnicodeCanBeSplitAtEveryByteBoundary() throws {
        let text = "启动成功：中文🙂 e\u{301}"
        var buffer = SidecarLineBuffer()
        for byte in text.utf8 {
            XCTAssertEqual(try buffer.append(Data([byte])), [])
        }
        XCTAssertEqual(try buffer.append(Data([0x0A])), [text])
        XCTAssertEqual(try buffer.finish(), [])
    }

    func testMultipleCRLFLinesAndEmptyLinesPreserveOrder() throws {
        var buffer = SidecarLineBuffer()
        XCTAssertEqual(try buffer.append(Data("first\r\n\r\nsecond\n\n".utf8)),
                       ["first", "", "second", ""])
        XCTAssertEqual(try buffer.finish(), [])
    }

    func testCRLFSplitBetweenChunksDoesNotConsumeBodyLimit() throws {
        var buffer = SidecarLineBuffer(maxLineBytes: 4)
        XCTAssertEqual(try buffer.append(Data("1234\r".utf8)), [])
        XCTAssertEqual(try buffer.append(Data("\nxy\r".utf8)), ["1234"])
        XCTAssertEqual(try buffer.append(Data([0x0A])), ["xy"])
        XCTAssertEqual(try buffer.finish(), [])
    }

    func testEOFFlushesUnterminatedTailOnceAndRejectsFurtherAppend() throws {
        var buffer = SidecarLineBuffer()
        XCTAssertEqual(try buffer.append(Data("complete\n最后".utf8)), ["complete"])
        XCTAssertEqual(try buffer.finish(), ["最后"])
        XCTAssertEqual(try buffer.finish(), [])
        assertError(.finished) { try buffer.append(Data()) }
    }

    func testEmptyStreamHasNoPhantomEOFLine() throws {
        var buffer = SidecarLineBuffer()
        XCTAssertEqual(try buffer.append(Data()), [])
        XCTAssertEqual(try buffer.finish(), [])
        XCTAssertEqual(try buffer.finish(), [])
    }

    func testMalformedUTF8CompleteLineTerminatesWithoutReplacementText() {
        for bytes: [UInt8] in [[0xFF, 0x0A], [0xC0, 0xAF, 0x0A], [0xED, 0xA0, 0x80, 0x0A]] {
            var buffer = SidecarLineBuffer()
            assertError(.invalidUTF8) { try buffer.append(Data(bytes)) }
            XCTAssertEqual(try buffer.finish(), [])
            assertError(.finished) { try buffer.append(Data("later\n".utf8)) }
        }
    }

    func testEOFRejectsAnIncompleteMultibyteSequence() throws {
        var buffer = SidecarLineBuffer()
        XCTAssertEqual(try buffer.append(Data([0xF0, 0x9F, 0x99])), [])
        assertError(.invalidUTF8) { try buffer.finish() }
        XCTAssertEqual(try buffer.finish(), [])
        assertError(.finished) { try buffer.append(Data([0x82])) }
    }

    func testInvalidUTF8AcrossChunksIsRejectedWhenLineCompletes() throws {
        var buffer = SidecarLineBuffer()
        XCTAssertEqual(try buffer.append(Data([0xE4])), [])
        XCTAssertEqual(try buffer.append(Data([0x41])), [])
        assertError(.invalidUTF8) { try buffer.append(Data([0x0A])) }
    }

    func testLimitCountsUTF8BytesAndAcceptsExactBoundary() throws {
        var exact = SidecarLineBuffer(maxLineBytes: 7)
        XCTAssertEqual(try exact.append(Data("中🙂\n".utf8)), ["中🙂"])
        var tooShort = SidecarLineBuffer(maxLineBytes: 6)
        assertError(.lineTooLong) { try tooShort.append(Data("中🙂\n".utf8)) }
    }

    func testLongLineFailsAcrossChunksBeforeDelimiterAndCannotResume() throws {
        var buffer = SidecarLineBuffer(maxLineBytes: 4)
        XCTAssertEqual(try buffer.append(Data("1234".utf8)), [])
        assertError(.lineTooLong) { try buffer.append(Data("5".utf8)) }
        XCTAssertEqual(try buffer.finish(), [])
        assertError(.finished) { try buffer.append(Data([0x0A])) }
    }

    func testExtraCRRequiresLFAndCannotExpandTheBound() throws {
        var eof = SidecarLineBuffer(maxLineBytes: 4)
        XCTAssertEqual(try eof.append(Data("1234\r".utf8)), [])
        assertError(.lineTooLong) { try eof.finish() }
        var nextByte = SidecarLineBuffer(maxLineBytes: 4)
        XCTAssertEqual(try nextByte.append(Data("1234\r".utf8)), [])
        assertError(.lineTooLong) { try nextByte.append(Data([0x0D])) }
    }

    func testLargeChunkOfBoundedLinesIsNotLimitedByTotalChunkSize() throws {
        var buffer = SidecarLineBuffer(maxLineBytes: 4)
        let chunk = Data(String(repeating: "1234\n", count: 10000).utf8)
        let lines = try buffer.append(chunk)
        XCTAssertEqual(lines.count, 10000)
        XCTAssertTrue(lines.allSatisfy { $0 == "1234" })
        XCTAssertEqual(try buffer.finish(), [])
    }

    func testCancelDiscardsPartialUTF8TailAndClosesTheBuffer() throws {
        var buffer = SidecarLineBuffer()
        XCTAssertEqual(try buffer.append(Data("visible\n".utf8)), ["visible"])
        XCTAssertEqual(try buffer.append(Data([0xF0, 0x9F])), [])
        buffer.cancel()
        buffer.cancel()
        XCTAssertEqual(try buffer.finish(), [])
        assertError(.finished) { try buffer.append(Data([0x99, 0x82, 0x0A])) }
    }

    func testBareCRIsContentAtEOFAndOnlyOneCRIsStrippedBeforeLF() throws {
        var eof = SidecarLineBuffer(maxLineBytes: 4)
        XCTAssertEqual(try eof.append(Data("abc\r".utf8)), [])
        XCTAssertEqual(try eof.finish(), ["abc\r"])
        var doubled = SidecarLineBuffer(maxLineBytes: 4)
        XCTAssertEqual(try doubled.append(Data("abc\r\r\n".utf8)), ["abc\r"])
    }

    func testZeroBodyLimitAllowsOnlyEmptyLFOrCRLFLines() throws {
        var buffer = SidecarLineBuffer(maxLineBytes: 0)
        XCTAssertEqual(try buffer.append(Data("\n\r\n".utf8)), ["", ""])
        assertError(.lineTooLong) { try buffer.append(Data("x".utf8)) }
    }
}
