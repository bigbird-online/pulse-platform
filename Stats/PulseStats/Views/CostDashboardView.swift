import AppKit
import SwiftUI

#if DEBUG
private struct CostRenderAnchor: NSViewRepresentable {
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
    @ViewBuilder func costAnchor(_ value: String) -> some View {
        #if DEBUG
        background(CostRenderAnchor(value: value))
        #else
        self
        #endif
    }
}

struct CostDashboardView: View {
    let document: CostDashboard?
    let now: Date
    private let refresh: CostRefreshStatus?
    private let tablePreferences: UserDefaults?
    @State private var browser: CostBrowserState
    private let onOpenDetails: (() -> Void)?
    @State private var unregisteredExpanded: Bool
    @State private var quotaExpanded: Bool
    @State private var ccQuotaExpanded: Bool
    @State private var grokQuotaExpanded: Bool
    /// Antigravity rows expanded by default; the names toggled away from that default.
    private let agyQuotaExpandedByDefault: Bool
    @State private var agyQuotaToggled: Set<String> = []
    private let statusContext: DashboardStatusContext?
    private let platform: OikosPlatformViewModel?
    @State private var oikosExpanded: Bool
    /// Cards placed after the cost card; they share the panel's reading order.
    private let trailing: AnyView?

    init(document: CostDashboard?, now: Date, refresh: CostRefreshStatus? = nil,
         initialPeriod: CostPeriod = .today, initialUnregisteredExpanded: Bool = false, initialQuotaExpanded: Bool = false,
         initialCCQuotaExpanded: Bool = false, initialGrokQuotaExpanded: Bool = false,
         initialAgyQuotaExpanded: Bool = false,
         tablePreferences: UserDefaults? = .standard, platform: OikosPlatformViewModel? = nil,
         initialOikosExpanded: Bool = false, statusContext: DashboardStatusContext? = nil,
         browser: CostBrowserState? = nil, onOpenDetails: (() -> Void)? = nil, trailing: AnyView? = nil) {
        self.document = document
        self.refresh = refresh
        self.trailing = trailing
        self.now = now
        self.tablePreferences = tablePreferences
        self.statusContext = statusContext
        self.platform = platform
        _oikosExpanded = State(initialValue: initialOikosExpanded)
        _browser = State(initialValue: browser ?? CostBrowserState(period: initialPeriod))
        self.onOpenDetails = onOpenDetails
        _unregisteredExpanded = State(initialValue: initialUnregisteredExpanded)
        _quotaExpanded = State(initialValue: initialQuotaExpanded)
        _ccQuotaExpanded = State(initialValue: initialCCQuotaExpanded)
        _grokQuotaExpanded = State(initialValue: initialGrokQuotaExpanded)
        agyQuotaExpandedByDefault = initialAgyQuotaExpanded
    }

