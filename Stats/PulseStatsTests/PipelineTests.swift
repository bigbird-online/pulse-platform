import AppKit
import SwiftUI
import XCTest
@testable import PulseStats

/// 「产线 · PR审核与合并」：App 只按 WI 归组排版 exporter 分好的环节；守恒、来源边界、默认折叠与展开保留。
final class PipelineTests: XCTestCase {
    private func entry(_ number: Int, phase: String, bucket: String, tone: String = "warn", dwell: Int? = 3600,
                       owner: String = "pulse", wi: String = "wi_20261101_001", title: String = "经营 Oikos 平台",
                       round: Int = 1) -> [String: MetricScalar] {
        ["kind": .string("pr"), "id": .string("bigbird-online/pulse#\(number)"),
         "repository": .string("bigbird-online/PULSE"), "repo_name": .string("PULSE"), "number": .number(Double(number)),
         "work_item_id": .string(wi), "work_item_title": .string(title), "owner": .string(owner),
         "author": .string(owner), "phase": .string(phase), "bucket": .string(bucket), "tone": .string(tone),
         "round": .number(Double(round)), "superseded_rounds": .number(Double(round - 1)),
         "head_sha": .string(String(repeating: "a", count: 40)), "blocker": .string("卡点"), "next": .string("下一步"),
         "entered_at": dwell == nil ? .null : .string("2026-11-24T05:30:00+00:00"),
         "dwell_seconds": dwell.map { .number(Double($0)) } ?? .null,
         "review": .string("第1轮审核 · 通过 · 91分"), "review_note": .string("当前有效提交的独立审核结论。"),
         "checks": .string("失败 1 · 通过 4"), "checks_note": .string("Harness CI / contracts"),
         "dispatch": .string("已派 1 次 · 已接收当前派发"), "timeline": .string("11-24 13:30 登记本轮提交\n11-24 14:00 审核通过"),
         "basis": .string("内核状态 checks_failed")]
    }
    private func summary(_ status: String, active: Int?, blocked: Int? = nil, working: Int? = nil, queued: Int? = nil,
                         reason: String? = nil, exact: Bool? = nil) -> [String: MetricScalar] {
        func n(_ value: Int?) -> MetricScalar { value.map { .number(Double($0)) } ?? .null }
        return ["kind": .string("pipeline"), "id": .string("pipeline"), "status": .string(status),
                "reason": reason.map { .string($0) } ?? .null, "observed_at": .string("2026-11-24T06:30:00+00:00"),
                "stale_minutes": status == "stale" ? .number(100) : .null, "active_count": n(active),
                "blocked_count": n(blocked), "working_count": n(working), "queued_count": n(queued),
                "count_exact": .boolean(exact ?? (status == "complete")), "unreadable_work_items": .number(status == "partial" ? 1 : 0),
                "history_count": .number(2), "merged_count": .number(1), "merged_time_unknown": .number(0),
                "merged_window_hours": .number(24)]
    }
    private let merged: [String: MetricScalar] = [
        "kind": .string("merged"), "id": .string("merged:bigbird-online/pulse#13"), "repository": .string("bigbird-online/PULSE"),
        "repo_name": .string("PULSE"), "number": .number(13), "work_item_id": .string("wi_20261101_002"),
        "work_item_title": .string("服务通知迁移"), "owner": .string("hestia"), "observed_at": .string("2026-11-24T05:55:00+00:00"),
        "merged_at": .string("2026-11-24T05:54:00Z"), "score": .number(90), "reviewed_rounds": .number(1),
        "decision": .string("review"), "head_sha": .string(String(repeating: "c", count: 40)),
        "merge_commit": .string(String(repeating: "f", count: 40))]

