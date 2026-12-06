import AppKit
import SwiftUI

/// One read-only panel: overview, work board (with the main-body filter), PR pipeline, automations and cost.
struct StatsPopoverView: View {
    let store: SnapshotStore
    var tablePreferences: UserDefaults? = .standard
    @State var costBrowser = CostBrowserState()
    var sourceNotice: String? = nil

    @State private var diagnosticsExpanded = false
    /// Survives refreshes: the section is rebuilt from each new snapshot.
    @State private var automationDisclosure = AutomationDisclosure()
    /// 「在办」的全部／主身筛选；头部入口把它切到主身并滚到在办。
    @State private var boardFilter: WorkBoardFilter = .all
    @State private var boardJump = 0

    private var model: TriageViewModel {
        TriageViewModel(snapshot: store.snapshot, presentation: store.presentation)
    }

    private var relay: RelayViewModel {
        RelayViewModel(metrics: SnapshotMetrics(store.snapshot), hasSnapshot: store.snapshot != nil, at: store.presentationTime)
    }

    private var platform: OikosPlatformViewModel {
        OikosPlatformViewModel(snapshot: store.snapshot, now: store.presentationTime)
    }

    private var harness: HarnessViewModel {
        HarnessViewModel(metrics: SnapshotMetrics(store.snapshot), hasSnapshot: store.snapshot != nil)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
                .padding(.horizontal, 14)
                .padding(.top, 12)
                .padding(.bottom, 10)
            Divider()
            if let sourceNotice {
                Text(sourceNotice + " · 独立查看，不写生产数据")
                    .font(.caption).foregroundStyle(.secondary)
                    .padding(.horizontal, 14).padding(.vertical, 6)
                    .accessibilityIdentifier("snapshot-source-notice")
            }
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        if let failure = PanelStatusText.refreshFailure(store.transportState) {
                            Text(failure).font(.caption).foregroundStyle(.orange)
                                .accessibilityIdentifier("snapshot-refresh-failure")
                        }
                        dashboardSection
                    }
                    .padding(14)
                }
                .onChange(of: boardJump) { _, _ in
                    withAnimation { proxy.scrollTo(WorkBoardSection.scrollID, anchor: .top) }
                }
            }
            Divider()
            footer
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
        }
        // Keep the original menu-bar footprint. Columns scroll inside their
        // own viewport; their total width must never enlarge the popover.
        .frame(width: 420, height: 580)
        .background(Color(nsColor: .windowBackgroundColor))
        .disclosureGroupStyle(StatsDisclosureStyle())
        .multilineTextAlignment(.leading)
        .textSelection(.enabled)
        // Read one published snapshot on open; never reprice or start business jobs.
        .task {
            await store.refresh()
        }
    }

    // MARK: 头部

    private var header: some View {
        HStack(spacing: 8) {
            Text("PULSE").font(.headline)
            LampDot(lamp: model.statusLamp, size: 7)
            if let statusText = model.statusText {
                Text(statusText).font(.caption).foregroundStyle(.secondary).lineLimit(1).help(statusText)
            }
            Spacer(minLength: 4)
            if model.hasSnapshot {
                let board = self.board
                Button {
                    boardFilter = .main; boardJump += 1
                } label: {
                    Text(board.mainEntryText).font(.caption.monospacedDigit())
                        .foregroundStyle(board.mainEntryNeedsAttention ? Color.orange : Color.secondary)
                }
                .buttonStyle(.plain).fixedSize()
                .help("主身 = 在办里带主身标签的 WI；请求 = 计入菜单栏 WI 数、但不属于主身 WI 的人工请求。点开在办的主身筛选")
                .accessibilityLabel(board.mainEntryText + "，点开主身筛选")
                .automationAnchor("header-main-body-entry")
            }
            Text(model.hasSnapshot ? StatsFormat.age(model.generatedAt, now: store.presentationTime) : "待更新")
                .font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                .help("快照更新于 " + StatsFormat.clockBeijing(model.generatedAt) + "（北京）")
        }
    }

    private var snapshotCurrent: Bool {
        guard let snapshot = store.snapshot else { return false }
        return snapshot.generatedAt <= store.presentationTime && store.presentationTime < snapshot.expiresAt
    }

    // MARK: 自动任务

    private var automationSection: some View {
        AutomationTasksSection(model: AutomationTasksViewModel(
            metrics: SnapshotMetrics(store.snapshot), now: store.presentationTime),
            disclosure: $automationDisclosure)
    }

    // MARK: 在办

    /// 标题入口与看板读同一个模型：主身数就是点进去看到的主身行，独立请求逐条列在主身筛选里。
    private var board: WorkBoardViewModel {
        WorkBoardViewModel(metrics: SnapshotMetrics(store.snapshot), actAlerts: model.act,
            actTotal: model.hasSnapshot ? model.actCount : nil,
            requestSourceCurrent: store.snapshot?.capabilities.first(where: { $0.id == "notify.action_package" })?.freshness.state == .fresh)
    }

    private var workBoardSection: some View {
        WorkBoardSection(
            model: board,
            current: snapshotCurrent, verified: model.authority.lamp == .green, filter: $boardFilter)
            .id(WorkBoardSection.scrollID)
    }

    // MARK: 产线

    /// 在途 PR 与成本期间无关：不读 CostBrowser 的今日／本周／本月。
    private var pipelineSection: some View {
        PipelineSection(model: PipelineViewModel(metrics: SnapshotMetrics(store.snapshot), now: store.presentationTime,
                                                 snapshotCurrent: snapshotCurrent))
            .id(PipelineSection.scrollID)
    }

    // MARK: 仪表盘与成本

    private var dashboardSection: some View {
        CostDashboardView(document: store.costDashboard, now: store.presentationTime, refresh: store.costRefresh,
            tablePreferences: tablePreferences, platform: platform,
            statusContext: DashboardStatusContext(authority: model.authority, relay: relay,
                harness: harness, health: store.presentation.runtimeHealth,
                incidents: store.snapshot?.incidents ?? [], observedAt: store.snapshot?.generatedAt,
                runtimeObservations: DashboardStatusContext.runtimeObservations(in: store.snapshot)),
            browser: costBrowser, onOpenDetails: { costBrowser.openDetails(store: store, preferences: tablePreferences) },
            // Panel order: 仪表盘 → 产出与成本 → 在办 → 产线 → 自动任务. 主身 WI 并入在办，不另设卡片。
            trailing: AnyView(VStack(alignment: .leading, spacing: 12) {
                workBoardSection
                pipelineSection
                automationSection
            }))
    }

    // MARK: 页脚

    private var footer: some View {
        HStack(spacing: 12) {
            Button { diagnosticsExpanded.toggle() } label: {
                Label("数据说明", systemImage: "info.circle")
            }
            .buttonStyle(.plain).font(.caption).foregroundStyle(.secondary)
            .popover(isPresented: $diagnosticsExpanded, arrowEdge: .bottom) {
                ScrollView {
                    VStack(alignment: .leading, spacing: 10) {
                        Text("数据与覆盖").font(.headline)
                        StatsDetailRow("快照时间", StatsFormat.clockBeijing(model.generatedAt) + "（北京）")
                        Text(PanelStatusText.describe(store.transportState))
                        Text("监控范围：" + (store.presentation.coverage == .full ? "已声明范围完整" : store.presentation.coverage == .partial ? "部分覆盖" : "完整范围尚未核验"))
                        if model.hasSnapshot { Text(model.capabilityFooter) }
                        Text("能力接入分类不等于本轮业务均已验证；各卡片保留自己的数据范围与原始时间。")
                        if let producer = model.producerName { StatsDetailRow("生产者", producer) }
                        Text(model.authority.detail)
                    }.font(.caption).frame(maxWidth: .infinity, alignment: .leading)
                        .multilineTextAlignment(.leading).padding(14)
                }.frame(width: 340, height: 250)
            }
            Spacer()
            if case .loading = store.transportState {
                ProgressView().controlSize(.mini)
            }
            Button("刷新") { Task { await store.refresh() } }
                .buttonStyle(.plain).font(.caption).keyboardShortcut("r")
            Button("退出") { NSApplication.shared.terminate(nil) }
                .buttonStyle(.plain).font(.caption).foregroundStyle(.secondary)
        }
    }

    // MARK: 零件

    private func sectionHeader(lamp: StatusLamp, title: String, count: String?, hint: String) -> some View {
        StatsSectionHeading(lamp: lamp, title: title, count: count, hint: hint)
    }

    private func emptyLine(_ text: String) -> some View {
        Text(text)
            .font(.caption)
            .foregroundStyle(.secondary)
            .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// One reducer-backed incident. Kept deliberately shorter than an alert card:
/// it names current impact, last update and the next diagnostic action, while
/// event chronology stays in the alert pool instead of being repeated here.
struct OpenIncidentCard: View {
    let incident: Incident

    private var accentColor: Color {
        switch incident.severity {
        case .critical: .red
        case .warning, .info: .orange
        }
    }

    var body: some View {
        HStack(alignment: .top, spacing: 0) {
            Rectangle()
                .fill(accentColor)
                .frame(width: 3)
            VStack(alignment: .leading, spacing: 4) {
                Text(incident.title)
                    .font(.callout.weight(.semibold))
                    .fixedSize(horizontal: false, vertical: true)
                Text("影响：\(incident.impact)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Text("最近更新：\(StatsFormat.clockBeijing(incident.updatedAt))（北京时间）")
                    .font(.caption2)
                    .foregroundStyle(.tertiary)
                Text("建议：\(incident.suggestedAction)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 9)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 7))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(
            "\(incident.title)，影响 \(incident.impact)，最近更新"
                + " \(StatsFormat.clockBeijing(incident.updatedAt)) 北京时间，"
                + "建议 \(incident.suggestedAction)"
        )
    }
}

private struct OikosNodeRow: View {
    let node: OikosNode
    var isCurrent = true
    private func percent(_ value: Int?) -> String { value.map { "\($0)%" } ?? "未知" }
    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 6) {
                Text(node.label).font(.caption).fontWeight(.medium)
                Spacer(minLength: 4)
                Text("磁盘 \(percent(node.disk))").font(.caption).monospacedDigit()
                Text(isCurrent ? node.statusText : "历史读数").font(.caption2)
                    .foregroundStyle(!isCurrent ? Color.secondary : node.status == "incident" ? Color.red : ["ok", "unknown"].contains(node.status) ? Color.secondary : Color.orange)
            }
            Text("内存余 \(percent(node.memory)) · swap \(percent(node.swap)) · \(node.writable == "ok" ? "可写" : node.writable == "failed" ? "写入失败" : "可写性未知") · inode \(percent(node.inode))")
                .font(.caption2).foregroundStyle(.secondary).monospacedDigit()
            if node.runnerExpected != "n/a" {
                Text("Runner \(["active":"运行中", "inactive":"未运行", "failed":"运行失败"][node.runner] ?? "待核验") · 预期 \(["inactive":"按安排停用", "active":"运行"][node.runnerExpected] ?? "待核验")")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            if !node.reason.isEmpty {
                Text(node.reason).font(.caption2).foregroundStyle(.secondary)
            }
            if node.status == "incident" {
                Text(node.deliveryText).font(.caption2).foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 5)
        .accessibilityElement(children: .combine)
    }
}


struct OikosOverview: View {
    let model: OikosPlatformViewModel?
    @State private var expanded: Bool
    private let externalExpansion: Binding<Bool>?
    init(model: OikosPlatformViewModel?, initiallyExpanded: Bool = false, expansion: Binding<Bool>? = nil) {
        self.model = model
        self.externalExpansion = expansion
        _expanded = State(initialValue: initiallyExpanded)
    }
    private var expansion: Binding<Bool> { externalExpansion ?? $expanded }
    private var summary: String {
        guard let model else { return "无法确认" }
        guard model.available else { return model.evidence == .expired ? "数据待更新" : "无法确认" }
        if model.confirmedCount > 0 { return "有资源异常" }
        if model.unknownCount > 0 { return "部分资源读不到" }
        return model.lamp == .amber ? "容量需关注" : "资源正常"
    }
    var body: some View {
        DisclosureGroup(isExpanded: expansion) {
            VStack(alignment: .leading, spacing: 5) {
                Text(model?.reason ?? "尚未取得 Oikos 资源采样").font(.caption2).foregroundStyle(.secondary)
                if let model {
                    ForEach(model.nodes) { OikosNodeRow(node: $0, isCurrent: model.available) }
                    if let at = model.observedAt {
                        Text("采样 \(StatsFormat.clockBeijing(at))（北京）")
                            .font(.caption2).foregroundStyle(.secondary)
                    }
                }
            }.frame(maxWidth: .infinity, alignment: .leading).multilineTextAlignment(.leading)
                .automationAnchor("oikos-resource-details")
        } label: {
            HStack(spacing: 6) {
                LampDot(lamp: model?.lamp ?? .gray, size: 7)
                Text("Oikos 平台概览")
                Spacer(minLength: 8)
                Text(summary).foregroundStyle(.secondary)
            }
        }.font(.caption).disclosureGroupStyle(StatsDisclosureStyle()).automationAnchor("oikos-overview")
    }
}

/// Which automation groups and rows the reader opened. Held by the popover so a
/// refresh, which rebuilds the section from new rows, keeps the reader's place.
struct AutomationDisclosure: Equatable {
    var expandedTasks: Set<String> = []
    /// Purpose groups start folded; only the ones the reader opened are kept.
    var expandedGroups: Set<String> = []
}

/// 「自动任务」: folded purpose groups that name their own problems, then four
/// columns and two lines per row (node over task name). Colour carries only the
/// actual run result; rows that do not run are gray and sit in「未激活」.
struct AutomationTasksSection: View {
    let model: AutomationTasksViewModel
    private let external: Binding<AutomationDisclosure>?
    @State private var local: AutomationDisclosure
    init(model: AutomationTasksViewModel, disclosure: Binding<AutomationDisclosure>) {
        self.model = model; external = disclosure
        _local = State(initialValue: disclosure.wrappedValue)
    }
    init(model: AutomationTasksViewModel, initiallyExpanded: Set<String> = [], expandedGroups: Set<String> = []) {
        self.model = model; external = nil
        _local = State(initialValue: AutomationDisclosure(expandedTasks: initiallyExpanded, expandedGroups: expandedGroups))
    }
    /// The section reads its own state, seeded from the popover's copy and written back on
    /// every change, so a section rebuilt for a new snapshot reopens what the reader opened.
    private var state: Binding<AutomationDisclosure> { $local }
    static let planWidth: CGFloat = 64, recentWidth: CGFloat = 50, statusWidth: CGFloat = 86
    static func textColor(_ lamp: StatusLamp) -> Color {
        switch lamp {
        case .green: return .green
        case .red: return .red
        case .amber: return .orange
        case .gray: return .secondary
        }
    }
    private func taskBinding(_ id: String) -> Binding<Bool> {
        Binding(get: { state.wrappedValue.expandedTasks.contains(id) },
                set: { open in if open { state.wrappedValue.expandedTasks.insert(id) } else { state.wrappedValue.expandedTasks.remove(id) } })
    }
    private func groupBinding(_ id: String) -> Binding<Bool> {
        Binding(get: { state.wrappedValue.expandedGroups.contains(id) },
                set: { open in if open { state.wrappedValue.expandedGroups.insert(id) } else { state.wrappedValue.expandedGroups.remove(id) } })
    }
    /// Summary pieces joined by「 · 」, each in its own colour.
    static func line(_ parts: [AutomationSummaryPart], plain: Color = .secondary) -> Text {
        parts.enumerated().reduce(Text("")) { text, part in
            text + Text(part.offset == 0 ? "" : " · ").foregroundStyle(.secondary)
                + Text(part.element.text).foregroundStyle(part.element.lamp.map(textColor) ?? plain)
        }
    }
    private func columns<A: View, B: View, C: View, D: View>(_ task: A, _ plan: B, _ recent: C, _ status: D) -> some View {
        HStack(alignment: .top, spacing: 6) {
            task.frame(maxWidth: .infinity, alignment: .leading)
            plan.frame(width: Self.planWidth, alignment: .leading)
            recent.frame(width: Self.recentWidth, alignment: .leading)
            status.frame(width: Self.statusWidth, alignment: .leading)
        }
    }
    private func twoLines(_ upper: String, _ lower: String, upperIsSmall: Bool) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(upper).font(upperIsSmall ? .caption2 : .caption).foregroundStyle(upperIsSmall ? Color.secondary : Color.primary)
                .lineLimit(1).truncationMode(.middle)
            Text(lower).font(upperIsSmall ? .caption : .caption2).foregroundStyle(upperIsSmall ? Color.primary : Color.secondary)
                .lineLimit(upperIsSmall ? 2 : 1).fixedSize(horizontal: false, vertical: true)
        }.help(upper + " " + lower)
    }
    private func row(_ task: AutomationTaskRow) -> some View {
        DisclosureGroup(isExpanded: taskBinding(task.id)) {
            VStack(alignment: .leading, spacing: 5) {
                // Only what the row does not already show.
                StatsDetailRow("负责人", task.owner + " · " + task.nodeLine)
                if !task.expectation.isEmpty { StatsDetailRow("应交付", task.expectation) }
                if !task.reason.isEmpty { Text(task.reason).foregroundStyle(Self.textColor(task.lamp)) }
                if !task.originTitle.isEmpty { StatsDetailRow("原属", task.originTitle) }
                if let at = task.nextAt {
                    StatsDetailRow("下次计划", StatsFormat.clockBeijing(at) + "（北京）")
                }
                if !task.progress.isEmpty { Text(task.progress) }
                DisclosureGroup("执行依据") {
                    Text(task.reference).font(.caption2).textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }.font(.caption2).foregroundStyle(.secondary).padding(.vertical, 5)
                .frame(maxWidth: .infinity, alignment: .leading)
                .automationAnchor("automation-detail-" + task.id)
                // Nested in a purpose group, the style's own inset is not applied a second time.
                .padding(.leading, 16)
        } label: {
            let recent = task.lastResultLines
            columns(twoLines(task.nodeLine, task.title, upperIsSmall: true),
                    twoLines(task.planHead, task.planSub, upperIsSmall: false),
                    twoLines(recent.0, recent.1, upperIsSmall: false),
                    HStack(alignment: .firstTextBaseline, spacing: 4) {
                        Circle().fill(task.lamp.color).frame(width: 6, height: 6)
                        Text(task.status).font(.caption).foregroundStyle(Self.textColor(task.lamp))
                            .lineLimit(3).fixedSize(horizontal: false, vertical: true)
                    })
                .accessibilityElement(children: .combine)
                .accessibilityLabel(task.title + "：" + task.status)
        }.font(.caption).automationAnchor("automation-row-" + task.id)
    }
    var body: some View {
        StatsCard {
            StatsSectionHeading(lamp: .gray, title: "自动任务",
                count: model.tasks.isEmpty ? nil : model.count,
                hint: "按用途分组，没在运行的归「未激活」；颜色只表达本期实际运行结果。"
                    + "未到时间：本轮计划时点还没到，不代表已完成。本轮跳过（有据）：本轮符合任务预先声明的静默条件。"
                    + "已执行 · 未核验：程序正常结束，没有可验证的业务结果检查。"
                    + "暂停待恢复：任务停用或未部署。未获许可：任务已启用但没有执行许可，调度器到点拦下。")
            if model.tasks.isEmpty {
                Text("任务数据待更新").font(.caption).foregroundStyle(.orange)
            } else {
                VStack(alignment: .leading, spacing: 2) {
                    Self.line(model.parts, plain: .primary).font(.caption)
                    Text(model.sourceLine).font(.caption2).foregroundStyle(.secondary)
                }.automationAnchor("automation-summary")
                if model.groups.contains(where: { state.wrappedValue.expandedGroups.contains($0.id) }) {
                    columns(Text("任务"), Text("执行计划"), Text("最近结果"), Text("本期状态"))
                        .font(.caption2).foregroundStyle(.secondary).padding(.leading, 32)
                        .accessibilityHidden(true).automationAnchor("automation-columns")
                }
            }
            ForEach(model.groups) { group in
                DisclosureGroup(isExpanded: groupBinding(group.id)) {
                    ForEach(group.tasks) { task in row(task) }
                } label: {
                    HStack(alignment: .firstTextBaseline) {
                        Text(group.title).font(.caption.weight(.semibold)).fixedSize()
                        Spacer(minLength: 6)
                        HStack(alignment: .firstTextBaseline, spacing: 4) {
                            Circle().fill(group.lamp.color).frame(width: 6, height: 6)
                            // Every named task stays readable: the summary wraps, it is never cut.
                            Self.line(group.parts).font(.caption2).multilineTextAlignment(.trailing)
                                .fixedSize(horizontal: false, vertical: true)
                        }.help(group.summary)
                    }.accessibilityElement(children: .combine).accessibilityLabel(group.title + "：" + group.summary)
                }.automationAnchor("automation-group-" + group.id)
            }
        }.disclosureGroupStyle(StatsDisclosureStyle()).automationAnchor("automation-section")
            .onChange(of: local) { _, value in external?.wrappedValue = value }
    }
}

/// 「在办」：在办 WI 与协作合同，按“下一步该谁动”分到各 Agent 名下。
/// 折叠行只给件数与卡住摘要；展开后一件一行；再点一行才显示核对凭据。
/// 「主身」筛选只列带主身标签（需大鸟本人参与）的 WI，按 Agent 直接展开。
struct WorkBoardSection: View {
    static let scrollID = "work-board"
    let model: WorkBoardViewModel
    /// 快照仍在有效期内。
    var current = true
    /// 账本跨端一致性已核验。
    var verified = true
    @Binding var filter: WorkBoardFilter
    @State private var expandedGroups: Set<String>
    @State private var expandedEntries: Set<String>
    init(model: WorkBoardViewModel, current: Bool = true, verified: Bool = true,
         filter: Binding<WorkBoardFilter> = .constant(.all),
         initiallyExpanded: Set<String> = [], initiallyExpandedEntries: Set<String> = []) {
        self.model = model; self.current = current; self.verified = verified
        _filter = filter
        _expandedGroups = State(initialValue: initiallyExpanded)
        _expandedEntries = State(initialValue: initiallyExpandedEntries)
    }
    private func binding(_ set: Binding<Set<String>>, _ id: String) -> Binding<Bool> {
        Binding(get: { set.wrappedValue.contains(id) },
                set: { open in if open { set.wrappedValue.insert(id) } else { set.wrappedValue.remove(id) } })
    }
    private var lamp: StatusLamp {
        guard model.groups != nil, current else { return .gray }
        return model.stuckCount > 0 ? .amber : .green
    }
    private func groupLabel(_ group: WorkBoardGroup) -> some View {
        let spoken = group.title + "，" + [group.countText, group.summary].compactMap { $0 }.joined(separator: "，")
        return HStack(alignment: .firstTextBaseline, spacing: 6) {
            Text(group.title).font(.caption.weight(.medium)).lineLimit(1)
                .fixedSize(horizontal: true, vertical: false)
            if let count = group.countText {
                Text(count).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    .fixedSize(horizontal: true, vertical: false)
            }
            Text(group.summary).font(.caption2)
                .foregroundStyle(group.stuck ? Color.orange : Color.secondary).lineLimit(1)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, group.stuck ? 3 : 0)
        .background(group.stuck ? Color.orange.opacity(0.12) : Color.clear, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(spoken + (group.stuck ? "，有卡住项" : ""))
    }
    private func filterButton(_ value: WorkBoardFilter, _ title: String) -> some View {
        let selected = filter == value
        return Button { filter = value } label: {
            Text(title).font(.caption2.monospacedDigit())
                .foregroundStyle(selected ? Color.primary : Color.secondary)
                .padding(.horizontal, 6).padding(.vertical, 2)
                .background(selected ? Color.secondary.opacity(0.18) : Color.clear, in: RoundedRectangle(cornerRadius: 4))
        }
        .buttonStyle(.plain).fixedSize()
        .accessibilityAddTraits(selected ? .isSelected : [])
        .automationAnchor("work-board-filter-" + value.rawValue)
    }
    @ViewBuilder private var filterBar: some View {
        HStack(spacing: 4) {
            filterButton(.all, "全部 \(model.wiTotal)")
            filterButton(.main, "主身 " + (model.verifiedMainTotal.map(String.init) ?? "待核验")
                + model.requestSuffix)
            Spacer(minLength: 0)
        }
    }
    @ViewBuilder private var mainBody: some View {
        Text("「主身」= 需你本人参与，沿用 WI 的现有标签；合同的“主会话”是投递路由，不在此列。")
            .font(.caption2).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        if let groups = model.mainGroups {
            if groups.isEmpty {
                Text("当前没有带主身标签的在办 WI").font(.caption).foregroundStyle(.secondary)
            }
            ForEach(groups) { group in
                VStack(alignment: .leading, spacing: 4) {
                    groupLabel(group)
                    ForEach(group.entries) { entry in
                        WorkBoardLine(entry: entry, expanded: binding($expandedEntries, entry.id))
                    }
                }.font(.caption).automationAnchor("work-board-group-" + group.id)
            }
        } else {
            Text("看板没有提供主身计数，暂不能筛选；请看全部").font(.caption).foregroundStyle(.orange)
        }
        requestList
    }
    /// 计入菜单 WI 数、但不属于任何主身 WI 的人工请求：一条一行，点开看原文。
    @ViewBuilder private var requestList: some View {
        if let notice = model.unreadNotice {
            Text(notice).font(.caption).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                .automationAnchor("work-board-request-unread")
        }
        if let notice = model.mismatchNotice {
            Text(notice).font(.caption).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                .automationAnchor("work-board-request-mismatch")
        }
        if !model.requests.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                Text("另有 \(model.requests.count) 件请求要你决定（不属于主身 WI，计入菜单栏 WI 数）")
                    .font(.caption.weight(.medium)).fixedSize(horizontal: false, vertical: true)
                ForEach(model.requests) { request in
                    WorkBoardRequestLine(request: request, expanded: binding($expandedEntries, "request:" + request.id))
                }
            }.font(.caption).automationAnchor("work-board-requests")
        }
    }
    var body: some View {
        StatsCard {
            StatsSectionHeading(lamp: lamp, title: "在办", count: model.countText,
                hint: "橙色 = 卡住：合同待接超 6 小时或过了期限、已交回或已完成但发起方未处理、WI 超 7 天没推进、草案超 3 天")
            if let groups = model.groups {
                filterBar
                if !current {
                    Text("以下为上次记录，当前状态待核验").font(.caption).foregroundStyle(.orange)
                } else if !verified {
                    Text("已读取当前账本，跨端一致性待核验").font(.caption).foregroundStyle(.secondary)
                }
                if filter == .main {
                    mainBody
                } else {
                    Text("按“下一步该谁动”分组；橙色 = 卡住").font(.caption2).foregroundStyle(.secondary)
                    if !model.contractsAvailable {
                        Text("协作合同来源暂不可用，以下只列 WI").font(.caption).foregroundStyle(.orange)
                    }
                    if groups.isEmpty {
                        Text("当前没有在办的 WI 或合同").font(.caption).foregroundStyle(.secondary)
                    }
                    ForEach(groups) { group in
                        DisclosureGroup(isExpanded: binding($expandedGroups, group.id)) {
                            VStack(alignment: .leading, spacing: 4) {
                                ForEach(group.entries) { entry in
                                    WorkBoardLine(entry: entry, expanded: binding($expandedEntries, entry.id))
                                }
                            }
                        } label: { groupLabel(group) }
                        .font(.caption).automationAnchor("work-board-group-" + group.id)
                    }
                }
            } else {
                Text(current ? "读不到在办看板，说不好有多少" : "以下为上次记录，看板数据不完整")
                    .font(.caption).foregroundStyle(.secondary)
                requestList
            }
        }.disclosureGroupStyle(StatsDisclosureStyle()).automationAnchor("work-board-section")
    }
}

/// 一件独立人工请求一行；点开显示请求原文（多行）、关联 WI 与时间。
struct WorkBoardRequestLine: View {
    let request: TriagedAlert
    @Binding var expanded: Bool
    var body: some View {
        DisclosureGroup(isExpanded: $expanded) {
            VStack(alignment: .leading, spacing: 3) {
                Text(request.originalText).fixedSize(horizontal: false, vertical: true)
                    .automationAnchor("work-board-request-original-" + request.id)
                StatsDetailRow("关联 WI", request.relatedWorkItemText)
                    .automationAnchor("work-board-request-wi-" + request.id)
                StatsDetailRow("类型", request.title)
                if let meta = request.meta { Text(meta).fixedSize(horizontal: false, vertical: true) }
                StatsDetailRow("时间", StatsFormat.clockBeijing(request.occurredAt) + "（北京）")
            }.font(.caption2).foregroundStyle(.secondary).padding(.vertical, 2)
                .frame(maxWidth: .infinity, alignment: .leading)
                .automationAnchor("work-board-request-detail-" + request.id)
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: 4) {
                Text("请求").font(.system(size: 10, weight: .medium)).foregroundStyle(.orange)
                    .padding(.horizontal, 3).overlay(RoundedRectangle(cornerRadius: 3).stroke(Color.orange.opacity(0.7)))
                    .fixedSize()
                // 结构化请求的标题是通用模板，一行正文才说明是什么事。
                Text(request.body).lineLimit(1).help(request.body)
                Spacer(minLength: 0)
            }
            .font(.caption2)
            .accessibilityElement(children: .combine)
            .accessibilityLabel("请求，" + request.body)
        }
        .automationAnchor("work-board-request-" + request.id)
    }
}