    private var period: CostPeriod { browser.period }
    private var activity: CostQueryView? { document?.activityView(period: period, at: now) }
    private var query: CostQueryView? { activity ?? document?.view(period: period, dimension: .agent, at: now) }
    /// Set while the figures shown are a retained, no longer current publication.
    private var notice: CostDataNotice? { document?.notice(at: now, refresh: refresh) }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            StatsCard {
                HStack {
                    StatsSectionHeading(lamp: .gray, title: "仪表盘")
                    Picker("统计期间", selection: $browser.period) {
                        ForEach(CostPeriod.allCases) { Text($0.title).tag($0) }
                    }.pickerStyle(.segmented).labelsHidden().frame(width: 142)
                }.costAnchor("dashboard-section-heading")
                summaryMetrics
                statusRows
            }.costAnchor("stats-card-dashboard")
            StatsCard {
                StatsSectionHeading(lamp: nil, title: "产出与成本").costAnchor("outcome-cost-section-heading")
                collaboration
            }.costAnchor("stats-card-cost")
            if let trailing { trailing }
        }
        .disclosureGroupStyle(StatsDisclosureStyle())
        .multilineTextAlignment(.leading)
        .costAnchor("cost-dashboard")

    }

    private var summaryMetrics: some View {
        let health = statusContext?.currentStatus(now: now, resources: platform ?? OikosPlatformViewModel(metrics: SnapshotMetrics([]), now: now)) ?? (value: "无法确认", note: "运行证据读不到", lamp: StatusLamp.gray)
        let workItems = statusContext?.workItemCounts(period: period, now: now) ?? (created: nil, closed: nil)
        let warning = statusContext.map { $0.workItemFactsWarning(now: now) } ?? DashboardStatusContext.workItemFactsWarningText
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 0) {
                metric("平台运行", value: health.value, note: health.note, anchor: "dashboard-platform-state", lamp: health.lamp) { oikosExpanded.toggle() }
                Divider().frame(height: 33)
                metric("WI 数", value: DashboardStatusContext.workItemCountsValue(workItems),
                       note: DashboardStatusContext.workItemCountsNote(period: period), anchor: "dashboard-wi-created")
                Divider().frame(height: 33)
                metric("PR 数", value: query?.mergedPullRequestText ?? "—", note: retainedNote ?? "\(period.title)内核合并", anchor: "dashboard-merged-prs",
                       extra: unregisteredPullRequests?.tileText, retained: notice != nil,
                       action: unregisteredPullRequests?.tileText == nil ? nil : { unregisteredExpanded.toggle() })
                Divider().frame(height: 33)
                metric("总成本", value: query?.adjustedTotalAmount.map { StatsFormat.usdDecimal($0) } ?? "—",
                       note: CostQueryView.totalCostNote(completeness: query?.totalCompletenessText,
                                                         adjustment: query?.adjustmentNote, retained: retainedNote),
                       anchor: "collaboration-cost-amount",
                       extra: document?.collectionBacklog?.tileText, retained: notice != nil,
                       incomplete: document?.collectionBacklog != nil, action: onOpenDetails)
            }
            if unregisteredExpanded, let unregistered = unregisteredPullRequests, unregistered.tileText != nil {
                unregisteredList(unregistered)
            }
            // One line across the whole summary, so the sentence never breaks mid-word.
            if let warning {
                Text(warning).font(.system(size: 10)).foregroundStyle(Color.orange).lineLimit(1)
                    .padding(.horizontal, 7).costAnchor("dashboard-platform-state-warning")
            }
        }
        .padding(.vertical, 9)
        .background(Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.secondary.opacity(0.18)))
    }

    /// Retained tiles name their own time instead of the period caption.
    private var retainedNote: String? {
        guard notice != nil, let document else { return nil }
        return "截至 " + StatsFormat.clockBeijing(document.generatedAt)
    }

    @ViewBuilder private func metric(_ label: String, value: String, note: String, anchor: String, lamp: StatusLamp? = nil,
                                     extra: String? = nil, retained: Bool = false,
                                     incomplete: Bool = false, action: (() -> Void)? = nil) -> some View {
        let content = VStack(alignment: .leading, spacing: 5) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.system(size: 19, weight: .semibold)).monospacedDigit()
                .foregroundStyle(retained ? Color.secondary : incomplete ? Color.orange : lamp?.color ?? Color.primary)
                .lineLimit(1).minimumScaleFactor(0.85).costAnchor(anchor)
            // A tile is too narrow for a subtitle of several parts, so each "·" part takes its own line.
            ForEach(note.components(separatedBy: " · "), id: \.self) {
                Text($0).font(.system(size: 10)).foregroundStyle(.secondary).lineLimit(1)
            }
            if let extra {
                Text(extra).font(.system(size: 10, weight: incomplete ? .semibold : .regular))
                    .foregroundStyle(incomplete ? Color.orange : Color.secondary).lineLimit(1)
                    .minimumScaleFactor(0.8).costAnchor(anchor + "-extra")
            }
        }.frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 7)
        if let action {
            Button(action: action) { content }.buttonStyle(.plain).help(label == "总成本" ? "打开完整明细" : "展开\(label)依据")
        } else {
            content
        }
    }

    private var statusRows: some View {
        VStack(alignment: .leading, spacing: 8) {
            OikosOverview(model: platform, expansion: $oikosExpanded)
            quotaRow("Codex", lamp: statusContext?.relay.codexLamp, value: statusContext?.relay.codexQuotaSummary,
                     expanded: $quotaExpanded, anchor: "dashboard-codex-quota") { quotaDetails }
            quotaRow("CC", lamp: statusContext?.relay.ccLamp, value: statusContext?.relay.ccQuotaSummary,
                     expanded: $ccQuotaExpanded, anchor: "dashboard-cc-quota") { ccQuotaDetails }
            quotaRow("GROK", lamp: statusContext?.relay.grokLamp, value: statusContext?.relay.grokQuotaSummary,
                     expanded: $grokQuotaExpanded, anchor: "dashboard-grok-quota") { grokQuotaDetails }
            agyQuotaRows
        }
    }

    /// One subscription row: lamp, the subscription's name and both windows; details on expansion.
    private func quotaRow<Details: View>(_ name: String, lamp: StatusLamp?, value: String?, expanded: Binding<Bool>,
                                         anchor: String, @ViewBuilder details: () -> Details) -> some View {
        let content = details()
        return DisclosureGroup(isExpanded: expanded) {
            content
        } label: {
            HStack(spacing: 6) {
                LampDot(lamp: lamp ?? .gray, size: 7)
                Text(name)
                Spacer()
                Text(value ?? QuotaFigure.summary(weekly: .unknown, fiveHour: .unknown)).monospacedDigit()
            }
        }.font(.caption).costAnchor(anchor)
    }

    /// One row per Antigravity group; a single row states the reason when there is no reading.
    private var agyQuotaRows: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let groups = statusContext?.relay.agyQuotaGroups {
                ForEach(groups, id: \.name) { group in
                    quotaRow("Antigravity · " + group.shortName, lamp: group.lamp, value: group.summary,
                             expanded: agyExpansion(group.name), anchor: "dashboard-agy-quota-" + group.shortName) {
                        agyGroupDetails(group)
                    }
                }
            } else {
                quotaRow("Antigravity", lamp: .gray, value: statusContext?.relay.agyUnavailableSummary, expanded: agyExpansion(""),
                         anchor: "dashboard-agy-quota-unavailable") {
                    VStack(alignment: .leading, spacing: 7) {
                        Text(statusContext?.relay.agyQuotaReason ?? "配额暂未更新")
                            .costAnchor("agy-quota-unavailable")
                        agyObservedLine
                    }.padding(.top, 5).font(.caption2)
                }
            }
        }.costAnchor("dashboard-agy-quota")
    }

    private func agyExpansion(_ name: String) -> Binding<Bool> {
        Binding(get: { agyQuotaExpandedByDefault != agyQuotaToggled.contains(name) },
                set: { if $0 != (agyQuotaExpandedByDefault != agyQuotaToggled.contains(name)) {
                    agyQuotaToggled.formSymmetricDifference([name]) } })
    }

    private var quotaDetails: some View {
        VStack(alignment: .leading, spacing: 7) {
            detailLine("周配额重置", CostDetailContent.dateText(statusContext?.relay.codexResetsAt))
                .costAnchor("codex-quota-reset-detail")
            if let at = statusContext?.relay.codexFiveHourResetsAt {
                detailLine("5 小时配额重置", CostDetailContent.dateText(at)).costAnchor("codex-quota-5h-reset-detail")
            }
            if let at = statusContext?.relay.codexQuotaObservedAt {
                detailLine("配额读取", CostDetailContent.dateText(at))
            }
            if statusContext?.relay.codexUsedPercent == nil {
                Text(statusContext?.relay.codexQuotaReason ?? "配额暂未更新")
                    .costAnchor("codex-quota-unavailable")
            } else if let reason = statusContext?.relay.codexFiveHourReason {
                Text("5 小时配额：" + reason).costAnchor("codex-quota-5h-unavailable")
            }
        }.padding(.top, 5).font(.caption2)
    }

    /// Relay records CC quota on real CC turns, so the read time shows how
    /// recent the figure inside the current weekly window is.
    private var ccQuotaDetails: some View {
        VStack(alignment: .leading, spacing: 7) {
            detailLine("周配额重置", CostDetailContent.dateText(statusContext?.relay.ccResetsAt))
                .costAnchor("cc-quota-reset-detail")
            if let at = statusContext?.relay.ccFiveHourResetsAt {
                detailLine("5 小时配额重置", CostDetailContent.dateText(at)).costAnchor("cc-quota-5h-reset-detail")
            }
            if let at = statusContext?.relay.ccQuotaObservedAt {
                detailLine("配额读取", CostDetailContent.dateText(at))
                    .costAnchor("cc-quota-observed-detail")
            }
            if statusContext?.relay.ccUsedPercent == nil {
                Text(statusContext?.relay.ccQuotaReason ?? "配额暂未更新")
                    .costAnchor("cc-quota-unavailable")
            } else if let reason = statusContext?.relay.ccFiveHourReason {
                Text("5 小时配额：" + reason).costAnchor("cc-quota-5h-unavailable")
            }
            Divider()
            Text("今日已记录用量 · CC").font(.caption.weight(.medium))
            if let view = document?.todayActivityView(at: now) {
                if let usage = view.runtimeUsage("cc") {
                    CostDetailContent.tokenDetails(usage.tokens)
                        .costAnchor("cc-quota-today-tokens")
                    detailLine("用量截至", CostDetailContent.dateText(usage.lastUsageAt))
                } else if view.isUsageSourceComplete {
                    Text("今日 CC 已记录用量为 0（采集范围已核验）").costAnchor("cc-quota-today-zero")
                } else {
                    Text("今日暂无 CC 用量记录；采集范围尚未完整证明，不等于零用量")
                        .costAnchor("cc-quota-today-none")
                }
            } else {
                Text("今日用量尚未更新").costAnchor("cc-quota-today-unavailable")
            }
        }.padding(.top, 5).font(.caption2)
    }

    private var grokQuotaDetails: some View {
        VStack(alignment: .leading, spacing: 7) {
            detailLine("周配额重置", CostDetailContent.dateText(statusContext?.relay.grokResetsAt))
                .costAnchor("grok-quota-reset-detail")
            detailLine("配额读取", CostDetailContent.dateText(statusContext?.relay.grokQuotaObservedAt))
                .costAnchor("grok-quota-observed-detail")
            if let plan = statusContext?.relay.grokPlanLabel {
                detailLine("套餐", plan)
            }
            if statusContext?.relay.grokUsedPercent == nil {
                Text(statusContext?.relay.grokQuotaReason ?? "配额暂未更新")
                    .costAnchor("grok-quota-unavailable")
            }
        }.padding(.top, 5).font(.caption2)
    }

    /// Reset times of one Antigravity group's current windows.
    private func agyGroupDetails(_ group: AgyQuotaGroup) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            detailLine("周配额重置", group.weeklyResetText)
                .costAnchor("agy-quota-weekly-reset-detail")
            if group.fiveHourRemainingPercent != nil {
                detailLine("5 小时配额重置", group.fiveHourResetText)
                    .costAnchor("agy-quota-5h-reset-detail")
            }
            agyObservedLine
        }.padding(.top, 5).font(.caption2)
    }

    private var agyObservedLine: some View {
        detailLine("配额读取", CostDetailContent.dateText(statusContext?.relay.agyQuotaObservedAt))
            .costAnchor("agy-quota-observed-detail")
    }

    private func detailLine(_ label: String, _ value: String) -> some View {
        StatsDetailRow(label, value)
    }

    private var collaboration: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let notice, query != nil {
                Text(notice.text).font(.caption).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true).costAnchor("cost-data-notice")
            }
            collaborationContent.opacity(notice != nil && query != nil ? 0.6 : 1)
        }
    }

    /// The card shows one line per Agent and the way into the full window; per-WI rows live there.
    private var collaborationContent: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let backlog = document?.collectionBacklog, query != nil {
                CostIncompleteBanner(backlog: backlog).costAnchor("cost-incomplete-banner")
            }
            if query != nil {
                if let activity {
                    CostCompactPreview(rows: activity.presentationRows, browser: browser, onOpenDetails: onOpenDetails)
                        .costAnchor("cost-joint-activity")
                } else {
                    Text("明细尚未更新，正在等待数据发布")
                        .font(.caption).foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, minHeight: 50, alignment: .leading)
                        .costAnchor("cost-activity-awaiting-source")
                }
            } else {
                Text(document?.unavailableReason(at: now) ?? "成本来源尚未接入或格式不兼容")
                    .font(.caption).foregroundStyle(.secondary).costAnchor("collaboration-cost-unavailable")
            }
        }
    }

    /// This period's merged PRs without a kernel record, from a fresh document.
    private var unregisteredPullRequests: PullRequestAnomalies.Unregistered? {
        guard let doc = document, doc.isDisplayable(at: now), let query else { return nil }
        return doc.pullRequestAnomalies?.unregistered(from: query.query.fromDate, to: query.query.toDate)
    }

    /// Opened from the PR tile: the PRs merged on GitHub that no WI's kernel record names.
    private func unregisteredList(_ unregistered: PullRequestAnomalies.Unregistered) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text("\(period.title)在 GitHub 合并、没有 WI 内核记录的 PR（不计入 PR 数与产出）").foregroundStyle(.secondary)
            ForEach(unregistered.items) { Text($0.line) }
            if let count = unregistered.knownCount, count > unregistered.items.count {
                Text("另有 \(count - unregistered.items.count) 个未列出").foregroundStyle(.secondary)
            }
        }.font(.caption2).padding(.horizontal, 7).frame(maxWidth: .infinity, alignment: .leading)
            .costAnchor("pull-request-unregistered")
    }
}

