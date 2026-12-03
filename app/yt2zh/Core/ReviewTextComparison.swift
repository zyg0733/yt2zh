import Foundation

enum ReviewTextChange: Sendable, Equatable {
    case unchanged, removed, inserted
}

struct ReviewTextFragment: Sendable, Equatable {
    let text: String
    let change: ReviewTextChange
}

/// A presentation-only comparison. Each side retains its exact original text;
/// highlights describe textual edits, not whether a translation is correct.
struct ReviewTextComparison: Sendable, Equatable {
    let original: [ReviewTextFragment]
    let revised: [ReviewTextFragment]
    let hasChanges: Bool

    // Prefix/suffix scanning is linear. Bound the quadratic middle comparison
    // to 2 MiB of Int cells; long unrelated text is conservatively highlighted.
    private static let maximumLCSCells = 262_144

    static func compare(original: String, revised: String) -> Self {
        guard !original.utf8.elementsEqual(revised.utf8) else {
            let fragments = original.isEmpty ? [] : [ReviewTextFragment(text: original, change: .unchanged)]
            return Self(original: fragments, revised: fragments, hasChanges: false)
        }

        // Byte identities avoid treating canonically equivalent but differently
        // encoded graphemes as identical, or normalizing a user's saved text.
        var identities: [[UInt8]: Int] = [:]
        let before = units(original, identities: &identities)
        let after = units(revised, identities: &identities)
        var prefix = 0
        while prefix < before.count && prefix < after.count && before[prefix].identity == after[prefix].identity {
            prefix += 1
        }
        var beforeEnd = before.count
        var afterEnd = after.count
        while beforeEnd > prefix && afterEnd > prefix && before[beforeEnd - 1].identity == after[afterEnd - 1].identity {
            beforeEnd -= 1; afterEnd -= 1
        }

        var oldFragments = FragmentBuilder()
        var newFragments = FragmentBuilder()
        oldFragments.append(join(before[0..<prefix]), change: .unchanged)
        newFragments.append(join(after[0..<prefix]), change: .unchanged)
        let oldCount = beforeEnd - prefix
        let newCount = afterEnd - prefix
        let columns = newCount + 1

        if oldCount > 0 && newCount > 0 && oldCount + 1 <= maximumLCSCells / columns {
            var lengths = [Int](repeating: 0, count: (oldCount + 1) * columns)
            for oldIndex in stride(from: oldCount - 1, through: 0, by: -1) {
                for newIndex in stride(from: newCount - 1, through: 0, by: -1) {
                    let cell = oldIndex * columns + newIndex
                    lengths[cell] = before[prefix + oldIndex].identity == after[prefix + newIndex].identity
                        ? 1 + lengths[cell + columns + 1]
                        : max(lengths[cell + columns], lengths[cell + 1])
                }
            }
            var oldIndex = 0
            var newIndex = 0
            while oldIndex < oldCount && newIndex < newCount {
                let oldUnit = before[prefix + oldIndex]
                let newUnit = after[prefix + newIndex]
                if oldUnit.identity == newUnit.identity {
                    oldFragments.append(oldUnit.text, change: .unchanged)
                    newFragments.append(newUnit.text, change: .unchanged)
                    oldIndex += 1; newIndex += 1
                } else if lengths[(oldIndex + 1) * columns + newIndex] >= lengths[oldIndex * columns + newIndex + 1] {
                    oldFragments.append(oldUnit.text, change: .removed)
                    oldIndex += 1
                } else {
                    newFragments.append(newUnit.text, change: .inserted)
                    newIndex += 1
                }
            }
            oldFragments.append(join(before[(prefix + oldIndex)..<beforeEnd]), change: .removed)
            newFragments.append(join(after[(prefix + newIndex)..<afterEnd]), change: .inserted)
        } else {
            // A coarse highlight may include unchanged interior characters. It
            // never claims a changed grapheme is unchanged or hides any text.
            oldFragments.append(join(before[prefix..<beforeEnd]), change: .removed)
            newFragments.append(join(after[prefix..<afterEnd]), change: .inserted)
        }
        oldFragments.append(join(before[beforeEnd..<before.count]), change: .unchanged)
        newFragments.append(join(after[afterEnd..<after.count]), change: .unchanged)
        return Self(original: oldFragments.finish(), revised: newFragments.finish(), hasChanges: true)
    }

    private struct Unit {
        let text: String
        let identity: Int
    }

    private static func units(_ text: String, identities: inout [[UInt8]: Int]) -> [Unit] {
        text.map { character in
            let value = String(character)
            let bytes = Array(value.utf8)
            let identity: Int
            if let existing = identities[bytes] {
                identity = existing
            } else {
                identity = identities.count
                identities[bytes] = identity
            }
            return Unit(text: value, identity: identity)
        }
    }

    private static func join(_ units: ArraySlice<Unit>) -> String {
        units.map(\.text).joined()
    }

    private struct FragmentBuilder {
        private var fragments: [ReviewTextFragment] = []
        private var text = ""
        private var change: ReviewTextChange?

        mutating func append(_ value: String, change nextChange: ReviewTextChange) {
            guard !value.isEmpty else { return }
            if change != nextChange {
                flush()
                change = nextChange
            }
            text.append(contentsOf: value)
        }

        mutating func finish() -> [ReviewTextFragment] {
            flush()
            return fragments
        }

        private mutating func flush() {
            guard let change, !text.isEmpty else { return }
            fragments.append(ReviewTextFragment(text: text, change: change))
            text = ""
        }
    }
}
