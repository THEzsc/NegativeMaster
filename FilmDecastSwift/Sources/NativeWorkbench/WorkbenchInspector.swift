import SwiftUI

struct WorkbenchInspector: View {
  @Environment(WorkbenchState.self) var s
  private var bindings: Bindable<WorkbenchState> { Bindable(s) }
  var mode: WorkbenchState.Workspace = .develop
  @State private var hslBand = "red"
  @State private var curveChannel = "curve"
  @State private var vectorscopeExpanded = false
  var body: some View {
    VStack(spacing: 0) {
      HStack {
        Text(mode == .develop ? "调整" : "排版设置").font(.headline)
        Spacer()
        if mode == .develop {
          Toggle("独显", isOn: bindings.soloPanels).toggleStyle(.checkbox).help("展开一栏时收起其他调整栏")
        }
      }.padding(16)
      if mode == .develop {
        if vectorscopeExpanded {
          VStack(spacing: 8) {
            HistogramView(data: ["r", "g", "b"].map { s.histogram[$0].array.map { Float($0.double) } })
              .frame(height: 62)
            VectorscopeView(
              trace: s.vectorscope,
              zoom2x: bindings.vectorscopeZoom2x,
              expanded: $vectorscopeExpanded
            )
            .frame(maxWidth: .infinity)
            .frame(height: 256)
          }.padding(.horizontal, 16)
        } else {
          HStack(spacing: 8) {
            HistogramView(data: ["r", "g", "b"].map { s.histogram[$0].array.map { Float($0.double) } })
              .frame(height: 96)
            VectorscopeView(
              trace: s.vectorscope,
              zoom2x: bindings.vectorscopeZoom2x,
              expanded: $vectorscopeExpanded
            )
            .frame(width: 96, height: 96)
          }.padding(.horizontal, 16)
        }
        HStack {
          Button(s.selectionTool == "crop" ? "完成裁剪" : "裁剪") {
            s.selectionTool = s.selectionTool == "crop" ? "" : "crop"
            if s.selectionTool == "crop" { s.revealDevelopPanel("crop") }
          }
          Menu("自动") {
            Button("裁剪这张（自动判断有/无黑边）") { s.autoCrop() }
            Button("裁剪这张（按有黑边/片夹）") { s.autoCrop(borderMode: "dark_holder") }
            Button("裁剪这张（按无黑边/纯片基）") { s.autoCrop(borderMode: "bright_base") }
            Button("裁剪这张（120 双层去边）") { s.autoCrop(borderMode: "medium_120") }
            Button("裁剪这张（正冲反转片暗片夹）") { s.autoCrop(borderMode: "positive_slide") }
            Divider()
            Button("整卷裁剪（含共识纠偏）…") { s.presentRollAutomation("crop") }
            Button("整卷智能扶正与镜像（Vision）…") { s.presentRollAutomation("vision_orient") }
            Button("整卷暗房自动影调（黑白 / 正冲）…") { s.presentRollAutomation("darkroom_tone") }
            Button("整卷智能校色（彩负）…") { s.presentRollAutomation("smart_color") }
            Button("逐张估计整卷 Gamma…") { s.presentRollAutomation("gamma") }
            Divider()
            Button("整卷智能分组与批量 HDR 合成…") { s.presentHDRBatchSheet() }
            Button("生成整卷质检接触印相") { s.generateQCContactSheet() }
          }
          Spacer()
        }.padding(.horizontal, 16).padding(.top, 8).disabled(s.selected == nil || s.busy)
        ScrollViewReader { proxy in
          Form { developForm }.formStyle(.grouped)
            .onChange(of: s.developPanelJump) { _, _ in
              DispatchQueue.main.async {
                proxy.scrollTo("develop." + s.requestedDevelopPanel, anchor: .top)
              }
            }
        }
        ClassicActionBar()
      } else {
        Picker("排版面板", selection: bindings.sheetPane) {
          Text("胶卷与边字").tag("film")
          Text("布局与片头").tag("layout")
          Text("单张构图").tag("frame")
          Text("背景与层次").tag("background")
          Text("顶部信息").tag("header")
          Text("导出与项目").tag("export")
        }.labelsHidden().padding(.horizontal, 16).padding(.bottom, 8)
        Form { sheetForm }.formStyle(.grouped).disabled(s.busy)
      }
    }.controlSize(.small)
  }
  @ViewBuilder private var developForm: some View {
    if s.selectionTool == "crop" {
    DevelopPanel("裁剪与旋转", id: "crop") {
      HStack {
        Button("左转") { s.rotate(-90) }
        Button("右转") { s.rotate(90) }
        Button("水平翻转") { s.mirror("h") }
        Button("垂直翻转") { s.mirror("v") }
      }
      Picker("裁剪比例", selection: Binding(get: { s.cropAspect }, set: {
        s.cropAspect = $0
        s.updateCropAspect()
      })) {
        Text("自由").tag("free")
        ForEach(["3:2", "2:3", "4:3", "3:4", "1:1", "6:7", "7:6"], id: \.self) {
          Text($0).tag($0)
        }
      }
      Picker("自动裁剪模式", selection: bindings.cropBorderMode) {
        Text("自动判断（有/无黑边）").tag("auto")
        Text("有黑边（片夹 / 齿孔）").tag("dark_holder")
        Text("无黑边（纯亮片基）").tag("bright_base")
        Text("120 中画幅（双层去边）").tag("medium_120")
        Text("正冲反转片（暗片夹）").tag("positive_slide")
      }
      Button(s.selectionTool == "crop" ? "完成裁剪" : "编辑裁剪框") {
        s.selectionTool = s.selectionTool == "crop" ? "" : "crop"
      }
      Button("清除裁剪") { s.setParam("crop_rect", .null) }
      Button("重置裁剪边距") { s.setParam("crop_rect", .doubles([0.06, 0.06, 0.94, 0.94])) }
      number("level_angle", "微量旋转 · 度", -15...15, 0.05)
      HStack {
        Button("−0.1°") { s.setParam("level_angle", .number(max(-15, s.params["level_angle"].double - 0.1))) }
        Button("归零") { s.setParam("level_angle", .number(0)) }
        Button("+0.1°") { s.setParam("level_angle", .number(min(15, s.params["level_angle"].double + 0.1))) }
      }
    }
    }
    DevelopPanel("基本", id: "light") {
      stringPicker("白平衡", key: "wb", choices: [("smart", "智能灰边"), ("gray", "灰世界"), ("none", "关闭")])
      number("temp", "色温", -100...100, 1)
      number("tint", "色调", -100...100, 1)
      sampleButton("wb_rect", "框选中性灰")
      number("exposure", "曝光", -3...3, 0.05)
      number("contrast", "对比度", -0.5...0.6, 0.02)
      number("highlights", "高光", -100...100, 1)
      number("shadows", "阴影", -100...100, 1)
      number("whites", "白色", -100...100, 1)
      number("blacks", "黑色", -100...100, 1)
      number("filmic_rolloff", "电影高光滚降", 0...1, 0.05)
      number("vibrance", "鲜艳度", -100...100, 1)
      number("saturation", "饱和度", 0...2, 0.02)
    }
    DevelopPanel("色调曲线", id: "curves") {
      Picker("通道", selection: $curveChannel) {
        Text("RGB").tag("curve")
        Text("红").tag("curve_r")
        Text("绿").tag("curve_g")
        Text("蓝").tag("curve_b")
      }.pickerStyle(.segmented)
      CurveEditor(
        value: Binding(get: { s.params[curveChannel] }, set: { s.setParam(curveChannel, $0) }),
        channel: curveChannel
      ).frame(height: 240).help("点击添加控制点，拖动任意点（含黑白端点可左右拖动）；双击删除控制点或重置端点")
      Button("重置当前曲线") { s.setParam(curveChannel, .null) }
    }
    DevelopPanel("颜色混合 · HSL", id: "hsl") {
      HSLBandSelector(selection: $hslBand)
      number("hsl.\(hslBand).h", "色相", -100...100, 1)
      number("hsl.\(hslBand).s", "饱和度", -100...100, 1)
      number("hsl.\(hslBand).l", "明亮度", -100...100, 1)
      Button("重置全部 HSL") { s.setParam("hsl", .object([:])) }
    }
    DevelopPanel("细节", id: "detail") {
      number("sharpen", "锐化强度", 0...3, 0.05)
      number("sharpen_radius", "锐化半径", 0.5...5, 0.1)
      number("denoise", "色度降噪", 0...12, 1)
      number("luma_denoise", "明度降噪", 0...100, 1)
      Toggle("RAW 解码降噪", isOn: boolBinding("raw_denoise"))
    }
    DevelopPanel("效果", id: "effects") {
      number("vignette", "晕影", -100...100, 1)
    }
    DevelopPanel("胶片反转", id: "film") {
      Toggle("药膜面翻拍", isOn: Binding(get: { s.emulsionMirrored }, set: { s.setEmulsionMirrored($0) }))
        .toggleStyle(.checkbox)
        .help("校正药膜面翻拍的镜像方向；新照片默认开启。")
      Picker("类型", selection: Binding(get: { s.params["mode"].string }, set: { s.setFilmMode($0) })) {
        Text("彩色负片").tag("color")
        Text("黑白负片").tag("bw")
        Text("正片").tag("positive")
      }
      FilmGammaControls()
      number("gamma", "亮度 Gamma", 0.6...3, 0.05)
      number("black_pct", "黑点百分位", 0...3, 0.1)
      number("white_pct", "白点百分位", 97...100, 0.1)
      DisclosureGroup("片基与影调取样") {
      sampleButton("film_base_rect", "框选片基")
      sampleButton("shadow_rect", "框选暗部")
      sampleButton("highlight_rect", "框选亮部")
      if s.params["roll_dmin"] != .null {
        HStack {
          Text("已锁定整卷片基").font(.caption).foregroundStyle(.secondary)
          Spacer()
          Button("清除") { s.setParam("roll_dmin", .null) }
        }
      }
      }
      DisclosureGroup("物理色彩增强") {
      number("dye_unmix", "染料串扰解耦", 0...1, 0.05)
      number("auto_crossover", "去交叉偏色", 0...1, 0.05)
      }
      DisclosureGroup("Negadoctor 冲印") {
      Toggle("启用 Negadoctor", isOn: boolBinding("negadoctor"))
      if s.params["negadoctor"].bool {
        number("nd_gamma", "纸张反差", 1...8, 0.05)
        number("nd_exposure", "印相曝光", 0.1...4, 0.05)
        number("nd_dmax", "最大密度", 0.1...6, 0.01)
        number("nd_offset", "密度偏移", -1...1, 0.01)
        number("nd_black", "黑位", -0.5...0.5, 0.005)
        number("nd_softclip", "高光柔和度", 0...1, 0.01)
      }
    }
    }
    DevelopPanel("高级", id: "input") {
      Toggle("参考同卷已调照片", isOn: bindings.useRollReference)
      DisclosureGroup("参照匹配") {
      Button("选择参照成片…", action: s.pickReference)
      if !s.referenceName.isEmpty {
        Text(s.referenceName).font(.caption).foregroundStyle(.secondary)
        Toggle("启用参照匹配", isOn: boolBinding("use_match")).help("启用后替代部分基础影调调整")
        Button("清除参照", action: s.clearReference)
      }
      }
      Toggle("载入时重置调整", isOn: bindings.resetOnLoad)
      stringPicker("普通图片编码", key: "input_gamma", choices: [("srgb", "sRGB"), ("linear", "线性")])
      Toggle("关闭相机白平衡", isOn: boolBinding("no_camera_wb"))
      Toggle("关闭 EXIF 自动旋转", isOn: boolBinding("no_autorotate"))
    }
  }
  @ViewBuilder private var sheetForm: some View {
    if s.sheetPane == "film" {
      Section("胶卷资料库 · \(s.stocks.count) 款") {
        TextField("搜索品牌、型号或 ISO", text: bindings.stockSearch)
        Picker("型号", selection: Binding(get: { s.stockID }, set: { s.applyStock($0) })) {
          ForEach(
            s.stocks.filter {
              s.stockSearch.isEmpty
                || ($0["brand"].string + " " + $0["name"].string + " "
                  + String(Int($0["iso"].double))).localizedCaseInsensitiveContains(s.stockSearch)
                || $0["id"].string == s.stockID
            }, id: \.id
          ) { stock in Text(stock["name"].string).tag(stock["id"].string) }
        }
        Text(s.currentStock["brand"].string + " · " + s.currentStock["process"].string).font(
          .caption
        ).foregroundStyle(.secondary)
      }
    }
    if s.sheetPane == "frame" {
      frameForm
    } else {
      Section(
        s.sheetPane == "film"
          ? "边字与帧号"
          : s.sheetPane == "layout"
            ? "画格与片头"
            : s.sheetPane == "background" ? "背景与层次" : s.sheetPane == "header" ? "顶部信息" : "输出设置"
      ) {
        ForEach(s.fields.filter { $0.pane == s.sheetPane && visible($0.id) }) { field in
          if field.id == "background.sourceIndex" {
            Picker(
              "背景照片",
              selection: Binding(
                get: {
                  s.sheetConfig.at(field.id) == .string("custom")
                    ? "custom" : String(Int(s.sheetConfig.at(field.id).double))
                },
                set: {
                  s.setConfig(
                    field.id, $0 == "custom" ? .string("custom") : .number(Double($0) ?? 0))
                })
            ) {
              ForEach(s.sheetPhotos) { p in Text(p.name).tag(String(p.sheetID)) }
              if s.backgroundPath != nil { Text("自定义照片").tag("custom") }
            }
            Button("选择自定义背景照片…", action: s.importBackground).disabled(s.sheetJob.isEmpty)
          } else {
            SchemaControl(
              field: field,
              value: Binding(
                get: { s.sheetConfig.at(field.id) }, set: { s.setConfig(field.id, $0) }))
          }
        }
        if s.sheetPane == "layout" {
          Button("换一组漏光纹理") {
            s.setConfig("strip.leakSeed", .number(Double(Int.random(in: 1...99999))))
          }
        }
      }
    }
    if s.sheetPane == "film" {
      Section("资料依据") {
        Text(
          s.currentStock["edge_evidence"].string == "verified"
            ? "边字内容有资料依据；字形与颜色为可编辑复刻。" : "边字、字形与颜色为可编辑的近似复刻，可能随产地与年代变化。"
        ).font(.caption).foregroundStyle(.secondary)
        if !s.currentStock["notes"].string.isEmpty {
          Text(s.currentStock["notes"].string).font(.caption)
        }
        ForEach(s.currentStock["sources"].array, id: \.id) { source in
          if let u = URL(string: source["url"].string), ["http", "https"].contains(u.scheme ?? "") {
            Link(source["title"].string, destination: u).font(.caption)
          }
        }
      }
    }
    if s.sheetPane == "background" {
      Section("推荐配色") {
        HStack {
          ForEach(
            ["#d7d2c6|#65776d", "#eee3d0|#8d6346", "#e4dbe8|#4f5d77", "#f0eee8|#292e34"], id: \.self
          ) { pair in
            let colors = pair.split(separator: "|").map(String.init)
            Button {
              s.setConfig("background.mode", .string("gradient"))
              s.setConfig("background.color", .string(colors[0]))
              s.setConfig("background.color2", .string(colors[1]))
            } label: {
              RoundedRectangle(cornerRadius: 6).fill(
                LinearGradient(
                  colors: colors.map(Color.init(hex:)), startPoint: .topLeading,
                  endPoint: .bottomTrailing)
              ).frame(height: 28)
            }.buttonStyle(.plain)
          }
        }
      }
    }
    if s.sheetPane == "export" {
      Section("导出图片") {
        Picker("格式", selection: bindings.sheetFormat) {
          Text("PNG · 保留透明").tag("png")
          Text("JPEG · 分享").tag("jpg")
        }
        Text(s.outputDimensions).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
        Button("导出整卷图片…", action: s.exportSheet).buttonStyle(.borderedProminent).disabled(
          s.sheetSelection.isEmpty)
      }
      Section("可编辑项目") {
        Button("保存项目…", action: s.saveProject).disabled(s.sheetSelection.isEmpty).help("包含照片、背景和排版，可继续编辑")
        Button("打开项目…", action: s.chooseProject)
        if s.draftAvailable { Button("恢复上次草稿", action: s.restoreDraft) }
      }
      Section("版式预设") {
        Picker("已存版式", selection: Binding(get: { s.selectedLayout }, set: { s.applyLayout($0) })) {
          Text("选择版式").tag("")
          ForEach(s.layoutNames, id: \.self) { Text($0).tag($0) }
        }
        Button("保存当前版式…") { s.askName("layout") }
        Button("删除版式", role: .destructive, action: s.deleteLayout).disabled(
          s.selectedLayout.isEmpty)
      }
    }
  }
  @ViewBuilder private var frameForm: some View {
    if let p = s.activePhoto {
      Section(p.name) {
        HStack {
          Button("上一张") {
            if let i = s.sheetPhotos.firstIndex(of: p), i > 0 {
              s.activateFrame(s.sheetPhotos[i - 1].sheetID)
            }
          }
          Button("下一张") {
            if let i = s.sheetPhotos.firstIndex(of: p), i + 1 < s.sheetPhotos.count {
              s.activateFrame(s.sheetPhotos[i + 1].sheetID)
            }
          }
        }
        Button("查看单张构图") { s.activateFrame(p.sheetID) }
        HStack {
          Button("左转") { s.rotateFrame(-90) }
          Button("右转") { s.rotateFrame(90) }
          Button("前移") { s.moveFrame(-1) }
          Button("后移") { s.moveFrame(1) }
        }
        TextField(
          "单帧标签",
          text: Binding(
            get: { s.frameValue("label").string }, set: { s.setFrame("label", .string($0)) }))
        Picker(
          "填充",
          selection: Binding(
            get: { s.frameValue("fit", fallback: s.sheetConfig.at("strip.fit")).string },
            set: { s.setFrame("fit", .string($0)) })
        ) {
          Text("完整显示").tag("contain")
          Text("铺满窗口").tag("cover")
        }
        NumericControl(title: "放大", value: frameBinding("crop.scale", 1), range: 1...8, step: 0.05)
        NumericControl(title: "水平中心", value: frameBinding("crop.x", 0.5), range: 0...1, step: 0.01)
        NumericControl(title: "垂直中心", value: frameBinding("crop.y", 0.5), range: 0...1, step: 0.01)
        Toggle("三分构图线", isOn: bindings.frameGrid)
        Button("重置构图", action: s.resetFrame)
        Button(s.sheetSelection.contains(p.sheetID) ? "移出排版" : "加入排版") { s.toggleFrame(p.sheetID) }
      }
    } else {
      Text("选择一张照片").foregroundStyle(.secondary)
    }
  }
  private func frameBinding(_ key: String, _ fallback: Double) -> Binding<Double> {
    Binding(
      get: { s.frameValue(key, fallback: .number(fallback)).double },
      set: { s.setFrame(key, .number($0)) })
  }
  private func visible(_ key: String) -> Bool {
    let c = s.sheetConfig
    if key == "strip.leaderCount" {
      return c.at("strip.leader").bool && c.at("strip.leaderMode").string == "manual"
    }
    if ["strip.leaderMode", "strip.leaderShape"].contains(key) { return c.at("strip.leader").bool }
    if ["strip.sprocketStyle", "strip.sprocketRim"].contains(key) {
      return c.at("strip.sprockets").bool
    }
    if key.hasPrefix("background.") {
      let mode = c.at("background.mode").string
      if ["background.sourceIndex", "background.blur", "background.brightness"].contains(key) {
        return mode == "blur"
      }
      if key == "background.color" { return ["solid", "gradient"].contains(mode) }
      if ["background.color2", "background.angle"].contains(key) { return mode == "gradient" }
    }
    return true
  }
  private func number(_ key: String, _ title: String, _ range: ClosedRange<Double>, _ step: Double)
    -> some View
  {
    NumericControl(
      title: title,
      value: Binding(get: { s.params.at(key).double }, set: { s.setParam(key, .number($0)) }),
      range: range, step: step)
  }
  private func boolBinding(_ key: String) -> Binding<Bool> {
    Binding(get: { s.params.at(key).bool }, set: { s.setParam(key, .bool($0)) })
  }
  private func stringPicker(_ title: String, key: String, choices: [(String, String)]) -> some View
  {
    Picker(
      title,
      selection: Binding(get: { s.params[key].string }, set: { s.setParam(key, .string($0)) })
    ) { ForEach(choices, id: \.0) { Text($0.1).tag($0.0) } }
  }
  private func sampleButton(_ key: String, _ title: String) -> some View {
    HStack {
      Button(s.selectionTool == key ? "取消取样" : title) {
        s.selectionTool = s.selectionTool == key ? "" : key
      }
      Spacer()
      if s.params[key] != .null { Button("清除") { s.setParam(key, .null) } }
    }
  }
}

