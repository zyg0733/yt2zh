import XCTest
@testable import YT2ZHCore

final class ServerEventBufferTests: XCTestCase {
    func testMultipleEventsRemainSeparate() throws {
        var f = ServerEventBuffer()
        XCTAssertEqual(try f.append(Data("data: one\n\ndata: two\n\n".utf8)), ["one", "two"])
    }
    func testCRLFRetainsEventBoundary() throws {
        var f = ServerEventBuffer()
        XCTAssertEqual(try f.append(Data("data: one\r\n\r\ndata: two\r\n\r\n".utf8)), ["one", "two"])
    }
    func testSplitUnicodeAndBlankLines() throws {
        var f = ServerEventBuffer(); var result: [String] = []
        for byte in "data: 中文\n\n".utf8 { result += try f.append(Data([byte])) }
        XCTAssertEqual(result, ["中文"])
    }
    func testMultilineDataAndIgnoredFields() throws {
        var f = ServerEventBuffer()
        XCTAssertEqual(try f.append(Data(": heartbeat\nevent: ignored\nid: 1\ndata: first\ndata: second\n\n".utf8)), ["first\nsecond"])
    }
    func testOneOptionalSpaceOnly() throws {
        var f = ServerEventBuffer()
        XCTAssertEqual(try f.append(Data("data:  two\n\n".utf8)), [" two"])
    }
    func testEmptyBlocksProduceNoEvents() throws {
        var f = ServerEventBuffer()
        XCTAssertEqual(try f.append(Data("\n\n:comment\n\n".utf8)), [])
    }
    func testEOFDispatchesUnterminatedFrame() throws {
        var f = ServerEventBuffer()
        XCTAssertEqual(try f.append(Data("data: final".utf8)), [])
        XCTAssertEqual(try f.finish(), ["final"])
        XCTAssertEqual(try f.finish(), [])
    }
    func testEventLimitCountsSeparatingNewline() throws {
        var f = ServerEventBuffer(maxEventBytes: 3)
        XCTAssertEqual(try f.append(Data("data: a\ndata: b\n\n".utf8)), ["a\nb"])
        XCTAssertThrowsError(try f.append(Data("data: a\ndata: bc\n".utf8)))
    }
    func testLineLimitWithoutTerminator() throws {
        var f = ServerEventBuffer(maxLineBytes: 8)
        XCTAssertThrowsError(try f.append(Data("data: abc".utf8)))
    }
    func testInvalidUTF8CannotBecomePayload() throws {
        var f = ServerEventBuffer()
        XCTAssertThrowsError(try f.append(Data([0x64,0x61,0x74,0x61,0x3a,0x20,0xff,0x0a])))
    }
}
