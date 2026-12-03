//
//  VectorscopeView.swift —— 均匀六色相色彩矢量示波器（Vectorscope）
//
//  采用正交 RGB 色度平面投影（旋转使 R 位于标准 103° 左上方位，肤色 I-Line 位于 123°）：
//  - R / Mg / B / Cy / G / Yl 六原色/间色严格等距 60°、等半径分布，形成对称正六边形色域
//  - 中性灰严格落在圆心，互补色严格呈 180° 对称，便于直观校准白平衡与色彩平衡
//  - 240×240 双线性柔化点云渲染，支持点击面板放大 / 再次点击缩回，以及展开态下的 1×/2× 增益切换
//

import CoreGraphics
import SwiftUI

enum VectorscopeRenderer {
  static let gridSize = 240

  /// 标准矢量示波器 Red 轴方位角（103°，左上象限；保证肤色线自然落在 ~123°）
  static let redAngleRad: Double = 103.0 * .pi / 180.0
  static let skinLineAngleRad: Double = 123.0 * .pi / 180.0

  // 三基色在正交色度平面上的单位投影基向量（相隔 120°，等模长 1.0）
  nonisolated static let rCos: Float = Float(cos(103.0 * Double.pi / 180.0))
  nonisolated static let rSin: Float = Float(sin(103.0 * Double.pi / 180.0))
  nonisolated static let gCos: Float = Float(cos(223.0 * Double.pi / 180.0))
  nonisolated static let gSin: Float = Float(sin(223.0 * Double.pi / 180.0))
  nonisolated static let bCos: Float = Float(cos(343.0 * Double.pi / 180.0))
  nonisolated static let bSin: Float = Float(sin(343.0 * Double.pi / 180.0))

  /// 6 个均匀分布的原色/间色参考目标（严格 60° 等间隔、75% 饱和度等半径）
  static let targets: [(label: String, angleDeg: Double, u: Double, v: Double, color: Color)] = {
    let spec: [(String, Double, Color)] = [
      ("R",  103.0, Color(red: 1.00, green: 0.30, blue: 0.28)),
      ("Mg",  43.0, Color(red: 0.96, green: 0.32, blue: 0.88)),
      ("B",  343.0, Color(red: 0.32, green: 0.54, blue: 1.00)),
      ("Cy", 283.0, Color(red: 0.24, green: 0.90, blue: 0.96)),
      ("G",  223.0, Color(red: 0.30, green: 0.94, blue: 0.42)),
      ("Yl", 163.0, Color(red: 0.98, green: 0.88, blue: 0.24)),
    ]
    return spec.map { label, deg, color in
      let rad = deg * .pi / 180.0
      return (label, deg, cos(rad) * 0.75, sin(rad) * 0.75, color)
    }
  }()

  /// 将线性/sRGB 像素投影到均匀正交色度平面 (u, v)，全饱和原色/间色半径恒为 1.0
  nonisolated static func project(r: Float, g: Float, b: Float) -> (u: Float, v: Float) {
    let u = r * rCos + g * gCos + b * bCos
    let v = r * rSin + g * gSin + b * bSin
    return (u, v)
  }

