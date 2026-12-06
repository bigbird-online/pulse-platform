import AppKit
import SwiftUI

struct CostRecordDetail: View {
    let row: CostQueryGroup
    let view: CostQueryView
    let onClose: () -> Void
    @State private var showsEvidence: Bool

    /// `showsEvidence` opens 核对凭据 at first (the reading surfaces start it closed).
    init(row: CostQueryGroup, view: CostQueryView, showsEvidence: Bool = false, onClose: @escaping () -> Void) {
        self.row = row
        self.view = view
        self.onClose = onClose
        _showsEvidence = State(initialValue: showsEvidence)
    }

    private var isWorkItem: Bool {
        !row.isNonWI && !["unassigned", "ambiguous"].contains(row.key["wi"] ?? "unassigned")
    }
    private var hasUsage: Bool { (row.usage?.eventCount ?? 0) > 0 }
    /// Amount, usage span and Agent; a row without usage this period says so instead.
    private var facts: String {
        guard hasUsage else { return "本期没有用量记录 · " + CostTableColumn.agent.text(row) }
        let span = row.detail.flatMap { detail -> String? in
            guard let first = detail.firstUsageAt, let last = detail.lastUsageAt else { return nil }
            return CostDetailContent.dateText(first) + " 至 " + CostDetailContent.dateText(last)
        }
        return [CostTableColumn.amount.text(row), span, CostTableColumn.agent.text(row)].compactMap { $0 }.joined(separator: " · ")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline) {
                Text(row.detailHeadline).font(.caption.weight(.semibold))
                Spacer()
                Button("收起") { onClose() }.buttonStyle(.plain).font(.caption2)
            }
            if let item = row.workItem {
                if let summary = row.detailSummary { Text(summary) }
                Text(row.detailWorkItemLine ?? item.id).foregroundStyle(.secondary)
                if let parent = item.parent {
                    Text("子 WI · 父 WI：" + ([parent, row.parentWorkItem?.title].compactMap { $0 }.joined(separator: " "))
                         + "；本行只计本子 WI").foregroundStyle(.secondary)
                }
                if let family = row.family {
                    Text(family.text + "；本行仍只计本 WI，总计不重复相加")
                }
            } else if isWorkItem, let wi = row.key["wi"] {
                Text(wi).foregroundStyle(.secondary)
            } else if let meaning = row.workItemMeaning {
                Text(meaning).foregroundStyle(.secondary)
            }
            Text(facts)
            if hasUsage, view.collectionBacklog != nil {
                Text(CostQueryView.uncollectedRowText).foregroundStyle(.orange)
            }
            if hasUsage, let partial = row.cost.partialText {
                Text(partial).foregroundStyle(row.cost.withheldConflictParts > 0 ? Color.orange : Color.secondary)
            }
            if hasUsage, !row.cost.note.isEmpty { Text("需处理：" + row.cost.note).foregroundStyle(.orange) }
            if row.hasHolderSupplement {
                HStack(alignment: .firstTextBaseline, spacing: 4) {
                    Text("●").foregroundStyle(Color(nsColor: CostMarks.holderSupplement))
                    Text("其中 \(row.holderSupplementCount) 条用量按该会话写入内核的 WI 归入（写入即切换点）。")
                }
            }
            if row.usageParts.count > 0 {
                Text("按入口、节点、Runtime、模型").fontWeight(.medium)
                ForEach(row.usageParts) { part in
                    HStack(alignment: .firstTextBaseline) {
                        Text(CostQueryGroup.splitColumns.map { $0.text(part) }.joined(separator: " · "))
                        Spacer()
                        Text(CostTableColumn.amount.text(part)).monospacedDigit()
                            .foregroundStyle(part.amountNeedsAttention ? Color.orange : Color.primary)
                    }
                }
            }
            if isWorkItem {
                if let agent = row.outputShownOn {
                    Text("产出：本 WI 本期的合并 PR 与验收成果计在 \(agent) 那一行，此处不重复").foregroundStyle(.secondary)
                } else {
                    CostDetailContent.pullRequestList(row.pullRequests, result: view.validPullRequests)
                    Text("验收成果").fontWeight(.medium)
                    if let absence = row.outcomeAbsenceText {
                        Text(absence).foregroundStyle(.secondary)
                    } else {
                        let refs = Set(row.outcomes?.refs ?? [])
                        CostDetailContent.outcomeList(view.validOutcomes?.items.filter { refs.contains($0.id) } ?? [],
                                                      result: view.validOutcomes, workItemText: { row.outcomeWorkItemText($0) })
                    }
                }
            }
            DisclosureGroup("核对凭据", isExpanded: $showsEvidence) { evidence }
        }.font(.caption2).padding(9)
         .frame(maxWidth: .infinity, alignment: .leading)
         .background(Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 6))
    }

    @ViewBuilder private var evidence: some View {
        VStack(alignment: .leading, spacing: 4) {
            if let summary = row.detailAttributionSummary { Text("归属方式：" + summary) }
            if !row.cost.proofGapNote.isEmpty { Text("完整性未证明：" + row.cost.proofGapNote) }
            Text("租户：\(row.tenantText)\(row.tenantSourceText.map { "（来源：\($0)）" } ?? "")")
            if hasUsage { CostDetailContent.tokenDetails(row.usage?.tokens) }
            if isWorkItem { Text("合并 PR 与验收成果都按 WI 引用，跨行不重复计数") }
            ForEach(row.usageParts) { part in
                if let calls = part.detail?.subcalls {
                    if calls.isValid(eventCount: part.usage?.eventCount ?? 0, runtime: part.key["runtime"]) {
                        Text("调用来源 · \(calls.eventCount) 条子调用用量 · 根入口：\(CostTableColumn.entrypoint.entrypointText(part))")
                        ForEach(calls.items) { call in
                            Text(call.chain + (call.label.map { " · 来源任务：" + $0 } ?? "")
                                 + " · \(call.eventCount) 条用量 · " + (call.basis == "reviewed_launch" ? "经原始凭据复核" : "原生工具执行回执"))
                        }
                        if calls.itemCount > calls.items.count {
                            Text("另有 \(calls.itemCount - calls.items.count) 条调用关系，未列出。")
                        }
                    } else { Text("子调用凭据待核验，未采用来源标签") }
                }
            }
            Text("期间 \(view.periodText)")
        }.foregroundStyle(.secondary)
    }
}