/// The period's totals, sources, outcomes and procurement, under the full table.
/// People read it; references and hashes stay in the query (pulse_stats).
struct CostStatisticsDetail: View {
    let document: CostDashboard
    let view: CostQueryView
    let refresh: CostRefreshStatus?
    let now: Date

    var body: some View {
        let usage = view.summary.usage
        VStack(alignment: .leading, spacing: 8) {
            // Why the total is only the priced part, or why its completeness is unproven.
            VStack(alignment: .leading, spacing: 4) { CostDetailContent.reasonLines(view.summary.cost) }
                .costAnchor("cost-summary-reasons")
            StatsDetailRow("用量记录", "\(usage.eventCount) 条")
            StatsDetailRow("用量截至", CostDetailContent.dateText(usage.lastUsageAt))
            StatsDetailRow("活跃 Agent", view.activeAgentCount.map { "\($0) 个 · " + (view.activeAgents ?? []).map(StatsFormat.agentName).joined(separator: "、") } ?? "未提供")
                .costAnchor("cost-active-agents")
            if !view.multiTenantAgents.isEmpty {
                Text("在多个租户下活动，按一人计：" + view.multiTenantAgents.map(StatsFormat.agentName).joined(separator: "、")).foregroundStyle(.secondary)
            }
            if let unknown = usage.agentUnassignedEventCount, unknown > 0 {
                Text("Agent 未识别 \(unknown) 条").foregroundStyle(.orange).costAnchor("cost-agent-unassigned")
            }
            if let unlinked = usage.wiUnassignedEventCount ?? usage.unassignedEventCount, unlinked > 0 {
                Text("未关联 WI \(unlinked) 条").foregroundStyle(.orange).costAnchor("cost-wi-unassigned")
            }
            if !view.summary.cost.unpriced.isEmpty { Text("未计价 \(view.summary.cost.unpricedEventCount) 条").foregroundStyle(.orange) }
            if let n = usage.conflictedEventCount, n > 0 { Text("用量冲突 \(n) 条").foregroundStyle(.orange) }
            if let n = usage.timeUnallocatedEventCount, n > 0 { Text("无法归期 \(n) 条").foregroundStyle(.orange) }
            sourceFailures(usage)
            DisclosureGroup("用量分项") { CostDetailContent.tokenDetails(usage.tokens) }
            StatsDetailRow("合并 PR（内核）", view.validPullRequests.map { result in
                result.status == "unavailable" ? result.note
                    : (result.count.map { "\($0) 个" } ?? "已读到 \(result.knownCount) 个") + " · " + result.note } ?? "未提供")
                .costAnchor("cost-merged-pull-requests")
            DisclosureGroup("验收成果") {
                CostDetailContent.outcomeList(view.validOutcomes?.items ?? [], result: view.validOutcomes)
            }
            // Only anomalies a person must handle; reference-only GitHub merges are not shown.
            if let anomalies = document.pullRequestAnomalies, anomalies.needsAttention {
                DisclosureGroup { CostDetailContent.anomalyList(anomalies) } label: {
                    Text(anomalies.headline).foregroundStyle(.orange)
                }.costAnchor("pull-request-anomalies")
            }
            if let stage = view.validStages { CostStageSection(stage: stage) }
            DisclosureGroup("套餐与采购") { CostProcurement(document: document, now: now).padding(.top, 4) }
            if let title = usage.sourceDetailsTitle(pausedPeers: refresh?.pausedPeers.count ?? 0) {
                DisclosureGroup(title) { sources(usage) }
            }
            DisclosureGroup("技术凭据") {
                ForEach(Self.technicalEvidence(view), id: \.label) { StatsDetailRow($0.label, $0.value) }
            }
        }.font(.caption2).frame(maxWidth: .infinity, alignment: .leading).costAnchor("cost-statistics-detail")
    }

