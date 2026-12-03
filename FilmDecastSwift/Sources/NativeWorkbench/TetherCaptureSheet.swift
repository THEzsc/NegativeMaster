import AppKit
import SwiftUI

extension WorkbenchState {
  func presentTetherSheet() {
    guard ready, !busy else { return }
    if tetherFolder.isEmpty {
      tetherFolder = (folder ?? FileManager.default.urls(for: .picturesDirectory, in: .userDomainMask)[0])
        .appendingPathComponent("双曝光翻拍").path
    }
    let chosen = visibleCheckedPhotos.map(\.path)
    if chosen.count == 2 {
      mergePathA = chosen[0]
      mergePathB = chosen[1]
    }
    tetherError = nil
    showTetherSheet = true
    refreshCameraStatus()
  }

  func chooseTetherFolder() {
    let panel = NSOpenPanel()
    panel.canChooseDirectories = true
    panel.canChooseFiles = false
    panel.canCreateDirectories = true
    panel.prompt = "选择保存目录"
    panel.directoryURL = URL(fileURLWithPath: tetherFolder)
    if panel.runModal() == .OK, let url = panel.url { tetherFolder = url.path }
  }

  func chooseMergeFile(slot: Int) {
    let panel = NSOpenPanel()
    panel.canChooseFiles = true
    panel.canChooseDirectories = false
    panel.allowsMultipleSelection = false
    panel.prompt = slot == 0 ? "选择正常曝光底片" : "选择过曝高光底片"
    if let folder { panel.directoryURL = folder }
    if panel.runModal() == .OK, let url = panel.url {
      if slot == 0 { mergePathA = url.path } else { mergePathB = url.path }
    }
  }

  func refreshCameraStatus() {
    guard !tetherBusy else { return }
    tetherBusy = true
    tetherError = nil
    tetherMessage = "正在检测 USB 相机…"
    let workDir = tetherJSRWorkDir
    Task {
      do {
        let r = try await tetherEngine.call(.object([
          "action": .string("camera_status"),
          "body": .object(["jsr_work_dir": .string(workDir)]),
        ]))
        gphoto2Available = r["gphoto2_available"].bool
        let jsr = r["jsr"]
        if jsr != .null {
          tetherJSRAvailable = jsr["available"].bool
          if !jsr["model_name"].string.isEmpty { tetherJSRModelName = jsr["model_name"].string }
        }
        if r["ok"].bool {
          cameraModel = r["model"].string
          cameraPort = r["port"].string
          cameraShutter = r["shutter"].string
          cameraShutterChoices = r["shutter_choices"].array.map(\.string)
          cameraISO = r["iso"].string
          cameraISOChoices = r["iso_choices"].array.map(\.string)
          cameraAperture = r["aperture"].string
          cameraExpProgram = r["exp_program"].string
          cameraCaptureTarget = r["capture_target"].string
          cameraPixelShiftSupported = r["pixel_shift_supported"].bool
          cameraWarnings = r["warnings"].array.map(\.string)
          if tetherBaseShutter.isEmpty || !cameraShutterChoices.contains(tetherBaseShutter) {
            tetherBaseShutter = cameraShutter
          }
          tetherMessage = "已连接：\(cameraModel) · 快门 \(cameraShutter) · ISO \(cameraISO) · \(cameraAperture)"
        } else {
          cameraModel = ""
          cameraPort = ""
          cameraShutterChoices = []
          cameraISOChoices = []
          cameraPixelShiftSupported = false
          cameraWarnings = []
          tetherMessage = r["error"].string
        }
      } catch {
        tetherError = error.localizedDescription
        tetherMessage = ""
      }
      tetherBusy = false
    }
  }

