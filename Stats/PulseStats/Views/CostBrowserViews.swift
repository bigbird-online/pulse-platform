import AppKit
import SwiftUI

#if DEBUG
private struct BrowserAnchor: NSViewRepresentable {
    let id: String
    func makeNSView(context: Context) -> NSView {
        let view = NSView(); view.identifier = NSUserInterfaceItemIdentifier(id); return view
    }
    func updateNSView(_ view: NSView, context: Context) { view.identifier = NSUserInterfaceItemIdentifier(id) }
}
#endif
extension View {
    @ViewBuilder func browserAnchor(_ id: String) -> some View {
        #if DEBUG
        background(BrowserAnchor(id: id))
        #else
        self
        #endif
    }
}

/// One line per Agent with its output and amount for the period, ordered by the card's headers.
/// Labels and rows scroll with the popover. Each line opens the Agent's rows in the full window.
struct CostCompactPreview: View {
    let rows: [CostQueryGroup]
    @Bindable var browser: CostBrowserState
    var onOpenDetails: (() -> Void)?
    private var available: [CostTableColumn] { CostTableColumn.available(in: rows) }
    /// The full table's rows under its current filters: what "查看全部 N 行" counts.
    private var filtered: [CostQueryGroup] { browser.selection.limited(to: available).rows(rows) }
    /// The card's columns; 租户 only when the publication carries the tenant dimension.
    private var columns: [CostTableColumn] { (showsTenant ? [.tenant] : []) + [.agent, .outcome, .amount] }
    /// The shared sort of card and full window, on a column the card shows; otherwise 金额 descending.
    private var sort: CostTableSelection { browser.selection.limited(to: columns) }
    private static let tenantWidth: CGFloat = 64, outputWidth: CGFloat = 128, amountWidth: CGFloat = 72
    /// The 租户 column, as in the full table: only when the publication carries the tenant dimension.
    private var showsTenant: Bool { available.contains(.tenant) }

    /// Opens the full window showing only this Agent's rows.
    private func open(_ agent: CostAgentSummary) {
        browser.filter(to: agent)
        onOpenDetails?()
    }

    private func line(_ agent: CostAgentSummary) -> some View {
        let tenant: String = showsTenant ? (agent.tenantText ?? "") + " · " : ""
        let label: String = tenant + agent.name + "：" + agent.outputText + "，" + agent.amountText + agent.completenessSuffix
        return Button { open(agent) } label: {
            HStack(spacing: 8) {
                if showsTenant { Text(agent.tenantText ?? "").frame(width: Self.tenantWidth, alignment: .leading) }
                Text(agent.name).frame(maxWidth: .infinity, alignment: .leading)
                Text(agent.outputText).frame(width: Self.outputWidth, alignment: .trailing)
                Text(agent.amountText)
                    .foregroundStyle(agent.amountNeedsAttention ? Color.orange : Color.primary)
                    .frame(width: Self.amountWidth, alignment: .trailing)
            }.lineLimit(1).truncationMode(.middle).monospacedDigit()
                .padding(.horizontal, 6).padding(.vertical, 9).contentShape(Rectangle())
        }.buttonStyle(.plain)
            .disabled(onOpenDetails == nil)
            .help("打开 \(agent.name) 的完整明细" + agent.completenessSuffix)
            .accessibilityLabel(label)
    }

    @ViewBuilder private func agentRow(_ agent: CostAgentSummary) -> some View {
        line(agent).font(.system(size: 11)).foregroundStyle(.primary)
            .browserAnchor("cost-agent-row-" + agent.id)
        Divider().opacity(0.4)
    }

    /// A fixed column's width; the Agent column takes the rest.
    private func width(_ column: CostTableColumn) -> CGFloat? {
        switch column { case .tenant: Self.tenantWidth; case .outcome: Self.outputWidth; case .amount: Self.amountWidth; default: nil }
    }

    /// A clickable column header: sorts by its column, a second click flips the direction.
    private func header(_ column: CostTableColumn) -> some View {
        let sorted = sort.sortColumn == column
        let alignment: Alignment = column == .outcome || column == .amount ? .trailing : .leading
        return Button {
            // From the order the card shows: a full-window sort on a column the card lacks reads as 金额 ↓.
            var next = sort; next.sort(by: column)
            browser.selection.sortColumn = next.sortColumn; browser.selection.ascending = next.ascending
        } label: {
            Text(column.title + (sorted ? (sort.ascending ? " ↑" : " ↓") : ""))
                .frame(maxWidth: .infinity, alignment: alignment).contentShape(Rectangle())
        }.buttonStyle(.plain).frame(width: width(column))
            .help("按" + column.title + "排序")
    }

    /// Show every Agent in the current sort order.
    var body: some View {
        let sort = self.sort
        return table(CostAgentSummary.summaries(CostQueryGroup.workItemRows(rows), by: sort.sortColumn, ascending: sort.ascending))
    }