    struct EvidenceLine: Equatable {
        let label: String
        let value: String
    }
    /// 技术凭据: each time once. The publication time is the window footer's 发布于, and the
    /// price catalog is named here only (not on every row's detail).
    static func technicalEvidence(_ view: CostQueryView) -> [EvidenceLine] {
        [EvidenceLine(label: "凭据入账", value: CostDetailContent.dateText(view.recordedAt)),
         EvidenceLine(label: "价格目录", value: CostDetailContent.dateText(view.catalogObservedAt))]
    }

    /// Usage-source gaps qualify the cost figures.
    @ViewBuilder private func sourceFailures(_ usage: CostQueryUsage) -> some View {
        // A paused node's older rows are history, not a current read failure.
        let failures = usage.sourceDetails?.filter { $0.needsAttention && refresh?.pausedReason(node: $0.node) == nil } ?? []
        if !failures.isEmpty {
            DisclosureGroup {
                ForEach(failures, id: \.sourceRef) { source in
                    Text(source.displayName).fontWeight(.medium)
                    Text(source.failureImpact)
                    if let reason = source.reason { Text(CostText.reason(reason)) }
                    if let peer = refresh?.peerReason(node: source.node) {
                        Text("来源暂不可用（\(peer)）").costAnchor("cost-source-peer-reason")
                    }
                    Text("来源：" + source.label).foregroundStyle(.secondary)
                }
            } label: {
                Text("\(failures.count) 项成本用量来源未完整读取").foregroundStyle(.orange)
            }.costAnchor("usage-source-failure-disclosure")
        }
        if let pending = usage.sourceDetails?.filter(\.hasPendingUsage).count, pending > 0 {
            Text("\(pending) 项来源有执行待回报").foregroundStyle(.secondary)
        }
    }

