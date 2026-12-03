import AppKit
import SwiftUI

struct RollSuggestion: Identifiable {
  var id: String { path }
  let path: String
  var name: String { URL(fileURLWithPath: path).lastPathComponent }
  var before: J = .null
  var token: J = .null
  var patch: J = .null
  var report: J = .null
  var included = false
  var note = ""
  var undoID: String?
  var applied = false
  var eligible: Bool { patch != .null }
  var summary: String {
    if patch["crop_rect"] != .null {
      let r = patch["crop_rect"].array.map(\.double)
      return String(format: "画面 %.0f%% × %.0f%% · 校平 %+.2f°", (r[2]-r[0])*100, (r[3]-r[1])*100, patch["level_angle"].double)
    }
    if patch["rotate"] != .null || patch["flip"] != .null {
      let rot = Int(patch["rotate"].double)
      let fl = patch["flip"].string == "h" ? "水平镜像" : "不镜像"
      return "旋转 \(rot)° · \(fl)"
    }
    if patch["roll_dmin"] != .null {
      let key = report["parameter_key"].string.isEmpty ? "gamma" : report["parameter_key"].string
      let gPart = patch[key] != .null ? String(format: " · %@ %.3f", key == "nd_gamma" ? "反差" : "Gamma", patch[key].double) : ""
      return "锁定整卷片基 · 智能灰边 · 染料解耦\(gPart)"
    }
    if patch["filmic_rolloff"] != .null && patch["highlights"] != .null {
      let ev = patch["exposure"].double
      let hi = patch["highlights"].double
      let sh = patch["shadows"].double
      let bl = patch["blacks"].double
      return String(format: "曝光 %+.2f · 高光 %+.0f · 阴影 %+.0f · 黑色 %+.0f · Gamma %.2f", ev, hi, sh, bl, patch["gamma"].double)
    }
    let key = report["parameter_key"].string
    guard patch[key] != .null else { return note }
    return String(format: "%@ %.3f → %.3f", key == "nd_gamma" ? "纸张反差" : "Gamma", before[key].double, patch[key].double)
  }
  static func analyzed(path: String, snapshot: J, result: J, kind: String) -> RollSuggestion {
    var row = RollSuggestion(path: path, before: snapshot["params"], token: snapshot["token"])
    if kind == "crop" {
      let rect = result["rect"].array.map(\.double)
      guard result["status"].string != "uncertain", rect.count == 4,
        rect.allSatisfy({ $0.isFinite && (0...1).contains($0) }), rect[2] > rect[0], rect[3] > rect[1],
        case .number(let angle) = result["angle"], angle.isFinite, (-15...15).contains(angle) else {
        row.note = "未找到可靠片框，保留原裁剪"; return row
      }
      row.patch = .object(["crop_rect": result["rect"], "level_angle": result["angle"], "geometry_source": .string("auto")])
      row.included = true
    } else {
      row.report = result["report"]
      guard GammaRecommendation.canApply(row.report) else {
        row.note = row.report["warnings"].array.last?.string ?? "没有可靠建议"; return row
      }
      row.patch = .object([row.report["parameter_key"].string: row.report["recommendation"]])
      row.included = ["medium", "high"].contains(row.report["confidence"].string)
      row.note = row.included ? "" : "低可信度 · 默认不应用"
    }
    return row
  }
}

extension WorkbenchState {
  var automationPhotos: [Photo] {
    if automationScope == "roll" { return photos }
    return automationScope == "selected" ? visibleCheckedPhotos : filteredPhotos
  }
  var automationTitle: String {
    if automationKind == "crop" { return "整卷自动裁剪与校平" }
    if automationKind == "smart_color" { return "整卷智能校色（片基 + 灰边 + 解耦 + Gamma）" }
    if automationKind == "darkroom_tone" { return "整卷暗房自动影调（黑白 / 正冲 / HDR）" }
    if automationKind == "vision_orient" { return "整卷智能扶正与镜像（Vision）" }
    return "整卷逐张 Gamma 分析"
  }