  func captureDualBracket() {
    guard !tetherBusy else { return }
    let dir = tetherFolder.trimmingCharacters(in: .whitespacesAndNewlines)
    guard dir.hasPrefix("/") else {
      tetherError = "请选择以 / 开头的有效保存目录。"
      return
    }
    tetherBusy = true
    tetherError = nil
    tetherMessage = "正在拍摄正常曝光与 +\(String(format: "%.1f", tetherDeltaEV)) EV 包围双片…"
    let prefix = tetherPrefix.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "Scan" : tetherPrefix.trimmingCharacters(in: .whitespacesAndNewlines)
    let baseS = tetherBaseShutter
    let delta = tetherDeltaEV
    let settle = tetherSettleSec
    let autoMerge = tetherAutoMerge
    let align = tetherAlign
    let port = cameraPort
    Task {
      do {
        var body: [String: J] = [
          "output_dir": .string(dir),
          "prefix": .string(prefix),
          "delta_ev": .number(delta),
          "settle_sec": .number(settle),
          "auto_merge": .bool(autoMerge),
          "align": .bool(align),
        ]
        if !baseS.isEmpty { body["base_shutter"] = .string(baseS) }
        if !port.isEmpty { body["port"] = .string(port) }
        let r = try await analysisEngine.call(.object([
          "action": .string("camera_capture_bracket"),
          "body": .object(body),
        ]))
        let merged = r["merged_path"].string
        let normal = r["normal_path"].string
        let actualEV = r["actual_ev"].double
        let measuredEV = r["merge_stats"]["measured_ev"].double
        tetherMessage = merged.isEmpty
          ? "已拍摄双曝光（\(r["base_shutter"].string) & \(r["over_shutter"].string)，实测 \(String(format: "+%.2f", actualEV)) EV）"
          : "拍摄并融合完成！实测包围 +\(String(format: "%.2f", measuredEV > 0 ? measuredEV : actualEV)) EV → \(URL(fileURLWithPath: merged).lastPathComponent)"
        tetherLastOutput = merged.isEmpty ? normal : merged
        if !tetherLastOutput.isEmpty {
          openCapturedPhoto(tetherLastOutput, inFolder: dir)
        }
      } catch {
        tetherError = error.localizedDescription
      }
      tetherBusy = false
    }
  }

  func mergeExistingBracketPair() {
    guard !tetherBusy else { return }
    let a = mergePathA.trimmingCharacters(in: .whitespacesAndNewlines)
    let b = mergePathB.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !a.isEmpty, !b.isEmpty, a != b else {
      tetherError = "请选择两张不同的包围曝光底片（正常曝光 + 过曝高光）。"
      return
    }
    let outDir = URL(fileURLWithPath: a).deletingLastPathComponent()
    let stem = URL(fileURLWithPath: a).deletingPathExtension().lastPathComponent + "_hdr"
    let outURL = BatchExportPlan.availableURL(in: outDir, stem: stem, ext: "tif")
    tetherBusy = true
    tetherError = nil
    tetherMessage = "正在进行 32-bit 浮点线性双曝光融合…"
    let align = tetherAlign
    Task {
      do {
        let r = try await analysisEngine.call(.object([
          "action": .string("merge_dual_exposure"),
          "body": .object([
            "path_a": .string(a), "path_b": .string(b), "out": .string(outURL.path),
            "align": .bool(align),
          ]),
        ]))
        let out = r["out"].string
        let ev = r["measured_ev"].double
        let cov = r["over_coverage"].double * 100
        let shift = r["align_shift"].array.map { Int($0.double) }
        let shiftText = shift.count == 2 ? " · 对齐偏移 (\(shift[0]), \(shift[1]))px" : ""
        tetherMessage = String(format: "融合完成！实测曝光差 +%.2f EV · 高光区采用过曝张 %.0f%%%@ → %@", ev, cov, shiftText, URL(fileURLWithPath: out).lastPathComponent)
        tetherLastOutput = out
        if !out.isEmpty {
          openCapturedPhoto(out, inFolder: outDir.path)
        }
      } catch {
        tetherError = error.localizedDescription
      }
      tetherBusy = false
    }
  }

  private func openCapturedPhoto(_ path: String, inFolder dir: String) {
    let name = URL(fileURLWithPath: path).lastPathComponent
    if !photos.contains(where: { $0.path == path }) {
      photos.append(Photo(path: path, name: name, edited: true))
    }
    if folder == nil { folder = URL(fileURLWithPath: dir) }
    rawOnly = false
    selectPhoto(path)
  }
}

struct TetherCaptureSheet: View {
  @Environment(WorkbenchState.self) private var s
  @Environment(\.dismiss) private var dismiss
  private var b: Bindable<WorkbenchState> { Bindable(s) }
  @State private var tab = "camera"

  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      HStack {
        VStack(alignment: .leading, spacing: 3) {
          Text("双曝光包围翻拍 · 14 档真 HDR").font(.title2.bold())
          Text("通过 USB 直控相机拍摄正常 + 过曝双 RAW，在线性空间融合为 32-bit 浮点底片").font(.caption).foregroundStyle(.secondary)
        }
        Spacer()
      }

      Picker("模式", selection: $tab) {
        Text("USB 联机直控拍摄").tag("camera")
        Text("合并已有两张包围 RAW").tag("merge")
      }.pickerStyle(.segmented)

