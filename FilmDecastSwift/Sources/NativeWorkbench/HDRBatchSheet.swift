import AppKit
import SwiftUI

struct HDRBatchGroupItem: Identifiable {
  let id: Int
  let kind: String
  let files: [String]
  let paths: [String]
  let evSpan: Double
  var included: Bool
  var note: String
  var done = false
  var outputName = ""
  var errorText = ""

  var kindLabel: String {
    switch kind {
    case "3shot_aeb": return "3张 AEB 包围"
    case "3shot_bracket": return "3张手动包围"
    case "2shot_bracket": return "2张包围"
    case "equal_stack": return "同曝光降噪叠图"
    case "pixel_shift": return "4张像素位移"
    case "single": return "单拍"
    default: return kind
    }
  }
}

extension WorkbenchState {
  func presentHDRBatchSheet() {
    guard ready, !busy else { return }
    hdrBatchDir = folder?.path ?? ""
    hdrBatchGroups = []
    hdrBatchError = nil
    hdrBatchPhase = "idle"
    hdrBatchDone = 0
    hdrBatchTotal = 0
    hdrBatchStop = false
    hdrBatchOutDir = ""
    showHDRBatch = true
    if !hdrBatchDir.isEmpty {
      scanHDRBatchFolder()
    }
  }

  func chooseHDRBatchFolder() {
    let panel = NSOpenPanel()
    panel.canChooseFiles = false
    panel.canChooseDirectories = true
    panel.allowsMultipleSelection = false
    panel.message = "选择包含包围曝光 RAW 文件的胶卷目录"
    if panel.runModal() == .OK, let url = panel.url {
      hdrBatchDir = url.path
      scanHDRBatchFolder()
    }
  }

  func scanHDRBatchFolder() {
    let dir = hdrBatchDir.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !dir.isEmpty else { return }
    hdrBatchPhase = "scanning"
    hdrBatchError = nil
    hdrBatchGroups = []
    Task {
      do {
        let res = try await analysisEngine.call(.object([
          "action": .string("hdr_batch_scan"),
          "body": .object(["directory": .string(dir)]),
        ]))
        let detMode = res["detected_mode"].string
        if !detMode.isEmpty { hdrBatchMode = detMode }
        hdrBatchGroups = res["groups"].array.map { g in
          HDRBatchGroupItem(
            id: Int(g["index"].double),
            kind: g["kind"].string,
            files: g["files"].array.map(\.string),
            paths: g["paths"].array.map(\.string),
            evSpan: g["ev_span"].double,
            included: g["included"].bool,
            note: g["note"].string
          )
        }
        hdrBatchPhase = "review"
      } catch {
        hdrBatchError = error.localizedDescription
        hdrBatchPhase = "idle"
      }
    }
  }

  func startHDRBatchMerge() {
    let chosen = hdrBatchGroups.indices.filter { hdrBatchGroups[$0].included }
    guard !chosen.isEmpty, !hdrBatchDir.isEmpty else { return }
    let outDir = URL(fileURLWithPath: hdrBatchDir).appendingPathComponent("HDR合成").path
    hdrBatchOutDir = outDir
    hdrBatchPhase = "merging"
    hdrBatchError = nil
    hdrBatchStop = false
    hdrBatchDone = 0
    hdrBatchTotal = chosen.count
    busy = true

    let mode = hdrBatchMode
    let align = hdrBatchAlign
    let compress = hdrBatchCompress

    Task {
      var mergedLog: [J] = []
      var seq = 0
      for idx in chosen {
        if hdrBatchStop { break }
        seq += 1
        let item = hdrBatchGroups[idx]
        hdrBatchCurrent = item.files.first ?? ""
        do {
          let r = try await analysisEngine.call(.object([
            "action": .string("hdr_batch_merge_one"),
            "body": .object([
              "paths": .array(item.paths.map { .string($0) }),
              "out_dir": .string(outDir),
              "seq_index": .number(Double(seq)),
              "mode": .string(mode),
              "align": .bool(align),
              "compress": .bool(compress),
            ]),
          ]))
          hdrBatchGroups[idx].done = true
          hdrBatchGroups[idx].outputName = URL(fileURLWithPath: r["out"].string).lastPathComponent
          hdrBatchGroups[idx].note = String(format: "%.2f EV · %.1f MB · %.1fs", r["measured_ev"].double, r["size_mb"].double, r["elapsed_s"].double)
          mergedLog.append(.object([
            "out": r["out"],
            "kind": .string(item.kind),
            "files": .array(item.files.map { .string($0) }),
            "measured_ev": r["measured_ev"],
            "align_shifts": r["align_shifts"],
            "size_mb": r["size_mb"],
          ]))
        } catch {
          hdrBatchGroups[idx].errorText = error.localizedDescription
        }
        hdrBatchDone += 1
      }
      let skippedLog: [J] = hdrBatchGroups.filter { !$0.included }.map { sk in
        .object([
          "files": .array(sk.files.map { .string($0) }),
          "note": .string(sk.note.isEmpty ? "用户未勾选" : sk.note),
        ])
      }
      _ = try? await analysisEngine.call(.object([
        "action": .string("hdr_batch_manifest"),
        "body": .object([
          "out_dir": .string(outDir),
          "merged": .array(mergedLog),
          "skipped": .array(skippedLog),
          "mode": .string(mode),
        ]),
      ]))
      busy = false
      hdrBatchPhase = "finished"
      status = "整卷 HDR 批量合成完成：\(mergedLog.count) 张已保存到 HDR合成/"
    }
  }
}