  func generateQCContactSheet() {
    guard ready, !busy, !filteredPhotos.isEmpty, let dir = folder else { return }
    let paths = filteredPhotos.map(\.path)
    let outPath = dir.appendingPathComponent("00_整卷质检接触印相.jpg").path
    busy = true
    status = "正在生成整卷质检接触印相（\(paths.count) 张）…"
    Task {
      do {
        if let active = parameterPath == selected ? selected : nil {
          _ = try? await engine.call(.object(["action": .string("save"), "body": .object([
            "path": .string(active), "params": params, "sidecar": .bool(true),
          ])]))
        }
        let r = try await analysisEngine.call(.object([
          "action": .string("qc_contact_sheet"),
          "body": .object([
            "paths": .array(paths.map { .string($0) }),
            "out": .string(outPath),
            "cols": .number(Double(paths.count <= 12 ? 4 : 5)),
          ]),
        ]))
        let url = URL(fileURLWithPath: r["out"].string)
        status = "质检接触印相已生成：\(url.lastPathComponent)"
        NSWorkspace.shared.open(url)
      } catch {
        self.error = error.localizedDescription
      }
      busy = false
    }
  }
  var automationChosen: Int { automationRows.filter { $0.included && $0.eligible && !$0.applied }.count }
  var automationUndoCount: Int { automationRows.filter { $0.applied && $0.undoID != nil }.count }