    private func table(_ agents: [CostAgentSummary]) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 8) {
                ForEach(columns) { column in header(column) }
            }.font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                .padding(.horizontal, 6).padding(.vertical, 8).browserAnchor("cost-preview-header")
            Divider()
            ForEach(agents) { agent in agentRow(agent) }
            if agents.isEmpty {
                Text("本期暂无已记录成果或用量")
                    .font(.caption).foregroundStyle(.secondary).padding(.vertical, 12)
            }
            HStack(spacing: 8) {
                Button("查看全部 \(filtered.count) 行" + (browser.selection.isFiltered ? "（已筛选）" : "") + " ↗") { onOpenDetails?() }
                    .buttonStyle(.plain).foregroundStyle(.tint)
                    .disabled(onOpenDetails == nil).help("打开可调整大小的完整明细窗口")
                if browser.selection.isFiltered {
                    Button("清除筛选") { browser.selection.clearFilters() }.buttonStyle(.plain)
                }
                Spacer(minLength: 4)
            }.font(.caption2).foregroundStyle(.secondary).padding(.top, 9).browserAnchor("cost-preview-open-details")
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .browserAnchor("cost-compact-preview")
        .onChange(of: filtered.map(\.id)) { _, _ in browser.reconcile(filtered) }
    }
}

/// This is a standalone window, not a sheet or an inner popover scroller.
/// The single App store supplies live publications; opening never triggers I/O.
struct CostDetailsView: View {
    let store: SnapshotStore
    @Bindable var browser: CostBrowserState
    var preferences: UserDefaults? = .standard
    private var document: CostDashboard? { store.costDashboard }
    private var activity: CostQueryView? { document?.activityView(period: browser.period, at: store.presentationTime) }
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("产出与成本").font(.title3.weight(.semibold))
                Picker("统计期间", selection: $browser.period) {
                    ForEach(CostPeriod.allCases) { Text($0.title).tag($0) }
                }.pickerStyle(.segmented).labelsHidden().frame(width: 160)
                Spacer()
                Button(browser.filtersVisible ? "收起筛选" : "筛选") { browser.filtersVisible.toggle() }
                Button("刷新") { Task { await store.refresh() } }.keyboardShortcut("r")
            }
            if let failure = PanelStatusText.refreshFailure(store.transportState) {
                Text(failure).font(.caption).foregroundStyle(.orange)
                    .accessibilityIdentifier("snapshot-refresh-failure")
            }
            if let notice = document?.notice(at: store.presentationTime, refresh: store.costRefresh), activity != nil {
                Text(notice.text).font(.caption).foregroundStyle(.orange)
                    .browserAnchor("cost-full-notice")
            }
            if let backlog = document?.collectionBacklog, activity != nil {
                CostIncompleteBanner(backlog: backlog).browserAnchor("cost-full-incomplete")
            }
            if let activity {
                HStack {
                    Text(activity.periodText)
                    Spacer()
                    if document?.collectionBacklog != nil {
                        Text(activity.totalLine(collectionBacklog: document?.collectionBacklog))
                            .fontWeight(.semibold).foregroundStyle(.orange)
                    } else {
                        Text(activity.totalLine(collectionBacklog: nil))
                    }
                    if let note = activity.adjustmentNote {
                        Text("合计 \(StatsFormat.usdDecimal(activity.adjustedTotalAmount)) · \(note)")
                    }
                }.font(.caption).foregroundStyle(.secondary)
                if let filters = browser.selection.filterText {
                    Text("筛选：" + filters + "；上方合计不随筛选改变").font(.caption).foregroundStyle(.secondary)
                        .browserAnchor("cost-full-filters")
                }
                CostActivityTable(rows: activity.presentationRows,
                    scope: "\(browser.period.rawValue)|\(activity.query.fromDate)|\(activity.query.toDate)",
                    preferences: preferences, showFilters: browser.filtersVisible, selectedRowID: browser.selectedRowID,
                    onSelection: { browser.selectedRowID = $0?.id },
                    querySelection: browser.selection, onQueryChange: { browser.selection = $0 })
                    .frame(maxWidth: .infinity, maxHeight: .infinity).clipped()
                    .browserAnchor("cost-full-table")
                if let selected = browser.selection.rows(activity.presentationRows).first(where: { $0.id == browser.selectedRowID }) {
                    Divider()
                    ScrollView {
                        CostRecordDetail(row: selected, view: activity, onClose: { browser.selectedRowID = nil })
                    }.frame(height: 190).clipped().browserAnchor("cost-full-detail")
                }
                if let document {
                    DisclosureGroup("统计详情") {
                        ScrollView {
                            CostStatisticsDetail(document: document, view: activity, refresh: store.costRefresh,
                                                 now: store.presentationTime).padding(.vertical, 4)
                        }.frame(maxHeight: 240)
                    }.font(.caption).browserAnchor("cost-full-statistics")
                }
                Text("发布于 " + StatsFormat.clockBeijing(document?.generatedAt) + "（北京） · 与菜单栏使用同一份数据")
                    .font(.caption2).foregroundStyle(.secondary)
            } else {
                Text(document?.unavailableReason(at: store.presentationTime) ?? "明细尚未发布，不能把缺失显示成零")
                    .foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            }
        }
        .padding(16).frame(minWidth: 760, minHeight: 460)
        .background(Color(nsColor: .windowBackgroundColor))
        .disclosureGroupStyle(StatsDisclosureStyle()).multilineTextAlignment(.leading).textSelection(.enabled)
        .onChange(of: activity?.presentationRows.map(\.id)) { _, _ in
            browser.reconcile(browser.selection.rows(activity?.presentationRows ?? []))
        }
    }
}
