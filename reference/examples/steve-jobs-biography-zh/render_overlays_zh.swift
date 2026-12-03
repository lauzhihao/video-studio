import AppKit
import Foundation

struct OverlayJob: Codable {
    let outputPath: String
    let mode: String
    let primary: String
    let secondary: String?
    let footer: String?
    let position: String?
}

func makeFont(candidates: [String], size: CGFloat) -> NSFont {
    for name in candidates {
        if let f = NSFont(name: name, size: size) {
            return f
        }
    }
    return NSFont.boldSystemFont(ofSize: size)
}

@discardableResult
func drawOutlinedText(
    _ text: String,
    font: NSFont,
    fillColor: NSColor,
    strokeColor: NSColor = NSColor.black,
    strokeWidth: CGFloat = -3.2,
    kern: CGFloat = 0.0,
    x: CGFloat? = nil,
    rightX: CGFloat? = nil,
    centerX: CGFloat? = nil,
    y: CGFloat,
    maxWidth: CGFloat = 1700,
    alignment: NSTextAlignment = .center,
    lineSpacing: CGFloat = 6,
    shadowOpacity: CGFloat = 0.90,
    shadowBlur: CGFloat = 8
) -> NSRect {
    let para = NSMutableParagraphStyle()
    para.alignment = alignment
    para.lineSpacing = lineSpacing

    let shadow = NSShadow()
    shadow.shadowColor = NSColor.black.withAlphaComponent(shadowOpacity)
    shadow.shadowOffset = NSSize(width: 0, height: -2)
    shadow.shadowBlurRadius = shadowBlur

    var attrs: [NSAttributedString.Key: Any] = [
        .font: font,
        .foregroundColor: fillColor,
        .strokeColor: strokeColor,
        .strokeWidth: strokeWidth,
        .paragraphStyle: para,
        .shadow: shadow
    ]
    if kern != 0.0 {
        attrs[.kern] = kern
    }
    let attrStr = NSAttributedString(string: text, attributes: attrs)
    let bounds = attrStr.boundingRect(with: NSSize(width: maxWidth, height: 800), options: [.usesLineFragmentOrigin, .usesFontLeading])
    let w = ceil(bounds.width) + 12
    let h = ceil(bounds.height) + 10
    let drawX: CGFloat
    if let cx = centerX {
        drawX = cx - w / 2.0
    } else if let rx = rightX {
        drawX = rx - w
    } else if let lx = x {
        drawX = lx
    } else {
        drawX = 0
    }
    let rect = NSRect(x: drawX, y: y, width: w, height: h)
    attrStr.draw(with: rect, options: [.usesLineFragmentOrigin, .usesFontLeading])
    return rect
}

func drawHorizontalBadge(role: String, name: String, isRight: Bool, canvasW: CGFloat, canvasH: CGFloat) {
    let boldSans = ["HiraginoSansGB-W6", "PingFangSC-Semibold", "STHeitiSC-Medium"]
    let roleFont = makeFont(candidates: boldSans, size: 24)
    let nameFont = makeFont(candidates: boldSans, size: 42)
    let gold = NSColor(calibratedRed: 0.96, green: 0.78, blue: 0.28, alpha: 1.0)
    let white = NSColor(calibratedRed: 0.99, green: 0.98, blue: 0.96, alpha: 1.0)

    let topY: CGFloat = canvasH - 82
    let barH: CGFloat = 76
    let barW: CGFloat = 5

    let barShadow = NSShadow()
    barShadow.shadowColor = NSColor.black.withAlphaComponent(0.75)
    barShadow.shadowOffset = NSSize(width: 0, height: -2)
    barShadow.shadowBlurRadius = 6

    NSGraphicsContext.saveGraphicsState()
    barShadow.set()
    gold.setFill()
    if isRight {
        let barX = canvasW - 86 - barW
        NSRect(x: barX, y: topY - barH, width: barW, height: barH).fill()
    } else {
        let barX: CGFloat = 86
        NSRect(x: barX, y: topY - barH, width: barW, height: barH).fill()
    }
    NSGraphicsContext.restoreGraphicsState()

    if isRight {
        let rx = canvasW - 104
        _ = drawOutlinedText(
            role,
            font: roleFont,
            fillColor: gold,
            strokeWidth: -2.2,
            kern: 1.8,
            rightX: rx,
            y: topY - 32,
            maxWidth: 700,
            alignment: .right,
            shadowOpacity: 0.92
        )
        _ = drawOutlinedText(
            name,
            font: nameFont,
            fillColor: white,
            strokeWidth: -2.8,
            kern: 0.8,
            rightX: rx,
            y: topY - 82,
            maxWidth: 900,
            alignment: .right,
            shadowOpacity: 0.95
        )
    } else {
        let lx: CGFloat = 104
        _ = drawOutlinedText(
            role,
            font: roleFont,
            fillColor: gold,
            strokeWidth: -2.2,
            kern: 1.8,
            x: lx,
            y: topY - 32,
            maxWidth: 700,
            alignment: .left,
            shadowOpacity: 0.92
        )
        _ = drawOutlinedText(
            name,
            font: nameFont,
            fillColor: white,
            strokeWidth: -2.8,
            kern: 0.8,
            x: lx,
            y: topY - 82,
            maxWidth: 900,
            alignment: .left,
            shadowOpacity: 0.95
        )
    }
}