struct NumericControl: View {
  @Environment(\.compactDevelopControls) private var compact
  @Environment(WorkbenchState.self) private var state
  let title: String
  @Binding var value: Double
  let range: ClosedRange<Double>
  var step = 1.0
  var body: some View {
    if compact {
      ViewThatFits(in: .horizontal) {
        HStack(spacing: 8) {
          Text(title).fixedSize().frame(minWidth: 56, alignment: .leading)
          slider.frame(minWidth: 100)
          valueField.frame(width: 52)
        }.frame(minHeight: 28)
        stacked
      }
    } else {
      stacked.padding(.vertical, 3)
    }
  }
  private var stacked: some View {
    VStack(spacing: compact ? 2 : 6) {
      HStack {
        Text(title)
        Spacer()
        valueField.frame(width: 64)
      }
      slider
    }
  }
  private var slider: some View {
    Slider(value: $value, in: range, step: step, onEditingChanged: { editing in
      state.adjustmentGesture = editing
      if !editing && state.pendingAutoBefore != nil { state.commitAutoSync() }
    }).labelsHidden().accessibilityLabel(title)
  }
  private var valueField: some View {
    TextField(
          title,
          value: Binding(
            get: { value },
            set: {
              value = min(
                range.upperBound, max(range.lowerBound, $0.isFinite ? $0 : range.lowerBound))
            }), format: .number.precision(.fractionLength(step >= 1 ? 0 : 2))
        ).labelsHidden().multilineTextAlignment(.trailing).textFieldStyle(.plain).font(
          .system(.caption, design: .monospaced)
        ).accessibilityLabel(title + "数值")
  }
}
struct SchemaControl: View {
  let field: ControlField
  @Binding var value: J
  var body: some View {
    switch field.kind {
    case "checkbox":
      Toggle(field.title, isOn: Binding(get: { value.bool }, set: { value = .bool($0) }))
    case "range", "number":
      NumericControl(
        title: field.title, value: Binding(get: { value.double }, set: { value = .number($0) }),
        range: field.value["min"]
          .double...max(field.value["min"].double, field.value["max"].double),
        step: field.value["step"].double)
    case "color":
      RecommendedColor(field: field, value: $value)
    case "select":
      Picker(
        field.title,
        selection: Binding(
          get: {
            field.value["boolean"].bool
              ? (value.bool ? "true" : "false")
              : (field.id == "width" ? String(Int(value.double)) : value.string)
          },
          set: {
            value =
              field.value["boolean"].bool
              ? .bool($0 == "true")
              : field.id == "width" ? .number(Double($0) ?? 4800) : .string($0)
          })
      ) {
        ForEach(field.value["options"].array, id: \.id) { o in
          Text(o["label"].string).tag(o["value"].string)
        }
      }
    default:
      TextField(
        field.title,
        text: Binding(get: { value.string }, set: { value = .string(String($0.prefix(220))) }),
        axis: field.id == "header.notes" ? .vertical : .horizontal)
    }
  }
}