    @ViewBuilder private func sources(_ usage: CostQueryUsage) -> some View {
        ForEach(refresh?.pausedPeers ?? [], id: \.id) { peer in
            Text(CostNode.title(peer.id) + "：" + CostText.refreshReason(peer.reason) + "，本期覆盖不含该节点；已入账历史保留")
                .foregroundStyle(.secondary).costAnchor("cost-source-paused-peer")
        }
        if let sources = usage.sourceDetails {
            ForEach(sources.sorted { $0.hasReadFailure && !$1.hasReadFailure }, id: \.sourceRef) { source in
                VStack(alignment: .leading, spacing: 3) {
                    Text(source.displayName).fontWeight(.medium)
                    let paused = refresh?.pausedReason(node: source.node)
                    Text(paused.map { $0 + " · 历史记录保留" } ?? source.readStatusText).foregroundStyle(.secondary)
                    if let reason = source.reason, paused == nil, source.needsAttention || source.hasPendingUsage { Text(CostText.reason(reason)) }
                    if source.filesInvalid > 0 { Text("异常文件 \(source.filesInvalid) 个") }
                }.padding(.vertical, 3)
            }
        }
    }
}

/// Stage outputs, only when the publication carries a valid projection.
struct CostStageSection: View {
    let stage: CostStageProjection

