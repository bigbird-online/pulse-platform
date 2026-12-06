import Foundation

/// 「产线 · PR审核与合并」的一行在途 PR。环节、卡点、下一步与停留都由 exporter
/// （`pipeline.py`）从内核事实分好；App 只按 WI 归组排版，不重新判断环节。
struct PipelineEntry: Identifiable, Equatable, Sendable {
    enum Bucket: String, Sendable, CaseIterable { case blocked, working, queued }
    enum Tone: String, Sendable { case bad, warn, blue, muted }
    /// 仓库（小写）#号：同一 PR 只有一行，展开状态按它保留。
    let id: String
    let repository: String
    let repoName: String
    let number: Int
    let workItemID: String
    let workItemTitle: String
    /// 所属 WI 的父 WI（内核 `parent`）；非子 WI 与旧快照为 nil。
    let workItemParent: String?
    let owner: String
    let author: String
    let phase: String
    let bucket: Bucket
    let tone: Tone
    let round: Int
    let supersededRounds: Int
    let headSHA: String
    let blocker: String
    let next: String
    let enteredAt: Date?
    /// 进入本环节到原观测时刻；nil = 缺进入时间，显示未知。
    let dwellSeconds: Int?
    let review: String
    let reviewNote: String
    let checks: String
    let checksNote: String
    let dispatch: String
    let timeline: [String]
    let basis: String

    init?(row: [String: MetricScalar]) {
        guard row["kind"]?.string == "pr",
              let id = row["id"]?.string, !id.isEmpty,
              let repository = row["repository"]?.string,
              let number = row["number"]?.int,
              let phase = row["phase"]?.string,
              let bucket = row["bucket"]?.string.flatMap(Bucket.init(rawValue:)),
              let round = row["round"]?.int else { return nil }
        self.id = id; self.repository = repository; self.number = number
        self.phase = phase; self.bucket = bucket; self.round = round
        repoName = row["repo_name"]?.string ?? repository
        workItemID = row["work_item_id"]?.string ?? ""
        workItemTitle = row["work_item_title"]?.string ?? ""
        workItemParent = row["work_item_parent"]?.string.flatMap { $0.isEmpty ? nil : $0 }
        owner = row["owner"]?.string ?? ""
        author = row["author"]?.string ?? ""
        tone = row["tone"]?.string.flatMap(Tone.init(rawValue:)) ?? .muted
        supersededRounds = row["superseded_rounds"]?.int ?? 0
        headSHA = row["head_sha"]?.string ?? ""
        blocker = row["blocker"]?.string ?? ""
        next = row["next"]?.string ?? ""
        enteredAt = OikosNode.date(row["entered_at"]?.string)
        dwellSeconds = row["dwell_seconds"]?.int
        review = row["review"]?.string ?? ""
        reviewNote = row["review_note"]?.string ?? ""
        checks = row["checks"]?.string ?? ""
        checksNote = row["checks_note"]?.string ?? ""
        dispatch = row["dispatch"]?.string ?? ""
        timeline = (row["timeline"]?.string ?? "").split(separator: "\n").map(String.init)
        basis = row["basis"]?.string ?? ""
    }

    var title: String { repoName + " #" + String(number) }
    /// 「编号 · 标题」；子 WI 前加「↳ 」。
    var workItemText: String {
        StatsFormat.workItem([workItemID, workItemTitle].filter { !$0.isEmpty }.joined(separator: " · "), parent: workItemParent)
    }
    /// 读屏用的 WI 标题；子 WI 前加「↳ 」。
    var workItemTitleText: String { StatsFormat.workItem(workItemTitle, parent: workItemParent) }

    /// 「2时」「30分」；缺进入时间为「未知」，不写 0。
    var dwellText: String { PipelineFormat.dwell(dwellSeconds) }
}

/// 最近合并：内核读回成功的合并，与在途分开；不代表部署或业务验收。
struct PipelineMerge: Identifiable, Equatable, Sendable {
    let id: String
    let title: String
    let workItemID: String
    let workItemTitle: String
    /// 所属 WI 的父 WI；非子 WI 与旧快照为 nil。
    let workItemParent: String?
    let owner: String
    let observedAt: Date?
    let mergedAt: Date?
    let score: Int?
    let reviewedRounds: Int?
    let decidedByHuman: Bool
    let mergeCommit: String

