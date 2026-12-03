import Foundation

/// Text offsets are Unicode scalar offsets, with an exclusive end. They are
/// independent of UTF-16, grapheme counts and service-specific tokenization.
struct ManifestWordCue: Codable, Equatable, Sendable {
    let segmentID: Int
    let text: String
    let startMS: Int64
    let endMS: Int64
    let textStart: Int
    let textEnd: Int
    enum CodingKeys: String, CodingKey {
        case segmentID = "segment_id", text, startMS = "start_ms", endMS = "end_ms"
        case textStart = "text_start", textEnd = "text_end"
    }
    func isSupported(in cue: ManifestCue, translated: Bool) -> Bool {
        let caption = translated ? cue.translated : cue.original
        return segmentID == cue.segmentID && startMS >= cue.startMS && endMS <= cue.endMS
            && startMS < endMS && textStart >= 0 && textEnd > textStart
            && text.utf8.count <= 100_000 && !text.contains("\0")
            && PlaybackWordPolicy.scalarSubstring(caption, start: textStart, end: textEnd) == text
    }
}

struct ManifestWordCues: Codable, Equatable, Sendable {
    let source: [ManifestWordCue]
    let dubbed: [ManifestWordCue]

    func isSupported(cues: ManifestCues) -> Bool {
        guard source.count <= 250_000, dubbed.count <= 250_000 else { return false }
        return Self.validate(source, cues: cues.source, translated: false)
            && Self.validate(dubbed, cues: cues.rendered, translated: true)
    }
    private static func validate(_ words: [ManifestWordCue], cues: [ManifestCue], translated: Bool) -> Bool {
        guard Set(cues.map(\.segmentID)).count == cues.count else { return false }
        let indexed = Dictionary(uniqueKeysWithValues: cues.map { ($0.segmentID, $0) })
        var previousEnd: Int64 = -1
        var offsets: [Int: Int] = [:]
        var ranges: [Int: [Range<Int>]] = [:]
        for word in words {
            guard let cue = indexed[word.segmentID], word.isSupported(in: cue, translated: translated),
                  word.startMS >= previousEnd, word.textStart >= (offsets[word.segmentID] ?? 0) else { return false }
            previousEnd = word.endMS
            offsets[word.segmentID] = word.textEnd
            ranges[word.segmentID, default: []].append(word.textStart..<word.textEnd)
        }
        // An absent axis permits sentence-only playback. A supplied sentence
        // axis must cover all spoken letters/numbers, not just a plausible
        // first or last word. Whitespace and punctuation need no fake timing.
        for (id, spans) in ranges {
            guard let cue = indexed[id] else { return false }
            let text = translated ? cue.translated : cue.original
            var span = 0
            for (offset, scalar) in text.unicodeScalars.enumerated() {
                while span < spans.count && offset >= spans[span].upperBound { span += 1 }
                if PlaybackWordPolicy.requiresWordCoverage(scalar),
                   span == spans.count || !spans[span].contains(offset) { return false }
            }
        }
        return true
    }
}

enum PlaybackWordPolicy {
    struct Fragments: Equatable, Sendable {
        let prefix: String
        let active: String
        let suffix: String
    }
    static func requiresWordCoverage(_ scalar: UnicodeScalar) -> Bool {
        // Foundation's alphanumerics also includes marks such as emoji VS16.
        // The service's NFKC + isalnum coverage uses only letter/number
        // categories, including compatibility scalars such as circled A.
        String(scalar).precomposedStringWithCompatibilityMapping.unicodeScalars.contains { normalized in
            switch normalized.properties.generalCategory {
            case .uppercaseLetter, .lowercaseLetter, .titlecaseLetter, .modifierLetter, .otherLetter,
                 .decimalNumber, .letterNumber, .otherNumber: true
            default: false
            }
        }
    }
    static func scalarSubstring(_ text: String, start: Int, end: Int) -> String? {
        guard start >= 0, end >= start else { return nil }
        let scalars = text.unicodeScalars
        guard let a = scalars.index(scalars.startIndex, offsetBy: start, limitedBy: scalars.endIndex),
              let b = scalars.index(a, offsetBy: end - start, limitedBy: scalars.endIndex) else { return nil }
        return String(scalars[a..<b])
    }
    static func fragments(_ text: String, word: ManifestWordCue?) -> Fragments? {
        guard let word, scalarSubstring(text, start: word.textStart, end: word.textEnd) == word.text else { return nil }
        let scalars = text.unicodeScalars
        let start = scalars.index(scalars.startIndex, offsetBy: word.textStart)
        let end = scalars.index(scalars.startIndex, offsetBy: word.textEnd)
        return Fragments(prefix: String(scalars[..<start]), active: String(scalars[start..<end]), suffix: String(scalars[end...]))
    }
    /// Half-open intervals clear the previous word in gaps and at exact ends.
    static func activeWord(in words: [ManifestWordCue], at seconds: Double, segmentID: Int?) -> ManifestWordCue? {
        guard seconds.isFinite, seconds >= 0, let segmentID else { return nil }
        let ms = seconds * 1000
        var low = 0, high = words.count
        while low < high {
            let middle = (low + high) / 2
            if Double(words[middle].startMS) <= ms { low = middle + 1 } else { high = middle }
        }
        guard low > 0 else { return nil }
        let word = words[low - 1]
        return word.segmentID == segmentID && ms < Double(word.endMS) ? word : nil
    }
}