/// 一张合同或一件 WI 一行；点开才显示时间线和编号。子 WI 紧跟父 WI 时缩进一级；
/// 主身筛选里垫上的非主身父 WI 灰显。
struct WorkBoardLine: View {
    let entry: WorkBoardEntry
    @Binding var expanded: Bool
    private func tag(_ text: String, _ color: Color) -> some View {
        Text(text).font(.system(size: 10, weight: .medium)).foregroundStyle(color)
            .padding(.horizontal, 3).overlay(RoundedRectangle(cornerRadius: 3).stroke(color.opacity(0.7)))
            .fixedSize()
    }
    private var spoken: String {
        let kind = entry.kind == .contract ? "合同" : "WI"
        let mark = entry.mainOnly ? (entry.kind == .wi ? "，主身" : "，只投主会话") : ""
        let context = entry.isContext ? "父 WI，不带主身标签，" : ""
        return context + kind + mark + "，" + entry.fullDisplayLine + "，" + entry.status + (entry.stuck ? "，卡住" : "")
    }
    @ViewBuilder private var contractEvidence: some View {
        StatsDetailRow("合同号", entry.id)
        StatsDetailRow("方向", entry.route + (entry.mainOnly ? "（只投递给主会话）" : ""))
        StatsDetailRow("工作项", entry.workItemText)
        StatsDetailRow("目的", entry.purpose)
        StatsDetailRow("下一步", entry.next)
        ForEach(Array(entry.timeline.enumerated()), id: \.offset) { _, line in
            Text(line).fixedSize(horizontal: false, vertical: true)
        }
    }
    @ViewBuilder private var workItemEvidence: some View {
        StatsDetailRow("WI", entry.workItemIDText)
        if let parent = entry.parent { StatsDetailRow("父 WI", parent) }
        StatsDetailRow("标题", entry.workItemTitleText)
        StatsDetailRow("负责人", entry.owner)
        if !entry.holder.isEmpty, entry.holder != entry.owner { StatsDetailRow("持有人", entry.holder) }
        if let at = entry.updatedAt { StatsDetailRow("最近推进", StatsFormat.clockBeijing(at) + "（北京）") }
        if let at = entry.createdAt { StatsDetailRow("建立", StatsFormat.clockBeijing(at) + "（北京）") }
        if entry.mainOnly { Text("主身：需你本人参与（WI 标签）。").foregroundStyle(.secondary) }
    }
    private var evidence: some View {
        VStack(alignment: .leading, spacing: 3) {
            if entry.kind == .contract { contractEvidence } else { workItemEvidence }
        }.font(.caption2).foregroundStyle(.secondary).padding(.vertical, 2)
            .frame(maxWidth: .infinity, alignment: .leading)
            .automationAnchor("work-board-detail-" + entry.id)
    }
    private var label: some View {
        HStack(alignment: .firstTextBaseline, spacing: 4) {
            tag(entry.kind == .contract ? "合同" : "WI", .secondary)
            if entry.mainOnly {
                if entry.kind == .wi {
                    tag("主身", .orange).automationAnchor("work-board-main-" + entry.id)
                } else {
                    tag("主会话", .secondary)
                }
            }
            Text(entry.displayLine).lineLimit(1).truncationMode(.tail).help(entry.fullDisplayLine)
            if let note = entry.parentNote {
                Text(note).foregroundStyle(.secondary).lineLimit(1).fixedSize().help(entry.fullDisplayLine)
            }
            Spacer(minLength: 4)
            Text(entry.status).foregroundStyle(entry.stuck ? Color.orange : Color.secondary)
                .monospacedDigit().lineLimit(1).fixedSize()
        }
        .font(.caption2)
        .padding(.horizontal, entry.stuck ? 3 : 0)
        .background(entry.stuck ? Color.orange.opacity(0.12) : Color.clear, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(spoken)
    }
    var body: some View {
        DisclosureGroup(isExpanded: $expanded) { evidence } label: { label }
            .opacity(entry.isContext ? 0.5 : 1)
            .padding(.leading, entry.nested ? 12 : 0)
            .automationAnchor("work-board-entry-" + entry.id)
    }
}

#if DEBUG
private struct AutomationRenderAnchor: NSViewRepresentable {
    let value: String
    func makeNSView(context: Context) -> NSView {
        let view = NSView(frame: .zero)
        view.identifier = NSUserInterfaceItemIdentifier(value)
        return view
    }
    func updateNSView(_ view: NSView, context: Context) { view.identifier = NSUserInterfaceItemIdentifier(value) }
}
#endif
private extension View {
    @ViewBuilder func automationAnchor(_ value: String) -> some View {
        #if DEBUG
        background(AutomationRenderAnchor(value: value))
        #else
        self
        #endif
    }
}