    init?(row: [String: MetricScalar]) {
        guard row["kind"]?.string == "merged", let id = row["id"]?.string,
              let repository = row["repository"]?.string, let number = row["number"]?.int else { return nil }
        self.id = id
        title = (row["repo_name"]?.string ?? repository) + " #" + String(number)
        workItemID = row["work_item_id"]?.string ?? ""
        workItemTitle = row["work_item_title"]?.string ?? ""
        workItemParent = row["work_item_parent"]?.string.flatMap { $0.isEmpty ? nil : $0 }
        owner = row["owner"]?.string ?? ""
        observedAt = OikosNode.date(row["observed_at"]?.string)
        mergedAt = OikosNode.date(row["merged_at"]?.string)
        score = row["score"]?.int
        reviewedRounds = row["reviewed_rounds"]?.int
        decidedByHuman = row["decision"]?.string == "human"
        mergeCommit = String((row["merge_commit"]?.string ?? "").prefix(10))
    }

    /// 标题行的 WI 标题；子 WI 前加「↳ 」。
    var workItemText: String { StatsFormat.workItem(workItemTitle, parent: workItemParent) }
    /// 第二行「WI 编号 · 负责人 · 审核 · 合并提交」；子 WI 的编号前加「↳ 」。
    var detailLine: String {
        [StatsFormat.workItem(workItemID, parent: workItemParent), owner,
         decidedByHuman ? "人类确认合并" : score.map { "审核 \($0)分" } ?? "审核分未知",
         mergeCommit.isEmpty ? nil : "合并提交 " + mergeCommit]
            .compactMap { $0 }.joined(separator: " · ")
    }
}

/// 一个 WI 名下的在途 PR，折叠行写「Agent · WI · 名字」与件数。
struct PipelineGroup: Identifiable, Equatable, Sendable {
    /// 分组键，展开状态按它保留：有 WI 编号时即编号；缺编号时为「pr:」＋规范化 PR 身份（仓库不分大小写＋PR号），各自成组，不把不同事项并在一起。
    let id: String
    /// WI 编号；exporter 未给时为空。
    let workItemID: String
    /// 负责该 WI 的 Agent（内核 `definition.owner`）；未给时为空。
    let owner: String
    /// WI 标题首行；内核无标题时为空（exporter 以 WI 编号顶替的也算无标题）。
    let name: String
    /// 子 WI 的父 WI；非子 WI 为 nil。
    var parent: String? = nil
    /// 保持 exporter 顺序：受阻在前，同档进入本环节早的在前。
    let entries: [PipelineEntry]
    var blockedCount: Int { entries.filter { $0.bucket == .blocked }.count }
    /// 本组已知停留的最大值；全部缺进入时间为 nil，不当作 0。
    var longestDwell: Int? { entries.compactMap(\.dwellSeconds).max() }
    var agentText: String { owner.isEmpty ? "Agent 未知" : StatsFormat.agentName(owner) }
    var idText: String { workItemID.isEmpty ? "WI 未知" : StatsFormat.workItem(workItemID, parent: parent) }
    var nameText: String { name.isEmpty ? "名字未知" : name }
    /// 「Pulse · wi_20261125_631 · 在 Oracle 节点启用 Agy」；缺哪项写哪项未知，不拿别的字段顶替。
    var lineText: String { [agentText, idText, nameText].joined(separator: " · ") }
    /// 「在途 3 · 受阻 1」；无受阻时只写在途。
    var countText: String {
        "在途 \(entries.count)" + (blockedCount > 0 ? " · 受阻 \(blockedCount)" : "")
    }
}

enum PipelineFormat {
    static func dwell(_ seconds: Int?) -> String {
        guard let seconds, seconds >= 0 else { return "未知" }
        let minutes = seconds / 60
        if minutes < 60 { return "\(minutes)分" }
        if minutes < 24 * 60 { return "\(minutes / 60)时" + (minutes % 60 > 0 ? "\(minutes % 60)分" : "") }
        return "\(minutes / (24 * 60))天" + (minutes % (24 * 60) >= 60 ? "\(minutes % (24 * 60) / 60)时" : "")
    }
}

