// Hearth OCR helper: reads the text in images with Apple's Vision framework, on this Mac.
//
// Usage: hearth-ocr [--] IMAGE...
//
// Prints one JSON object per line, in argument order, as soon as each image is done:
//   {"confidence":0.93,"index":0,"text":"first line\nsecond line"}
//   {"error":"unreadable","index":1}
// An error is always one of the short fixed codes in `Failure`, never file content. The helper
// writes nothing to disk and makes no network requests; it won't even let macOS fetch a file
// that iCloud has moved off this Mac. hearth/ocr.py compiles this file locally with swiftc; no
// prebuilt binary is ever downloaded.

import CoreGraphics
import Darwin
import Foundation
import ImageIO
import Vision

let maxPixels = 4096 * 4096         // decoded area handed to Vision; a tall page is tiled, not shrunk
let maxSourcePixels = 100_000_000   // bigger images are refused, not decoded (decompression bombs)
let dataless: UInt32 = 0x40000000   // SF_DATALESS: the content is in iCloud, not on this Mac

enum Failure: String, Error {
    case missing                    // no such file
    case noAccess = "no_access"     // file exists but can't be opened (permissions)
    case notDownloaded = "not_downloaded"   // iCloud placeholder; opening it would download it
    case unreadable                 // not an image ImageIO can decode
    case tooLarge = "too_large"     // over maxSourcePixels
    case visionFailed = "vision_failed"
}

func emit(_ object: [String: Any]) {
    guard var data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    else { return }
    data.append(0x0A)
    FileHandle.standardOutput.write(data)   // unbuffered: finished images survive a later crash
}

func checkOpenable(_ path: String) throws {
    var info = stat()
    if stat(path, &info) != 0 {
        throw errno == ENOENT || errno == ENOTDIR ? Failure.missing : Failure.noAccess
    }
    if info.st_flags & dataless != 0 { throw Failure.notDownloaded }
    let fd = open(path, O_RDONLY)
    if fd < 0 {
        throw errno == ENOENT || errno == ENOTDIR ? Failure.missing : Failure.noAccess
    }
    close(fd)
}

/// Decodes the first frame, upright (EXIF orientation applied) and at most `maxPixels` in area.
/// The area, not the long side, is what's limited: a long scrolling screenshot keeps its text
/// size and is read in tiles. ImageIO subsamples while decoding where the format allows, so a
/// big photo never sits in memory at full size.
func loadImage(_ path: String) throws -> CGImage {
    try checkOpenable(path)
    let url = URL(fileURLWithPath: path)
    let sourceOptions = [kCGImageSourceShouldCache: false] as CFDictionary
    guard let source = CGImageSourceCreateWithURL(url as CFURL, sourceOptions),
          CGImageSourceGetCount(source) > 0,
          let props = CGImageSourceCopyPropertiesAtIndex(source, 0, sourceOptions)
              as? [CFString: Any],
          let width = (props[kCGImagePropertyPixelWidth] as? NSNumber)?.intValue,
          let height = (props[kCGImagePropertyPixelHeight] as? NSNumber)?.intValue,
          width > 0, height > 0
    else { throw Failure.unreadable }
    let (pixels, overflow) = width.multipliedReportingOverflow(by: height)
    if overflow || pixels > maxSourcePixels { throw Failure.tooLarge }

    let scale = min(1.0, (Double(maxPixels) / Double(pixels)).squareRoot())
    let longSide = max(1, Int(Double(max(width, height)) * scale))
    let options: [CFString: Any] = [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceThumbnailMaxPixelSize: longSide,
        kCGImageSourceShouldCacheImmediately: true,
    ]
    guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary)
    else { throw Failure.unreadable }
    return try opaque(image)
}

/// Vision reads transparent pixels as black, so dark text on a transparent background (window
/// captures, exported diagrams) would vanish. Such images are drawn over white first.
func opaque(_ image: CGImage) throws -> CGImage {
    switch image.alphaInfo {
    case .none, .noneSkipFirst, .noneSkipLast:
        return image
    default:
        break
    }
    guard let space = CGColorSpace(name: CGColorSpace.sRGB),
          let context = CGContext(data: nil, width: image.width, height: image.height,
                                  bitsPerComponent: 8, bytesPerRow: 0, space: space,
                                  bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)
    else { throw Failure.unreadable }
    let rect = CGRect(x: 0, y: 0, width: image.width, height: image.height)
    context.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
    context.fill(rect)
    context.draw(image, in: rect)
    guard let flat = context.makeImage() else { throw Failure.unreadable }
    return flat
}