struct HDRBatchSheet: View {
  @Environment(WorkbenchState.self) private var s
  private var bindings: Bindable<WorkbenchState> { Bindable(s) }
  private var includedCount: Int { s.hdrBatchGroups.filter(\.included).count }

  var body: some View {
    VStack(alignment: .leading, spacing: 14) {
      HStack {
        Text("整卷智能分组与批量 HDR 合成").font(.title2.bold())
        Spacer()
        if s.hdrBatchPhase != "merging" {
          Button("选择目录…") { s.chooseHDRBatchFolder() }
        }
      }

      if !s.hdrBatchDir.isEmpty {
        Text(s.hdrBatchDir).font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
      }

      if s.hdrBatchPhase == "review" || s.hdrBatchPhase == "finished" {
        HStack(spacing: 14) {
          Picker("底片类型", selection: bindings.hdrBatchMode) {
            Text("黑白负片").tag("bw")
            Text("彩色负片").tag("color")
            Text("正冲反转片").tag("positive")
          }.frame(width: 210)
          Toggle("微移对齐", isOn: bindings.hdrBatchAlign)
          Toggle("zlib 无损压缩", isOn: bindings.hdrBatchCompress)
          Spacer()
        }.disabled(s.hdrBatchPhase == "merging")
      }

      if s.hdrBatchPhase == "scanning" {
        HStack(spacing: 10) {
          ProgressView().controlSize(.small)
          Text("正在分析 EXIF 与中心画面相关性，自动识别包围分组与重复废片…")
        }.padding(.vertical, 20)
      } else if s.hdrBatchPhase == "merging" {
        ProgressView(value: Double(s.hdrBatchDone), total: Double(max(1, s.hdrBatchTotal)))
        Text("正在合成 \(s.hdrBatchDone) / \(s.hdrBatchTotal) · \(s.hdrBatchCurrent)")
          .font(.callout).monospacedDigit()
      }

      if !s.hdrBatchGroups.isEmpty {
        Text("共识别 \(s.hdrBatchGroups.count) 组 · 已勾选 \(includedCount) 组（原片绝不改动）")
          .font(.callout).foregroundStyle(.secondary)
        ScrollView {
          LazyVStack(alignment: .leading, spacing: 8) {
            ForEach(s.hdrBatchGroups.indices, id: \.self) { i in
              let item = s.hdrBatchGroups[i]
              HStack(alignment: .top, spacing: 10) {
                Toggle(isOn: Binding(
                  get: { s.hdrBatchGroups[i].included },
                  set: { s.hdrBatchGroups[i].included = $0 }
                )) {
                  VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                      Text(String(format: "#%02d", item.id)).font(.callout.monospacedDigit().bold())
                      Text(item.kindLabel).font(.caption).padding(.horizontal, 6).padding(.vertical, 1)
                        .background(Color.accentColor.opacity(0.14)).clipShape(Capsule())
                      if item.evSpan > 0.1 {
                        Text(String(format: "%.1f EV", item.evSpan)).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                      }
                      Text(item.files.joined(separator: ", ")).font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                    }
                    if !item.outputName.isEmpty {
                      Text("→ \(item.outputName) (\(item.note))").font(.caption).foregroundStyle(.green)
                    } else if !item.note.isEmpty {
                      Text(item.note).font(.caption).foregroundStyle(.secondary)
                    }
                    if !item.errorText.isEmpty {
                      Text(item.errorText).font(.caption).foregroundStyle(.red)
                    }
                  }
                }.toggleStyle(.checkbox).disabled(s.hdrBatchPhase == "merging" || s.hdrBatchPhase == "finished")
                Spacer(minLength: 0)
                if item.done {
                  Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
                }
              }
              Divider()
            }
          }
        }.frame(height: 310)
      } else if s.hdrBatchPhase == "review" {
        Text("所选目录下未找到支持的 RAW 文件。").foregroundStyle(.secondary).padding(.vertical, 24)
      }

      if let err = s.hdrBatchError {
        Text(err).foregroundStyle(.red).font(.caption)
      }

      HStack {
        if s.hdrBatchPhase == "finished", !s.hdrBatchOutDir.isEmpty {
          Button("在工作台打开 HDR合成 目录") {
            let url = URL(fileURLWithPath: s.hdrBatchOutDir)
            s.showHDRBatch = false
            s.openFolder(url)
          }
          Button("在访达中显示") {
            NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: s.hdrBatchOutDir)])
          }
        }
        Spacer()
        if s.hdrBatchPhase == "merging" {
          Button(s.hdrBatchStop ? "正在停止…" : "停止") { s.hdrBatchStop = true }.disabled(s.hdrBatchStop)
        } else {
          Button(s.hdrBatchPhase == "finished" ? "完成" : "取消") { s.showHDRBatch = false }.keyboardShortcut(.cancelAction)
          if s.hdrBatchPhase == "review" {
            Button("开始批量合成 \(includedCount) 组") { s.startHDRBatchMerge() }
              .keyboardShortcut(.defaultAction).disabled(includedCount == 0)
          }
        }
      }
    }.padding(24).frame(width: 660).interactiveDismissDisabled(s.hdrBatchPhase == "merging")
  }
}