struct PipelineViewModel: Equatable, Sendable {
    enum Source: String, Sendable { case complete, partial, stale, unavailable }
    /// 内核事实超过这个年龄就是旧记录（与 exporter `wi_facts.MAX_AGE` 同值）。
    static let sourceMaxAge: TimeInterval = 75 * 60
    /// nil：exporter 没有产线指标（旧版本）或行数与汇总对不上。导出时完整或部分、但按 App 当前
    /// 时刻已超过 75 分钟（或快照已过有效期）的，降为 stale：灯、标题、汇总与列表一起按旧记录显示。
    let source: Source?
    let reason: String?
    let observedAt: Date?
    let staleMinutes: Int?
    /// 在途件数；来源不完整、过期或失读时不是当前确数。
    let activeCount: Int?
    let countExact: Bool
    let bucketCounts: [PipelineEntry.Bucket: Int]
    let unreadableWorkItems: Int?
    let entries: [PipelineEntry]
    let merges: [PipelineMerge]
    let mergedCount: Int?
    let mergedTimeUnknown: Int

    /// `now` 是 App 当前时刻；来源年龄按内核原观测时刻算，不看快照生成或刷新时刻。
    init(metrics: SnapshotMetrics, now: Date, snapshotCurrent: Bool = true) {
        let rows = metrics.rows(MetricID.pipeline) ?? []
        let head = rows.first(where: { $0["kind"]?.string == "pipeline" })
        let entries = rows.compactMap(PipelineEntry.init(row:))
        let merges = rows.compactMap(PipelineMerge.init(row:))
        let source = head?["status"]?.string.flatMap(Source.init(rawValue:))
        var counts: [PipelineEntry.Bucket: Int] = [:]
        for bucket in PipelineEntry.Bucket.allCases {
            counts[bucket] = head?["\(bucket.rawValue)_count"]?.int
        }
        let active = head?["active_count"]?.int
        // 守恒：汇总件数与逐行一致、各档之和等于件数、身份不重复；否则整卡读不到。
        let consistent = active == nil ? entries.isEmpty : (
            active == entries.count
            && PipelineEntry.Bucket.allCases.allSatisfy { bucket in counts[bucket] == entries.filter { $0.bucket == bucket }.count }
            && Set(entries.map(\.id)).count == entries.count)
        let observedAt = OikosNode.date(head?["observed_at"]?.string)
        let age = observedAt.map { now.timeIntervalSince($0) }
        let fresh = snapshotCurrent && age.map { (0...Self.sourceMaxAge).contains($0) } == true
        var shown = consistent ? source : nil
        if !fresh, shown == .complete || shown == .partial { shown = .stale }
        self.source = shown
        reason = head?["reason"]?.string
        self.observedAt = observedAt
        staleMinutes = shown == .stale ? age.flatMap { $0 >= 0 ? Int($0 / 60) : nil } ?? head?["stale_minutes"]?.int : nil
        activeCount = consistent ? active : nil
        countExact = consistent && shown == .complete && head?["count_exact"]?.bool == true
        bucketCounts = consistent ? counts : [:]
        unreadableWorkItems = head?["unreadable_work_items"]?.int
        self.entries = consistent ? entries : []
        self.merges = merges
        mergedCount = head?["merged_count"]?.int
        mergedTimeUnknown = head?["merged_time_unknown"]?.int ?? 0
    }

    /// 原观测时读不出的 WI 数；过期后仍是那次记录的覆盖边界。
    private var unreadAtObservation: Int { unreadableWorkItems ?? 0 }

    /// 旧记录：过期或来源不完整，行只作上次记录，不当实时判断。
    var isHistorical: Bool { source == .stale || source == .partial }