    var body: some View {
        DisclosureGroup("阶段产出") {
            Text(stage.statusText).foregroundStyle(.secondary)
            Text("当前查询范围；不随成本表行筛选变化。期间形成与截止累计不能相加。").foregroundStyle(.secondary)
            if let outputs = stage.outputs {
                groups(outputs.formed, title: "期间形成（按发生时间）", items: outputs.items)
                groups(outputs.cumulative.groups, title: "截止期末累计", items: outputs.items)
                if let accepted = outputs.accepted.groups, let items = outputs.accepted.items {
                    let refs = Set(items.map(\.outputFactRef))
                    groups(accepted, title: "截止期末已接受版本（含明确豁免，已记录部分）", items: outputs.items.filter { refs.contains($0.factRef) })
                    Text("仅展示同一冻结版本的核验或明确豁免与人审记录；数量仍来自原产出声明，不授予执行权限。").foregroundStyle(.secondary)
                } else {
                    Text(outputs.accepted.reason == "native_assessment_conflict"
                         ? "验收记录冲突，待核对原始决定。" : "验收证据尚未与准确版本关联，不推定为零或已验收。")
                        .foregroundStyle(.secondary)
                }
                if let diagnostics = stage.diagnostics {
                    ForEach(diagnostics.keys.sorted(), id: \.self) { key in
                        if let refs = diagnostics[key], !refs.isEmpty {
                            Text(Self.diagnosticTitle(key) + " · \(refs.count) 项").foregroundStyle(.orange)
                        }
                    }
                }
            }
        }.costAnchor("stage-output-section")
    }