    /// 原观测 06:30 之后 10 分钟：来源仍在 75 分钟内。
    private let observed = ISO8601DateFormatter().date(from: "2026-11-24T06:30:00Z")!
    private func viewModel(_ rows: [[String: MetricScalar]], minutesAfter: Double = 10,
                       snapshotCurrent: Bool = true) -> PipelineViewModel {
        PipelineViewModel(metrics: metrics(rows), now: observed.addingTimeInterval(minutesAfter * 60),
                          snapshotCurrent: snapshotCurrent)
    }
    private func metrics(_ rows: [[String: MetricScalar]]) -> SnapshotMetrics {
        SnapshotMetrics([Metric(id: MetricID.pipeline, capabilityID: "s2.ledger_invariants", status: .available,
                                value: .rows(rows), unit: "list", window: "current", quality: .validated, scope: "test")])
    }
    private func busy(_ status: String = "complete") -> [[String: MetricScalar]] {
        [summary(status, active: 4, blocked: 2, working: 1, queued: 1),
         entry(2, phase: "检查失败", bucket: "blocked", tone: "bad", owner: "hestia", wi: "wi_20261101_002", title: "同步检查修复"),
         entry(3, phase: "派审受阻", bucket: "blocked", dwell: nil),
         entry(4, phase: "审核中", bucket: "working", tone: "blue", dwell: 1320, round: 2),
         entry(7, phase: "待派审", bucket: "queued", tone: "muted", dwell: 300, owner: "aki", wi: "wi_20261101_003", title: LONG),
         merged]
    }

    private let LONG = "伴读推文质量专题：提升推文质量与优秀文章数量，让每天都有好文可推"

    func testRowsKeepExporterOrderCountsAndMergesApart() {
        let model = viewModel(busy())
        XCTAssertEqual(model.source, .complete)
        XCTAssertEqual(model.countText, "在途 4 · 受阻 2")
        XCTAssertEqual(model.summaryText, "4项在途 · 2受阻 · 1处理中 · 1排队")
        XCTAssertEqual(model.entries.map(\.number), [2, 3, 4, 7])
        XCTAssertNil(model.coverageText)
        // Recent merges are listed apart and never counted in flight.
        XCTAssertEqual(model.merges.map(\.title), ["PULSE #13"])
        XCTAssertEqual(model.mergedText, "最近合并 · 近24小时 1 项")
    }

    /// 子 WI 只认 exporter 的 work_item_parent：组行编号、所属 WI 与最近合并标题都前加「↳ 」；缺字段当非子 WI。
    func testChildWorkItemsAreMarkedFromTheKernelParentOnly() {
        var child = entry(21, phase: "待派审", bucket: "queued", dwell: 300, wi: "wi_20261101_005", title: "子任务")
        child["work_item_parent"] = .string("wi_20261101_001")
        var childMerge = merged
        childMerge["work_item_parent"] = .string("wi_20261101_001")
        let model = viewModel([summary("complete", active: 2, blocked: 0, working: 0, queued: 2), child,
            entry(22, phase: "待派审", bucket: "queued", dwell: 600), childMerge])
        let groups = model.groups
        XCTAssertEqual(groups.map(\.lineText), ["Pulse · wi_20261101_001 · 经营 Oikos 平台",
            "Pulse · ↳ wi_20261101_005 · 子任务"])
        XCTAssertEqual(groups.map(\.parent), [nil, "wi_20261101_001"])
        XCTAssertEqual(model.entries.map(\.workItemText), ["↳ wi_20261101_005 · 子任务", "wi_20261101_001 · 经营 Oikos 平台"])
        XCTAssertEqual(model.merges.map(\.workItemText), ["↳ 服务通知迁移"])
        XCTAssertEqual(model.entries.map(\.workItemTitleText), ["↳ 子任务", "经营 Oikos 平台"])
        XCTAssertEqual(model.merges.map(\.detailLine), ["↳ wi_20261101_002 · hestia · 审核 90分 · 合并提交 ffffffffff"])
        XCTAssertEqual(viewModel(busy()).merges.map(\.detailLine), ["wi_20261101_002 · hestia · 审核 90分 · 合并提交 ffffffffff"])
        XCTAssertNil(viewModel(busy()).merges.first?.workItemParent)
    }

