import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct CapturedItem: Identifiable, Hashable {
  let id: String
  let path: String
  let name: String
  let badge: String
  let detail: String
  let capturedAt: Date
}

extension WorkbenchState {
  func enterCaptureWorkspace() {
    if tetherFolder.isEmpty {
      tetherFolder = (folder ?? FileManager.default.urls(for: .picturesDirectory, in: .userDomainMask)[0])
        .appendingPathComponent("联机翻拍").path
    }
    scanCaptureFolder()
    if cameraModel.isEmpty && !tetherBusy {
      refreshCameraStatus()
    }
  }

  func scanCaptureFolder() {
    let dir = tetherFolder.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !dir.isEmpty else { return }
    let url = URL(fileURLWithPath: dir)
    guard let items = try? FileManager.default.contentsOfDirectory(
      at: url,
      includingPropertiesForKeys: [.contentModificationDateKey],
      options: [.skipsHiddenFiles]
    ) else { return }
    let exts = Set(["arw", "dng", "tif", "tiff", "cr2", "cr3", "nef", "raf", "orf", "rw2", "jpg", "jpeg", "png"])
    let existing = Set(capturedItems.map(\.path))
    let discovered: [CapturedItem] = items.compactMap { file -> CapturedItem? in
      let ext = file.pathExtension.lowercased()
      guard exts.contains(ext), !existing.contains(file.path) else { return nil }
      let stem = file.deletingPathExtension().lastPathComponent.lowercased()
      // Hide raw intermediate burst pieces if merged output exists
      if stem.contains("_ps_") && !stem.hasSuffix("_hdr") && ext != "dng" { return nil }
      let badge: String
      if stem.contains("jsr") && stem.contains("hdr") { badge = "JSR+HDR" }
      else if stem.contains("jsr") { badge = "JSR" }
      else if stem.hasSuffix("_hdr") { badge = "HDR" }
      else if stem.hasSuffix("_ps") { badge = "PS" }
      else { badge = ext.uppercased() }
      let mtime = (try? file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? Date.distantPast
      return CapturedItem(id: file.path, path: file.path, name: file.lastPathComponent, badge: badge, detail: "", capturedAt: mtime)
    }.sorted { $0.capturedAt > $1.capturedAt }
    if !discovered.isEmpty {
      capturedItems.append(contentsOf: discovered.prefix(60))
    }
  }

  func chooseJSRWorkDir() {
    let panel = NSOpenPanel()
    panel.canChooseDirectories = true
    panel.canChooseFiles = false
    panel.canCreateDirectories = false
    panel.prompt = "选择 JSR work 目录"
    if !tetherJSRWorkDir.isEmpty {
      panel.directoryURL = URL(fileURLWithPath: tetherJSRWorkDir)
    }
    if panel.runModal() == .OK, let url = panel.url {
      tetherJSRWorkDir = url.path
      refreshCameraStatus()
    }
  }

  func choosePSMergeFiles() {
    let panel = NSOpenPanel()
    panel.canChooseFiles = true
    panel.canChooseDirectories = false
    panel.allowsMultipleSelection = true
    panel.allowedContentTypes = [.image, .rawImage]
    panel.prompt = "选择 4 张像素位移 RAW"
    if panel.runModal() == .OK {
      psMergePaths = panel.urls.map(\.path).sorted()
    }
  }

  func setAutoShootEnabled(_ enabled: Bool) {
    if enabled {
      guard !cameraModel.isEmpty else {
        tetherError = "请先连接相机后再开启一键连拍。"
        return
      }
      autoShootEnabled = true
      autoShootCount = 0
      autoShootMotion = 0.0
      autoShootEngine.start(shootCurrentFirst: true)
      autoShootPhase = autoShootEngine.phase
      tetherError = nil
      prearmCaptureMode()
      if !liveViewActive {
        startLiveView()
      }
    } else {
      autoShootEnabled = false
      autoShootMotion = 0.0
      autoShootEngine.stop()
      autoShootPhase = .off
    }
  }

  func startLiveView() {
    guard !liveViewActive, !tetherBusy else { return }
    liveViewTask?.cancel()
    liveViewActive = true
    tetherError = nil
    tetherMessage = "正在开启相机实时取景与直方图…"
    let port = cameraPort
    liveViewTask = Task {
      var lastTick = Date()
      var failStreak = 0
      while !Task.isCancelled && self.liveViewActive {
        if self.workspace != .capture {
          break
        }
        // Pause preview polling while a capture / auto-meter runs in the SAME persistent session!
        if self.tetherBusy {
          try? await Task.sleep(nanoseconds: 30_000_000)
          continue
        }
        do {
          let r = try await self.tetherEngine.call(.object([
            "action": .string("camera_liveview_frame"),
            "body": .object(port.isEmpty ? [:] : ["port": .string(port)]),
          ]))
          if Task.isCancelled || !self.liveViewActive { break }
          if self.tetherBusy { continue }
          if r["ok"].bool, let data = Data(base64Encoded: r["jpeg_b64"].string), let img = NSImage(data: data) {
            failStreak = 0
            self.liveViewImage = img
            self.liveViewHistogram = r["histogram"]
            self.liveViewMetrics = r["metrics"]
            let now = Date()
            let dt = now.timeIntervalSince(lastTick)
            if dt > 0.01 { self.liveViewFPS = 0.6 * self.liveViewFPS + 0.4 * (1.0 / dt) }
            lastTick = now
            if self.tetherMessage.contains("正在开启") {
              self.tetherMessage = "实时取景运行中（\(self.cameraModel.isEmpty ? "USB 相机" : self.cameraModel)）"
            }
            if self.autoShootEnabled,
               let gridData = Data(base64Encoded: r["roi_grid_b64"].string),
               !gridData.isEmpty
            {
              let tick = self.autoShootEngine.ingest(
                grid: Array(gridData),
                now: ProcessInfo.processInfo.systemUptime,
                stillDuration: self.tetherAutoShootDelay,
                sensitivity: AutoShootSensitivity(raw: self.tetherAutoShootSensitivity)
              )
              self.autoShootPhase = tick.phase
              self.autoShootMotion = tick.frameDiff
              if tick.shouldTrigger {
                self.capturePro(fromAutoShoot: true)
              }
            }
          } else {
            failStreak += 1
            if failStreak >= 3 {
              self.tetherError = r["error"].string.isEmpty ? "实时取景中断，请确认相机未休眠且处于 PC 遥控模式。" : r["error"].string
              break
            }
          }
        } catch {
          if Task.isCancelled { break }
          failStreak += 1
          if failStreak >= 2 {
            self.tetherError = error.localizedDescription
            break
          }
        }
        try? await Task.sleep(nanoseconds: 15_000_000)
      }
      self.liveViewActive = false
      self.liveViewFPS = 0
      if self.autoShootEnabled {
        self.setAutoShootEnabled(false)
      }
      _ = try? await self.tetherEngine.call(.object(["action": .string("camera_liveview_stop"), "body": .object([:])]))
    }
  }

  func stopLiveView() {
    if autoShootEnabled {
      setAutoShootEnabled(false)
    }
    liveViewActive = false
    liveViewFPS = 0
    liveViewTask?.cancel()
    liveViewTask = nil
    Task {
      _ = try? await tetherEngine.call(.object(["action": .string("camera_liveview_stop"), "body": .object([:])]))
    }
  }

  var desiredHardwareCaptureMode: String {
    if tetherHDREnabled && !tetherPixelShiftEnabled && tetherHDRMethod == "hw_brk3" {
      if tetherDeltaEV >= 2.5 { return "Bracketing C 3.0 Steps 3 Pictures" }
      if tetherDeltaEV >= 1.5 { return "Bracketing C 2.0 Steps 3 Pictures" }
      return "Bracketing C 1.0 Steps 3 Pictures"
    }
    return "Single Shot"
  }

  func prearmCaptureMode(pixelShift: Bool? = nil) {
    guard !cameraModel.isEmpty, !tetherBusy else { return }
    let psArg: Bool? = (pixelShift != nil && cameraPixelShiftSupported) ? pixelShift : nil
    let modeArg: String? = tetherPixelShiftEnabled ? nil : desiredHardwareCaptureMode
    applyCameraSetting(pixelShift: psArg, captureMode: modeArg)
  }

  func applyCameraSetting(
    shutter: String? = nil,
    iso: String? = nil,
    saveTarget: String? = nil,
    pixelShift: Bool? = nil,
    captureMode: String? = nil,
    liveViewEffect: Bool? = nil
  ) {
    guard !cameraModel.isEmpty, !tetherBusy else { return }
    var body: [String: J] = [:]
    if !cameraPort.isEmpty { body["port"] = .string(cameraPort) }
    if let shutter { body["shutter"] = .string(shutter) }
    if let iso { body["iso"] = .string(iso) }
    if let saveTarget { body["save_target"] = .string(saveTarget) }
    if let pixelShift { body["pixel_shift"] = .bool(pixelShift) }
    if let captureMode { body["capture_mode"] = .string(captureMode) }
    if let liveViewEffect { body["live_view_effect"] = .bool(liveViewEffect) }
    guard body.count > (cameraPort.isEmpty ? 0 : 1) else { return }
    Task {
      do {
        let r = try await tetherEngine.call(.object(["action": .string("camera_set_settings"), "body": .object(body)]))
        if r["ok"].bool {
          if let shutter { cameraShutter = shutter; tetherBaseShutter = shutter }
          if let iso { cameraISO = iso }
          if let saveTarget {
            let actual = r["actual_capture_target"].string
            cameraCaptureTarget = actual.isEmpty ? (saveTarget == "pc" ? "sdram" : "card+sdram") : actual
          }
          let warn = r["warning"].string
          cameraWarnings.removeAll { $0.contains("静止图像保存目的地") }
          if !warn.isEmpty {
            cameraWarnings.append(warn)
          }
          tetherError = nil
        } else if !r["error"].string.isEmpty {
          tetherError = r["error"].string
        }
      } catch {
        tetherError = error.localizedDescription
      }
    }
  }

  func autoMeterCamera() {
    guard !tetherBusy else { return }
    tetherBusy = true
    tetherError = nil
    tetherMessage = "正在锁定 ISO 100 并根据实时直方图自动计算 ETTR 最佳快门…"
    let port = cameraPort
    Task {
      do {
        var body: [String: J] = ["target_iso": .string("100"), "target_p98": .number(0.86)]
        if !port.isEmpty { body["port"] = .string(port) }
        let r = try await tetherEngine.call(.object(["action": .string("camera_auto_meter"), "body": .object(body)]))
        if r["ok"].bool {
          let newShutter = r["new_shutter"].string
          let newISO = r["iso"].string
          if !newShutter.isEmpty {
            cameraShutter = newShutter
            tetherBaseShutter = newShutter
          }
          if !newISO.isEmpty { cameraISO = newISO }
          if let data = Data(base64Encoded: r["jpeg_b64"].string), let img = NSImage(data: data) {
            liveViewImage = img
          }
          if r["histogram"] != .null { liveViewHistogram = r["histogram"] }
          if r["metrics"] != .null { liveViewMetrics = r["metrics"] }
          liveViewEffect = true
          tetherMessage = r["message"].string.isEmpty ? "自动测光设参完成" : r["message"].string
          cameraWarnings = []
        } else {
          tetherError = r["error"].string.isEmpty ? "自动测光失败" : r["error"].string
        }
      } catch {
        tetherError = error.localizedDescription
      }
      tetherBusy = false
    }
  }

  var captureModeSummary: String {
    let cardFast = tetherSaveTarget == "card" && !tetherAutoProcess
    switch (tetherHDREnabled, tetherPixelShiftEnabled) {
    case (false, false):
      return tetherSaveTarget == "card" ? "单张 RAW（极速直写卡）" : "单张标准 RAW"
    case (true, false):
      if tetherHDRMethod == "hw_brk3" {
        let evLabel = tetherDeltaEV >= 2.5 ? "±3.0" : (tetherDeltaEV >= 1.5 ? "±2.0" : "±1.0")
        return cardFast
          ? "机身 BRK C 3 张连拍 \(evLabel) EV（极速直写卡）"
          : (tetherAutoProcess ? "机身 BRK C 3 张 \(evLabel) EV → 后台 3 帧 HDR" : "机身 BRK C 3 张连拍 \(evLabel) EV")
      }
      return cardFast ? "软件双曝光 2 张（极速直写卡 · 稍后融合）" : (tetherAutoProcess ? "双曝光 2 张 → 后台异步 HDR" : "双曝光 2 张（仅存原片）")
    case (false, true):
      let eng = tetherPixelShiftEngine == "jsr" ? "JSR v9.8" : "4 帧直合"
      return cardFast ? "4 帧像素位移（极速直写卡 · 稍后 JSR）" : (tetherAutoProcess ? "4 帧像素位移 → 后台 \(eng)" : "4 帧像素位移（仅存原片）")
    case (true, true):
      let eng = tetherPixelShiftEngine == "jsr" ? "JSR v9.8" : "4 帧直合"
      return cardFast ? "2×4 帧像素位移 + 双曝光（直写卡）" : (tetherAutoProcess ? "2×4 帧 → 后台 \(eng) + HDR" : "2×4 帧（仅存原片）")
    }
  }

  var captureButtonTitle: String {
    let cardFast = tetherSaveTarget == "card" && !tetherAutoProcess
    switch (tetherHDREnabled, tetherPixelShiftEnabled) {
    case (false, false): return tetherSaveTarget == "card" ? "拍摄（直写卡）" : "拍摄单张 RAW"
    case (true, false):
      if tetherHDRMethod == "hw_brk3" {
        return cardFast ? "3 张包围连拍（直写卡）" : "3 张包围连拍 HDR"
      }
      return cardFast ? "拍摄双曝光（直写卡）" : "拍摄双曝光 HDR"
    case (false, true):  return cardFast ? "拍摄 4 帧位移（直写卡）" : "拍摄 4 帧像素转换"
    case (true, true):   return cardFast ? "拍摄 2×4 帧（直写卡）" : "拍摄 JSR + HDR"
    }
  }

  private func enqueueBackgroundPostProcess(
    mode: String,
    tag: String,
    folder: String,
    normalPaths: [String],
    overPaths: [String],
    psEngine: String,
    jsrDir: String,
    align: Bool,
    autoOpen: Bool
  ) {
    tetherPendingMerges += 1
    Task {
      defer { self.tetherPendingMerges = max(0, self.tetherPendingMerges - 1) }
      do {
        let dirURL = URL(fileURLWithPath: folder)
        var finalOut = ""
        var badge = "HDR"
        var detail = ""

        if mode == "hdr_brk3", normalPaths.count >= 3 {
          let outPath = dirURL.appendingPathComponent("\(tag)_hdr.tif").path
          let r = try await analysisEngine.call(.object([
            "action": .string("merge_multi_exposure"),
            "body": .object([
              "paths": .array(normalPaths.map { .string($0) }),
              "out": .string(outPath),
              "align": .bool(align),
            ]),
          ]))
          finalOut = r["out"].string
          badge = "HDR"
          detail = "后台 3 帧 HDR 完成（跨度 \(String(format: "%.1f", r["measured_ev"].double)) EV）"
        } else if mode == "hdr", let n0 = normalPaths.first, let o0 = overPaths.first {
          let outPath = dirURL.appendingPathComponent("\(tag)_hdr.tif").path
          let r = try await analysisEngine.call(.object([
            "action": .string("merge_dual_exposure"),
            "body": .object([
              "path_a": .string(n0),
              "path_b": .string(o0),
              "out": .string(outPath),
              "align": .bool(align),
            ]),
          ]))
          finalOut = r["out"].string
          badge = "HDR"
          detail = "后台 HDR 完成（实测 +\(String(format: "%.2f", r["measured_ev"].double)) EV）"
        } else if mode == "pixel_shift", normalPaths.count == 4 {
          let suffix = psEngine == "jsr" ? "jsr" : "ps"
          let outPath = dirURL.appendingPathComponent("\(tag)_\(suffix).dng").path
          let r = try await analysisEngine.call(.object([
            "action": .string("merge_pixel_shift"),
            "body": .object([
              "raw_paths": .array(normalPaths.map { .string($0) }),
              "out": .string(outPath),
              "engine": .string(psEngine),
              "jsr_work_dir": .string(jsrDir),
            ]),
          ]))
          finalOut = r["out"].string
          badge = psEngine == "jsr" ? "JSR" : "PS"
          detail = "后台合成完成：\(r["engine_label"].string)"
        } else if mode == "pixel_shift_hdr", normalPaths.count == 4, overPaths.count == 4 {
          let suffix = psEngine == "jsr" ? "jsr" : "ps"
          let nDng = dirURL.appendingPathComponent("\(tag)_normal_\(suffix).dng").path
          let oDng = dirURL.appendingPathComponent("\(tag)_over_\(suffix).dng").path
          _ = try await analysisEngine.call(.object([
            "action": .string("merge_pixel_shift"),
            "body": .object([
              "raw_paths": .array(normalPaths.map { .string($0) }),
              "out": .string(nDng),
              "engine": .string(psEngine),
              "jsr_work_dir": .string(jsrDir),
            ]),
          ]))
          _ = try await analysisEngine.call(.object([
            "action": .string("merge_pixel_shift"),
            "body": .object([
              "raw_paths": .array(overPaths.map { .string($0) }),
              "out": .string(oDng),
              "engine": .string(psEngine),
              "jsr_work_dir": .string(jsrDir),
            ]),
          ]))
          let finalHdr = dirURL.appendingPathComponent("\(tag)_\(suffix)_hdr.tif").path
          let r = try await analysisEngine.call(.object([
            "action": .string("merge_dual_exposure"),
            "body": .object([
              "path_a": .string(nDng),
              "path_b": .string(oDng),
              "out": .string(finalHdr),
              "align": .bool(align),
              "input_gamma": .string("linear"),
            ]),
          ]))
          finalOut = r["out"].string
          badge = "JSR+HDR"
          detail = "后台终极合成完成（+\(String(format: "%.2f", r["measured_ev"].double)) EV）"
        }

        if !finalOut.isEmpty {
          let url = URL(fileURLWithPath: finalOut)
          let item = CapturedItem(id: finalOut, path: finalOut, name: url.lastPathComponent, badge: badge, detail: detail, capturedAt: Date())
          capturedItems.removeAll { $0.path == finalOut }
          capturedItems.insert(item, at: 0)
          tetherMessage = detail
          if autoOpen && workspace == .capture {
            openCapturedInDevelop(finalOut)
          }
        }
      } catch {
        tetherError = "后台融合失败：\(error.localizedDescription)"
      }
    }
  }

  func capturePro() {
    capturePro(fromAutoShoot: false)
  }

  func capturePro(fromAutoShoot: Bool) {
    guard !tetherBusy else { return }
    let dir = tetherFolder.trimmingCharacters(in: .whitespacesAndNewlines)
    let wantBackgroundMerge = tetherAutoProcess && (tetherHDREnabled || tetherPixelShiftEnabled)
    let needsFolder = wantBackgroundMerge || tetherSaveTarget != "card"
    if needsFolder && !dir.hasPrefix("/") {
      tetherError = "请先选择有效的电脑保存目录。"
      if fromAutoShoot { setAutoShootEnabled(false) }
      return
    }
    // Keep persistent gphoto2 --shell alive! LiveView loop automatically yields while tetherBusy == true.
    let isQuickCardShot = tetherSaveTarget == "card" && !wantBackgroundMerge
    tetherBusy = true
    tetherFastShootActive = isQuickCardShot || fromAutoShoot
    tetherError = nil
    tetherMessage = "正在执行：\(captureModeSummary)…"

    let body: [String: J] = [
      "output_dir": .string(dir.isEmpty ? NSTemporaryDirectory() : dir),
      "prefix": .string(tetherPrefix.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "Scan" : tetherPrefix.trimmingCharacters(in: .whitespacesAndNewlines)),
      "save_target": .string(wantBackgroundMerge && tetherSaveTarget == "card" ? "both" : tetherSaveTarget),
      "hdr_enabled": .bool(tetherHDREnabled),
      "hdr_method": .string(tetherHDRMethod),
      "pixel_shift_enabled": .bool(tetherPixelShiftEnabled),
      "pixel_shift_engine": .string(tetherPixelShiftEngine),
      "jsr_work_dir": .string(tetherJSRWorkDir),
      "base_shutter": .string(tetherBaseShutter),
      "iso": .string(cameraISO),
      "delta_ev": .number(tetherDeltaEV),
      "settle_sec": .number(tetherSettleSec),
      "brk_hold_margin": .number(tetherBrkHoldMargin),
      "align": .bool(tetherAlign),
      "port": .string(cameraPort),
      // Always return immediately after shutter/download; post-processing runs asynchronously in background if enabled!
      "auto_process": .bool(false),
    ]
    let autoOpen = tetherAutoOpenDevelop && !autoShootEnabled
    let psEngine = tetherPixelShiftEngine
    let jsrDir = tetherJSRWorkDir
    let doAlign = tetherAlign
    Task {
      var succeeded = false
      do {
        let r = try await tetherEngine.call(.object(["action": .string("camera_capture_pro"), "body": .object(body)]))
        succeeded = true
        let mode = r["mode"].string
        let msg = r["message"].string
        tetherMessage = msg.isEmpty ? "拍摄完成" : msg
        let primary = r["primary_path"].string

        if primary.isEmpty {
          // Fast card-only capture: log directly in sidebar so user tracks frame count
          tetherCardShotCount += 1
          let id = "card://\(tetherCardShotCount)-\(Date().timeIntervalSince1970)"
          let badge = mode.contains("pixel_shift") && mode.contains("hdr")
            ? "卡·2×4"
            : (mode == "hdr_brk3_card" ? "卡·3张" : (mode.contains("hdr") ? "卡·HDR" : (mode.contains("pixel_shift") ? "卡·PS4" : "卡·RAW")))
          let item = CapturedItem(id: id, path: "", name: "SD卡 第 \(tetherCardShotCount) 格", badge: badge, detail: msg, capturedAt: Date())
          capturedItems.insert(item, at: 0)
        } else {
          tetherLastOutput = primary
          if wantBackgroundMerge && (mode == "hdr" || mode == "hdr_brk3" || mode == "pixel_shift" || mode == "pixel_shift_hdr") {
            let nPaths = r["normal_paths"].array.map(\.string)
            let oPaths = r["over_paths"].array.map(\.string)
            let tag = r["tag"].string
            let outDir = r["output_dir"].string
            tetherMessage = "\(msg) · 已送入后台融合（可立即拍下一格）"
            enqueueBackgroundPostProcess(
              mode: mode, tag: tag, folder: outDir,
              normalPaths: nPaths, overPaths: oPaths,
              psEngine: psEngine, jsrDir: jsrDir, align: doAlign, autoOpen: autoOpen
            )
          } else {
            let url = URL(fileURLWithPath: primary)
            let item = CapturedItem(id: primary, path: primary, name: url.lastPathComponent, badge: url.pathExtension.uppercased(), detail: msg, capturedAt: Date())
            capturedItems.removeAll { $0.path == primary }
            capturedItems.insert(item, at: 0)
            if autoOpen { openCapturedInDevelop(primary) }
          }
        }
      } catch {
        tetherError = error.localizedDescription
        tetherMessage = ""
      }
      if autoShootEnabled {
        if succeeded {
          if fromAutoShoot { autoShootCount += 1 }
          if tetherAutoShootSound { NSSound(named: NSSound.Name("Tink"))?.play() }
          autoShootEngine.markShotCompleted(succeeded: true)
          autoShootPhase = autoShootEngine.phase
        } else {
          setAutoShootEnabled(false)
        }
      }
      tetherFastShootActive = false
      tetherBusy = false
    }
  }

  func mergeOfflinePixelShift() {
    guard !tetherBusy else { return }
    guard psMergePaths.count == 4 else {
      tetherError = "请选择同一画面的 4 张像素位移 RAW 文件。"
      return
    }
    let firstURL = URL(fileURLWithPath: psMergePaths[0])
    let suffix = tetherPixelShiftEngine == "jsr" ? "_jsr.dng" : "_ps.dng"
    let outURL = firstURL.deletingLastPathComponent().appendingPathComponent(firstURL.deletingPathExtension().lastPathComponent + suffix)
    tetherBusy = true
    tetherError = nil
    tetherMessage = tetherPixelShiftEngine == "jsr"
      ? "正在调用本地 JSR v9.8 神经超分模型融合 4 帧 RAW（MoltenVK 加速中）…"
      : "正在执行 4 帧整数像素位移直合…"
    let paths = psMergePaths
    let engineName = tetherPixelShiftEngine
    let workDir = tetherJSRWorkDir
    Task {
      do {
        let r = try await tetherEngine.call(.object([
          "action": .string("merge_pixel_shift"),
          "body": .object([
            "raw_paths": .array(paths.map { .string($0) }),
            "out": .string(outURL.path),
            "engine": .string(engineName),
            "jsr_work_dir": .string(workDir),
          ]),
        ]))
        let outPath = r["out"].string
        tetherMessage = "合成完成：\(r["engine_label"].string)（\(Int(r["width"].double))×\(Int(r["height"].double))）"
        if !outPath.isEmpty {
          let item = CapturedItem(
            id: outPath,
            path: outPath,
            name: URL(fileURLWithPath: outPath).lastPathComponent,
            badge: engineName == "jsr" ? "JSR" : "PS",
            detail: tetherMessage,
            capturedAt: Date()
          )
          capturedItems.removeAll { $0.path == outPath }
          capturedItems.insert(item, at: 0)
        }
      } catch {
        tetherError = error.localizedDescription
        tetherMessage = ""
      }
      tetherFastShootActive = false
      tetherBusy = false
    }
  }

  func openCapturedInDevelop(_ path: String) {
    stopLiveView()
    workspace = .develop
    acceptURLs([URL(fileURLWithPath: path)])
  }
}

// MARK: - Sidebar

struct CaptureSidebar: View {
  @Environment(WorkbenchState.self) var s
  @State private var showOfflineTools = false

