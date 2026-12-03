import CoreGraphics
import Foundation
import ImageIO
import Vision

/// Native macOS Vision.framework orientation & emulsion-mirroring analyzer.
/// Evaluates all 4 clockwise rotations (0/90/180/270) x 2 horizontal mirror states
/// matching `decast.orient_image(lin, rotate, flip)` exactly, combining OCR text
/// readability (Chinese + English) and upright face detection.
enum VisionOrientation {
  struct CandidateScore {
    let rotate: Int
    let flip: String  // "none" or "h"
    let textScore: Double
    let faceScore: Double
    let sampleText: String
    var totalScore: Double { textScore * 1.4 + faceScore }
  }

  struct FrameResult {
    let path: String
    let scores: [CandidateScore]
    let bestRotate: Int
    let bestFlip: String
    let normalTextBest: Double
    let flipHTextBest: Double
    let bestFaceCount: Int
    let sampleText: String

    func bestRotate(forFlip flip: String) -> (rotate: Int, score: Double, sample: String, faces: Int) {
      let subset = scores.filter { $0.flip == flip }
      guard let best = subset.max(by: { $0.totalScore < $1.totalScore }) else {
        return (0, 0, "", 0)
      }
      return (best.rotate, best.totalScore, best.sampleText, Int(round(best.faceScore / 2.0)))
    }
  }

  struct RollVote {
    let recommendedFlip: String  // "h" or "none"
    let confidence: String       // "high", "medium", "low"
    let flipHScore: Double
    let normalScore: Double
    let textEvidenceFrames: Int
  }

  /// Create a transformed CGImage matching `decast.orient_image(lin, rotate, flip)` (CW rotate, then optional flip H).
  static func transform(_ image: CGImage, rotate: Int, flip: String) -> CGImage? {
    let w = image.width
    let h = image.height
    let normRot = ((rotate % 360) + 360) % 360
    let swapped = (normRot == 90 || normRot == 270)
    let outW = swapped ? h : w
    let outH = swapped ? w : h
    guard outW > 0, outH > 0,
      let ctx = CGContext(
        data: nil,
        width: outW,
        height: outH,
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: CGColorSpaceCreateDeviceRGB(),
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
      )
    else { return nil }

    ctx.interpolationQuality = .medium
    ctx.translateBy(x: CGFloat(outW) / 2.0, y: CGFloat(outH) / 2.0)
    if flip == "h" {
      ctx.scaleBy(x: -1.0, y: 1.0)
    }
    if normRot != 0 {
      ctx.rotate(by: -CGFloat(normRot) * .pi / 180.0)
    }
    ctx.draw(image, in: CGRect(x: -CGFloat(w) / 2.0, y: -CGFloat(h) / 2.0, width: CGFloat(w), height: CGFloat(h)))
    return ctx.makeImage()
  }

  static func decodeJPEG(_ base64: String) -> CGImage? {
    guard let data = Data(base64Encoded: base64),
      let src = CGImageSourceCreateWithData(data as CFData, nil)
    else { return nil }
    return CGImageSourceCreateImageAtIndex(src, 0, nil)
  }

  private static func evaluateCandidate(_ cg: CGImage, rotate: Int, flip: String) -> CandidateScore {
    let textReq = VNRecognizeTextRequest()
    textReq.recognitionLevel = .fast
    textReq.usesLanguageCorrection = true
    textReq.recognitionLanguages = ["zh-Hans", "en-US"]
    textReq.minimumTextHeight = 0.02

    let faceReq = VNDetectFaceRectanglesRequest()

    let handler = VNImageRequestHandler(cgImage: cg, orientation: .up, options: [:])
    try? handler.perform([textReq, faceReq])

    var textScore = 0.0
    var bestSample = ""
    if let obs = textReq.results {
      for o in obs {
        guard let top = o.topCandidates(1).first else { continue }
        let s = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
        // Filter 1-char noise/symbols; reward real multi-char words & Chinese characters
        let alnum = s.unicodeScalars.filter { CharacterSet.letters.contains($0) || CharacterSet.decimalDigits.contains($0) }.count
        guard alnum >= 2, top.confidence >= 0.45 else { continue }
        let cjkCount = s.unicodeScalars.filter { (0x4E00...0x9FFF).contains($0.value) }.count
        let weight = Double(top.confidence) * (Double(min(alnum, 12)) * 0.35 + Double(min(cjkCount, 6)) * 0.75)
        textScore += weight
        if bestSample.isEmpty || s.count > bestSample.count {
          bestSample = String(s.prefix(18))
        }
      }
    }

    var faceScore = 0.0
    if let faces = faceReq.results {
      for f in faces {
        // Vision face detection returns upright faces; reward clear face bounding boxes
        let area = Double(f.boundingBox.width * f.boundingBox.height)
        if area >= 0.002 {
          faceScore += 2.0 + min(2.0, area * 25.0)
        }
      }
    }

    return CandidateScore(
      rotate: rotate,
      flip: flip,
      textScore: textScore,
      faceScore: faceScore,
      sampleText: bestSample
    )
  }

  static func analyze(path: String, cgImage: CGImage) -> FrameResult {
    var scores: [CandidateScore] = []
    for flip in ["none", "h"] {
      for rot in [0, 90, 180, 270] {
        guard let candidate = transform(cgImage, rotate: rot, flip: flip) else { continue }
        scores.append(evaluateCandidate(candidate, rotate: rot, flip: flip))
      }
    }
    let best = scores.max(by: { $0.totalScore < $1.totalScore })
    let normalTextBest = scores.filter { $0.flip == "none" }.map(\.textScore).max() ?? 0.0
    let flipHTextBest = scores.filter { $0.flip == "h" }.map(\.textScore).max() ?? 0.0
    let maxFaces = Int(round((scores.map(\.faceScore).max() ?? 0.0) / 2.0))
    return FrameResult(
      path: path,
      scores: scores,
      bestRotate: best?.rotate ?? 0,
      bestFlip: best?.flip ?? "none",
      normalTextBest: normalTextBest,
      flipHTextBest: flipHTextBest,
      bestFaceCount: maxFaces,
      sampleText: best?.sampleText ?? ""
    )
  }

  /// Vote across an entire roll for whether the film strip was scanned emulsion-mirrored (`flip="h"`).
  static func voteRollMirroring(_ results: [FrameResult], defaultFlip: String = "none") -> RollVote {
    var flipH = 0.0
    var normal = 0.0
    var evidenceFrames = 0
    for r in results {
      let diff = abs(r.flipHTextBest - r.normalTextBest)
      if max(r.flipHTextBest, r.normalTextBest) >= 1.2 && diff >= 0.4 {
        evidenceFrames += 1
        flipH += r.flipHTextBest
        normal += r.normalTextBest
      }
    }
    if evidenceFrames == 0 {
      return RollVote(recommendedFlip: defaultFlip, confidence: "low", flipHScore: flipH, normalScore: normal, textEvidenceFrames: 0)
    }
    let winner = flipH >= normal ? "h" : "none"
    let ratio = max(flipH, normal) / max(min(flipH, normal), 0.1)
    let conf = (evidenceFrames >= 2 && ratio >= 1.35) || max(flipH, normal) >= 4.0 ? "high" : "medium"
    return RollVote(recommendedFlip: winner, confidence: conf, flipHScore: flipH, normalScore: normal, textEvidenceFrames: evidenceFrames)
  }
}
