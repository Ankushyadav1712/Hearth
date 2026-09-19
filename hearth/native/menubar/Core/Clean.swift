import Foundation

/// Card text as it may be shown: nothing in it the user can't see. The same rules as Hearth's
/// Python side (actions.clean_text), which already cleans everything it publishes; this is the
/// second line of defence, so a card can't hide text or reverse a word even if a wrong file
/// were read. Every character that stays either draws something or changes how its neighbour
/// draws:
///   - format characters (bidi overrides and isolates, zero-width spaces, tags...), controls,
///     private use, unassigned code points, and the U+E0000-E0FFF block are removed;
///   - tabs become spaces, other line breaks become newlines, unusual spaces become spaces;
///   - characters that draw nothing (Hangul fillers, the blank Braille pattern...) are removed;
///   - variation selectors stay only as U+FE0E/FE0F on an emoji (or in a keycap), joiners only
///     inside emoji sequences, next to a virama, or between letters of scripts that join.
enum Clean {
    static func text(_ value: String) -> String {
        let input = Array(value.unicodeScalars)
        var kept: [Unicode.Scalar] = []
        kept.reserveCapacity(input.count)
        for (i, original) in input.enumerated() {
            var c = original
            if c == "\r", i + 1 < input.count, input[i + 1] == "\n" { continue }    // CRLF
            if newlines.contains(c.value) {
                c = "\n"
            } else if c == "\t" || (c.properties.generalCategory == .spaceSeparator
                                    && c.value != 0x3000) {
                c = " "                               // the ideographic space is wide: it shows
            }
            if blank.contains(c.value) || (0xE0000...0xE0FFF).contains(c.value) { continue }
            if dropped.contains(c.properties.generalCategory) && c != "\n"
                && !joiners.contains(c.value) { continue }
            kept.append(c)
        }
        var out: [Unicode.Scalar] = []
        out.reserveCapacity(kept.count)
        for (i, c) in kept.enumerated() {
            let prev = out.last
            if (0xFE00...0xFE0F).contains(c.value)
                && !selects(prev, c, next: i + 1 < kept.count ? kept[i + 1] : nil) { continue }
            if mongolianSelectors.contains(c.value)
                && !(prev.map { (0x1820...0x18AA).contains($0.value) } ?? false) { continue }
            out.append(c)
        }
        var result = String.UnicodeScalarView()
        for (i, c) in out.enumerated() {
            if joiners.contains(c.value) {
                guard i > 0, i < out.count - 1, joins(out[i - 1], c, out[i + 1]) else { continue }
            }
            result.append(c)
        }
        return String(result)
    }

    // --- the rules ------------------------------------------------------------------------

    private static let joiners: Set<UInt32> = [0x200C, 0x200D]
    private static let blank: Set<UInt32> = [0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800, 0x034F,
                                             0x17B4, 0x17B5, 0xFFFC, 0x16FE4]
    private static let newlines: Set<UInt32> = [0x0D, 0x0B, 0x0C, 0x85, 0x2028, 0x2029]
    private static let mongolianSelectors: Set<UInt32> = [0x180B, 0x180C, 0x180D, 0x180F]
    private static let dropped: Set<Unicode.GeneralCategory> = [
        .format, .control, .surrogate, .privateUse, .unassigned, .lineSeparator,
        .paragraphSeparator]
    private static let keycap: UInt32 = 0x20E3
    private static let skinTones: ClosedRange<UInt32> = 0x1F3FB...0x1F3FF

    /// Does this variation selector change how `prev` looks? Only the emoji/text pair does,
    /// and only on an emoji; on a digit, # or * only as part of a keycap.
    private static func selects(_ prev: Unicode.Scalar?, _ selector: Unicode.Scalar,
                                next: Unicode.Scalar?) -> Bool {
        guard selector.value == 0xFE0E || selector.value == 0xFE0F, let prev else { return false }
        if prev.isASCII && "0123456789#*".unicodeScalars.contains(prev) {
            return next?.value == keycap
        }
        return pictographic(prev)
    }

    /// Does this joiner, between `prev` and `next`, change what is drawn?
    private static func joins(_ prev: Unicode.Scalar, _ joiner: Unicode.Scalar,
                              _ next: Unicode.Scalar) -> Bool {
        if joiners.contains(prev.value) || joiners.contains(next.value) || isSpace(prev)
            || isSpace(next) { return false }
        if joiner.value == 0x200D && pictographic(next)
            && (pictographic(prev) || prev.value == 0xFE0F || skinTones.contains(prev.value)) {
            return true                                        // 👨‍👩‍👧, 🏳️‍🌈, 👩🏽‍💻
        }
        if prev.properties.canonicalCombiningClass.rawValue == 9
            || next.properties.canonicalCombiningClass.rawValue == 9 {
            return letterOrMark(prev) && letterOrMark(next)
        }
        return joiningScript(prev) && joiningScript(next)
    }

    /// After the first pass only these three spaces are left.
    private static func isSpace(_ c: Unicode.Scalar) -> Bool {
        c == " " || c == "\n" || c.value == 0x3000
    }