    /// 一个 WI 一组：有受阻的在前，同档按最久停留；组内保持 exporter 顺序；件数守恒。
    func testGroupsByWorkItemBlockedFirstThenLongestDwell() {
        let groups = viewModel(busy()).groups
        // 002 and 001 both carry a blocked PR; 002 has waited 1h, 001 at most 22 min (#3 unknown).
        XCTAssertEqual(groups.map(\.id), ["wi_20261101_002", "wi_20261101_001", "wi_20261101_003"])
        XCTAssertEqual(groups.map(\.lineText), ["Hestia · wi_20261101_002 · 同步检查修复",
            "Pulse · wi_20261101_001 · 经营 Oikos 平台", "Aki · wi_20261101_003 · " + LONG])
        XCTAssertEqual(groups.map(\.countText), ["在途 1 · 受阻 1", "在途 2 · 受阻 1", "在途 1"])
        XCTAssertEqual(groups[1].entries.map(\.number), [3, 4])
        XCTAssertEqual(groups[1].longestDwell, 1320)  // The unknown dwell is not taken as 0 or as longest.
        XCTAssertEqual(groups.map(\.entries.count).reduce(0, +), 4)
        // Without blocked PRs the longest wait leads; a group with only unknown dwell sorts after known ones.
        let calm = viewModel([summary("complete", active: 3, blocked: 0, working: 1, queued: 2),
            entry(5, phase: "待派审", bucket: "queued", dwell: nil, wi: "wi_a", title: ""),
            entry(6, phase: "审核中", bucket: "working", dwell: 600, wi: "wi_b"),
            entry(8, phase: "待派审", bucket: "queued", dwell: 7200, wi: "wi_c", title: "服务通知迁移")]).groups
        XCTAssertEqual(calm.map(\.id), ["wi_c", "wi_b", "wi_a"])
        XCTAssertEqual(calm.last?.lineText, "Pulse · wi_a · 名字未知")  // No human title: say so, not the id again.
        XCTAssertNil(calm.last?.longestDwell)
    }

    /// 折叠行「Agent · WI · 名字」取自 exporter 的 owner、work_item_id、work_item_title；缺哪项写哪项未知。
    func testGroupLineNamesAgentWorkItemAndTitleAndMarksMissingFields() {
        var bare = entry(9, phase: "待派审", bucket: "queued", dwell: 60, owner: "", wi: "", title: "")
        bare["owner"] = nil; bare["work_item_id"] = nil; bare["work_item_title"] = nil
        let groups = viewModel([summary("complete", active: 3, blocked: 0, working: 0, queued: 3),
            entry(5, phase: "待派审", bucket: "queued", dwell: 900, owner: "", wi: "wi_20261125_631", title: "在 Oracle 节点启用 Agy"),
            // The exporter writes the WI id where the kernel has no title; that is no title either.
            entry(6, phase: "待派审", bucket: "queued", dwell: 600, owner: "marsh", wi: "wi_20261104_103", title: "wi_20261104_103"),
            bare]).groups
        XCTAssertEqual(groups.map(\.lineText), ["Agent 未知 · wi_20261125_631 · 在 Oracle 节点启用 Agy",
            "Marsh · wi_20261104_103 · 名字未知", "Agent 未知 · WI 未知 · 名字未知"])
        XCTAssertEqual(groups.map(\.owner), ["", "marsh", ""])
        XCTAssertEqual(groups.map(\.name), ["在 Oracle 节点启用 Agy", "", ""])
    }

    /// 缺 WI 编号的 PR 不共用一组：各按仓库＋PR号成行，字段不互相拼接。
    func testPullRequestsWithoutWorkItemIDEachFormTheirOwnLine() {
        var onlyOwner = entry(101, phase: "待派审", bucket: "queued", dwell: 900, owner: "pulse", wi: "", title: "")
        onlyOwner["work_item_id"] = nil; onlyOwner["work_item_title"] = nil
        var onlyTitle = entry(102, phase: "待派审", bucket: "queued", dwell: 600, owner: "", wi: "", title: "另一个事项")
        onlyTitle["work_item_id"] = nil; onlyTitle["owner"] = nil
        let groups = viewModel([summary("complete", active: 2, blocked: 0, working: 0, queued: 2), onlyOwner, onlyTitle]).groups
        XCTAssertEqual(groups.map(\.lineText), ["Pulse · WI 未知 · 名字未知", "Agent 未知 · WI 未知 · 另一个事项"])
        XCTAssertEqual(groups.map { $0.entries.map(\.number) }, [[101], [102]])
        XCTAssertEqual(Set(groups.map(\.id)).count, 2)
        XCTAssertEqual(groups.map(\.workItemID), ["", ""])
    }