      if tab == "camera" {
        Form {
          Section("相机连接") {
            HStack {
              VStack(alignment: .leading, spacing: 2) {
                Text(s.cameraModel.isEmpty ? "未检测到 USB 相机" : s.cameraModel).font(.headline)
                if !s.cameraModel.isEmpty {
                  Text("快门 \(s.cameraShutter) · ISO \(s.cameraISO) · 光圈 \(s.cameraAperture)").font(.caption).foregroundStyle(.secondary)
                  if s.cameraISO.localizedCaseInsensitiveContains("auto") {
                    Text("⚠️ 相机当前为 Auto ISO，拍摄前请改为固定 ISO（如 ISO 100），避免包围曝光被自动抵消")
                      .font(.caption).foregroundStyle(.orange)
                  }
                } else if !s.gphoto2Available {
                  Text("需先在终端运行：brew install gphoto2").font(.caption.monospaced()).foregroundStyle(.orange).textSelection(.enabled)
                } else {
                  Text("索尼机身请在菜单将 USB 连接设为「电脑遥控 (PC Remote)」并切到 M 档").font(.caption).foregroundStyle(.secondary)
                }
              }
              Spacer()
              Button("检测相机", action: s.refreshCameraStatus).disabled(s.tetherBusy)
            }
          }

          Section("双曝光包围参数") {
            if !s.cameraShutterChoices.isEmpty {
              Picker("基准快门（正常曝光）", selection: b.tetherBaseShutter) {
                ForEach(s.cameraShutterChoices, id: \.self) { Text($0).tag($0) }
              }
            }
            Picker("高光过曝包围步长", selection: b.tetherDeltaEV) {
              Text("+2.0 EV（4× 光量）").tag(2.0)
              Text("+2.5 EV（5.7× 光量）").tag(2.5)
              Text("+3.0 EV（8× 光量 · 推荐）").tag(3.0)
              Text("+3.5 EV（11× 光量）").tag(3.5)
              Text("+4.0 EV（16× 光量）").tag(4.0)
            }
            NumericControl(title: "切快门防抖等待 · 秒", value: b.tetherSettleSec, range: 0.1...2.0, step: 0.05)
            Toggle("拍完自动融合为 32-bit 线性 HDR 底片", isOn: b.tetherAutoMerge)
            Toggle("融合前自动微移对齐（防快门震动）", isOn: b.tetherAlign)
          }

          Section("保存设置") {
            LabeledContent("保存目录") {
              HStack {
                TextField("完整文件夹路径", text: b.tetherFolder).textFieldStyle(.roundedBorder).labelsHidden()
                Button("选择…", action: s.chooseTetherFolder)
              }
            }
            TextField("文件前缀", text: b.tetherPrefix)
          }
        }.formStyle(.grouped).frame(height: 360)
      } else {
        Form {
          Section("选择同一画面的两张包围曝光底片（顺序不限，自动识别）") {
            LabeledContent("第 1 张（正常曝光）") {
              HStack {
                TextField("选择 RAW / TIFF 路径", text: b.mergePathA).textFieldStyle(.roundedBorder).labelsHidden()
                Button("选择…") { s.chooseMergeFile(slot: 0) }
              }
            }
            LabeledContent("第 2 张（过曝高光）") {
              HStack {
                TextField("选择 RAW / TIFF 路径", text: b.mergePathB).textFieldStyle(.roundedBorder).labelsHidden()
                Button("选择…") { s.chooseMergeFile(slot: 1) }
              }
            }
            Toggle("融合前自动微移对齐（相位互相关）", isOn: b.tetherAlign)
          }
          Section("说明") {
            Text("融合产物为同目录下的 *_hdr.tif（32-bit 浮点线性 TIFF），会自动生成线性输入参数并在调片区打开。导出时选择「Ultra HDR JPEG (Gain Map)」即可在 HDR 屏幕点亮全部高光。")
              .font(.caption).foregroundStyle(.secondary)
          }
        }.formStyle(.grouped).frame(height: 360)
      }

      if !s.tetherMessage.isEmpty {
        HStack(spacing: 8) {
          if s.tetherBusy { ProgressView().controlSize(.small) }
          Text(s.tetherMessage).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
        }
      }
      if let err = s.tetherError {
        Text(err).font(.callout).foregroundStyle(.red).textSelection(.enabled)
      }

      HStack {
        Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
        Spacer()
        if tab == "camera" {
          Button("拍摄双曝光" + (s.tetherAutoMerge ? "并融合" : ""), action: s.captureDualBracket)
            .buttonStyle(.borderedProminent)
            .keyboardShortcut(.defaultAction)
            .disabled(s.tetherBusy || s.cameraModel.isEmpty)
        } else {
          Button("融合为 32-bit 线性 HDR 底片", action: s.mergeExistingBracketPair)
            .buttonStyle(.borderedProminent)
            .keyboardShortcut(.defaultAction)
            .disabled(s.tetherBusy || s.mergePathA.isEmpty || s.mergePathB.isEmpty)
        }
      }
    }.padding(24).frame(width: 600)
  }
}