// --- recognition -----------------------------------------------------------------------------
//
// Vision shrinks a big image before it looks for text, so small text in a large screenshot can
// vanish: on a nearly empty 2880x1800 screen even a 24 px line goes unseen. So when the whole
// image yields no text, or mostly small text, a big image is also read in overlapping tiles.
// Every word is scored by how far it sits from a tile edge inside the image (a word cut by an
// edge scores ~0); where two readings of the same spot disagree, the better-placed word wins.
// Whole-image words score `wholeImageMargin`: they beat words cut by a tile edge (big headings)
// and lose to words well inside a tile (small text the shrunken whole image misread).
// Photographed pages, often tilted, have big text and keep their single whole-image reading.

let tileSide = 1600                 // pixels; small text survives in a tile this size
let tileOverlap = 256               // wider than a word, so every word is whole in some tile
let wholeImageMargin = 32.0
let smallText = 0.012               // median line height, as a share of the longer side

struct Line {
    var box: CGRect                 // pixels, origin at the top left of the whole image
    var text: String
    let confidence: Double
}

struct Word {
    let box: CGRect                 // pixels, origin at the top left of the whole image
    let text: String
    let margin: Double              // distance to the nearest tile edge inside the image
    let pass: Int                   // which reading (whole image or a tile) it came from
    let line: Int                   // index of its line in that reading
}

struct Reading {
    let area: CGRect                // the part of the image that was read, in pixels
    var lines: [Line] = []
    var candidates: [VNRecognizedText] = []
}

/// Vision's normalised rect (origin bottom left) inside `area` → pixels in the whole image.
func pixels(_ r: CGRect, in area: CGRect) -> CGRect {
    CGRect(x: area.minX + r.minX * area.width, y: area.minY + (1 - r.maxY) * area.height,
           width: r.width * area.width, height: r.height * area.height)
}

func read(_ image: CGImage, area: CGRect) throws -> Reading {
    let whole = area == CGRect(x: 0, y: 0, width: image.width, height: image.height)
    guard let region = whole ? image : image.cropping(to: area) else { throw Failure.visionFailed }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    if #available(macOS 13.0, *) {
        request.automaticallyDetectsLanguage = true
    }
    do {
        try VNImageRequestHandler(cgImage: region, options: [:]).perform([request])
    } catch {
        throw Failure.visionFailed
    }
    var reading = Reading(area: area)
    for observation in request.results ?? [] {
        guard let best = observation.topCandidates(1).first else { continue }
        if best.string.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { continue }
        reading.lines.append(Line(box: pixels(observation.boundingBox, in: area),
                                  text: best.string, confidence: Double(best.confidence)))
        reading.candidates.append(best)
    }
    return reading
}

/// Each line's whitespace-separated words, with their own boxes where Vision provides them.
func words(of reading: Reading, pass: Int, margin: (CGRect) -> Double) -> [Word] {
    var found: [Word] = []
    for (index, (line, candidate)) in zip(reading.lines, reading.candidates).enumerated() {
        let text = candidate.string
        var ranges: [Range<String.Index>] = []
        var start: String.Index? = nil
        var i = text.startIndex
        while i < text.endIndex {
            if text[i].isWhitespace {
                if let s = start { ranges.append(s..<i); start = nil }
            } else if start == nil {
                start = i
            }
            i = text.index(after: i)
        }
        if let s = start { ranges.append(s..<text.endIndex) }
        for range in ranges {
            let box = (try? candidate.boundingBox(for: range))
                .map { pixels($0.boundingBox, in: reading.area) } ?? line.box
            found.append(Word(box: box, text: String(text[range]), margin: margin(box),
                              pass: pass, line: index))
        }
    }
    return found
}

/// Start and length of overlapping spans covering `length` pixels, none longer than tileSide.
func spans(_ length: Int) -> [(Int, Int)] {
    if length <= tileSide { return [(0, length)] }
    let step = tileSide - tileOverlap
    let count = (length - tileOverlap + step - 1) / step
    let size = (length + (count - 1) * tileOverlap + count - 1) / count
    return (0..<count).map { (min($0 * (size - tileOverlap), length - size), size) }
}

/// Do the boxes share more than 30% of the smaller one? (Readings of one word in two passes do;
/// neighbouring words don't.)
func overlapping(_ a: CGRect, _ b: CGRect) -> Bool {
    let common = a.intersection(b)
    if common.isNull || common.isEmpty { return false }
    let smaller = min(a.width * a.height, b.width * b.height)
    return smaller > 0 && common.width * common.height > 0.3 * smaller
}

func mostlySmall(_ lines: [Line], longSide: Int) -> Bool {
    if lines.isEmpty { return true }
    let heights = lines.map { Double($0.box.height) }.sorted()
    return heights[heights.count / 2] < smallText * Double(longSide)
}