  var body: some View {
    VStack(spacing: 0) {
      HStack {
        Text("本次翻拍").font(.headline)
        Spacer()
        Text("\(s.capturedItems.count)").font(.caption.monospacedDigit()).foregroundStyle(.secondary)
        Button {
          s.scanCaptureFolder()
        } label: {
          Image(systemName: "arrow.clockwise")
        }.buttonStyle(.borderless).help("刷新保存目录")
      }.padding(.horizontal, 14).padding(.vertical, 12)

      Divider()

      if s.capturedItems.isEmpty {
        VStack(spacing: 10) {
          Image(systemName: "camera.viewfinder").font(.system(size: 32)).foregroundStyle(.tertiary)
          Text("尚未拍摄底片").font(.subheadline).foregroundStyle(.secondary)
          Text("拍完的照片与 HDR / JSR 合成文件会自动出现在这里，点击即可进入「调片」。")
            .font(.caption).foregroundStyle(.tertiary).multilineTextAlignment(.center).padding(.horizontal, 16)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
      } else {
        List(s.capturedItems) { item in
          HStack(spacing: 8) {
            VStack(alignment: .leading, spacing: 2) {
              Text(item.name).font(.callout).lineLimit(1).truncationMode(.middle)
              if !item.detail.isEmpty {
                Text(item.detail).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
              }
            }
            Spacer()
            Text(item.badge)
              .font(.system(size: 9.5, weight: .semibold, design: .monospaced))
              .padding(.horizontal, 5).padding(.vertical, 2)
              .background(badgeColor(item.badge).opacity(0.18), in: Capsule())
              .foregroundStyle(badgeColor(item.badge))
          }
          .contentShape(Rectangle())
          .onTapGesture {
            if !item.path.isEmpty { s.openCapturedInDevelop(item.path) }
          }
          .contextMenu {
            if !item.path.isEmpty {
              Button("在「调片」中打开") { s.openCapturedInDevelop(item.path) }
              Button("在访达中显示") {
                NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: item.path)])
              }
            }
          }
        }
        .listStyle(.sidebar)
      }

