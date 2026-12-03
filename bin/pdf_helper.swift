import Foundation
import PDFKit
import AppKit

struct WordBox: Codable {
    let text: String
    let x: Double
    let y: Double
    let w: Double
    let h: Double
}

struct PageInfo: Codable {
    let pageNo: Int
    let widthPx: Int
    let heightPx: Int
    let text: String
    let hasEmbeddedText: Bool
    let words: [WordBox]
}

struct PdfInspection: Codable {
    let pageCount: Int
    let pages: [PageInfo]
}

func renderPageImage(_ page: PDFPage, scale: CGFloat, outUrl: URL) -> (Int, Int)? {
    let mediaBox = page.bounds(for: .mediaBox)
    let width = max(1, Int((mediaBox.width * scale).rounded()))
    let height = max(1, Int((mediaBox.height * scale).rounded()))

    guard let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: width,
        pixelsHigh: height,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ) else { return nil }

    NSGraphicsContext.saveGraphicsState()
    if let ctx = NSGraphicsContext(bitmapImageRep: rep) {
        NSGraphicsContext.current = ctx
        let cg = ctx.cgContext
        cg.setFillColor(NSColor.white.cgColor)
        cg.fill(CGRect(x: 0, y: 0, width: CGFloat(width), height: CGFloat(height)))
        cg.scaleBy(x: scale, y: scale)
        cg.translateBy(x: -mediaBox.minX, y: -mediaBox.minY)
        page.draw(with: .mediaBox, to: cg)
    }
    NSGraphicsContext.restoreGraphicsState()

    guard let pngData = rep.representation(using: .png, properties: [:]) else { return nil }
    do {
        try pngData.write(to: outUrl)
        return (width, height)
    } catch {
        return nil
    }
}

func extractWords(_ page: PDFPage) -> [WordBox] {
    guard let pageStr = page.string, !pageStr.isEmpty else { return [] }
    let mediaBox = page.bounds(for: .mediaBox)
    guard mediaBox.width > 0, mediaBox.height > 0 else { return [] }

    let ns = pageStr as NSString
    var boxes: [WordBox] = []
    // Split on whitespace runs to preserve tokens like $1,234.56, INV-2026-8841, 8.0%, etc.
    let pattern = try! NSRegularExpression(pattern: "\\S+")
    let matches = pattern.matches(in: pageStr, range: NSRange(location: 0, length: ns.length))
    for match in matches {
        let token = ns.substring(with: match.range)
        guard let sel = page.selection(for: match.range) else { continue }
        for lineSel in sel.selectionsByLine() {
            let b = lineSel.bounds(for: page)
            if b.width <= 0 || b.height <= 0 { continue }
            let nx = (b.minX - mediaBox.minX) / mediaBox.width
            let ny = 1.0 - ((b.maxY - mediaBox.minY) / mediaBox.height)
            let nw = b.width / mediaBox.width
            let nh = b.height / mediaBox.height
            if nx.isFinite, ny.isFinite, nw.isFinite, nh.isFinite {
                boxes.append(WordBox(
                    text: token,
                    x: max(0.0, min(1.0, Double(nx))),
                    y: max(0.0, min(1.0, Double(ny))),
                    w: max(0.001, min(1.0, Double(nw))),
                    h: max(0.001, min(1.0, Double(nh)))
                ))
            }
        }
    }
    return boxes
}

func main() {
    let args = CommandLine.arguments
    if args.count < 3 {
        fputs("Usage: pdf_helper <pdf_path> <out_dir> [dpi]\n", stderr)
        exit(2)
    }
    let pdfPath = args[1]
    let outDir = URL(fileURLWithPath: args[2], isDirectory: true)
    let dpi: CGFloat = args.count >= 4 ? CGFloat(Double(args[3]) ?? 160.0) : 160.0
    let scale = dpi / 72.0

    try? FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)

    guard let doc = PDFDocument(url: URL(fileURLWithPath: pdfPath)) else {
        fputs("Failed to open PDF: \(pdfPath)\n", stderr)
        exit(1)
    }

    var pagesOut: [PageInfo] = []
    for idx in 0..<doc.pageCount {
        guard let page = doc.page(at: idx) else { continue }
        let pageNo = idx + 1
        let pngUrl = outDir.appendingPathComponent("page_\(pageNo).png")
        let dims = renderPageImage(page, scale: scale, outUrl: pngUrl) ?? (0, 0)
        let text = page.string ?? ""
        let words = extractWords(page)
        pagesOut.append(PageInfo(
            pageNo: pageNo,
            widthPx: dims.0,
            heightPx: dims.1,
            text: text,
            hasEmbeddedText: !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
            words: words
        ))
    }

    let result = PdfInspection(pageCount: doc.pageCount, pages: pagesOut)
    let encoder = JSONEncoder()
    if let jsonData = try? encoder.encode(result), let jsonStr = String(data: jsonData, encoding: .utf8) {
        print(jsonStr)
    }
}

main()
