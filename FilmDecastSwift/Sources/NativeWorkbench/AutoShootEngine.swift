import Foundation

enum AutoShootSensitivity: String, CaseIterable, Equatable {
  case strict
  case normal
  case relaxed

  init(raw: String) {
    self = AutoShootSensitivity(rawValue: raw) ?? .normal
  }

  /// Frame-to-frame MAE (0..255) below which the Live View is considered still.
  var stillThreshold: Double {
    switch self {
    case .strict:  return 1.2
    case .normal:  return 2.2
    case .relaxed: return 3.5
    }
  }

  /// Frame-to-frame MAE (0..255) above which active film movement is recognized.
  var moveThreshold: Double {
    switch self {
    case .strict:  return 3.2
    case .normal:  return 4.2
    case .relaxed: return 6.0
    }
  }

  /// MAE (0..255) against the last captured frame confirming a genuinely new frame.
  var newFrameThreshold: Double {
    switch self {
    case .strict:  return 5.5
    case .normal:  return 7.5
    case .relaxed: return 10.5
    }
  }
}

enum AutoShootPhase: Equatable {
  case off
  case waitingForMove
  case moving
  case stabilizing(elapsed: Double, target: Double)
  case shooting

  var isActive: Bool { self != .off }
}

struct AutoShootTickResult: Equatable {
  let shouldTrigger: Bool
  let phase: AutoShootPhase
  let frameDiff: Double
  let refDiff: Double
}

/// Deterministic stillness-triggered continuous capture engine for hands-free film roll scanning.
///
/// Lifecycle per frame:
///   (optional first shot: stabilizing -> shooting)
///   waitingForMove --[film moves / new frame]--> moving --[still]--> stabilizing(elapsed >= target) --[trigger]--> shooting
///   shooting --[markShotCompleted]--> waitingForMove
struct AutoShootEngine {
  private(set) var phase: AutoShootPhase = .off
  private var prevGrid: [UInt8]?
  private var lastShotGrid: [UInt8]?
  private var stillSince: TimeInterval?
  private var postShotSettlePending = false
  private var peakMotionDuringMove: Double = 0.0

  static func meanAbsDiff(_ a: [UInt8], _ b: [UInt8]) -> Double {
    let n = min(a.count, b.count)
    guard n > 0 else { return 0.0 }
    var sum: Int = 0
    for i in 0..<n {
      let d = Int(a[i]) - Int(b[i])
      sum += d >= 0 ? d : -d
    }
    return Double(sum) / Double(n)
  }

  mutating func start(shootCurrentFirst: Bool = true) {
    prevGrid = nil
    lastShotGrid = nil
    stillSince = nil
    postShotSettlePending = false
    peakMotionDuringMove = 0.0
    phase = shootCurrentFirst ? .stabilizing(elapsed: 0.0, target: 0.8) : .waitingForMove
  }

  mutating func stop() {
    prevGrid = nil
    lastShotGrid = nil
    stillSince = nil
    postShotSettlePending = false
    peakMotionDuringMove = 0.0
    phase = .off
  }

  /// Call when the triggered capture finishes (whether card-only BRK C, Pixel Shift, or PC download).
  mutating func markShotCompleted(succeeded: Bool) {
    guard phase != .off else { return }
    stillSince = nil
    peakMotionDuringMove = 0.0
    if succeeded {
      postShotSettlePending = true
      phase = .waitingForMove
    } else {
      stop()
    }
  }

  /// Feed the latest 32x24 grayscale center-ROI Live View fingerprint and monotonic timestamp.
  mutating func ingest(
    grid: [UInt8],
    now: TimeInterval,
    stillDuration: Double,
    sensitivity: AutoShootSensitivity
  ) -> AutoShootTickResult {
    let target = max(0.2, stillDuration)
    guard phase != .off, !grid.isEmpty else {
      return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: 0.0, refDiff: 0.0)
    }
    if phase == .shooting {
      prevGrid = grid
      return AutoShootTickResult(shouldTrigger: false, phase: .shooting, frameDiff: 0.0, refDiff: 0.0)
    }

    let refDiff = lastShotGrid.map { Self.meanAbsDiff(grid, $0) } ?? 255.0

    // First frame right after a shot completes: absorb any single-frame shutter/AE refresh blip
    // by resetting prevGrid, while still checking refDiff in case the user already advanced the film!
    if postShotSettlePending {
      postShotSettlePending = false
      prevGrid = grid
      if refDiff >= sensitivity.newFrameThreshold {
        peakMotionDuringMove = refDiff
        phase = .moving
      } else {
        phase = .waitingForMove
      }
      return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: 0.0, refDiff: refDiff)
    }

    guard let prev = prevGrid else {
      // Very first Live View frame right after enabling Auto-Shoot
      prevGrid = grid
      if case .stabilizing = phase {
        stillSince = now
        phase = .stabilizing(elapsed: 0.0, target: target)
      }
      return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: 0.0, refDiff: refDiff)
    }

    let frameDiff = Self.meanAbsDiff(grid, prev)
    prevGrid = grid

    switch phase {
    case .off, .shooting:
      return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: frameDiff, refDiff: refDiff)

    case .waitingForMove:
      if frameDiff >= sensitivity.moveThreshold || refDiff >= sensitivity.newFrameThreshold {
        peakMotionDuringMove = max(frameDiff, refDiff)
        stillSince = nil
        phase = .moving
      }
      return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: frameDiff, refDiff: refDiff)

    case .moving:
      peakMotionDuringMove = max(peakMotionDuringMove, frameDiff)
      if frameDiff <= sensitivity.stillThreshold {
        let isConfirmedNewFrame =
          lastShotGrid == nil
          || refDiff >= sensitivity.newFrameThreshold
          || peakMotionDuringMove >= sensitivity.moveThreshold * 2.2
        if isConfirmedNewFrame {
          stillSince = now
          phase = .stabilizing(elapsed: 0.0, target: target)
        } else {
          // Small bump/vibration that returned to the exact same frame -> do not double-shoot
          peakMotionDuringMove = 0.0
          phase = .waitingForMove
        }
      }
      return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: frameDiff, refDiff: refDiff)

    case .stabilizing:
      if frameDiff > sensitivity.stillThreshold {
        stillSince = nil
        peakMotionDuringMove = max(peakMotionDuringMove, frameDiff)
        phase = .moving
        return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: frameDiff, refDiff: refDiff)
      }
      if lastShotGrid != nil
        && refDiff < sensitivity.newFrameThreshold * 0.70
        && peakMotionDuringMove < sensitivity.moveThreshold * 2.2
      {
        stillSince = nil
        peakMotionDuringMove = 0.0
        phase = .waitingForMove
        return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: frameDiff, refDiff: refDiff)
      }

      let start = stillSince ?? now
      stillSince = start
      let elapsed = max(0.0, now - start)
      if elapsed >= target {
        lastShotGrid = grid
        stillSince = nil
        peakMotionDuringMove = 0.0
        phase = .shooting
        return AutoShootTickResult(shouldTrigger: true, phase: .shooting, frameDiff: frameDiff, refDiff: refDiff)
      }
      phase = .stabilizing(elapsed: elapsed, target: target)
      return AutoShootTickResult(shouldTrigger: false, phase: phase, frameDiff: frameDiff, refDiff: refDiff)
    }
  }
}