    /// 同一 WI 的 PR 仍并成一行；缺编号的另起一行，不并入有编号的组。
    func testMissingWorkItemIDDoesNotJoinAKnownWorkItem() {
        var orphan = entry(103, phase: "待派审", bucket: "queued", dwell: 300, owner: "hestia", wi: "", title: "")
        orphan["work_item_id"] = nil; orphan["work_item_title"] = nil
        let groups = viewModel([summary("complete", active: 3, blocked: 0, working: 0, queued: 3),
            entry(7, phase: "待派审", bucket: "queued", dwell: 1200, wi: "wi_a", title: "甲事项"),
            orphan,
            entry(8, phase: "待派审", bucket: "queued", dwell: 600, wi: "wi_a", title: "甲事项")]).groups
        XCTAssertEqual(groups.map(\.lineText), ["Pulse · wi_a · 甲事项", "Hestia · WI 未知 · 名字未知"])
        XCTAssertEqual(groups.map { $0.entries.map(\.number) }, [[7, 8], [103]])
        XCTAssertEqual(groups.map(\.entries.count).reduce(0, +), 3)
    }

    /// 缺 WI 编号的分组键取规范化 PR 身份：两次快照仓库原文大小写不同，分组键相同、刷新后仍展开。
    @MainActor
    func testMissingWorkItemGroupKeyIgnoresRepositoryCaseAcrossRefresh() async throws {
        func snapshot(_ repository: String) -> [[String: MetricScalar]] {
            var orphan = entry(101, phase: "待派审", bucket: "queued", dwell: 900, wi: "", title: "")
            orphan["work_item_id"] = nil; orphan["work_item_title"] = nil
            orphan["repository"] = .string(repository)
            return [summary("complete", active: 1, blocked: 0, working: 0, queued: 1), orphan]
        }
        let before = viewModel(snapshot("bigbird-online/PULSE"))
        let after = viewModel(snapshot("bigbird-online/pulse"))
        XCTAssertEqual(before.groups.map(\.id), ["pr:bigbird-online/pulse#101"])
        XCTAssertEqual(after.groups.map(\.id), before.groups.map(\.id))
        let (host, window) = try await host(PipelineSection(model: before,
            initiallyExpandedGroups: [before.groups[0].id]))
        defer { window.orderOut(nil) }
        XCTAssertNotNil(find(host, "pipeline-entry-bigbird-online/pulse#101"))
        host.rootView = wrap(PipelineSection(model: after))
        try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
        XCTAssertNotNil(find(host, "pipeline-entry-bigbird-online/pulse#101"))
    }

    func testDwellIsUnknownWithoutEntryTimeAndNeverZero() {
        let model = viewModel(busy())
        XCTAssertEqual(model.entries[1].dwellText, "未知")
        XCTAssertNil(model.entries[1].enteredAt)
        XCTAssertEqual(model.entries[0].dwellText, "1时")
        XCTAssertEqual(model.entries[2].dwellText, "22分")
        XCTAssertEqual(PipelineFormat.dwell(26 * 3600), "1天2时")
    }