func recognizeLines(_ image: CGImage) throws -> [Line] {
    let width = image.width, height = image.height
    let full = CGRect(x: 0, y: 0, width: width, height: height)
    let whole = try read(image, area: full)
    if max(width, height) <= tileSide || !mostlySmall(whole.lines, longSide: max(width, height)) {
        return whole.lines
    }

    var passes = [whole]
    var all = words(of: whole, pass: 0, margin: { _ in wholeImageMargin })
    for (y, h) in spans(height) {
        for (x, w) in spans(width) {
            let tile = CGRect(x: x, y: y, width: w, height: h)
            let reading = try read(image, area: tile)
            all += words(of: reading, pass: passes.count) { box in
                var m = Double.greatestFiniteMagnitude
                if tile.minX > 0 { m = min(m, Double(box.minX - tile.minX)) }
                if tile.maxX < full.maxX { m = min(m, Double(tile.maxX - box.maxX)) }
                if tile.minY > 0 { m = min(m, Double(box.minY - tile.minY)) }
                if tile.maxY < full.maxY { m = min(m, Double(tile.maxY - box.maxY)) }
                return m
            }
            passes.append(reading)
        }
    }

    // Best-placed words first; a word is dropped when a better reading from another pass
    // already covers much of it. Words of one pass never compete with each other.
    let order = all.indices.sorted {
        all[$0].margin != all[$1].margin ? all[$0].margin > all[$1].margin : $0 < $1
    }
    var kept: [Int] = []
    for i in order {
        let word = all[i]
        if !kept.contains(where: { all[$0].pass != word.pass && overlapping(all[$0].box, word.box) }) {
            kept.append(i)
        }
    }

    // Rebuild each line from its surviving words, in their original order.
    var survivors: [Int: [Int: [Int]]] = [:]
    for i in kept.sorted() {
        survivors[all[i].pass, default: [:]][all[i].line, default: []].append(i)
    }
    var lines: [Line] = []
    for (pass, reading) in passes.enumerated() {
        for (index, line) in reading.lines.enumerated() {
            guard let members = survivors[pass]?[index], let first = members.first else { continue }
            var rebuilt = line
            rebuilt.text = members.map { all[$0].text }.joined(separator: " ")
            rebuilt.box = members.dropFirst().reduce(all[first].box) { $0.union(all[$1].box) }
            lines.append(rebuilt)
        }
    }
    return lines
}

/// A run of text on one row: a line from Vision, or neighbours on one row joined left to right.
struct Segment {
    var box: CGRect
    var text: String
    var lastPiece: Int              // characters in the rightmost piece joined so far
    let row: Int
}

/// May `piece` continue `segment` on its right? Close neighbours always may (Vision sometimes
/// splits one line in two). Across a wide gap only a short value may: a price or date beside its
/// label, or a cell in a table of short cells, and not when the piece is a short line of a
/// column of prose (the end of a paragraph, a short reply beside a sidebar). So a sidebar or a
/// second column is never fused into the text beside it. A short label ending in ":" keeps its
/// value, however long.
func continues(_ segment: Segment, _ piece: Line, _ lines: [Line]) -> Bool {
    let height = max(segment.box.height, piece.box.height)
    if piece.box.minX - segment.box.maxX <= height { return true }
    if segment.text.hasSuffix(":") && segment.lastPiece <= 24 { return true }  // "Address:"
    let value = piece.text.trimmingCharacters(in: .whitespacesAndNewlines)
    if value.count > 16 || inProse(piece, lines) { return false }
    return value.contains(where: \.isNumber) || segment.lastPiece <= 30
}

/// Does a longer line start where this piece starts, just above or below it? Then the piece is
/// part of a column of text, not a value beside a label (prices line up with other prices).
func inProse(_ piece: Line, _ lines: [Line]) -> Bool {
    let height = max(piece.box.height, 1)
    return lines.contains { other in
        let apart = abs(other.box.midY - piece.box.midY)
        return apart > 0.5 * height && apart <= 4 * height
            && abs(other.box.minX - piece.box.minX) <= height
            && other.text.trimmingCharacters(in: .whitespacesAndNewlines).count > 16
    }
}