    /// 按 WI 归组，缺 WI 编号的 PR 各自一组：有受阻的 WI 在前，其次按本组最久停留（缺进入时间的排在已知之后），再按 WI 编号。
    /// 每件 PR 恰在一组，各组件数之和等于在途件数。
    var groups: [PipelineGroup] {
        var order: [String] = []
        var members: [String: [PipelineEntry]] = [:]
        for entry in entries {
            // 缺编号时复用 exporter 已规范化（仓库小写）的 PR 身份，仓库原文大小写变了分组键与展开状态不变。
            let key = entry.workItemID.isEmpty ? "pr:" + entry.id : entry.workItemID
            if members[key] == nil { order.append(key) }
            members[key, default: []].append(entry)
        }
        let groups = order.map { key -> PipelineGroup in
            let rows = members[key] ?? []
            let wi = rows.first?.workItemID ?? ""
            let owner = rows.first { !$0.owner.isEmpty }?.owner ?? ""
            let name = rows.first { !$0.workItemTitle.isEmpty && $0.workItemTitle != wi }?.workItemTitle ?? ""
            return PipelineGroup(id: key, workItemID: wi, owner: owner, name: name,
                                 parent: rows.first?.workItemParent, entries: rows)
        }
        return groups.sorted { a, b in
            if (a.blockedCount > 0) != (b.blockedCount > 0) { return a.blockedCount > 0 }
            if a.longestDwell != b.longestDwell { return (a.longestDwell ?? -1) > (b.longestDwell ?? -1) }
            return a.id < b.id
        }
    }

    /// WI 行的件数：来源部分时前加「已读」，过期时前加「上次」，不当作当前确数。
    func countText(_ group: PipelineGroup) -> String {
        (source == .partial ? "已读 " : source == .stale ? "上次 " : "") + group.countText
    }

    /// 来源不完整时常显的一行；完整时为 nil，不占位置。
    var coverageText: String? { source == .complete ? nil : sourceText }

    /// 卡片标题右侧，如「在途 7 · 受阻 3」；不完整时不给确数。
    var countText: String {
        switch source {
        case .complete?:
            return "在途 \(activeCount ?? 0) · 受阻 \(bucketCounts[.blocked] ?? 0)"
        case .partial?, .stale?:
            return "当前待核对"
        case .unavailable?, nil:
            return "未读到"
        }
    }

    /// 汇总行，如「7项在途 · 3受阻 · 3处理中 · 1排队」；确证零只在来源完整时出现。
    var summaryText: String {
        let parts = "\(bucketCounts[.blocked] ?? 0)受阻 · \(bucketCounts[.working] ?? 0)处理中 · \(bucketCounts[.queued] ?? 0)排队"
        switch source {
        case .complete?:
            return activeCount == 0 ? "没有在途的已登记 PR（来源完整，已核对为 0）" : "\(activeCount ?? 0)项在途 · " + parts
        case .partial?:
            return "当前总量待核对 · 已读部分 \(activeCount ?? 0) 项：" + parts
        case .stale?:
            let scope = unreadAtObservation > 0 ? "上次已读部分" : "上次记录"
            return "当前总量待核对 · \(scope) \(activeCount ?? 0) 项：" + parts
        case .unavailable?, nil:
            return "在途数未知"
        }
    }

    /// 来源一行：完整、部分、过期、失读与未接入分开说。
    var sourceText: String {
        let at = observedAt.map { "原观测 " + StatsFormat.clockBeijing($0) } ?? "无观测时刻"
        switch source {
        case .complete?:
            return "内核读回完整 · " + at
        case .partial?:
            return "本次有 \(unreadableWorkItems ?? 0) 个 WI 读不出 · 以下为已读部分 · " + at
        case .stale?:
            // 部分来源过期后，读不出的 WI 数照常显示：时间与覆盖两条边界都留在常显处。
            let unread = unreadAtObservation > 0 ? "当时 \(unreadAtObservation) 个 WI 读不出 · 以下为上次已读部分 · " : ""
            return "上次记录 · 原观测已过 \(staleMinutes.map(String.init) ?? "?") 分 · " + unread + at
        case .unavailable?:
            switch reason {
            case "core_export_without_pull_request_pipeline":
                return "内核导出尚未提供在途 PR（未接入）· 在途数未知"
            case "wi_facts_stale", "invalid_wi_facts", "source_not_configured", "invalid_pull_request_pipeline":
                return "内核事实未读到（\(reason ?? "")）· 在途数未知"
            default:
                return "内核事实未读到 · 在途数未知"
            }
        case nil:
            return "产线数据读不到或前后不一致 · 在途数未知"
        }
    }

    var mergedText: String {
        guard let mergedCount else { return "最近合并 · 未读到" }
        return "最近合并 · 近24小时 \(mergedCount) 项" + (mergedTimeUnknown > 0 ? " · \(mergedTimeUnknown) 项读回时间未知" : "")
    }
}
