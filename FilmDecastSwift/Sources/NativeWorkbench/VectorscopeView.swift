//
//  VectorscopeView.swift —— BT.709 色彩矢量示波器（Vectorscope）
//
//  直接从预览 CGImage 的有效裁切区域采样像素，在 BT.709 (Cb, Cr) 色度平面上
//  以对数密度 + 真实像素着色绘制色彩分布，并标注 R/Mg/B/Cy/G/Yl 六色目标点与
//  肤色基准线（I-Line）。点击示波器可切换 1× / 2× 放大以精确核对中性白平衡。
//

import CoreGraphics
import SwiftUI

enum VectorscopeRenderer {
  static let gridSize = 160

  /// 6 个 BT.709 原色/间色在 75% 饱和度下的 (Cb, Cr) 参考位置
  static let targets: [(label: String, cb: Double, cr: Double, color: Color)] = [
    ("R", -0.114572 * 0.75, 0.500000 * 0.75, Color(red: 1.0, green: 0.30, blue: 0.28)),
    ("Mg", 0.385428 * 0.75, 0.454153 * 0.75, Color(red: 0.96, green: 0.32, blue: 0.88)),
    ("B", 0.500000 * 0.75, -0.045847 * 0.75, Color(red: 0.32, green: 0.54, blue: 1.0)),
    ("Cy", 0.114572 * 0.75, -0.500000 * 0.75, Color(red: 0.28, green: 0.88, blue: 0.96)),
    ("G", -0.385428 * 0.75, -0.454153 * 0.75, Color(red: 0.32, green: 0.94, blue: 0.40)),
    ("Yl", -0.500000 * 0.75, 0.045847 * 0.75, Color(red: 0.98, green: 0.88, blue: 0.26)),
  ]

  /// 从 CGImage 在 crop 归一化矩形内生成 160×160 彩色矢量密度图（耗时 < 1ms）。
  nonisolated static func render(from image: CGImage, crop: CGRect = CGRect(x: 0, y: 0, width: 1, height: 1), zoom2x: Bool = false) -> CGImage? {
    let iw = image.width
    let ih = image.height
    guard iw > 1, ih > 1 else { return nil }

    let normCrop = crop.standardized.intersection(CGRect(x: 0, y: 0, width: 1, height: 1))
    let useCrop = normCrop.width >= 0.02 && normCrop.height >= 0.02 ? normCrop : CGRect(x: 0, y: 0, width: 1, height: 1)

    // 读取像素到紧凑的 RGBA8 采样缓冲（最长边最多 256px，~40k–65k 像素，极速且平滑）
    let cropW = max(2, Int((Double(iw) * useCrop.width).rounded()))
    let cropH = max(2, Int((Double(ih) * useCrop.height).rounded()))
    let sampleScale = min(1.0, 256.0 / Double(max(cropW, cropH)))
    let sw = max(2, Int((Double(cropW) * sampleScale).rounded()))
    let sh = max(2, Int((Double(cropH) * sampleScale).rounded()))

    guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB) else { return nil }
    var sampleBuf = [UInt8](repeating: 0, count: sw * sh * 4)
    let ok = sampleBuf.withUnsafeMutableBytes { ptr -> Bool in
      guard let base = ptr.baseAddress,
            let ctx = CGContext(
              data: base, width: sw, height: sh, bitsPerComponent: 8, bytesPerRow: sw * 4,
              space: colorSpace, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ) else { return false }
      ctx.interpolationQuality = .low
      // 将目标裁剪区域映射到 [0, sw] x [0, sh]
      // 注意 CGContext 原点在左下角，而 crop 坐标原点在左上角
      let drawW = Double(sw) / useCrop.width
      let drawH = Double(sh) / useCrop.height
      let originX = -useCrop.minX * drawW
      let originY = -(1.0 - useCrop.maxY) * drawH
      ctx.draw(image, in: CGRect(x: originX, y: originY, width: drawW, height: drawH))
      return true
    }
    guard ok else { return nil }