/// Lines in reading order. Pieces side by side on one row (a label and its value on a receipt,
/// say) are joined left to right; lines stacked above one another, even tilted ones whose boxes
/// overlap, are not. Text in columns (an article, a sidebar beside a message list) is read one
/// column at a time, while things that merely alternate (chat bubbles on the left and right)
/// keep their top-to-bottom order.
func readingOrder(_ lines: [Line]) -> [String] {
    func stacked(_ a: CGRect, _ b: CGRect) -> Bool {
        min(a.maxX, b.maxX) - max(a.minX, b.minX) > 0.3 * min(a.width, b.width)
    }
    let sorted = lines.enumerated().sorted {
        $0.element.box.minY != $1.element.box.minY
            ? $0.element.box.minY < $1.element.box.minY : $0.offset < $1.offset
    }.map(\.element)
    var rows: [[Line]] = []
    for line in sorted {
        if let row = rows.last, let anchor = row.first,
           line.box.midY >= anchor.box.minY, line.box.midY <= anchor.box.maxY,
           !row.contains(where: { stacked($0.box, line.box) }) {
            rows[rows.count - 1].append(line)
        } else {
            rows.append([line])
        }
    }

    // Each row's pieces, left to right, joined where they read as one line.
    var segments: [Segment] = []
    for (index, row) in rows.enumerated() {
        let pieces = row.enumerated().sorted {
            $0.element.box.minX != $1.element.box.minX
                ? $0.element.box.minX < $1.element.box.minX : $0.offset < $1.offset
        }.map(\.element)
        var current: Segment? = nil
        for piece in pieces {
            let text = piece.text.trimmingCharacters(in: .whitespacesAndNewlines)
            if var segment = current, continues(segment, piece, lines) {
                segment.text += " " + text
                segment.box = segment.box.union(piece.box)
                segment.lastPiece = text.count
                current = segment
            } else {
                if let segment = current { segments.append(segment) }
                current = Segment(box: piece.box, text: text, lastPiece: text.count, row: index)
            }
        }
        if let segment = current { segments.append(segment) }
    }

    // Columns. A segment continues the block whose last segment sits just above it and shares
    // most of its width, unless something that started below that segment came in between (the
    // other side of a chat; a neighbouring column that was already running doesn't count, so a
    // paragraph break in one column doesn't split it). A segment under several blocks at once (a
    // heading across two columns) ends them all. Blocks come out in the order they started,
    // which is top to bottom, then left to right.
    var blocks: [[Int]] = []
    var blockOf: [Int] = []
    var open: [Int] = []
    for (k, segment) in segments.enumerated() {
        open.removeAll { b in
            let last = segments[blocks[b][blocks[b].count - 1]]
            return segment.box.minY - last.box.maxY > 3 * max(last.box.height, 1)
        }
        let fits = open.filter { b in
            let j = blocks[b][blocks[b].count - 1]
            let last = segments[j]
            let height = max(last.box.height, segment.box.height)
            let shared = min(last.box.maxX, segment.box.maxX) - max(last.box.minX, segment.box.minX)
            guard last.row < segment.row,
                  shared > 0.5 * min(last.box.width, segment.box.width),
                  segment.box.minY - last.box.maxY <= 2.5 * height
            else { return false }
            let slack = 0.2 * height
            return !((j + 1)..<k).contains { i in
                let between = segments[i].box
                let started = segments[blocks[blockOf[i]][0]].box
                return between.minY >= last.box.maxY - slack
                    && between.maxY <= segment.box.minY + slack
                    && started.minY >= last.box.maxY - slack
            }
        }
        if fits.count == 1 {
            blocks[fits[0]].append(k)
            blockOf.append(fits[0])
        } else {
            open.removeAll { fits.contains($0) }
            blocks.append([k])
            blockOf.append(blocks.count - 1)
            open.append(blocks.count - 1)
        }
    }
    return blocks.flatMap { $0.map { segments[$0].text } }
}

/// Returns the recognised text and its confidence: the mean over lines, weighted by length so a
/// stray one-character smudge doesn't outweigh a paragraph.
func recognize(_ image: CGImage) throws -> (String, Double) {
    let lines = try recognizeLines(image)
    let chars = lines.reduce(0) { $0 + $1.text.count }
    if chars == 0 { return ("", 0.0) }
    let weighted = lines.reduce(0.0) { $0 + $1.confidence * Double($1.text.count) }
    var confidence = weighted / Double(chars)
    if !confidence.isFinite { confidence = 0.0 }
    confidence = (min(max(confidence, 0.0), 1.0) * 1000).rounded() / 1000
    return (readingOrder(lines).joined(separator: "\n"), confidence)
}

// --- main --------------------------------------------------------------------------------------

// Reading an iCloud placeholder would download it; with this policy the read fails instead.
_ = setiopolicy_np(IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_PROCESS,
                   IOPOL_MATERIALIZE_DATALESS_FILES_OFF)

var paths = Array(CommandLine.arguments.dropFirst())
if paths.first == "--" { paths.removeFirst() }

for (index, path) in paths.enumerated() {
    autoreleasepool {
        do {
            let image = try loadImage(path)
            let (text, confidence) = try recognize(image)
            emit(["index": index, "text": text, "confidence": confidence])
        } catch let failure as Failure {
            emit(["index": index, "error": failure.rawValue])
        } catch {
            emit(["index": index, "error": Failure.visionFailed.rawValue])
        }
    }
}