    static func diagnosticTitle(_ key: String) -> String {
        ["membership_conflicts": "归属冲突", "revision_conflicts": "修订冲突", "shared_refs": "共享未分摊",
         "unknown_refs": "归属未知", "unresolved_link_targets": "关联目标未到", "time_unallocated_refs": "发生时间未知"][key] ?? "其他待核对"
    }

    private func groups(_ groups: [CostStageGroup], title: String, items: [CostStageOutput]) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(title).font(.caption.weight(.medium))
            if groups.isEmpty { Text("此范围暂无已记录产出，不代表实际为零。") }
            ForEach(groups) { group in
                DisclosureGroup("\(group.category) · \(group.contributionText) · \(group.quantityText)") {
                    Text("可比口径：" + group.comparisonBasis)
                    Text("记录涉及 \(group.objectCount) 个去重对象；对象数不是跨类别的产出总量。").foregroundStyle(.secondary)
                    ForEach(items.filter { group.factRefs.contains($0.factRef) }) { item in
                        DisclosureGroup(item.name + " · " + item.contributionText + " · " + item.quantityText) {
                            StatsDetailRow("范围", item.extent)
                            StatsDetailRow("归属", item.wiText)
                            StatsDetailRow("发生时间", CostDetailContent.dateText(item.occurredAt))
                            StatsDetailRow("观察时间", CostDetailContent.dateText(item.observedAt))
                            StatsDetailRow("性质", "Agent 判断；形成、核验、接受分别成立")
                        }
                    }
                }
            }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// Subscriptions and provider bills: what was bought, not the cost of the activity above.
struct CostProcurement: View {
    let document: CostDashboard
    let now: Date

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if document.isDisplayable(at: now), !document.subscriptions.isEmpty {
                let doc = document
                ForEach(doc.subscriptions.filter(\.active)) { subscription in
                    VStack(alignment: .leading, spacing: 3) {
                        HStack {
                            Text(subscription.name).font(.caption.weight(.medium))
                            Spacer()
                            Text("\(StatsFormat.usdDecimal(CostText.decimal(subscription.monthlyAmountUsd)))/月")
                                .font(.callout.monospacedDigit()).costAnchor("procurement-subscription")
                        }
                        if let day = subscription.billingDay, (1...31).contains(day) {
                            Text("账单日：每月 \(day) 日 · 用户于 \(subscription.confirmedOn) 确认")
                                .font(.caption2).foregroundStyle(.secondary)
                        }
                    }
                }
                Divider()
                if let provider = doc.openrouter {
                    HStack {
                        Text("OpenRouter API").font(.caption.weight(.medium))
                        Spacer()
                        Text(StatsFormat.usdDecimal(provider.amount(at: now)))
                            .font(.callout.monospacedDigit()).costAnchor("procurement-openrouter")
                    }
                    if provider.amount(at: now) != nil {
                        Text("\(provider.monthUtc) 已返回记录 · \(provider.requests.map { "\($0) 次请求" } ?? "请求数未提供")")
                            .font(.caption2).foregroundStyle(.secondary)
                        Text(provider.firstReturnedDay == nil ? "本月已完成的 UTC 日没有用量"
                             : "\(provider.firstReturnedDay ?? "—") 至 \(provider.lastReturnedDay ?? "—") · UTC")
                            .font(.caption2).foregroundStyle(.secondary)
                        Text("仅含已返回记录")
                            .font(.caption2).foregroundStyle(.secondary)
                    } else {
                        Text(CostText.reason(provider.reason)).font(.caption2).foregroundStyle(.secondary)
                    }
                    Text("读取：\(CostDetailContent.dateText(provider.observedAt))").font(.caption2).foregroundStyle(.secondary)
                } else {
                    Text("OpenRouter 账务尚未接入").font(.caption).foregroundStyle(.secondary)
                }
                ForEach(doc.subscriptions.filter { !$0.active }) { subscription in
                    Text("\(subscription.name) 已停订")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            } else {
                Text(document.unavailableReason(at: now))
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }


}


/// The whole 产出与成本 table is an incomplete result while observations wait to be read.
struct CostIncompleteBanner: View {
    let backlog: CollectionBacklog

    var body: some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
            VStack(alignment: .leading, spacing: 2) {
                Text(CollectionBacklog.tableHeadline).font(.caption.weight(.semibold))
                Text(backlog.tableDetail).font(.caption2).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(8).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.orange.opacity(0.14), in: RoundedRectangle(cornerRadius: 6))
        .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.orange.opacity(0.6)))
    }
}