    private static func letterOrMark(_ c: Unicode.Scalar) -> Bool {
        switch c.properties.generalCategory {
        case .uppercaseLetter, .lowercaseLetter, .titlecaseLetter, .modifierLetter, .otherLetter,
             .nonspacingMark, .spacingMark, .enclosingMark:
            return true
        default:
            return false
        }
    }

    /// Scripts whose letters join each other (Arabic, Syriac, N'Ko, Mandaic, Mongolian,
    /// Phags-pa, Adlam and the historic cursive scripts).
    private static let joiningScripts: [ClosedRange<UInt32>] = [
        0x0600...0x08FF, 0x1800...0x18AF, 0xA840...0xA877, 0xFB50...0xFDFF, 0xFE70...0xFEFF,
        0x10AC0...0x10AFF, 0x10B80...0x10BAF, 0x10D00...0x10D3F, 0x10EC0...0x10EFF,
        0x10F30...0x10FAF, 0x11660...0x1167F, 0x1E900...0x1E95F,
    ]

    private static func joiningScript(_ c: Unicode.Scalar) -> Bool {
        letterOrMark(c) && joiningScripts.contains { $0.contains(c.value) }
    }

    // --- Extended_Pictographic -------------------------------------------------------------

    /// Unicode's Extended_Pictographic property (emoji-data.txt, Unicode 17), which the Swift
    /// standard library doesn't expose. The same ranges as actions._PICTOGRAPHIC_RANGES in
    /// Python; a test checks that the two lists are identical.
    static let pictographicRanges = """
        a9 ae 203c 2049 2122 2139 2194-2199 21a9-21aa 231a-231b 2328 23cf 23e9-23f3
        23f8-23fa 24c2 25aa-25ab 25b6 25c0 25fb-25fe 2600-2604 260e 2611 2614-2615 2618 261d
        2620 2622-2623 2626 262a 262e-262f 2638-263a 2640 2642 2648-2653 265f-2660 2663
        2665-2666 2668 267b 267e-267f 2692-2697 2699 269b-269c 26a0-26a1 26a7 26aa-26ab
        26b0-26b1 26bd-26be 26c4-26c5 26c8 26ce-26cf 26d1 26d3-26d4 26e9-26ea 26f0-26f5
        26f7-26fa 26fd 2702 2705 2708-270d 270f 2712 2714 2716 271d 2721 2728 2733-2734 2744
        2747 274c 274e 2753-2755 2757 2763-2764 2795-2797 27a1 27b0 27bf 2934-2935 2b05-2b07
        2b1b-2b1c 2b50 2b55 3030 303d 3297 3299 1f004 1f02c-1f02f 1f094-1f09f 1f0af-1f0b0
        1f0c0 1f0cf-1f0d0 1f0f6-1f0ff 1f170-1f171 1f17e-1f17f 1f18e 1f191-1f19a 1f1ae-1f1e5
        1f201-1f20f 1f21a 1f22f 1f232-1f23a 1f23c-1f23f 1f249-1f25f 1f266-1f321 1f324-1f393
        1f396-1f397 1f399-1f39b 1f39e-1f3f0 1f3f3-1f3f5 1f3f7-1f3fa 1f400-1f4fd 1f4ff-1f53d
        1f549-1f54e 1f550-1f567 1f56f-1f570 1f573-1f57a 1f587 1f58a-1f58d 1f590 1f595-1f596
        1f5a4-1f5a5 1f5a8 1f5b1-1f5b2 1f5bc 1f5c2-1f5c4 1f5d1-1f5d3 1f5dc-1f5de 1f5e1 1f5e3
        1f5e8 1f5ef 1f5f3 1f5fa-1f64f 1f680-1f6c5 1f6cb-1f6d2 1f6d5-1f6e5 1f6e9 1f6eb-1f6f0
        1f6f3-1f6ff 1f7da-1f7ff 1f80c-1f80f 1f848-1f84f 1f85a-1f85f 1f888-1f88f 1f8ae-1f8af
        1f8bc-1f8bf 1f8c2-1f8cf 1f8d9-1f8ff 1f90c-1f93a 1f93c-1f945 1f947-1f9ff 1fa58-1fa5f
        1fa6e-1faff 1fc00-1fffd
        """

    private static let pictographic: [ClosedRange<UInt32>] = pictographicRanges
        .split(whereSeparator: { $0 == " " || $0 == "\n" })
        .compactMap { token in
            let parts = token.split(separator: "-")
            guard let low = UInt32(parts[0], radix: 16) else { return nil }
            let high = parts.count > 1 ? UInt32(parts[1], radix: 16) ?? low : low
            return low...high
        }

    static func pictographic(_ c: Unicode.Scalar) -> Bool {
        var low = 0, high = pictographic.count - 1
        while low <= high {
            let mid = (low + high) / 2
            let range = pictographic[mid]
            if c.value < range.lowerBound {
                high = mid - 1
            } else if c.value > range.upperBound {
                low = mid + 1
            } else {
                return true
            }
        }
        return false
    }
}
