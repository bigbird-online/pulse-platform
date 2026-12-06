import SwiftUI

/// 「产线 · PR审核与合并」：内核已登记、尚未合并的 PR 走到哪一关。与「在办」「自动任务」同一折叠样式：
/// 常态一个 WI 一行（「Agent · WI · 名字」与「在途 N · 受阻 M」）；展开后一件 PR 一行（PR号、环节、停留）；
/// 再点一行看卡点与下一步、提交、轮次、审核、检查与时间线。展开状态按 WI 编号与仓库＋PR号放在
/// @State，刷新换数据不清空。只看不操作：页面里没有放行、重试或合并按钮。
struct PipelineSection: View {
    static let scrollID = "pipeline"
    let model: PipelineViewModel
    @State private var expandedGroups: Set<String>
    @State private var expanded: Set<String>
    @State private var mergesExpanded: Bool

    init(model: PipelineViewModel, initiallyExpandedGroups: Set<String> = [],
         initiallyExpanded: Set<String> = [], mergesExpanded: Bool = false) {
        self.model = model
        _expandedGroups = State(initialValue: initiallyExpandedGroups)
        _expanded = State(initialValue: initiallyExpanded)
        _mergesExpanded = State(initialValue: mergesExpanded)
    }

    private var historical: Bool { model.isHistorical }
    private var lamp: StatusLamp {
        guard model.source == .complete else { return .gray }
        return (model.bucketCounts[.blocked] ?? 0) > 0 ? .amber : .green
    }
    private func binding(_ set: Binding<Set<String>>, _ id: String) -> Binding<Bool> {
        Binding(get: { set.wrappedValue.contains(id) },
                set: { open in if open { set.wrappedValue.insert(id) } else { set.wrappedValue.remove(id) } })
    }
    /// 与「在办」的分组行同一排版：「Agent · WI · 名字」、件数，受阻时橙底。旧记录不上色。
    /// 一行放不下时只在名字末尾截断，Agent 与 WI 编号总在；悬停看全文。
    private func groupLabel(_ group: PipelineGroup) -> some View {
        let stuck = group.blockedCount > 0 && !historical
        let count = model.countText(group)
        return HStack(alignment: .firstTextBaseline, spacing: 6) {
            (Text(group.agentText + " · " + group.idText + " · ").foregroundStyle(.secondary)
                + Text(group.nameText).fontWeight(.medium))
                .font(.caption).lineLimit(1).truncationMode(.tail)
                .help(group.lineText)
            Spacer(minLength: 4)
            Text(count).font(.caption2.monospacedDigit())
                .foregroundStyle(stuck ? Color.orange : Color.secondary).lineLimit(1).fixedSize()
        }
        .padding(.horizontal, stuck ? 3 : 0)
        .background(stuck ? Color.orange.opacity(0.12) : Color.clear, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(group.lineText + "，" + count)
    }
    @ViewBuilder private var list: some View {
        if model.entries.isEmpty {
            Text(model.summaryText).font(.caption).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
                .pipelineAnchor("pipeline-summary")
        }
        ForEach(model.groups) { group in
            DisclosureGroup(isExpanded: binding($expandedGroups, group.id)) {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(group.entries) { entry in
                        PipelineLine(entry: entry, historical: historical, observedAt: model.observedAt,
                                     expanded: binding($expanded, entry.id))
                    }
                }
            } label: { groupLabel(group) }
            .font(.caption).pipelineAnchor("pipeline-group-" + group.id)
        }
    }
    @ViewBuilder private var mergeList: some View {
        DisclosureGroup(isExpanded: $mergesExpanded) {
            VStack(alignment: .leading, spacing: 4) {
                Text("内核已读回的合并；不代表部署、节点采用或业务验收。")
                    .font(.caption2).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                if model.merges.isEmpty {
                    Text(model.mergedCount == nil ? "最近合并未读到" : "近24小时没有内核读回的合并")
                        .font(.caption).foregroundStyle(.secondary)
                }
                ForEach(model.merges) { merge in
                    VStack(alignment: .leading, spacing: 1) {
                        HStack(alignment: .firstTextBaseline, spacing: 6) {
                            Text(merge.title).font(.caption2.weight(.medium)).lineLimit(1).fixedSize()
                            Text(merge.workItemText).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                            Spacer(minLength: 4)
                            Text(merge.observedAt.map { StatsFormat.clockBeijing($0) } ?? "时间未知")
                                .font(.caption2.monospacedDigit()).foregroundStyle(.secondary).fixedSize()
                        }
                        Text(merge.detailLine)
                            .font(.caption2).foregroundStyle(.secondary).lineLimit(2)
                    }
                    .accessibilityElement(children: .combine)
                    .pipelineAnchor("pipeline-merged-" + merge.id)
                }
            }
        } label: {
            Text(model.mergedText).font(.caption2).foregroundStyle(.secondary)
        }
        .pipelineAnchor("pipeline-merged")
    }
    var body: some View {
        StatsCard {
            StatsSectionHeading(lamp: lamp, title: "产线 · PR审核与合并", count: model.countText,
                hint: "只列内核已登记、尚未合并的 PR，同一仓库＋PR号只计一次；不列 GitHub 全部开放 PR。"
                    + "按 WI 归组，受阻的 WI 在前，其余按最久停留。停留从进入当前环节算到原观测时刻。"
                    + "合并不等于部署或业务交付。")
            if let coverage = model.coverageText {
                Text(coverage).font(.caption2).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
                    .pipelineAnchor("pipeline-source")
            }
            if model.activeCount != nil { list }
            mergeList
        }
        .disclosureGroupStyle(StatsDisclosureStyle())
        .pipelineAnchor("pipeline-section")
    }
}