    return render(rgba: sampleBuf, width: sw, height: sh, zoom2x: zoom2x)
  }

  nonisolated static func render(rgba: [UInt8], width: Int, height: Int, zoom2x: Bool = false) -> CGImage? {
    let n = gridSize
    let countN = n * n
    var counts = [Int32](repeating: 0, count: countN)
    var sumR = [Float](repeating: 0, count: countN)
    var sumG = [Float](repeating: 0, count: countN)
    var sumB = [Float](repeating: 0, count: countN)

    let scale: Float = zoom2x ? (Float(n) * 0.5 / 0.28) : (Float(n) * 0.5 / 0.56)
    let half = Float(n) * 0.5
    let inv255: Float = 1.0 / 255.0
    var maxCount: Int32 = 1

    let totalPixels = min(width * height, rgba.count / 4)
    rgba.withUnsafeBufferPointer { buf in
      for i in 0..<totalPixels {
        let base = i * 4
        let r = Float(buf[base]) * inv255
        let g = Float(buf[base + 1]) * inv255
        let b = Float(buf[base + 2]) * inv255

        // BT.709 Cb / Cr
        let cb = -0.114572 * r - 0.385428 * g + 0.500000 * b
        let cr = 0.500000 * r - 0.454153 * g - 0.045847 * b

        let gx = Int((half + cb * scale).rounded(.toNearestOrAwayFromZero))
        let gy = Int((half - cr * scale).rounded(.toNearestOrAwayFromZero))
        if gx >= 0 && gx < n && gy >= 0 && gy < n {
          let idx = gy * n + gx
          let c = counts[idx] + 1
          counts[idx] = c
          if c > maxCount { maxCount = c }
          sumR[idx] += r
          sumG[idx] += g
          sumB[idx] += b
        }
      }
    }

    var out = [UInt8](repeating: 0, count: countN * 4)
    let denom = logf(1.0 + Float(maxCount) * 4.0)
    for idx in 0..<countN {
      let c = counts[idx]
      guard c > 0 else { continue }
      let invC = 1.0 / Float(c)
      var r = sumR[idx] * invC
      var g = sumG[idx] * invC
      var b = sumB[idx] * invC
      // 提亮暗部色相显示，确保阴影偏色也能在矢量图上清晰辨认
      let peak = max(r, max(g, b))
      if peak < 0.72 {
        let lift = 0.72 / max(peak, 0.12)
        r = min(1.0, r * lift)
        g = min(1.0, g * lift)
        b = min(1.0, b * lift)
      }
      let norm = denom > 0 ? logf(1.0 + Float(c) * 4.0) / denom : 1.0
      let alpha = min(1.0, powf(norm, 0.58) * 0.95 + 0.12)
      let base = idx * 4
      out[base] = UInt8(min(255.0, max(0.0, r * alpha * 255.0)))
      out[base + 1] = UInt8(min(255.0, max(0.0, g * alpha * 255.0)))
      out[base + 2] = UInt8(min(255.0, max(0.0, b * alpha * 255.0)))
      out[base + 3] = UInt8(min(255.0, max(0.0, alpha * 255.0)))
    }

    guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB),
          let provider = CGDataProvider(data: Data(out) as CFData) else { return nil }
    return CGImage(
      width: n, height: n, bitsPerComponent: 8, bitsPerPixel: 32,
      bytesPerRow: n * 4, space: colorSpace,
      bitmapInfo: CGBitmapInfo(rawValue: CGImageAlphaInfo.premultipliedLast.rawValue),
      provider: provider, decode: nil, shouldInterpolate: true, intent: .defaultIntent
    )
  }
}

struct VectorscopeView: View {
  let trace: CGImage?
  @Binding var zoom2x: Bool

  var body: some View {
    Canvas { ctx, size in
      let rect = CGRect(origin: .zero, size: size)
      ctx.fill(Path(roundedRect: rect, cornerRadius: 4), with: .color(Color(white: 0.12)))

      let side = min(size.width, size.height) - 6
      guard side > 10 else { return }
      let cx = size.width * 0.5
      let cy = size.height * 0.5
      let r = side * 0.5
      let circleRect = CGRect(x: cx - r, y: cy - r, width: side, height: side)

      // 1) 外圈 + 50% / 75% 参考环 + 十字准线
      ctx.stroke(Path(ellipseIn: circleRect), with: .color(.white.opacity(0.22)), lineWidth: 0.8)
      let inner50 = CGRect(x: cx - r * 0.5, y: cy - r * 0.5, width: side * 0.5, height: side * 0.5)
      ctx.stroke(Path(ellipseIn: inner50), with: .color(.white.opacity(0.11)), lineWidth: 0.6)
      var cross = Path()
      cross.move(to: CGPoint(x: cx - r, y: cy))
      cross.addLine(to: CGPoint(x: cx + r, y: cy))
      cross.move(to: CGPoint(x: cx, y: cy - r))
      cross.addLine(to: CGPoint(x: cx, y: cy + r))
      ctx.stroke(cross, with: .color(.white.opacity(0.12)), lineWidth: 0.6)

      // 2) 肤色基准线（I-Line，BT.709 约 123° 方向：左上象限）
      let skinAngle = 123.0 * .pi / 180.0
      var skinLine = Path()
      skinLine.move(to: CGPoint(x: cx, y: cy))
      skinLine.addLine(to: CGPoint(
        x: cx + CGFloat(cos(skinAngle)) * r,
        y: cy - CGFloat(sin(skinAngle)) * r
      ))
      ctx.stroke(
        skinLine,
        with: .color(Color(red: 0.96, green: 0.72, blue: 0.44).opacity(0.45)),
        style: StrokeStyle(lineWidth: 0.9, dash: [2.5, 2.0])
      )

      // 3) 矢量色彩点云（裁在圆内，叠加显示）
      if let trace {
        ctx.drawLayer { layer in
          layer.clip(to: Path(ellipseIn: circleRect))
          layer.draw(Image(decorative: trace, scale: 1), in: circleRect)
        }
      }

      // 4) 六色目标标点（R / Mg / B / Cy / G / Yl）
      let maxNorm = zoom2x ? 0.28 : 0.56
      for t in VectorscopeRenderer.targets {
        let tx = cx + CGFloat(t.cb / maxNorm) * r
        let ty = cy - CGFloat(t.cr / maxNorm) * r
        let dist = hypot(tx - cx, ty - cy)
        guard dist <= r + 1 else { continue }
        let box = CGRect(x: tx - 2.2, y: ty - 2.2, width: 4.4, height: 4.4)
        ctx.stroke(Path(box), with: .color(t.color.opacity(0.85)), lineWidth: 0.9)
      }

      // 5) 中心中性点标记
      let dot = CGRect(x: cx - 1.2, y: cy - 1.2, width: 2.4, height: 2.4)
      ctx.fill(Path(ellipseIn: dot), with: .color(.white.opacity(0.55)))

      if zoom2x {
        let badge = Text("2×").font(.system(size: 8, weight: .semibold, design: .monospaced)).foregroundColor(.white.opacity(0.65))
        ctx.draw(badge, at: CGPoint(x: size.width - 11, y: 8))
      }
    }
    .contentShape(Rectangle())
    .onTapGesture { zoom2x.toggle() }
    .help("BT.709 色彩矢量图（虚线为肤色线，中心为中性灰；点击切换 1× / 2× 放大）")
    .accessibilityLabel("色彩矢量图")
  }
}