  func presentRollAutomation(_ kind: String) {
    if pendingAutoBefore != nil { commitAutoSync { self.presentRollAutomation(kind) }; return }
    guard ready, !busy, !analyzing, workspace == .develop else { return }
    NSApp?.keyWindow?.makeFirstResponder(nil)
    automationKind = kind; automationScope = "visible"; automationPhase = "configure"
    automationRows = []; automationError = nil; automationStopped = false
    showRollAutomation = true
  }
  func startRollAutomation() {
    guard !busy, !automationPhotos.isEmpty else { return }
    NSApp?.keyWindow?.makeFirstResponder(nil)
    let paths = automationPhotos.map(\.path)
    let active = parameterPath == selected ? selected : nil, p = params
    saveTask?.cancel()
    busy = true; automationRunning = true; automationStop = false
    automationPhase = "analyzing"; automationError = nil
    Task {
      do {
        // Same serial transport drains old writes before freezing each frame's parameters.
        if let active {
          _ = try await engine.call(.object(["action": .string("save"), "body": .object([
            "path": .string(active), "params": p, "sidecar": .bool(true)
          ])]))
        }
        await runRollAnalysis(paths: paths) { try await self.analysisEngine.call($0) }
        if automationKind == "crop", !automationStopped, automationChosen > 0 {
          await applyRollAutomation(undo: false) { try await self.engine.call($0) }
        }
      } catch { automationError = error.localizedDescription; automationPhase = "configure" }
      busy = false; automationRunning = false
    }
  }
  func runRollAnalysis(paths: [String], request: (J) async throws -> J) async {
    let kind = automationKind, useReference = useRollReference, borderMode = cropBorderMode
    let consensusOn = useRollConsensus, aspectLock = cropAspectLock, neutralPos = neutralBWPositive
    automationRows = []; automationDone = 0; automationTotal = paths.count; visionRollVoteNote = ""
    if kind == "darkroom_tone" {
      for path in paths {
        if automationStop { break }
        automationName = "暗房分析 · " + URL(fileURLWithPath: path).lastPathComponent
        do {
          let snap = try await request(.object(["action": .string("batch_snapshot"), "body": .object(["path": .string(path)])]))
          if automationStop { break }
          let res = try await request(.object(["action": .string("analyze_darkroom_tone"), "body": .object([
            "path": .string(path),
            "params": snap["params"],
            "neutral_bw_positive": .bool(neutralPos),
          ])]))
          let patch = res["patch"]
          var row = RollSuggestion(path: path, before: snap["params"], token: snap["token"], patch: patch, included: patch != .null)
          let qAfter = res["metrics"]["after_q"].array.map(\.double)
          let qText = qAfter.count == 3 ? String(format: " · 亮度[%.2f, %.2f, %.2f]", qAfter[0], qAfter[1], qAfter[2]) : ""
          row.note = res["summary"].string + qText
          automationRows.append(row)
        } catch {
          automationRows.append(RollSuggestion(path: path, note: error.localizedDescription))
        }
        automationDone += 1
      }
      automationStopped = automationStop && automationDone < automationTotal
      automationPhase = "review"
      return
    }
    if kind == "vision_orient" {
      var frames: [(path: String, snap: J, res: VisionOrientation.FrameResult)] = []
      for path in paths {
        if automationStop { break }
        automationName = "Vision 识别 · " + URL(fileURLWithPath: path).lastPathComponent
        do {
          let snap = try await request(.object(["action": .string("batch_snapshot"), "body": .object(["path": .string(path)])]))
          if automationStop { break }
          let prev = try await request(.object(["action": .string("preview_for_vision"), "body": .object([
            "path": .string(path),
            "params": snap["params"],
          ])]))
          if let cg = VisionOrientation.decodeJPEG(prev["bytes"].string) {
            let vRes = VisionOrientation.analyze(path: path, cgImage: cg)
            frames.append((path, snap, vRes))
          } else {
            automationRows.append(RollSuggestion(path: path, before: snap["params"], token: snap["token"], note: "无法解码预览图"))
          }
        } catch {
          automationRows.append(RollSuggestion(path: path, note: error.localizedDescription))
        }
        automationDone += 1
      }
      let existingFlip = frames.first?.snap["params"]["flip"].string == "h" ? "h" : "none"
      let vote = VisionOrientation.voteRollMirroring(frames.map(\.res), defaultFlip: existingFlip)
      visionRollVoteNote = vote.textEvidenceFrames > 0
        ? "整卷药膜面镜像投票：\(vote.recommendedFlip == "h" ? "建议水平镜像（flip=h）" : "无需镜像") · 依据 \(vote.textEvidenceFrames) 张文字帧（置信度 \(vote.confidence)）"
        : "整卷未检测到足够清晰文字，保留当前镜像设置（\(vote.recommendedFlip == "h" ? "flip=h" : "none")），仅依据人脸/构图扶正旋转"
      for (path, snap, vRes) in frames {
        let pick = vRes.bestRotate(forFlip: vote.recommendedFlip)
        let curRot = Int(snap["params"]["rotate"].double)
        let curFlip = snap["params"]["flip"].string
        let targetRot = pick.score >= 0.8 ? pick.rotate : curRot
        let patch: J = .object([
          "rotate": .number(Double(targetRot)),
          "flip": .string(vote.recommendedFlip),
          "emulsion_mirrored": .bool(vote.recommendedFlip == "h"),
        ])
        let changed = (targetRot != curRot) || (vote.recommendedFlip != curFlip)
        var evidence: [String] = []
        if !pick.sample.isEmpty { evidence.append("文字「\(pick.sample)」") }
        if pick.faces > 0 { evidence.append("检测到 \(pick.faces) 张人脸") }
        if evidence.isEmpty { evidence.append("无显著文字/人脸，保持旋转 \(curRot)°") }
        let row = RollSuggestion(
          path: path,
          before: snap["params"],
          token: snap["token"],
          patch: patch,
          included: changed || vote.textEvidenceFrames > 0,
          note: evidence.joined(separator: " · ")
        )
        automationRows.append(row)
      }
      automationStopped = automationStop && automationDone < automationTotal
      automationPhase = "review"
      return
    }
    if kind == "smart_color" {
      // Phase 1: joint film-base Dmin estimation across all color negative frames.
      var snapshots: [(path: String, snap: J)] = []
      var samples: [J] = []
      for path in paths {
        if automationStop { break }
        automationName = "片基采样 · " + URL(fileURLWithPath: path).lastPathComponent
        do {
          let snap = try await request(.object(["action": .string("batch_snapshot"), "body": .object(["path": .string(path)])]))
          snapshots.append((path, snap))
          if snap["params"]["mode"].string == "color" {
            let s = try await request(.object(["action": .string("sample_roll_frame"), "body": .object(["path": .string(path), "params": snap["params"]])]))
            samples.append(s)
          }
        } catch {
          automationRows.append(RollSuggestion(path: path, note: error.localizedDescription))
        }
        automationDone += 1
      }
      if automationStop {
        automationStopped = true; automationPhase = "review"; return
      }
      let cal = (try? await request(.object(["action": .string("calibrate_roll_base"), "body": .object(["samples": .array(samples)])]))) ?? .null
      let rollDmin = cal["roll_dmin"]
      if !cal["ok"].bool || rollDmin == .null {
        automationError = cal["warnings"].array.first?.string ?? "未能从本卷彩色负片估计出有效片基。"
        automationPhase = "review"
        return
      }
      // Phase 2: evaluate per-frame Gamma under the locked roll Dmin + smart WB + unmixing.
      automationDone = 0; automationTotal = snapshots.count
      for (path, snap) in snapshots {
        if automationStop { break }
        automationName = "校色分析 · " + URL(fileURLWithPath: path).lastPathComponent
        let p = snap["params"]
        if p["mode"].string != "color" {
          automationRows.append(RollSuggestion(path: path, before: p, token: snap["token"], note: "非彩色负片，已跳过"))
          automationDone += 1; continue
        }
        var trial = p
        trial["roll_dmin"] = rollDmin
        trial["wb"] = .string("smart")
        trial["dye_unmix"] = .number(0.35)
        trial["auto_crossover"] = .number(0.40)
        trial["filmic_rolloff"] = .number(0.30)
        var patch: [String: J] = [
          "roll_dmin": rollDmin,
          "wb": .string("smart"),
          "dye_unmix": .number(0.35),
          "auto_crossover": .number(0.40),
          "filmic_rolloff": .number(0.30),
        ]
        var row = RollSuggestion(path: path, before: p, token: snap["token"], patch: .object(patch), included: true)
        if let gRes = try? await request(.object(["action": .string("analyze_gamma"), "body": .object(["path": .string(path), "params": trial])])) {
          let rep = gRes["report"]
          row.report = rep
          if GammaRecommendation.canApply(rep), ["medium", "high"].contains(rep["confidence"].string) {
            patch[rep["parameter_key"].string] = rep["recommendation"]
            row.patch = .object(patch)
          }
        }
        automationRows.append(row)
        automationDone += 1
      }
      automationStopped = automationStop && automationDone < automationTotal
      automationPhase = "review"
      return
    }
    var rawCropItems: [(idx: Int, path: String, snap: J, res: J)] = []
    for path in paths {
      if automationStop { break }
      automationName = URL(fileURLWithPath: path).lastPathComponent
      do {
        let snapshot = try await request(.object(["action": .string("batch_snapshot"), "body": .object(["path": .string(path)])]))
        if automationStop { break }
        var body = snapshot["params"]
        let action: String
        if kind == "crop" {
          action = "autocrop"; body["path"] = .string(path)
          body["level"] = .bool(true); body["use_reference"] = .bool(useReference)
          body["border_mode"] = .string(borderMode)
          body["aspect_lock"] = .string(aspectLock)
        } else {
          action = "analyze_gamma"; body = .object(["path": .string(path), "params": body])
        }
        let result = try await request(.object(["action": .string(action), "body": body]))
        let row = RollSuggestion.analyzed(path: path, snapshot: snapshot, result: result, kind: kind)
        if kind == "crop" {
          rawCropItems.append((automationRows.count, path, snapshot, result))
        }
        automationRows.append(row)
      } catch { automationRows.append(RollSuggestion(path: path, note: error.localizedDescription)) }
      automationDone += 1
    }
    // Phase 2 for crop: apply Roll Gate Consensus across all analyzed frames to snap outlier edges!
    if kind == "crop", consensusOn, rawCropItems.count >= 3, !automationStop {
      let payload = rawCropItems.map { item -> J in
        .object([
          "rect": item.res["rect"],
          "angle": item.res["angle"],
          "detected_edges": item.res["detected_edges"],
          "status": item.res["status"],
          "leveled": item.res["leveled"],
          "analysis_shape": item.res["analysis_shape"],
        ])
      }
      if let refined = try? await request(.object([
        "action": .string("refine_roll_crop"),
        "body": .object([
          "items": .array(payload),
          "max_edge_deviation": .number(0.035),
          "aspect_lock": .string(aspectLock),
        ]),
      ])) {
        let outItems = refined["items"].array
        if outItems.count == rawCropItems.count {
          for (j, entry) in rawCropItems.enumerated() {
            let rItem = outItems[j]
            var updated = RollSuggestion.analyzed(path: entry.path, snapshot: entry.snap, result: rItem, kind: "crop")
            let note = rItem["consensus_note"].string
            if !note.isEmpty { updated.note = note }
            automationRows[entry.idx] = updated
          }
        }
      }
    }
    automationStopped = automationStop && automationDone < automationTotal
    automationPhase = "review"
  }
  func commitRollAutomation(undo: Bool = false) {
    guard !busy else { return }
    busy = true; automationRunning = true; automationStop = false
    Task {
      await applyRollAutomation(undo: undo) { try await self.engine.call($0) }
      busy = false; automationRunning = false
    }
  }
  func applyRollAutomation(undo: Bool, request: (J) async throws -> J) async {
    automationPhase = undo ? "undoing" : "applying"
    let indices = automationRows.indices.filter { i in
      undo ? (automationRows[i].applied && automationRows[i].undoID != nil) :
        (automationRows[i].included && automationRows[i].eligible && !automationRows[i].applied)
    }
    automationDone = 0; automationTotal = indices.count
    for i in indices {
      if automationStop { break }
      let row = automationRows[i]
      automationName = row.name
      do {
        let body: J = undo ? .object(["undo_id": .string(row.undoID!)]) :
          .object(["path": .string(row.path), "token": row.token, "patch": row.patch])
        let r = try await request(.object(["action": .string(undo ? "batch_restore" : "batch_apply"), "body": body]))
        automationRows[i].applied = !undo
        automationRows[i].included = false
        automationRows[i].undoID = undo ? nil : r["undo_id"].string
        automationRows[i].note = undo ? "已撤销" : "已应用"
        if !r["warnings"].array.isEmpty { automationRows[i].note += " · " + r["warnings"].array.map(\.string).joined(separator: "；") }
        if row.path == selected {
          remember(); params = r["params"]; queueRender()
        }
        if let n = photos.firstIndex(where: { $0.path == row.path }) { photos[n].edited = true }
      } catch { automationRows[i].note = error.localizedDescription; automationRows[i].included = false }
      automationDone += 1
    }
    automationStopped = automationStop && automationDone < automationTotal
    automationPhase = "finished"
    status = "本次批量处理已应用 \(automationUndoCount) 张" + (automationStopped ? " · 已停止" : "")
    gammaAnalysis = .null
  }
}

