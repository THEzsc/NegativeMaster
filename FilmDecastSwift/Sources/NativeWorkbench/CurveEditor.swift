import SwiftUI

struct CurveEditor: View {
  @Binding var value: J
  let channel: String
  @State private var active: Int?
  private let pad: CGFloat = 7

  static func clampPoint(_ point: [Double], at index: Int, in points: [[Double]], minGap: Double = 0.01) -> [Double] {
    guard points.indices.contains(index) else {
      return [min(1, max(0, point[0])), min(1, max(0, point[1]))]
    }
    let low = index == 0 ? 0.0 : points[index - 1][0] + minGap
    let high = index == points.count - 1 ? 1.0 : points[index + 1][0] - minGap
    let clampedX = low <= high ? min(high, max(low, point[0])) : points[index][0]
    let clampedY = min(1.0, max(0.0, point[1]))
    return [clampedX, clampedY]
  }

  var points: [[Double]] {
    let p = value.array.map { $0.array.map(\.double) }.filter {
      $0.count == 2 && $0.allSatisfy { $0.isFinite && (0...1).contains($0) }
    }.sorted { $0[0] < $1[0] }
    var unique: [[Double]] = []
    for point in p {
      if let last = unique.last, abs(last[0] - point[0]) < 0.000001 {
        unique[unique.count - 1] = point
      } else {
        unique.append(point)
      }
    }
    return unique.count >= 2 ? unique : [[0, 0], [1, 1]]
  }
  var tint: Color {
    channel == "curve_r"
      ? .red : channel == "curve_g" ? .green : channel == "curve_b" ? .blue : .primary
  }
  private func plotRect(for size: CGSize) -> CGRect {
    CGRect(
      x: pad,
      y: pad,
      width: max(1, size.width - pad * 2),
      height: max(1, size.height - pad * 2))
  }
  private func canvasPoint(_ p: [Double], in size: CGSize) -> CGPoint {
    let r = plotRect(for: size)
    return CGPoint(x: r.minX + p[0] * r.width, y: r.minY + (1 - p[1]) * r.height)
  }
  private func normalizedPoint(_ q: CGPoint, in size: CGSize) -> [Double] {
    let r = plotRect(for: size)
    let x = min(1, max(0, (q.x - r.minX) / r.width))
    let y = min(1, max(0, 1 - (q.y - r.minY) / r.height))
    return [x, y]
  }
  var body: some View {
    GeometryReader { g in
      ZStack(alignment: .topLeading) {
        Canvas { ctx, size in
          let plot = plotRect(for: size)
          ctx.fill(
            Path(roundedRect: plot, cornerRadius: 8),
            with: .color(Color(nsColor: .textBackgroundColor)))
          var grid = Path()
          for i in 1...3 {
            let f = Double(i) / 4
            grid.move(to: CGPoint(x: plot.minX + plot.width * f, y: plot.minY))
            grid.addLine(to: CGPoint(x: plot.minX + plot.width * f, y: plot.maxY))
            grid.move(to: CGPoint(x: plot.minX, y: plot.minY + plot.height * f))
            grid.addLine(to: CGPoint(x: plot.maxX, y: plot.minY + plot.height * f))
          }
          ctx.stroke(grid, with: .color(.secondary.opacity(0.18)), lineWidth: 1)
          var diagonal = Path()
          diagonal.move(to: CGPoint(x: plot.minX, y: plot.maxY))
          diagonal.addLine(to: CGPoint(x: plot.maxX, y: plot.minY))
          ctx.stroke(
            diagonal, with: .color(.secondary.opacity(0.3)),
            style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
          var line = Path()
          for (i, p) in interpolated.enumerated() {
            let v = canvasPoint(p, in: size)
            if i == 0 { line.move(to: v) } else { line.addLine(to: v) }
          }
          ctx.stroke(line, with: .color(tint), lineWidth: 2)
          for (idx, p) in points.enumerated() {
            let c = canvasPoint(p, in: size)
            let radius: CGFloat = active == idx ? 5.5 : 4.5
            let dot = Path(
              ellipseIn: CGRect(x: c.x - radius, y: c.y - radius, width: radius * 2, height: radius * 2))
            ctx.fill(dot, with: .color(tint))
            ctx.stroke(dot, with: .color(.white.opacity(0.9)), lineWidth: 1.4)
          }
        }
        if let idx = active, points.indices.contains(idx) {
          let p = points[idx]
          Text("输入 \(Int((p[0] * 255).rounded())) · 输出 \(Int((p[1] * 255).rounded()))")
            .font(.caption2.monospacedDigit())
            .foregroundStyle(.secondary)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(.ultraThinMaterial, in: Capsule())
            .padding(.leading, pad + 6)
            .padding(.top, pad + 6)
            .allowsHitTesting(false)
        }
      }
      .contentShape(Rectangle())
      .gesture(
        DragGesture(minimumDistance: 0).onChanged { v in
          var ps = points
          let pt = normalizedPoint(v.location, in: g.size)
          if active == nil {
            if let i = ps.indices.min(by: {
              distance(ps[$0], v.startLocation, g.size) < distance(ps[$1], v.startLocation, g.size)
            }), distance(ps[i], v.startLocation, g.size) < 20 {
              active = i
            } else {
              let start = normalizedPoint(v.startLocation, in: g.size)
              let candidateX = start[0]
              if !ps.contains(where: { abs($0[0] - candidateX) < 0.01 }) {
                ps.append(start)
                ps.sort { $0[0] < $1[0] }
                active = ps.firstIndex(of: start)
              } else if let nearest = ps.indices.min(by: { abs(ps[$0][0] - candidateX) < abs(ps[$1][0] - candidateX) }) {
                active = nearest
              }
            }
          }
          guard let i = active, ps.indices.contains(i) else { return }
          ps[i] = CurveEditor.clampPoint(pt, at: i, in: ps)
          value = .array(ps.map { .doubles($0) })
        }.onEnded { _ in active = nil }
      )
      .simultaneousGesture(
        SpatialTapGesture(count: 2).onEnded { v in
          var ps = points
          if let i = ps.indices.min(by: {
            distance(ps[$0], v.location, g.size) < distance(ps[$1], v.location, g.size)
          }), distance(ps[i], v.location, g.size) < 20 {
            if i > 0, i < ps.count - 1 {
              ps.remove(at: i)
              value = .array(ps.map { .doubles($0) })
            } else if i == 0 {
              ps[0] = [0, 0]
              value = .array(ps.map { .doubles($0) })
            } else if i == ps.count - 1 {
              ps[i] = [1, 1]
              value = .array(ps.map { .doubles($0) })
            }
          }
        }
      )
      .accessibilityLabel("\(channel) 色调曲线，拖动控制点调整")
    }
  }
  private var interpolated: [[Double]] {
    let p = points
    let n = p.count
    let h = (0..<n - 1).map { max(0.000001, p[$0 + 1][0] - p[$0][0]) }
    let d = (0..<n - 1).map { (p[$0 + 1][1] - p[$0][1]) / h[$0] }
    var m = [Double](repeating: 0, count: n)
    m[0] = d[0]
    m[n - 1] = d[n - 2]
    if n > 2 {
      for i in 1..<n - 1 where d[i - 1] * d[i] > 0 {
        let a = 2 * h[i] + h[i - 1]
        let b = h[i] + 2 * h[i - 1]
        m[i] = (a + b) / (a / d[i - 1] + b / d[i])
      }
      for i in 0..<n - 1 {
        if abs(d[i]) < 1e-12 {
          m[i] = 0
          m[i + 1] = 0
        } else {
          let a = m[i] / d[i]
          let b = m[i + 1] / d[i]
          let q = a * a + b * b
          if q > 9 {
            let t = 3 / sqrt(q)
            m[i] = t * a * d[i]
            m[i + 1] = t * b * d[i]
          }
        }
      }
    }
    return (0...256).map { k in
      let x = Double(k) / 256
      if x <= p[0][0] { return [x, p[0][1]] }
      if x >= p[n - 1][0] { return [x, p[n - 1][1]] }
      let i = max(0, min(n - 2, (p.firstIndex { $0[0] >= x } ?? n - 1) - 1))
      let t = (x - p[i][0]) / h[i]
      let a = 2 * t * t * t - 3 * t * t + 1
      let b = t * t * t - 2 * t * t + t
      let c = -2 * t * t * t + 3 * t * t
      let e = t * t * t - t * t
      let y = p[i][1] * a + m[i] * h[i] * b + p[i + 1][1] * c + m[i + 1] * h[i] * e
      return [x, min(1, max(0, y))]
    }
  }
  private func distance(_ p: [Double], _ q: CGPoint, _ size: CGSize) -> Double {
    let c = canvasPoint(p, in: size)
    return hypot(c.x - q.x, c.y - q.y)
  }
}