  /// 从 CGImage 在 crop 归一化矩形内生成 240×240 彩色矢量密度图（耗时 ~1ms）。
  nonisolated static func render(from image: CGImage, crop: CGRect = CGRect(x: 0, y: 0, width: 1, height: 1), zoom2x: Bool = false) -> CGImage? {
    let iw = image.width
    let ih = image.height
    guard iw > 1, ih > 1 else { return nil }

    let normCrop = crop.standardized.intersection(CGRect(x: 0, y: 0, width: 1, height: 1))
    let useCrop = normCrop.width >= 0.02 && normCrop.height >= 0.02 ? normCrop : CGRect(x: 0, y: 0, width: 1, height: 1)

    let cropW = max(2, Int((Double(iw) * useCrop.width).rounded()))
    let cropH = max(2, Int((Double(ih) * useCrop.height).rounded()))
    let sampleScale = min(1.0, 280.0 / Double(max(cropW, cropH)))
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
    var weights = [Float](repeating: 0, count: countN)
    var sumR = [Float](repeating: 0, count: countN)
    var sumG = [Float](repeating: 0, count: countN)
    var sumB = [Float](repeating: 0, count: countN)

    // 1× 半径对应 1.05（完整包住 100% 正六边形）；2× 半径对应 0.525（精准放大中性白平衡区）
    let maxRange: Float = zoom2x ? 0.525 : 1.05
    let half = Float(n) * 0.5
    let scale = half / maxRange
    let inv255: Float = 1.0 / 255.0
    var maxWeight: Float = 0.001

    let totalPixels = min(width * height, rgba.count / 4)
    rgba.withUnsafeBufferPointer { buf in
      for i in 0..<totalPixels {
        let base = i * 4
        let r = Float(buf[base]) * inv255
        let g = Float(buf[base + 1]) * inv255
        let b = Float(buf[base + 2]) * inv255

        let (u, v) = project(r: r, g: g, b: b)
        let fx = half + u * scale
        let fy = half - v * scale
        let x0 = Int(floorf(fx))
        let y0 = Int(floorf(fy))
        let tx = fx - Float(x0)
        let ty = fy - Float(y0)

        // 双线性 2×2 柔化累加，消除颗粒噪点，展开放大后依然细腻顺滑
        let w00 = (1.0 - tx) * (1.0 - ty)
        let w10 = tx * (1.0 - ty)
        let w01 = (1.0 - tx) * ty
        let w11 = tx * ty

        @inline(__always)
        func splat(_ x: Int, _ y: Int, _ w: Float) {
          guard w > 0.001, x >= 0, x < n, y >= 0, y < n else { return }
          let idx = y * n + x
          let nw = weights[idx] + w
          weights[idx] = nw
          if nw > maxWeight { maxWeight = nw }
          sumR[idx] += r * w
          sumG[idx] += g * w
          sumB[idx] += b * w
        }

        splat(x0, y0, w00)
        splat(x0 + 1, y0, w10)
        splat(x0, y0 + 1, w01)
        splat(x0 + 1, y0 + 1, w11)
      }
    }

    var out = [UInt8](repeating: 0, count: countN * 4)
    let denom = logf(1.0 + maxWeight * 5.0)
    for idx in 0..<countN {
      let w = weights[idx]
      guard w > 0.02 else { continue }
      let invW = 1.0 / w
      var r = sumR[idx] * invW
      var g = sumG[idx] * invW
      var b = sumB[idx] * invW
      // 提亮暗部色相显示，同时保留中性灰与高饱和色彩的自然过渡
      let peak = max(r, max(g, b))
      if peak < 0.78 {
        let lift = 0.78 / max(peak, 0.14)
        r = min(1.0, r * lift)
        g = min(1.0, g * lift)
        b = min(1.0, b * lift)
      }
      let norm = denom > 0 ? logf(1.0 + w * 5.0) / denom : 1.0
      let alpha = min(1.0, powf(norm, 0.55) * 0.94 + 0.08)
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
  @Binding var expanded: Bool
  @State private var hovering = false

  var body: some View {
    ZStack {
      Canvas { ctx, size in
        let rect = CGRect(origin: .zero, size: size)
        let corner: CGFloat = expanded ? 10 : 6
        ctx.fill(Path(roundedRect: rect, cornerRadius: corner), with: .color(Color(white: 0.10)))
        ctx.stroke(
          Path(roundedRect: rect.insetBy(dx: 0.5, dy: 0.5), cornerRadius: corner),
          with: .color(.white.opacity(hovering ? 0.22 : 0.10)),
          lineWidth: 1
        )

        let inset: CGFloat = expanded ? 22 : 8
        let side = min(size.width, size.height) - inset * 2
        guard side > 16 else { return }
        let cx = size.width * 0.5
        let cy = size.height * 0.5
        let r = side * 0.5
        let circleRect = CGRect(x: cx - r, y: cy - r, width: side, height: side)
        let centerPt = CGPoint(x: cx, y: cy)

        // 1) 深色表盘径向底色
        ctx.fill(
          Path(ellipseIn: circleRect),
          with: .radialGradient(
            Gradient(colors: [Color(white: 0.14), Color(white: 0.06)]),
            center: centerPt,
            startRadius: 0,
            endRadius: r
          )
        )

        // 2) 外圈柔和六色色相环（按 60° 均匀对齐 R/Mg/B/Cy/G/Yl）
        // SwiftUI AngularGradient 0° 在 +X 右侧、顺时针增加；本坐标系 y 向下，
        // 屏幕角度 screenDeg = -mathDeg (mod 360)：
        // B(343°)->17°, Cy(283°)->77°, G(223°)->137°, Yl(163°)->197°, R(103°)->257°, Mg(43°)->317°
        let ringColors: [Color] = [
          Color(red: 0.32, green: 0.54, blue: 1.00), // B  at 17°
          Color(red: 0.24, green: 0.90, blue: 0.96), // Cy at 77°
          Color(red: 0.30, green: 0.94, blue: 0.42), // G  at 137°
          Color(red: 0.98, green: 0.88, blue: 0.24), // Yl at 197°
          Color(red: 1.00, green: 0.30, blue: 0.28), // R  at 257°
          Color(red: 0.96, green: 0.32, blue: 0.88), // Mg at 317°
          Color(red: 0.32, green: 0.54, blue: 1.00), // wrap
        ]
        ctx.stroke(
          Path(ellipseIn: circleRect),
          with: .conicGradient(
            Gradient(colors: ringColors),
            center: centerPt,
            angle: .degrees(17)
          ),
          lineWidth: expanded ? 1.8 : 1.3
        )
        // 给色相环压一点暗度，保持专业示波器克制感
        ctx.stroke(Path(ellipseIn: circleRect), with: .color(.black.opacity(0.45)), lineWidth: expanded ? 1.8 : 1.3)

        // 3) 同心参考环（25% / 50% / 75%）+ 30° 刻度 + 十字线
        let maxNorm = zoom2x ? 0.525 : 1.05
        let ringFracs: [Double] = expanded ? [0.25, 0.50, 0.75] : [0.50]
        for f in ringFracs {
          let rr = CGFloat(f / maxNorm) * r
          guard rr > 4 && rr < r - 1 else { continue }
          let ringRect = CGRect(x: cx - rr, y: cy - rr, width: rr * 2, height: rr * 2)
          ctx.stroke(Path(ellipseIn: ringRect), with: .color(.white.opacity(f == 0.75 ? 0.14 : 0.09)), lineWidth: 0.6)
        }

        // 75% 均匀正六边形色域参考框
        let hexRadius = CGFloat(0.75 / maxNorm) * r
        if hexRadius < r - 0.5 {
          var hex = Path()
          for (idx, t) in VectorscopeRenderer.targets.enumerated() {
            let rad = t.angleDeg * .pi / 180.0
            let pt = CGPoint(x: cx + CGFloat(cos(rad)) * hexRadius, y: cy - CGFloat(sin(rad)) * hexRadius)
            if idx == 0 { hex.move(to: pt) } else { hex.addLine(to: pt) }
          }
          hex.closeSubpath()
          ctx.stroke(hex, with: .color(.white.opacity(expanded ? 0.13 : 0.09)), lineWidth: 0.7)
        }

        // 12 方向刻度线（每 30° 一格，六色轴略长）
        var ticks = Path()
        for step in 0..<12 {
          let deg = 103.0 - Double(step) * 30.0
          let rad = deg * .pi / 180.0
          let isPrimary = step % 2 == 0
          let tickLen: CGFloat = expanded ? (isPrimary ? 5.5 : 3.0) : (isPrimary ? 3.2 : 1.8)
          let x1 = cx + CGFloat(cos(rad)) * r
          let y1 = cy - CGFloat(sin(rad)) * r
          let x2 = cx + CGFloat(cos(rad)) * (r - tickLen)
          let y2 = cy - CGFloat(sin(rad)) * (r - tickLen)
          ticks.move(to: CGPoint(x: x1, y: y1))
          ticks.addLine(to: CGPoint(x: x2, y: y2))
        }
        ctx.stroke(ticks, with: .color(.white.opacity(0.24)), lineWidth: 0.7)

        // 中心十字准线
        var cross = Path()
        cross.move(to: CGPoint(x: cx - r, y: cy))
        cross.addLine(to: CGPoint(x: cx + r, y: cy))
        cross.move(to: CGPoint(x: cx, y: cy - r))
        cross.addLine(to: CGPoint(x: cx, y: cy + r))
        ctx.stroke(cross, with: .color(.white.opacity(0.10)), lineWidth: 0.6)

        // 4) 肤色基准线（I-Line，123° 方向：左上象限）
        let skinAngle = VectorscopeRenderer.skinLineAngleRad
        var skinLine = Path()
        skinLine.move(to: centerPt)
        skinLine.addLine(to: CGPoint(
          x: cx + CGFloat(cos(skinAngle)) * r,
          y: cy - CGFloat(sin(skinAngle)) * r
        ))
        ctx.stroke(
          skinLine,
          with: .color(Color(red: 0.98, green: 0.74, blue: 0.44).opacity(expanded ? 0.58 : 0.45)),
          style: StrokeStyle(lineWidth: expanded ? 1.0 : 0.85, dash: [3.0, 2.5])
        )

        // 5) 矢量色彩点云（裁在圆内叠加）
        if let trace {
          ctx.drawLayer { layer in
            layer.clip(to: Path(ellipseIn: circleRect))
            layer.draw(Image(decorative: trace, scale: 1), in: circleRect)
          }
        }

        // 6) 六色均匀目标标点（R / Mg / B / Cy / G / Yl）
        for t in VectorscopeRenderer.targets {
          let rad = t.angleDeg * .pi / 180.0
          let tx = cx + CGFloat(t.u / maxNorm) * r
          let ty = cy - CGFloat(t.v / maxNorm) * r
          let dist = hypot(tx - cx, ty - cy)

          if dist <= r + 1 {
            if expanded {
              // 展开态：广播级带十字瞄准方框
              let halfBox: CGFloat = 4.2
              let box = CGRect(x: tx - halfBox, y: ty - halfBox, width: halfBox * 2, height: halfBox * 2)
              ctx.stroke(Path(box), with: .color(t.color.opacity(0.90)), lineWidth: 1.0)
              let dot = CGRect(x: tx - 1.1, y: ty - 1.1, width: 2.2, height: 2.2)
              ctx.fill(Path(ellipseIn: dot), with: .color(t.color.opacity(0.95)))
            } else {
              // 紧凑态：精致彩色圆点，视觉干净不拥挤
              let dot = CGRect(x: tx - 2.0, y: ty - 2.0, width: 4.0, height: 4.0)
              ctx.fill(Path(ellipseIn: dot), with: .color(t.color.opacity(0.90)))
              ctx.stroke(Path(ellipseIn: dot), with: .color(.black.opacity(0.55)), lineWidth: 0.6)
            }
          }

          // 展开态在外圈外侧标注清晰六色标签（严格等半径环绕）
          if expanded {
            let labelR = r + 11.5
            let lx = cx + CGFloat(cos(rad)) * labelR
            let ly = cy - CGFloat(sin(rad)) * labelR
            let labelText = Text(t.label)
              .font(.system(size: 9.5, weight: .semibold, design: .rounded))
              .foregroundColor(t.color.opacity(0.95))
            ctx.draw(labelText, at: CGPoint(x: lx, y: ly))
          }
        }

        // 7) 中心中性点准星
        let centerDot = CGRect(x: cx - 1.5, y: cy - 1.5, width: 3.0, height: 3.0)
        ctx.fill(Path(ellipseIn: centerDot), with: .color(.white.opacity(0.75)))
      }

      // 悬浮角标 / 展开态控件
      if expanded {
        VStack {
          HStack {
            Text("矢量示波器")
              .font(.system(size: 10, weight: .medium))
              .foregroundStyle(.white.opacity(0.55))
            Spacer()
            Button {
              zoom2x.toggle()
            } label: {
              Text(zoom2x ? "2× 放大" : "1×")
                .font(.system(size: 10, weight: .semibold, design: .monospaced))
                .foregroundStyle(.white.opacity(zoom2x ? 0.95 : 0.72))
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(
                  Capsule().fill(zoom2x ? Color.accentColor.opacity(0.75) : Color.white.opacity(0.12))
                )
            }
            .buttonStyle(.plain)
            .help("切换 1× 全局 / 2× 中心白平衡放大")
          }
          Spacer()
          HStack {
            Text("虚线：肤色线")
              .font(.system(size: 9.5))
              .foregroundStyle(Color(red: 0.98, green: 0.74, blue: 0.44).opacity(0.68))
            Spacer()
            Text("点击收起")
              .font(.system(size: 9.5))
              .foregroundStyle(.white.opacity(hovering ? 0.72 : 0.42))
          }
        }
        .padding(.horizontal, 9)
        .padding(.vertical, 6)
      } else if zoom2x || hovering {
        VStack {
          HStack {
            Spacer()
            if zoom2x {
              Text("2×")
                .font(.system(size: 8, weight: .semibold, design: .monospaced))
                .foregroundStyle(.white.opacity(0.75))
                .padding(.horizontal, 3)
                .padding(.vertical, 1)
                .background(Capsule().fill(.white.opacity(0.14)))
            } else if hovering {
              Image(systemName: "arrow.up.left.and.arrow.down.right")
                .font(.system(size: 8, weight: .semibold))
                .foregroundStyle(.white.opacity(0.72))
                .padding(3)
                .background(Circle().fill(.black.opacity(0.45)))
            }
          }
          Spacer()
        }
        .padding(4)
        .allowsHitTesting(false)
      }
    }
    .contentShape(Rectangle())
    .onHover { hovering = $0 }
    .onTapGesture {
      withAnimation(.spring(response: 0.28, dampingFraction: 0.86)) {
        expanded.toggle()
      }
    }
    .help(expanded ? "点击收起矢量示波器（右上角可切换 1× / 2× 中心增益）" : "色彩矢量示波器（点击放大，再点收起）")
    .accessibilityLabel("色彩矢量图")
  }
}