struct RollAutomationSheet: View {
  @Environment(WorkbenchState.self) private var s
  private var bindings: Bindable<WorkbenchState> { Bindable(s) }
  var body: some View {
    VStack(alignment: .leading, spacing: 18) {
      Text(s.automationTitle).font(.title2.bold())
      if s.automationPhase == "configure" {
        Picker("处理范围", selection: bindings.automationScope) {
          Text("当前整卷 · \(s.photos.count) 张").tag("roll")
          Text("当前列表 · \(s.filteredPhotos.count) 张").tag("visible")
          Text("所选照片 · \(s.visibleCheckedPhotos.count) 张").tag("selected")
        }
        if s.automationKind == "crop" {
          Picker("片边类型", selection: bindings.cropBorderMode) {
            Text("自动判断（推荐）").tag("auto")
            Text("周围有黑边（片夹 / 齿孔）").tag("dark_holder")
            Text("周围无黑边（纯亮片基）").tag("bright_base")
            Text("120 中画幅（白背光 + 内黑边双层剥离）").tag("medium_120")
            Text("正冲反转片（纯黑片夹亮片窗）").tag("positive_slide")
          }
          Picker("锁定画幅比例", selection: bindings.cropAspectLock) {
            Text("自由（保留实测片窗）").tag("free")
            Text("1:1（6×6 正方形）").tag("1:1")
            Text("4:3（645 中画幅）").tag("4:3")
            Text("3:2（135 全画幅）").tag("3:2")
          }
          Toggle("整卷片框共识（自动修正漏光 / 暗边离群帧）", isOn: bindings.useRollConsensus)
          Toggle("参考同卷已调照片", isOn: bindings.useRollReference)
          Text("无法识别片框的照片将由共识补全或跳过").foregroundStyle(.secondary)
        } else if s.automationKind == "darkroom_tone" {
          Toggle("正冲反转片转为纯中性黑白（去背光偏色）", isOn: bindings.neutralBWPositive)
          Text("依据每张裁剪区内的亮度分布与 HDR 跨度，自动平衡黑场去雾、高光滚降与暗部细节。").foregroundStyle(.secondary)
        } else if s.automationKind == "vision_orient" {
          Text("使用 macOS 原生 Vision 引擎检测每张的人脸与中英文文字方向，并整卷投票判断药膜面水平镜像。").foregroundStyle(.secondary)
        }
      } else {
        if !s.visionRollVoteNote.isEmpty && s.automationKind == "vision_orient" {
          Text(s.visionRollVoteNote).font(.callout).foregroundStyle(.secondary)
        }
        if s.automationRunning {
          ProgressView(value: Double(s.automationDone), total: Double(max(1, s.automationTotal)))
          Text("\(s.automationPhase == "analyzing" ? "分析" : s.automationPhase == "undoing" ? "撤销" : "保存") \(s.automationDone) / \(s.automationTotal) · \(s.automationName)")
            .lineLimit(1).truncationMode(.middle)
        } else {
          Text(s.automationPhase == "review" ? "已分析 \(s.automationRows.count) 张 · 可应用 \(s.automationChosen) 张" : "已应用 \(s.automationUndoCount) 张")
            .font(.headline)
          if s.automationStopped { Text("已停止").foregroundStyle(.secondary) }
        }
        ScrollView {
          LazyVStack(alignment: .leading, spacing: 12) {
            ForEach(s.automationRows.indices, id: \.self) { i in
              let row = s.automationRows[i]
              HStack(alignment: .top, spacing: 12) {
                Toggle(isOn: Binding(get: { s.automationRows[i].included }, set: { s.automationRows[i].included = $0 })) {
                  VStack(alignment: .leading, spacing: 4) {
                    Text(row.name).lineLimit(1).truncationMode(.middle)
                    if row.eligible { Text(row.summary).font(.callout).monospacedDigit().foregroundStyle(.secondary) }
                    if !row.note.isEmpty { Text(row.note).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
                  }
                }.toggleStyle(.checkbox).disabled(s.automationRunning || !row.eligible || row.applied || s.automationPhase == "finished")
                Spacer(minLength: 0)
                if row.applied { Image(systemName: "checkmark.circle.fill").foregroundStyle(.green).accessibilityLabel("已应用") }
              }
              Divider()
            }
          }
        }.frame(height: 300)
      }
      if let error = s.automationError { Text(error).foregroundStyle(.red).textSelection(.enabled) }
      HStack {
        if !s.automationRunning, s.automationUndoCount > 0 {
          Button("撤销本次批量处理") { s.commitRollAutomation(undo: true) }
        }
        Spacer()
        if s.automationRunning {
          Button(s.automationStop ? "正在停止…" : "停止") { s.automationStop = true }.disabled(s.automationStop)
        } else {
          Button(s.automationPhase == "configure" ? "取消" : "完成") { s.showRollAutomation = false }.keyboardShortcut(.cancelAction)
          if s.automationPhase == "configure" {
            Button("\(s.automationKind == "crop" ? "裁剪" : "分析") \(s.automationPhotos.count) 张", action: s.startRollAutomation)
              .keyboardShortcut(.defaultAction).disabled(s.automationPhotos.isEmpty)
          } else if s.automationPhase == "review" {
            Button("应用所选 \(s.automationChosen) 张") { s.commitRollAutomation() }
              .keyboardShortcut(.defaultAction).disabled(s.automationChosen == 0)
          }
        }
      }
    }.padding(24).frame(width: 580).interactiveDismissDisabled(s.automationRunning)
  }
}