/// 一件在途 PR 一行；点开显示卡点与下一步、停留、所属 WI、提交与轮次、审核与检查两条轨道及时间线。
struct PipelineLine: View {
    let entry: PipelineEntry
    var historical = false
    var observedAt: Date? = nil
    @Binding var expanded: Bool

    private var color: Color {
        if historical { return .secondary }
        switch entry.tone {
        case .bad: return .red
        case .warn: return .orange
        case .blue: return .blue
        case .muted: return .secondary
        }
    }
    private var spoken: String {
        [entry.title, entry.workItemTitleText,
         (historical ? "上次记录环节 " : "当前环节 ") + entry.phase,
         "卡点 " + entry.blocker, "下一步 " + entry.next, "本环节停留 " + entry.dwellText].joined(separator: "，")
    }
    /// 与「在办」的条目行同一排版：PR号、当前环节、停留一行；受阻橙底。
    private var label: some View {
        let stuck = entry.bucket == .blocked && !historical
        return HStack(alignment: .firstTextBaseline, spacing: 4) {
            Text(entry.title).fixedSize()
            Text(entry.phase).foregroundStyle(color).lineLimit(1)
            Spacer(minLength: 4)
            Text(entry.dwellText).foregroundStyle(.secondary).monospacedDigit().lineLimit(1).fixedSize()
        }
        .font(.caption2)
        .padding(.horizontal, stuck ? 3 : 0)
        .background(stuck ? Color.orange.opacity(0.12) : Color.clear, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(spoken)
    }
    private var detail: some View {
        VStack(alignment: .leading, spacing: 3) {
            if historical {
                Text("上次记录，不证明当前仍处于这一状态。").foregroundStyle(.orange)
            }
            StatsDetailRow("卡点", entry.blocker).foregroundStyle(.primary)
            StatsDetailRow("下一步", entry.next).foregroundStyle(.primary)
            StatsDetailRow("停留", entry.dwellText + "，" + (entry.enteredAt.map {
                "自 " + StatsFormat.clockBeijing($0) + " 进入本环节，算到原观测 " + StatsFormat.clockBeijing(observedAt)
            } ?? "缺进入本环节的准确时刻"))
            StatsDetailRow("所属 WI", entry.workItemText)
            StatsDetailRow("负责人", entry.owner + (entry.author.isEmpty || entry.author == entry.owner ? "" : " · 作者 " + entry.author))
            StatsDetailRow("当前提交", String(entry.headSHA.prefix(12)))
            StatsDetailRow("当前轮次", "第\(entry.round)轮" + (entry.supersededRounds > 0
                ? "；旧轮次 \(entry.supersededRounds) 轮只进历史" : ""))
            StatsDetailRow("独立审核", entry.review + "\n" + entry.reviewNote)
            StatsDetailRow("自动检查", entry.checks + "\n" + entry.checksNote)
            StatsDetailRow("派审", entry.dispatch)
            Text(entry.basis).fixedSize(horizontal: false, vertical: true)
            if !entry.timeline.isEmpty {
                Text("本轮时间线（北京）").padding(.top, 2)
                ForEach(Array(entry.timeline.enumerated()), id: \.offset) { _, line in
                    Text(line).fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .font(.caption2).foregroundStyle(.secondary).padding(.vertical, 2)
        .frame(maxWidth: .infinity, alignment: .leading)
        .pipelineAnchor("pipeline-detail-" + entry.id)
    }
    var body: some View {
        DisclosureGroup(isExpanded: $expanded) { detail } label: { label }
            .pipelineAnchor("pipeline-entry-" + entry.id)
    }
}

#if DEBUG
private struct PipelineRenderAnchor: NSViewRepresentable {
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
    @ViewBuilder func pipelineAnchor(_ value: String) -> some View {
        #if DEBUG
        background(PipelineRenderAnchor(value: value))
        #else
        self
        #endif
    }
}