func renderJob(_ job: OverlayJob) throws {
    let width = 1920
    let height = 1080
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
    ) else {
        throw NSError(domain: "Overlay", code: 1, userInfo: [NSLocalizedDescriptionKey: "Failed to allocate bitmap"])
    }

    NSGraphicsContext.saveGraphicsState()
    guard let ctx = NSGraphicsContext(bitmapImageRep: rep) else {
        throw NSError(domain: "Overlay", code: 2, userInfo: [NSLocalizedDescriptionKey: "Failed to create context"])
    }
    NSGraphicsContext.current = ctx
    NSColor.clear.setFill()
    NSRect(x: 0, y: 0, width: width, height: height).fill()

    let boldSans = ["HiraginoSansGB-W6", "PingFangSC-Semibold", "STHeitiSC-Medium"]
    let heavySans = ["HiraginoSansGB-W6", "PingFangSC-Semibold", "Arial-BoldMT"]
    let serifFonts = ["STSongti-SC-Black", "STSongti-SC-Bold", "HiraginoSansGB-W6"]
    let engSubCandidates = ["HelveticaNeue-CondensedBold", "Arial-BoldMT", "Helvetica-Bold"]

    let white = NSColor(calibratedRed: 0.99, green: 0.98, blue: 0.96, alpha: 1.0)
    let gold = NSColor(calibratedRed: 0.96, green: 0.78, blue: 0.30, alpha: 1.0)
    let crimson = NSColor(calibratedRed: 0.85, green: 0.16, blue: 0.16, alpha: 1.0)
    let silver = NSColor(calibratedRed: 0.74, green: 0.74, blue: 0.76, alpha: 1.0)

    switch job.mode {
    case "subtitle":
        let subFont = makeFont(candidates: boldSans, size: 50)
        _ = drawOutlinedText(
            job.primary,
            font: subFont,
            fillColor: white,
            strokeColor: NSColor.black,
            strokeWidth: -3.2,
            centerX: CGFloat(width) / 2.0,
            y: 54,
            maxWidth: 1700,
            alignment: .center,
            lineSpacing: 6,
            shadowOpacity: 0.95
        )

    case "char_badge":
        let isRight = (job.position ?? "") == "top_right"
        drawHorizontalBadge(
            role: job.primary,
            name: job.secondary ?? "",
            isRight: isRight,
            canvasW: CGFloat(width),
            canvasH: CGFloat(height)
        )

    case "era_tag":
        let isTop = (job.position ?? "") == "top_left"
        let yBase: CGFloat = isTop ? CGFloat(height) - 190 : 175
        let yearFont = makeFont(candidates: heavySans, size: 54)
        let subFont = makeFont(candidates: boldSans, size: 30)
        _ = drawOutlinedText(
            job.primary,
            font: yearFont,
            fillColor: gold,
            strokeWidth: -2.8,
            kern: 0.8,
            x: 84,
            y: yBase + 40,
            maxWidth: 1000,
            alignment: .left
        )
        if let sec = job.secondary, !sec.isEmpty {
            _ = drawOutlinedText(
                sec,
                font: subFont,
                fillColor: white,
                strokeWidth: -2.6,
                kern: 1.5,
                x: 86,
                y: yBase,
                maxWidth: 1150,
                alignment: .left
            )
        }

    case "chapter_title":
        let titleFont = makeFont(candidates: heavySans, size: 66)
        let subFont = makeFont(candidates: engSubCandidates + boldSans, size: 28)
        _ = drawOutlinedText(
            job.primary,
            font: titleFont,
            fillColor: white,
            strokeWidth: -3.2,
            kern: 3.0,
            centerX: CGFloat(width) / 2.0,
            y: 530,
            maxWidth: 1600,
            alignment: .center,
            shadowOpacity: 0.95
        )
        if let sec = job.secondary, !sec.isEmpty {
            _ = drawOutlinedText(
                sec,
                font: subFont,
                fillColor: gold,
                strokeWidth: -2.4,
                kern: 3.0,
                centerX: CGFloat(width) / 2.0,
                y: 482,
                maxWidth: 1500,
                alignment: .center,
                shadowOpacity: 0.95
            )
        }

    case "year_card":
        NSColor.black.setFill()
        NSRect(x: 0, y: 0, width: width, height: height).fill()
        if let sec = job.secondary, !sec.isEmpty {
            let heroFont = makeFont(candidates: heavySans, size: 92)
            let subFont = makeFont(candidates: boldSans, size: 38)
            _ = drawOutlinedText(
                job.primary,
                font: heroFont,
                fillColor: crimson,
                strokeWidth: 0,
                kern: 4.0,
                centerX: CGFloat(width) / 2.0,
                y: 535,
                maxWidth: 1700,
                alignment: .center,
                shadowOpacity: 0.0
            )
            _ = drawOutlinedText(
                sec,
                font: subFont,
                fillColor: white,
                strokeWidth: 0,
                kern: 1.6,
                centerX: CGFloat(width) / 2.0,
                y: 415,
                maxWidth: 1500,
                alignment: .center,
                shadowOpacity: 0.0
            )
        } else {
            let bigFont = makeFont(candidates: ["HelveticaNeue-CondensedBold", "Arial-BoldMT"], size: 112)
            _ = drawOutlinedText(
                job.primary,
                font: bigFont,
                fillColor: white,
                strokeWidth: 0,
                kern: 2.0,
                centerX: CGFloat(width) / 2.0,
                y: 465,
                maxWidth: 1600,
                alignment: .center,
                shadowOpacity: 0.0
            )
        }

    case "memorial_card":
        NSColor.black.setFill()
        NSRect(x: 0, y: 0, width: width, height: height).fill()
        let titleFont = makeFont(candidates: serifFonts, size: 80)
        let subFont = makeFont(candidates: boldSans, size: 36)
        let footFont = makeFont(candidates: ["Georgia-Italic", "TimesNewRomanPS-ItalicMT"], size: 26)
        _ = drawOutlinedText(
            job.primary,
            font: titleFont,
            fillColor: white,
            strokeWidth: 0,
            kern: 3.0,
            centerX: CGFloat(width) / 2.0,
            y: 565,
            maxWidth: 1500,
            alignment: .center,
            shadowOpacity: 0.0
        )
        if let sec = job.secondary, !sec.isEmpty {
            _ = drawOutlinedText(
                sec,
                font: subFont,
                fillColor: gold,
                strokeWidth: 0,
                centerX: CGFloat(width) / 2.0,
                y: 430,
                maxWidth: 1550,
                alignment: .center,
                lineSpacing: 14,
                shadowOpacity: 0.0
            )
        }
        if let foot = job.footer, !foot.isEmpty {
            _ = drawOutlinedText(
                foot,
                font: footFont,
                fillColor: silver,
                strokeWidth: 0,
                kern: 2.0,
                centerX: CGFloat(width) / 2.0,
                y: 325,
                maxWidth: 1200,
                alignment: .center,
                shadowOpacity: 0.0
            )
        }

    case "epilogue":
        let epFont = makeFont(candidates: boldSans, size: 42)
        _ = drawOutlinedText(
            job.primary,
            font: epFont,
            fillColor: white,
            strokeWidth: -2.8,
            centerX: CGFloat(width) / 2.0,
            y: 110,
            maxWidth: 1640,
            alignment: .center,
            shadowOpacity: 0.95,
            shadowBlur: 10
        )

    default:
        break
    }

    NSGraphicsContext.restoreGraphicsState()
    guard let pngData = rep.representation(using: .png, properties: [:]) else {
        throw NSError(domain: "Overlay", code: 3, userInfo: [NSLocalizedDescriptionKey: "Failed to encode PNG"])
    }
    let outURL = URL(fileURLWithPath: job.outputPath)
    try FileManager.default.createDirectory(at: outURL.deletingLastPathComponent(), withIntermediateDirectories: true)
    try pngData.write(to: outURL)
}

let args = CommandLine.arguments
if args.count < 2 {
    fputs("Usage: swift render_overlays_zh.swift <jobs.json>\n", stderr)
    exit(1)
}
let data = try Data(contentsOf: URL(fileURLWithPath: args[1]))
let jobs = try JSONDecoder().decode([OverlayJob].self, from: data)
for job in jobs {
    try renderJob(job)
}
print("Rendered \(jobs.count) Chinese overlay PNGs cleanly.")