      Divider()

      DisclosureGroup("离线手动合成（HDR / JSR）", isExpanded: $showOfflineTools) {
        VStack(alignment: .leading, spacing: 8) {
          HStack {
            Button("选 4 张做 JSR 像素转换…", action: s.choosePSMergeFiles).disabled(s.tetherBusy)
            if s.psMergePaths.count == 4 {
              Button("开始合成", action: s.mergeOfflinePixelShift)
                .buttonStyle(.borderedProminent).disabled(s.tetherBusy)
            }
          }
          if !s.psMergePaths.isEmpty {
            Text("已选 \(s.psMergePaths.count)/4 张：\(URL(fileURLWithPath: s.psMergePaths[0]).lastPathComponent)…")
              .font(.caption2).foregroundStyle(.secondary).lineLimit(1)
          }
          Divider()
          Button("合并已有 2 张双曝光 RAW…") { s.showTetherSheet = true }.disabled(s.tetherBusy)
        }
        .padding(.top, 6)
      }
      .font(.caption)
      .padding(12)
    }
  }

  private func badgeColor(_ badge: String) -> Color {
    switch badge {
    case "JSR+HDR": return .purple
    case "JSR": return .blue
    case "HDR": return .orange
    case "PS": return .teal
    default: return .secondary
    }
  }
}

