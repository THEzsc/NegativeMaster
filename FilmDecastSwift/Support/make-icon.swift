import AppKit
import CoreGraphics

let folder = URL(fileURLWithPath: CommandLine.arguments[1])
try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)

let scriptDir = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
let artworkURL = scriptDir.appendingPathComponent("AppIconArtwork.png")
let artworkCG: CGImage? = {
    guard let data = try? Data(contentsOf: artworkURL),
          let src = CGImageSourceCreateWithData(data as CFData, nil) else { return nil }
    return CGImageSourceCreateImageAtIndex(src, 0, nil)
}()

/// Apple macOS HIG continuous-curvature superellipse path (squircle)
func squirclePath(in rect: CGRect, cornerRatio: CGFloat = 0.225) -> CGPath {
    // Smooth continuous-like rounded rect with Apple HIG 22.5% radius
    let r = min(rect.width, rect.height) * cornerRatio
    return CGPath(roundedRect: rect, cornerWidth: r, cornerHeight: r, transform: nil)
}

func renderIcon(pixels: Int) -> Data {
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
    )!
    let nsCtx = NSGraphicsContext(bitmapImageRep: rep)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = nsCtx
    let ctx = nsCtx.cgContext
    ctx.interpolationQuality = .high
    ctx.setAllowsAntialiasing(true)
    ctx.setShouldAntialias(true)

    let scale = CGFloat(pixels) / 1024.0
    ctx.scaleBy(x: scale, y: scale)

    // Apple macOS HIG icon grid: 824x824 centered inside 1024x1024
    let tile = CGRect(x: 100, y: 100, width: 824, height: 824)
    let squircle = squirclePath(in: tile, cornerRatio: 0.225)

    // 1) Soft macOS Dock ambient drop shadow
    ctx.saveGState()
    ctx.setShadow(offset: CGSize(width: 0, height: -14), blur: 28, color: CGColor(gray: 0, alpha: 0.42))
    ctx.addPath(squircle)
    ctx.setFillColor(CGColor(gray: 0.08, alpha: 1))
    ctx.fillPath()
    ctx.restoreGState()

    // 2) Artwork clipped to continuous macOS squircle
    ctx.saveGState()
    ctx.addPath(squircle)
    ctx.clip()

    if let img = artworkCG {
        // Slight 1.04x fill so the optical prism & 35mm carrier balance nicely in the squircle
        let pad: CGFloat = -16
        let drawRect = tile.insetBy(dx: pad, dy: pad)
        ctx.draw(img, in: drawRect)
    } else {
        // Fallback gradient if artwork file is missing
        let cs = CGColorSpaceCreateDeviceRGB()
        let grad = CGGradient(colorsSpace: cs, colors: [
            CGColor(red: 0.18, green: 0.18, blue: 0.20, alpha: 1),
            CGColor(red: 0.06, green: 0.06, blue: 0.07, alpha: 1)
        ] as CFArray, locations: [0, 1])!
        ctx.drawLinearGradient(grad, start: CGPoint(x: 512, y: 924), end: CGPoint(x: 512, y: 100), options: [])
    }

    // 3) Subtle macOS glass rim highlight along top/edges for tactile depth
    ctx.addPath(squircle)
    ctx.setStrokeColor(CGColor(gray: 1.0, alpha: 0.14))
    ctx.setLineWidth(3.0)
    ctx.strokePath()
    ctx.restoreGState()

    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

for size in [16, 32, 128, 256, 512] {
    try renderIcon(pixels: size).write(to: folder.appendingPathComponent("icon_\(size)x\(size).png"))
    try renderIcon(pixels: size * 2).write(to: folder.appendingPathComponent("icon_\(size)x\(size)@2x.png"))
}