/// Same original-query detail content in both reading surfaces.
enum CostDetailContent {
    /// A WI's output: the PRs the core reviewed and merged, with scores and cost per PR.
    static func pullRequestList(_ prs: CostRowPullRequests?, result: WIPullRequestOutputs?) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            if prs?.count == 0 {
                Text("产出：本期没有经内核合并的 PR").fontWeight(.medium)
            } else if let count = prs?.count {
                Text("产出：合并 PR \(count) 个").fontWeight(.medium)
                if let item = prs?.item {
                    Text(item.costText)
                    ForEach(item.pullRequests) { pr in
                        HStack(alignment: .firstTextBaseline) {
                            Text(pr.title)
                            Spacer()
                            Text(pr.reviewText).foregroundStyle(.secondary)
                        }
                        Text(pr.mergedText).foregroundStyle(.secondary)
                    }
                }
            } else {
                Text("产出：合并 PR 未提供").fontWeight(.medium)
                Text(result?.note ?? "合并 PR 记录未提供，不等于 0 个").foregroundStyle(.secondary)
            }
        }.font(.caption2).frame(maxWidth: .infinity, alignment: .leading)
    }

    /// GitHub merges without a kernel record and direct pushes to main.
    static func anomalyList(_ anomalies: PullRequestAnomalies) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("读取于 " + dateText(anomalies.observedAt)).foregroundStyle(.secondary)
            if anomalies.status != "verified" {
                Text(PullRequestAnomalies.reasonText(anomalies.reason) + "；未核验部分不计为 0。").foregroundStyle(.secondary)
            }
            if anomalies.mergeCount != nil {
                ForEach(anomalies.unrecordedMerges?.items ?? []) { Text($0.line("未经内核合并")) }
            }
            ForEach(anomalies.directCommits?.items ?? []) { Text($0.line) }
            if anomalies.unlistedCount > 0 {
                Text("另有 \(anomalies.unlistedCount) 项未列出").foregroundStyle(.secondary)
            }
        }.font(.caption2).frame(maxWidth: .infinity, alignment: .leading)
    }

    static func outcomeList(_ items: [WIOutcomeItem], result: WIOutcomeResult?,
                            workItemText: @escaping (String) -> String = { $0 }) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(result?.note ?? "Outcome 未提供")
            ForEach(items) { item in
                VStack(alignment: .leading, spacing: 4) {
                    HStack { Text(workItemText(item.wi)).fontWeight(.medium); Spacer(); Text(item.statusText) }
                    Text(item.title ?? "成果名称未随上游凭据提供")
                    if let summary = item.summary { Text(summary) }
                    Text(dateText(item.occurredAt)).foregroundStyle(.secondary)
                    if !item.reviewDecisions.isEmpty {
                        Text("审核状态：" + item.reviewDecisions.joined(separator: "、")).foregroundStyle(.secondary)
                    }
                }.padding(8).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 5))
            }
        }.font(.caption2).frame(maxWidth: .infinity, alignment: .leading)
    }

    /// Anomalies need a correction; proof gaps only qualify completeness.
    @ViewBuilder static func reasonLines(_ cost: QueryMachineCost) -> some View {
        if !cost.note.isEmpty { Text("需处理：" + cost.note).foregroundStyle(.orange) }
        if !cost.proofGapNote.isEmpty { Text("完整性未证明：" + cost.proofGapNote).foregroundStyle(.secondary) }
    }

    static func tokenDetails(_ tokens: [String: CostTokenQuantity]?) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            ForEach(["uncached_input", "cache_write", "output", "cache_read"], id: \.self) { key in
                let label = ["uncached_input":"新输入", "cache_write":"缓存创建", "output":"输出 Token", "cache_read":"缓存复读"][key]!
                let unknown = tokens?[key]?.unknownEventCount ?? 0
                StatsDetailRow(label, StatsFormat.grouped(tokens?[key]?.known) + (unknown > 0 ? " · 另有 \(unknown) 条未知" : ""))
            }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    static func dateText(_ date: Date?) -> String { date.map(StatsFormat.beijingMinute) ?? "未知" }
}