// MARK: - Canvas (Live View + Alignment Grid + Big Shutter Bar)

struct CaptureCanvas: View {
  @Environment(WorkbenchState.self) var s

  var body: some View {
    VStack(spacing: 0) {
      // Top Live View control strip
      HStack(spacing: 12) {
        HStack(spacing: 6) {
          Circle()
            .fill(s.cameraModel.isEmpty ? Color.secondary : (s.liveViewActive ? Color.green : Color.orange))
            .frame(width: 8, height: 8)
          Text(s.cameraModel.isEmpty ? "未连接 USB 相机" : s.cameraModel)
            .font(.callout.weight(.medium))
          if !s.cameraShutter.isEmpty {
            Text("· \(s.cameraShutter) · ISO \(s.cameraISO) · \(s.cameraAperture)")
              .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
          }
        }
        Spacer()
        Toggle("构图网格", isOn: Bindable(s).liveViewGrid).toggleStyle(.checkbox).controlSize(.small)
        Toggle("反色预览", isOn: Bindable(s).liveViewInvert).toggleStyle(.checkbox).controlSize(.small)
          .help("在实时取景中粗略反色，方便判断胶片正像构图")
        if s.liveViewActive && s.liveViewFPS > 0.2 {
          Text(String(format: "%.1f fps", s.liveViewFPS))
            .font(.caption2.monospacedDigit())
            .foregroundStyle(.secondary)
            .padding(.horizontal, 6).padding(.vertical, 2)
            .background(.quaternary, in: Capsule())
        }
      }
      .padding(.horizontal, 16).padding(.vertical, 8)
      .background(.bar)

      Divider()

      // Main Live View darkroom canvas
      ZStack {
        Color(nsColor: .underPageBackgroundColor)

        if let img = s.liveViewImage {
          GeometryReader { g in
            let avail = CGSize(width: max(1, g.size.width - 32), height: max(1, g.size.height - 32))
            let imgSize = img.size
            let scale = min(avail.width / max(1, imgSize.width), avail.height / max(1, imgSize.height))
            let drawW = imgSize.width * scale
            let drawH = imgSize.height * scale

            ZStack {
              Group {
                if s.liveViewInvert {
                  Image(nsImage: img).resizable().interpolation(.high).colorInvert()
                } else {
                  Image(nsImage: img).resizable().interpolation(.high)
                }
              }
              .frame(width: drawW, height: drawH)
              .clipShape(RoundedRectangle(cornerRadius: 4))
              .shadow(color: .black.opacity(0.35), radius: 12, y: 4)

              if s.liveViewGrid {
                Canvas { ctx, sz in
                  var p = Path()
                  for i in 1...2 {
                    let f = CGFloat(i) / 3.0
                    p.move(to: CGPoint(x: sz.width * f, y: 0))
                    p.addLine(to: CGPoint(x: sz.width * f, y: sz.height))
                    p.move(to: CGPoint(x: 0, y: sz.height * f))
                    p.addLine(to: CGPoint(x: sz.width, y: sz.height * f))
                  }
                  ctx.stroke(p, with: .color(.white.opacity(0.28)), lineWidth: 0.8)
                  // Center crosshair for copy-stand alignment
                  let cx = sz.width * 0.5, cy = sz.height * 0.5
                  var c = Path()
                  c.move(to: CGPoint(x: cx - 12, y: cy)); c.addLine(to: CGPoint(x: cx + 12, y: cy))
                  c.move(to: CGPoint(x: cx, y: cy - 12)); c.addLine(to: CGPoint(x: cx, y: cy + 12))
                  ctx.stroke(c, with: .color(.yellow.opacity(0.65)), lineWidth: 1.0)
                }
                .frame(width: drawW, height: drawH)
                .allowsHitTesting(false)
              }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
          }
        } else {
          VStack(spacing: 14) {
            Image(systemName: "camera.aperture").font(.system(size: 52)).foregroundStyle(.tertiary)
            Text(s.cameraModel.isEmpty ? "请连接 USB 相机（索尼请设为 PC 遥控）" : "已连接 \(s.cameraModel)")
              .font(.title3.weight(.medium))
            Text("点击下方「开启实时预览」查看实时画面与直方图，或直接点击「一键自动测光设参」自动定好 ISO 100 与最佳 ETTR 快门。")
              .font(.callout).foregroundStyle(.secondary).multilineTextAlignment(.center).frame(maxWidth: 460)
            HStack(spacing: 12) {
              Button("检测相机", action: s.refreshCameraStatus).disabled(s.tetherBusy)
              if !s.cameraModel.isEmpty {
                Button("开启实时预览", action: s.startLiveView)
                  .buttonStyle(.borderedProminent).disabled(s.tetherBusy)
              }
            }
          }.padding(32)
        }

        // Top-left live exposure telemetry pill
        if s.liveViewMetrics != .null {
          VStack {
            HStack {
              let p98 = Int((s.liveViewMetrics["p98"].double * 100).rounded())
              let hiClip = s.liveViewMetrics["clip_hi_pct"].double
              let ev = s.liveViewMetrics["ev_offset_to_ettr"].double
              let evText = abs(ev) < 0.25 ? "ETTR 曝光准确 ✓" : String(format: "建议 %+.1f EV", ev)
              HStack(spacing: 10) {
                Text("亮部 P98: \(p98)%")
                Text(String(format: "高光溢出: %.1f%%", hiClip))
                  .foregroundStyle(hiClip > 1.0 ? Color.red : Color.secondary)
                Text(evText)
                  .foregroundStyle(abs(ev) < 0.25 ? Color.green : Color.orange)
              }
              .font(.caption.monospacedDigit())
              .padding(.horizontal, 10).padding(.vertical, 5)
              .background(.ultraThinMaterial, in: Capsule())
              Spacer()
            }
            Spacer()
          }
          .padding(14)
          .allowsHitTesting(false)
        }

        // Auto-Shoot live stillness HUD pill (top-right when active)
        if s.autoShootEnabled {
          VStack {
            HStack {
              Spacer()
              autoShootBanner
            }
            Spacer()
          }
          .padding(14)
          .allowsHitTesting(false)
        } else if s.tetherBusy && s.tetherFastShootActive {
          VStack {
            HStack {
              Spacer()
              HStack(spacing: 6) {
                ProgressView().controlSize(.mini)
                Text("快门触发中…").font(.caption.weight(.medium))
              }
              .padding(.horizontal, 10).padding(.vertical, 5)
              .background(.ultraThinMaterial, in: Capsule())
            }
            Spacer()
          }
          .padding(14)
          .allowsHitTesting(false)
        } else if s.tetherBusy {
          VStack(spacing: 12) {
            ProgressView().controlSize(.large)
            Text(s.tetherMessage.isEmpty ? "正在处理…" : s.tetherMessage)
              .font(.callout.weight(.medium))
          }
          .padding(24)
          .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 12))
          .shadow(radius: 12)
        }
      }
      .frame(maxWidth: .infinity, maxHeight: .infinity)

      Divider()

      // Bottom Shutter & Live-View Action Bar
      HStack(spacing: 10) {
        Button {
          if s.liveViewActive { s.stopLiveView() } else { s.startLiveView() }
        } label: {
          Label(s.liveViewActive ? "暂停预览" : "实时预览", systemImage: s.liveViewActive ? "pause.circle" : "play.circle")
        }
        .disabled(s.cameraModel.isEmpty || s.tetherBusy)

        Button(action: s.autoMeterCamera) {
          Label("自动测光设参", systemImage: "wand.and.stars")
        }
        .disabled(s.cameraModel.isEmpty || s.tetherBusy)
        .help("自动锁定 ISO 100、开启实时曝光模拟，并按实时直方图将快门调到 ETTR 最佳点")

        Button {
          s.setAutoShootEnabled(!s.autoShootEnabled)
        } label: {
          Label(
            s.autoShootEnabled ? "停止连拍 (\(s.autoShootCount))" : "一键连拍",
            systemImage: s.autoShootEnabled ? "bolt.circle.fill" : "bolt.circle"
          )
        }
        .tint(s.autoShootEnabled ? .green : .accentColor)
        .buttonStyle(.borderedProminent)
        .opacity(s.autoShootEnabled ? 1.0 : 0.88)
        .disabled(s.cameraModel.isEmpty || (s.tetherBusy && !s.autoShootEnabled))
        .help("开启后自动检测推片与静止：画面静止 \(String(format: "%.1f", s.tetherAutoShootDelay)) 秒后自动按当前模式（AEB/像素位移等）拍摄，双手专心推片")

        Spacer()

        VStack(alignment: .trailing, spacing: 1) {
          Text(s.captureModeSummary).font(.caption).foregroundStyle(.secondary)
          if let err = s.tetherError, !err.isEmpty {
            Text(err).font(.caption2).foregroundStyle(.red).lineLimit(1)
          } else if !s.tetherMessage.isEmpty {
            Text(s.tetherMessage).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
          }
        }

        Button(action: s.capturePro) {
          HStack(spacing: 6) {
            Label(s.captureButtonTitle, systemImage: "camera.shutter.button.fill")
              .font(.body.weight(.semibold))
            Text("空格")
              .font(.caption2.monospaced())
              .padding(.horizontal, 5).padding(.vertical, 1)
              .background(.white.opacity(0.22), in: RoundedRectangle(cornerRadius: 4))
          }
          .padding(.horizontal, 6)
        }
        .buttonStyle(.borderedProminent)
        .controlSize(.large)
        .keyboardShortcut(.space, modifiers: [])
        .disabled(s.cameraModel.isEmpty || s.tetherBusy)
      }
      .padding(.horizontal, 16).padding(.vertical, 10)
      .background(.bar)
    }
  }

  @ViewBuilder
  private var autoShootBanner: some View {
    HStack(spacing: 8) {
      switch s.autoShootPhase {
      case .waitingForMove:
        Circle().fill(Color.blue).frame(width: 8, height: 8)
        Text("一键连拍待命 · 请推下一格")
          .font(.caption.weight(.semibold))
        Text(String(format: "波动 %.1f · 已拍 %d", s.autoShootMotion, s.autoShootCount))
          .font(.caption2.monospacedDigit()).foregroundStyle(.secondary)
      case .moving:
        Circle().fill(Color.orange).frame(width: 8, height: 8)
        Text("检测到推片移动…")
          .font(.caption.weight(.semibold)).foregroundStyle(Color.orange)
        Text(String(format: "波动 %.1f", s.autoShootMotion))
          .font(.caption2.monospacedDigit()).foregroundStyle(.secondary)
      case .stabilizing(let elapsed, let target):
        let ratio = min(1.0, max(0.0, elapsed / max(0.1, target)))
        Circle().fill(Color.green).frame(width: 8, height: 8)
        Text(String(format: "画面静止 %.1f / %.1fs", min(elapsed, target), target))
          .font(.caption.weight(.semibold).monospacedDigit()).foregroundStyle(Color.green)
        ProgressView(value: ratio)
          .progressViewStyle(.linear)
          .frame(width: 56)
          .tint(.green)
      case .shooting:
        ProgressView().controlSize(.mini)
        Text("自动触发拍摄中…")
          .font(.caption.weight(.semibold)).foregroundStyle(Color.green)
      case .off:
        EmptyView()
      }
    }
    .padding(.horizontal, 12).padding(.vertical, 6)
    .background(.ultraThinMaterial, in: Capsule())
    .overlay(Capsule().strokeBorder(Color.green.opacity(0.35), lineWidth: 1))
  }
}