    func testPartialStaleUnavailableAndConfirmedEmptyAreDistinct() {
        let partial = viewModel(busy("partial"))
        XCTAssertEqual(partial.countText, "当前待核对")
        XCTAssertTrue(partial.isHistorical)
        XCTAssertFalse(partial.countExact)
        XCTAssertTrue(partial.sourceText.hasPrefix("本次有 1 个 WI 读不出"))
        XCTAssertEqual(partial.coverageText, partial.sourceText)
        XCTAssertEqual(partial.groups.map(partial.countText), ["已读 在途 1 · 受阻 1", "已读 在途 2 · 受阻 1", "已读 在途 1"])
        let stale = viewModel(busy("stale"), minutesAfter: 100)
        XCTAssertEqual(stale.countText, "当前待核对")
        XCTAssertTrue(stale.sourceText.contains("原观测已过 100 分"))
        XCTAssertEqual(stale.entries.count, 4)  // Old records stay readable, marked historical.
        XCTAssertEqual(stale.countText(stale.groups[0]), "上次 在途 1 · 受阻 1")
        let legacy = viewModel([summary("unavailable", active: nil,
            reason: "core_export_without_pull_request_pipeline"), merged])
        XCTAssertEqual(legacy.countText, "未读到")
        XCTAssertNil(legacy.activeCount)
        XCTAssertTrue(legacy.sourceText.contains("未接入"))
        XCTAssertEqual(legacy.merges.count, 1)
        let empty = viewModel([summary("complete", active: 0, blocked: 0, working: 0, queued: 0)])
        XCTAssertEqual(empty.countText, "在途 0 · 受阻 0")
        XCTAssertEqual(empty.groups, [])
        XCTAssertTrue(empty.summaryText.contains("已核对为 0"))
        XCTAssertNil(PipelineViewModel(metrics: SnapshotMetrics([]), now: observed).source)  // Older exporter: unknown, not 0.
        XCTAssertEqual(PipelineViewModel(metrics: SnapshotMetrics([]), now: observed).countText, "未读到")
    }

    /// 导出时完整，但原观测到 App 当前已超 75 分钟（或快照过期）：灯、标题、汇总与列表一起降为旧记录。
    func testSourceAgeIsJudgedFromTheOriginalObservationAtAppTime() {
        let zero = [summary("complete", active: 0, blocked: 0, working: 0, queued: 0)]
        XCTAssertEqual(viewModel(zero, minutesAfter: 74).source, .complete)
        for old in [viewModel(zero, minutesAfter: 80), viewModel(zero, minutesAfter: 10, snapshotCurrent: false)] {
            XCTAssertEqual(old.source, .stale)
            XCTAssertTrue(old.isHistorical)
            XCTAssertFalse(old.countExact)
            XCTAssertEqual(old.countText, "当前待核对")
            XCTAssertFalse(old.summaryText.contains("已核对为 0"))
        }
        XCTAssertTrue(viewModel(zero, minutesAfter: 80).sourceText.contains("原观测已过 80 分"))
        let busyOld = viewModel(busy(), minutesAfter: 80)
        XCTAssertEqual(busyOld.countText, "当前待核对")
        XCTAssertTrue(busyOld.summaryText.hasPrefix("当前总量待核对 · 上次记录 4 项"))
        XCTAssertEqual(busyOld.entries.count, 4)
        // A clock before the observation cannot vouch for the source either.
        XCTAssertEqual(viewModel(zero, minutesAfter: -5).source, .stale)
        XCTAssertEqual(viewModel([summary("unavailable", active: nil)], minutesAfter: 80).source, .unavailable)
    }

    /// 部分来源过期：常显的来源行与汇总同时保留过期分钟和读不出的 WI 数，不只在展开处可见。
    func testStalePartialSourceKeepsCoverageVisible() {
        var head = summary("partial", active: 0, blocked: 0, working: 0, queued: 0)
        head["unreadable_work_items"] = .number(2)
        let fresh = viewModel([head], minutesAfter: 70)
        XCTAssertEqual(fresh.source, .partial)
        XCTAssertTrue(fresh.sourceText.contains("2 个 WI 读不出"))
        XCTAssertTrue(fresh.summaryText.contains("已读部分 0 项"))
        for old in [viewModel([head], minutesAfter: 80), viewModel([head], minutesAfter: 10, snapshotCurrent: false)] {
            XCTAssertEqual(old.source, .stale)
            XCTAssertTrue(old.sourceText.contains("2 个 WI 读不出"))
            XCTAssertTrue(old.summaryText.contains("上次已读部分 0 项"))
            XCTAssertFalse(old.summaryText.contains("已核对为 0"))
        }
        XCTAssertTrue(viewModel([head], minutesAfter: 80).sourceText.contains("原观测已过 80 分"))
        // An exporter-side stale record of a partial read carries the same count.
        var exported = head
        exported["status"] = .string("stale")
        XCTAssertTrue(viewModel([exported], minutesAfter: 100).sourceText.contains("当时 2 个 WI 读不出"))
        // A complete source that went stale has nothing unread to report.
        let whole = viewModel([summary("complete", active: 0, blocked: 0, working: 0, queued: 0)], minutesAfter: 80)
        XCTAssertFalse(whole.sourceText.contains("读不出"))
        XCTAssertTrue(whole.summaryText.contains("上次记录 0 项"))
    }