// MARK: - Inspector (Live RGB Histogram + Save Target + HDR/PixelShift JSR + Camera Controls)

struct CaptureInspector: View {
  @Environment(WorkbenchState.self) var s
  private var b: Bindable<WorkbenchState> { Bindable(s) }

  var body: some View {
    VStack(spacing: 0) {
      HStack {
        Text("联机拍摄").font(.headline)
        Spacer()
        Button("检测相机", action: s.refreshCameraStatus).disabled(s.tetherBusy)
      }.padding(16)

      // Live RGB Histogram
      VStack(spacing: 4) {
        HistogramView(data: ["r", "g", "b"].map { s.liveViewHistogram[$0].array.map { Float($0.double) } })
          .frame(height: 92)
        if s.liveViewMetrics != .null {
          HStack {
            Text(String(format: "暗部 %.1f%%", s.liveViewMetrics["clip_lo_pct"].double))
            Spacer()
            Text(String(format: "中值 %.0f%%", s.liveViewMetrics["p50"].double * 100))
            Spacer()
            Text(String(format: "P98 %.0f%%", s.liveViewMetrics["p98"].double * 100))
            Spacer()
            let hi = s.liveViewMetrics["clip_hi_pct"].double
            Text(String(format: "溢出 %.1f%%", hi)).foregroundStyle(hi > 1.0 ? Color.red : Color.secondary)
          }
          .font(.caption2.monospacedDigit())
          .foregroundStyle(.secondary)
        } else {
          Text("开启「实时预览」后实时刷新直方图")
            .font(.caption2).foregroundStyle(.tertiary)
        }
      }.padding(.horizontal, 16).padding(.bottom, 8)

      Form {
        // 0. Hands-Free Stillness Auto-Shoot ("一键连拍")
        Section("一键连拍（静止自动拍）") {
          Toggle("开启一键连拍", isOn: Binding(
            get: { s.autoShootEnabled },
            set: { s.setAutoShootEnabled($0) }
          ))
          .disabled(s.cameraModel.isEmpty)

          NumericControl(title: "静止触发时长 · 秒", value: b.tetherAutoShootDelay, range: 0.3...3.0, step: 0.1)

          Picker("静止判定灵敏度", selection: b.tetherAutoShootSensitivity) {
            Text("严格（防微震）").tag("strict")
            Text("标准（推荐）").tag("normal")
            Text("宽松（抗频闪）").tag("relaxed")
          }

          Toggle("拍完提示音（免盯屏幕）", isOn: b.tetherAutoShootSound)

          Text("打开后自动启用实时取景：双手推到下一格停稳满设定时长，即自动执行当前模式（如 BRK C 3 张 AEB / 像素位移）；同一格不会重复触发。")
            .font(.caption2).foregroundStyle(.secondary)
        }

        // 1. Storage Destination (Write Card vs Write PC)
        Section("存储位置") {
          Picker("保存方式", selection: Binding(
            get: { s.tetherSaveTarget },
            set: { val in
              s.tetherSaveTarget = val
              s.applyCameraSetting(saveTarget: val)
            }
          )) {
            Text("仅存电脑").tag("pc")
            Text("卡 + 电脑").tag("both")
            Text("仅写卡").tag("card")
          }.pickerStyle(.segmented)

          if !s.cameraCaptureTarget.isEmpty {
            let isMismatch = (s.tetherSaveTarget == "pc" && s.cameraCaptureTarget.lowercased().contains("card"))
              || (s.tetherSaveTarget != "pc" && s.cameraCaptureTarget.lowercased() == "sdram")
            let label = s.cameraCaptureTarget.lowercased() == "sdram"
              ? "仅电脑（不写卡）"
              : (s.cameraCaptureTarget.lowercased() == "card" ? "仅相机卡" : "卡 + 电脑（\(s.cameraCaptureTarget)）")
            Text(isMismatch
              ? "⚠️ 机身实际仍为「\(label)」：请在相机菜单【设置 → 电脑遥控设置 → 静止图像保存目的地】手动切到「仅电脑」即可彻底不写卡。"
              : "机身已确认保存目的地：\(label)")
              .font(.caption2)
              .foregroundStyle(isMismatch ? Color.orange : Color.secondary)
          }

          if s.tetherSaveTarget == "card" && !s.tetherAutoProcess {
            Text("极速直写卡模式：不走 USB 下载、不阻塞后处理，按「空格」~0.5–0.6 秒打完 3 张即可推下一格，拍完整卷再统一导卡处理。")
              .font(.caption2).foregroundStyle(.green)
          } else if s.tetherSaveTarget == "card" && s.tetherAutoProcess && (s.tetherHDREnabled || s.tetherPixelShiftEnabled) {
            Text("已开启后台自动融合：原片写入相机卡并自动回传电脑异步融合（不阻塞下一格拍摄）。")
              .font(.caption2).foregroundStyle(.secondary)
          }
          Toggle("拍完后台自动融合（HDR / JSR）", isOn: b.tetherAutoProcess)
            .help("关闭时只管极速拍摄（直写卡或仅存 RAW），拍完整卷再统一处理；开启时在后台异步融合不卡快门")
          if s.tetherPendingMerges > 0 {
            HStack(spacing: 6) {
              ProgressView().controlSize(.mini)
              Text("后台正在融合 \(s.tetherPendingMerges) 组照片（可直接继续拍下一格）")
                .font(.caption2).foregroundStyle(.secondary)
            }
          }
          if s.tetherSaveTarget != "card" || s.tetherAutoProcess {
            LabeledContent("电脑目录") {
              HStack(spacing: 4) {
                TextField("/Users/…", text: b.tetherFolder).textFieldStyle(.roundedBorder).labelsHidden()
                Button("选择…", action: s.chooseTetherFolder)
              }
            }
            TextField("文件前缀", text: b.tetherPrefix)
            Toggle("拍完自动进入「调片」", isOn: b.tetherAutoOpenDevelop)
          }
        }

        // 2. HDR + Pixel Shift (JSR v9.8) Independent Toggles
        Section("高画质合成模式（可同时开启）") {
          Toggle("HDR 包围曝光（大光比）", isOn: Binding(
            get: { s.tetherHDREnabled },
            set: { val in
              s.tetherHDREnabled = val
              s.prearmCaptureMode()
            }
          ))
          if s.tetherHDREnabled {
            if !s.tetherPixelShiftEnabled {
              Picker("包围方式", selection: Binding(
                get: { s.tetherHDRMethod },
                set: { val in
                  s.tetherHDRMethod = val
                  s.prearmCaptureMode()
                }
              )) {
                Text("机身 3 张连续包围（BRK C · 极速推荐）").tag("hw_brk3")
                Text("软件双曝光 2 张（0 / +ΔEV）").tag("sw_2shot")
              }
            }
            if s.tetherHDRMethod == "hw_brk3" && !s.tetherPixelShiftEnabled {
              Picker("机身包围步长（-EV / 0 / +EV）", selection: Binding(
                get: { s.tetherDeltaEV },
                set: { val in
                  s.tetherDeltaEV = val
                  s.prearmCaptureMode()
                }
              )) {
                Text("±1.0 EV · 3 张").tag(1.0)
                Text("±2.0 EV · 3 张").tag(2.0)
                Text("±3.0 EV · 3 张（推荐）").tag(3.0)
              }
              NumericControl(title: "连拍按住余量 · 秒", value: b.tetherBrkHoldMargin, range: 0.20...1.20, step: 0.05)
              Text("切换时已预置机身 Bracketing C 驱动，按「空格」约 0.5–0.6 秒打完 3 张即松开。若相机开启「静音电子快门」可将余量调低到 0.25s 更极限；若只拍出 2 张则略调高。")
                .font(.caption2).foregroundStyle(.secondary)
            } else {
              Picker("过曝包围步长", selection: b.tetherDeltaEV) {
                Text("+2.0 EV（4× 光量）").tag(2.0)
                Text("+2.5 EV（5.7× 光量）").tag(2.5)
                Text("+3.0 EV（8× 光量 · 推荐）").tag(3.0)
                Text("+3.5 EV（11× 光量）").tag(3.5)
                Text("+4.0 EV（16× 光量）").tag(4.0)
              }
            }
            if s.tetherAutoProcess {
              Toggle("融合前微移对齐（防快门震动）", isOn: b.tetherAlign)
            }
          }

          Toggle("多重像素转换（Sony 4 帧像素位移）", isOn: Binding(
            get: { s.tetherPixelShiftEnabled },
            set: { val in
              s.tetherPixelShiftEnabled = val
              s.prearmCaptureMode(pixelShift: val)
            }
          ))
          if s.tetherPixelShiftEnabled {
            Picker("像素转换引擎", selection: b.tetherPixelShiftEngine) {
              Text("JSR v9.8 神经超分（本地模型）").tag("jsr")
              Text("快速 4 帧位移直合（真 RGB）").tag("fast")
            }
            if s.tetherPixelShiftEngine == "jsr" {
              HStack(spacing: 6) {
                Circle().fill(s.tetherJSRAvailable ? Color.green : Color.orange).frame(width: 7, height: 7)
                Text(s.tetherJSRAvailable ? "已就绪 · \(s.tetherJSRModelName)" : "未检测到 JSR 推理目录，请指定 work 目录")
                  .font(.caption2).foregroundStyle(s.tetherJSRAvailable ? Color.secondary : Color.orange)
                Spacer()
                Button("目录…", action: s.chooseJSRWorkDir)
              }
            }
            if !s.cameraModel.isEmpty && !s.cameraPixelShiftSupported {
              Text("⚠️ 当前相机未上报 Pixel Shift 控制接口").font(.caption2).foregroundStyle(.orange)
            }
          }

          if s.tetherHDREnabled && s.tetherPixelShiftEnabled {
            Text("终极模式：先拍正常曝光 4 帧 → 再拍 +\(String(format: "%.1f", s.tetherDeltaEV)) EV 4 帧 → 分别 JSR/位移合成后再融合为 32-bit 线性 HDR。")
              .font(.caption2).foregroundStyle(.purple)
          }
        }

        // 3. Camera Exposure & Auto-Setup
        Section("机身曝光参数与自动设参") {
          Button(action: s.autoMeterCamera) {
            Label("一键自动测光设参（ISO 100 + ETTR 快门）", systemImage: "wand.and.stars")
              .frame(maxWidth: .infinity)
          }
          .buttonStyle(.bordered)
          .disabled(s.cameraModel.isEmpty || s.tetherBusy)

          if !s.cameraShutterChoices.isEmpty {
            Picker("基准快门", selection: Binding(
              get: { s.tetherBaseShutter.isEmpty ? s.cameraShutter : s.tetherBaseShutter },
              set: { val in
                s.tetherBaseShutter = val
                s.applyCameraSetting(shutter: val)
              }
            )) {
              ForEach(s.cameraShutterChoices, id: \.self) { Text($0).tag($0) }
            }
          }

          if !s.cameraISOChoices.isEmpty {
            Picker("感光度 ISO", selection: Binding(
              get: { s.cameraISO },
              set: { val in
                s.cameraISO = val
                s.applyCameraSetting(iso: val)
              }
            )) {
              ForEach(s.cameraISOChoices, id: \.self) { Text($0).tag($0) }
            }
          }

          Toggle("实时曝光模拟（直方图准度）", isOn: Binding(
            get: { s.liveViewEffect },
            set: { val in
              s.liveViewEffect = val
              s.applyCameraSetting(liveViewEffect: val)
            }
          ))

          NumericControl(title: "切参数防抖等待 · 秒", value: b.tetherSettleSec, range: 0.1...2.0, step: 0.05)

          ForEach(s.cameraWarnings, id: \.self) { w in
            Text("⚠️ \(w)").font(.caption2).foregroundStyle(.orange)
          }
        }
      }.formStyle(.grouped)
    }.controlSize(.small)
  }
}