    func testCountsThatDoNotConserveBlankTheList() {
        var rows = busy()
        rows[0]["active_count"] = .number(5)
        let model = viewModel(rows)
        XCTAssertNil(model.source)
        XCTAssertEqual(model.entries, [])
        XCTAssertNil(model.activeCount)
        var duplicate = busy()
        duplicate[2] = entry(2, phase: "派审受阻", bucket: "blocked")
        XCTAssertNil(viewModel(duplicate).source)
    }

    @MainActor
    private func find(_ view: NSView, _ id: String) -> NSView? {
        if view.identifier?.rawValue == id { return view }
        return view.subviews.compactMap { find($0, id) }.first
    }

    @MainActor
    private func wrap(_ root: PipelineSection, width: CGFloat = 420, dark: Bool = false) -> AnyView {
        AnyView(ScrollView { root.padding(14) }
            .frame(width: width, height: 580).background(Color(nsColor: .windowBackgroundColor))
            .environment(\.colorScheme, dark ? .dark : .light))
    }

    @MainActor
    private func host(_ root: PipelineSection, width: CGFloat = 420, dark: Bool = false) async throws
        -> (NSHostingView<AnyView>, NSWindow) {
        let host = NSHostingView(rootView: wrap(root, width: width, dark: dark))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: width, height: 580), styleMask: [.titled],
                              backing: .buffered, defer: false)
        window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        window.contentView = host; window.orderFront(nil)
        try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
        return (host, window)
    }

    @MainActor
    private func save(_ host: NSHostingView<AnyView>, _ name: String) throws {
        guard let folder = Bundle.main.object(forInfoDictionaryKey: "PulseTestRenderDirectory") as? String,
              !folder.isEmpty, let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return }
        try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        host.cacheDisplay(in: host.bounds, to: rep)
        try rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: folder)
            .appendingPathComponent(name + ".png"))
    }

    private let groupIDs = ["wi_20261101_002", "wi_20261101_001", "wi_20261101_003"]
    private let prIDs = ["bigbird-online/pulse#2", "bigbird-online/pulse#3", "bigbird-online/pulse#4",
                         "bigbird-online/pulse#7"]

    /// 默认只有 WI 行与折叠的最近合并：没有 PR 行、表头、筛选、搜索或来源面板。
    @MainActor
    func testCollapsedDefaultShowsOnlyWorkItemLinesInBothAppearances() async throws {
        let model = viewModel(busy())
        for dark in [false, true] {
            let (host, window) = try await host(PipelineSection(model: model), dark: dark)
            defer { window.orderOut(nil) }
            let section = try XCTUnwrap(find(host, "pipeline-section"))
            let box = section.convert(section.bounds, to: host)
            XCTAssertEqual(box.minX, 14, accuracy: 1); XCTAssertEqual(box.width, 392, accuracy: 1)
            let rects = try groupIDs.map { id -> CGRect in
                let line = try XCTUnwrap(find(host, "pipeline-group-" + id))
                let rect = line.convert(line.bounds, to: host)
                XCTAssertGreaterThanOrEqual(rect.minX, 14); XCTAssertLessThanOrEqual(rect.maxX, 406)
                return rect
            }
            let tops = rects.map(\.minY)
            // The long title of wi_20261101_003 truncates in one line instead of wrapping.
            XCTAssertEqual(rects[2].height, rects[1].height, accuracy: 1)
            // Drawn in model order, blocked WIs first, whichever way the host flips.
            XCTAssertTrue(tops == tops.sorted() || tops == tops.sorted(by: >))
            XCTAssertEqual(Set(tops).count, 3)
            for id in prIDs { XCTAssertNil(find(host, "pipeline-entry-" + id)) }
            for id in ["pipeline-source", "pipeline-summary", "pipeline-search", "pipeline-filter-all"] {
                XCTAssertNil(find(host, id))
            }
            XCTAssertNotNil(find(host, "pipeline-merged"))
            XCTAssertNil(find(host, "pipeline-merged-merged:bigbird-online/pulse#13"))
            XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
            try save(host, "pipeline-collapsed-\(dark ? "dark" : "light")")
        }
    }

    /// 展开一个 WI 只列它的 PR，一件一行；再点一件才出详情。
    @MainActor
    func testExpandingOneWorkItemListsOnlyItsPullRequests() async throws {
        let model = viewModel(busy())
        for dark in [false, true] {
            let (host, window) = try await host(PipelineSection(model: model, initiallyExpandedGroups: [groupIDs[1]]),
                                                dark: dark)
            defer { window.orderOut(nil) }
            XCTAssertNotNil(find(host, "pipeline-entry-" + prIDs[1]))
            XCTAssertNotNil(find(host, "pipeline-entry-" + prIDs[2]))
            XCTAssertNil(find(host, "pipeline-entry-" + prIDs[0]))
            XCTAssertNil(find(host, "pipeline-entry-" + prIDs[3]))
            XCTAssertNil(find(host, "pipeline-detail-" + prIDs[1]))
            let line = try XCTUnwrap(find(host, "pipeline-entry-" + prIDs[1]))
            let rect = line.convert(line.bounds, to: host)
            XCTAssertGreaterThanOrEqual(rect.minX, 14); XCTAssertLessThanOrEqual(rect.maxX, 406)
            XCTAssertEqual(host.fittingSize.width, 420, accuracy: 1)
            try save(host, "pipeline-expanded-\(dark ? "dark" : "light")")
        }
        let (host, window) = try await host(PipelineSection(model: model, initiallyExpandedGroups: [groupIDs[1]],
                                                            initiallyExpanded: [prIDs[1]]))
        defer { window.orderOut(nil) }
        XCTAssertNotNil(find(host, "pipeline-detail-" + prIDs[1]))
        XCTAssertNil(find(host, "pipeline-detail-" + prIDs[2]))
        try save(host, "pipeline-pr-detail-light")
    }

    /// 来源不完整时常显一行覆盖说明，完整时不显示；确证为 0 照说。
    @MainActor
    func testCoverageLineAppearsOnlyWhenSourceIsIncomplete() async throws {
        for (model, shown) in [(viewModel(busy()), false), (viewModel(busy("partial")), true),
                               (viewModel(busy(), minutesAfter: 100), true)] {
            let (host, window) = try await host(PipelineSection(model: model))
            defer { window.orderOut(nil) }
            XCTAssertEqual(find(host, "pipeline-source") != nil, shown)
            XCTAssertNotNil(find(host, "pipeline-group-" + groupIDs[0]))  // Old records stay readable.
        }
        let (host, window) = try await host(PipelineSection(model: viewModel([summary("complete", active: 0,
            blocked: 0, working: 0, queued: 0)])))
        defer { window.orderOut(nil) }
        XCTAssertNotNil(find(host, "pipeline-summary"))
        XCTAssertNil(find(host, "pipeline-source"))
    }

    @MainActor
    func testRefreshKeepsExpandedWorkItemsAndRows() async throws {
        var rows = busy()
        let (host, window) = try await host(PipelineSection(model: viewModel(rows),
            initiallyExpandedGroups: [groupIDs[1]], initiallyExpanded: [prIDs[1]]))
        defer { window.orderOut(nil) }
        XCTAssertNotNil(find(host, "pipeline-detail-" + prIDs[1]))
        // A refresh brings a new snapshot; the section keeps the reader's place by WI id and repo+PR.
        rows[2]["blocker"] = .string("派审回执未到")
        host.rootView = wrap(PipelineSection(model: viewModel(rows)))
        try await Task.sleep(nanoseconds: 150_000_000); host.layoutSubtreeIfNeeded()
        XCTAssertNotNil(find(host, "pipeline-detail-" + prIDs[1]))
        XCTAssertNotNil(find(host, "pipeline-entry-" + prIDs[2]))
        XCTAssertNil(find(host, "pipeline-entry-" + prIDs[0]))  // Unopened WIs stay folded.
    }
}
